"""Razer input devices: discovery/hotplug (udev), grab + routing, vendor hidraw."""
from __future__ import annotations

import asyncio
import contextlib
import errno
import inspect
import logging
import os
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any

import pyudev
from evdev import InputDevice
from evdev import ecodes as E

from razertux.devices.db import load_devices
from razertux.engine.output import Output
from razertux.hw.button_maps import NAGA_V2_PRO, ButtonMap, InputSignal, identify
from razertux.hw.buttons import ButtonId, identify_vendor

from .uinput_out import VIRTUAL_NAME, VIRTUAL_NAMES

logger = logging.getLogger(__name__)

__all__ = ["VIRTUAL_NAME", "VIRTUAL_NAMES", "DeviceWatcher", "HidrawReader", "InputRouter",
           "classify", "source_from_links"]

NAGA_VENDOR = RAZER_VENDOR = "1532"
NAGA_PIDS = {"00a7", "00a8", "00e7", "00e8"}


def known_pids() -> frozenset[int]:
    """Every USB product id of the device database."""
    return frozenset(pid for info in load_devices().values() for pid in info.pids)

# Opening right at login can fail until logind/udev applied the seat ACL (EACCES/EPERM),
# or while another program still holds the grab (EBUSY): those are retried.
_RETRY_ERRNOS = {errno.EACCES, errno.EPERM, errno.EBUSY}
HELD_CHECK = 0.02  # seconds between looks whether a button held before the grab was let go
BUSY_RETRY, BUSY_TRIES = 1.0, 5  # another program holds the grab when the button is let go
# Wheel axes are produced by the mapper itself (WHEEL_* buttons), never forwarded.
_WHEEL_AXES = {E.REL_WHEEL, E.REL_HWHEEL, E.REL_WHEEL_HI_RES, E.REL_HWHEEL_HI_RES}


_LINK_RE = re.compile(r"-(?:if(?P<n>\d+)-)?event-(?P<kind>mouse|kbd)$|-event-if(?P<ev>\d+)$")


def source_from_links(links: Iterable[str]) -> str | None:
    """Source name from a /dev/input/by-id link suffix, or None.

    event-mouse -> mouse, ifNN-event-kbd -> ifNN, ifNN-event-mouse -> ifNN_mouse,
    event-ifNN -> ifNN_event."""
    for link in links:
        if "/by-id/" not in link:
            continue
        m = _LINK_RE.search(link)
        if not m:
            continue
        if m["ev"]:
            return f"if{m['ev']}_event"
        n, kind = m["n"], m["kind"]
        if kind == "mouse":
            return f"if{n}_mouse" if n else "mouse"
        if n:
            return f"if{n}"
    return None


def classify(props: Mapping[str, str], known_pids: set[int]) -> tuple[int, str] | None:
    """(pid, source) for a udev input event node of a known Razer device, else None."""
    if not props.get("DEVNAME", "").startswith("/dev/input/event"):
        return None
    if props.get("ID_VENDOR_ID", "").lower() != RAZER_VENDOR:
        return None
    try:
        pid = int(props.get("ID_MODEL_ID", ""), 16)
    except ValueError:
        return None
    if pid not in known_pids:
        return None
    source = source_from_links(props.get("DEVLINKS", "").split())
    if source:
        return pid, source
    # Fallback (e.g. different by-id names on the wireless dongle).
    iface = props.get("ID_USB_INTERFACE_NUM", "")
    keyboard = props.get("ID_INPUT_KEYBOARD") == "1"
    if iface == "00":
        return (pid, "mouse") if props.get("ID_INPUT_MOUSE") == "1" else None
    if iface.isdigit() and keyboard:
        return pid, f"if{iface}"
    if iface == "01":
        return pid, "if01_event"
    return None


def _sys_path(udev_dev: Any) -> str | None:
    return getattr(udev_dev, "sys_path", None)


def _list_input_devices():
    return pyudev.Context().list_devices(subsystem="input")


class DeviceWatcher:
    """Reports evdev nodes of every mouse in the device database (initial scan + udev
    hotplug); never our uinput device. The PID travels with the device (dev.info.product).

    on_added(source, dev) may return False when it could not use the device (grab
    failed); like a refused open (EACCES/EPERM/EBUSY) that is retried `retries` times,
    `retry_delay` seconds apart."""

    def __init__(self, on_added: Callable[[str, Any], bool | None],
                 on_removed: Callable[[str], None],
                 *, list_devices: Callable[[], Iterable[Any]] = _list_input_devices,
                 open_device: Callable[[str], Any] = InputDevice,
                 retries: int = 5, retry_delay: float = 1.0,
                 call_later: Callable[..., Any] | None = None,
                 pids: Iterable[int] | None = None) -> None:
        self._pids = set(known_pids() if pids is None else pids)
        self._on_added = on_added
        self._on_removed = on_removed
        self._list = list_devices
        self._open = open_device
        self._retries = retries
        self._retry_delay = retry_delay
        self._call_later = call_later
        self._stopped = False
        self._known: dict[str, str] = {}  # node path -> sys_path of the device behind it
        self._monitor: pyudev.Monitor | None = None

    def scan(self) -> None:
        for udev_dev in self._list():
            self._add(udev_dev)

    def start(self) -> None:
        self._monitor = pyudev.Monitor.from_netlink(pyudev.Context())
        self._monitor.filter_by("input")
        self._monitor.start()
        asyncio.get_running_loop().add_reader(self._monitor.fileno(), self._poll)

    def stop(self) -> None:
        self._stopped = True  # pending retries become no-ops
        if self._monitor is not None:
            asyncio.get_running_loop().remove_reader(self._monitor.fileno())
            self._monitor = None

    def _poll(self) -> None:
        while self._monitor is not None and (d := self._monitor.poll(timeout=0)) is not None:
            self.handle_udev(d)

    def handle_udev(self, udev_dev: Any) -> None:
        try:
            if udev_dev.action == "add":
                self._add(udev_dev)
            elif udev_dev.action == "remove":
                path = udev_dev.device_node
                # a node path can be reused before the old device's removal arrives
                # (driver rebind): only the device we hold may remove it
                if path in self._known and self._known[path] == _sys_path(udev_dev):
                    del self._known[path]
                    self._on_removed(path)
        except Exception:
            logger.exception("Error handling udev event")

    def _retry(self, udev_dev: Any, attempt: int) -> bool:
        """Schedule another _add; False once the retries are used up."""
        if attempt >= self._retries:
            return False
        later = self._call_later or asyncio.get_running_loop().call_later
        later(self._retry_delay, self._add, udev_dev, attempt + 1)
        return True

    def _add(self, udev_dev: Any, attempt: int = 0) -> None:
        if self._stopped:
            return
        found = classify(dict(udev_dev.properties), self._pids)
        path = udev_dev.device_node
        if found is None or self._known.get(path, "-") == _sys_path(udev_dev):
            return  # not ours, or already added (a known path with a new device replaces it)
        source = found[1]
        try:
            dev = self._open(path)
        except OSError as e:
            if e.errno in _RETRY_ERRNOS and self._retry(udev_dev, attempt):
                logger.info("Cannot open %s yet (%s), retrying ...", path, e)
            else:
                logger.warning("Cannot open %s: %s", path, e)
            return
        if dev.name in VIRTUAL_NAMES:
            dev.close()
            return
        self._known[path] = _sys_path(udev_dev)
        logger.info("Razer device found: %s (%s, %#06x)", path, source, found[0])
        try:
            ok = self._on_added(source, dev)
        except Exception:
            logger.exception("Error adding %s", path)
            return
        if ok is False:  # not grabbed (e.g. EBUSY): forget it, try again later
            del self._known[path]
            if not self._retry(udev_dev, attempt):
                logger.warning("Giving up on %s: cannot be used exclusively", path)


_TILT_BITS = ((0x20, ButtonId.WHEEL_LEFT), (0x40, ButtonId.WHEEL_RIGHT))


class InputRouter:
    """Feeds one mouse's button events into its mapper and forwards the rest.

    Grab on demand: with grab=False nodes are read but not grabbed and their events
    are ignored (the system sees the mouse directly). set_grab() switches all nodes.
    learn(cb): the next EV_KEY press the button map does not know is handed to cb
    (it may be async) instead of the output; press, repeats and release are swallowed."""

    def __init__(self, mapper: Any, out: Output, button_map: ButtonMap | None = None,
                 *, grab: bool = True) -> None:
        self._mapper = mapper
        self._out = out
        self._map: ButtonMap = dict(NAGA_V2_PRO if button_map is None else button_map)
        self._grab = grab
        self._devs: dict[str, tuple[Any, asyncio.Task]] = {}
        self._sources: dict[str, str] = {}
        self._grabbed: set[str] = set()  # paths currently grabbed
        self._waiting: dict[str, asyncio.Task] = {}  # grabs delayed by a held button
        self._top_down: list[ButtonId] = []
        self._tilt_down: set[ButtonId] = set()
        self._bg: set[asyncio.Task] = set()
        self._learn: Callable[[InputSignal], Any] | None = None
        self._swallow: set[tuple[str, int]] = set()  # (source, code) of a learned key
        self._ignored: frozenset[InputSignal] = frozenset()  # keys dropped outright

    @property
    def paths(self) -> set[str]:
        return set(self._devs)

    @property
    def grabbed(self) -> bool:
        """Whether nodes are (to be) grabbed."""
        return self._grab

    def set_map(self, button_map: ButtonMap) -> None:
        self._map = dict(button_map)

    @property
    def ignored(self) -> frozenset[InputSignal]:
        return self._ignored

    def set_ignored(self, signals: frozenset[InputSignal]) -> None:
        """Key events that are dropped (not mapped, learned or forwarded)."""
        self._ignored = frozenset(signals)

    async def release_side_buttons(self) -> None:
        """Release held side buttons (the side plate lost contact, so their release
        never comes); other buttons stay down."""
        for button in self._mapper.held_buttons():
            if button.value.startswith("side_"):
                await self._mapper.handle(button, 0)

    def add(self, source: str, dev: Any) -> bool:
        """Start reading (and grab if grabbing is on); False if the grab failed
        (device closed)."""
        loop = asyncio.get_running_loop()
        stale = self._devs.pop(dev.path, None)
        if stale:
            # Node path reused before we saw the removal: retire the old device.
            old, task = stale
            task.cancel()
            self._stop_waiting(dev.path)
            if dev.path in self._grabbed:
                with contextlib.suppress(OSError):
                    old.ungrab()
            self._grabbed.discard(dev.path)
            old.close()
            # Created before the new reader task, so the release runs first.
            self._background(self._release())
        wait = False
        if self._grab:
            try:
                wait = not self._grab_released(dev)
            except OSError as e:
                logger.warning("Cannot grab %s exclusively: %s", dev.path, e)
                dev.close()
                return False
        task = loop.create_task(self._read(source, dev))
        self._devs[dev.path] = (dev, task)
        self._sources[dev.path] = source
        if wait:
            self._wait_for_release(dev)
        return True

    def _grab_released(self, dev: Any) -> bool:
        """Grab the node unless one of its buttons is down (False). After a grab nobody else
        sees the release: the desktop would count the button as held for good and drop all
        its further clicks, also those of our virtual mouse (KWin does)."""
        if dev.active_keys():
            return False
        dev.grab()
        if dev.active_keys():  # pressed in between: the desktop may have seen that
            dev.ungrab()
            return False
        self._grabbed.add(dev.path)
        return True

    def _wait_for_release(self, dev: Any) -> None:
        if dev.path not in self._waiting:
            logger.info("%s: a button is held down, taking over once it is released", dev.path)
            self._waiting[dev.path] = asyncio.get_running_loop().create_task(self._grab_later(dev))

    def _stop_waiting(self, path: str) -> None:
        task = self._waiting.pop(path, None)
        if task is not None:
            task.cancel()

    async def _grab_later(self, dev: Any) -> None:
        """Until then the node's events are ignored: the system still gets them itself."""
        delay, busy = HELD_CHECK, 0
        while True:
            await asyncio.sleep(delay)
            delay = HELD_CHECK
            try:
                if self._grab_released(dev):
                    break
            except OSError as e:
                busy += 1
                if e.errno != errno.EBUSY or busy >= BUSY_TRIES:
                    logger.warning("Cannot grab %s exclusively: %s", dev.path, e)
                    break
                delay = BUSY_RETRY
        self._waiting.pop(dev.path, None)  # no await since the grab: still our own entry

    async def set_grab(self, on: bool) -> None:
        """Grab or release every node. Releasing first lets go of held outputs."""
        self._grab = on
        if not on:
            for path in list(self._waiting):
                self._stop_waiting(path)
            self._swallow.clear()  # their releases now go to the system, not to us
            await self._release()
        on = self._grab  # re-read: a newer set_grab may have run while we awaited
        for path, (dev, _task) in list(self._devs.items()):
            if on and path not in self._grabbed:
                try:
                    if self._grab_released(dev):
                        self._stop_waiting(path)
                    else:
                        self._wait_for_release(dev)
                except OSError as e:
                    logger.warning("Cannot grab %s exclusively: %s", path, e)
            elif not on and path in self._grabbed:
                with contextlib.suppress(OSError):
                    dev.ungrab()
                self._grabbed.discard(path)

    def learn(self, callback: Callable[[InputSignal], Any] | None) -> None:
        """Hand the next unknown key press to callback (None: stop learning)."""
        self._learn = callback

    async def remove(self, path: str) -> None:
        """Device unplugged: stop reading, forget it, release everything held."""
        await self.finish_remove(self.detach(path))

    def detach(self, path: str) -> tuple[Any, Any] | None:
        """Forget the node at ``path`` right away (no await), so a new node that reuses
        the path before the clean-up runs is not touched by it. Returns what
        finish_remove needs."""
        entry = self._devs.pop(path, None)
        self._stop_waiting(path)
        self._grabbed.discard(path)
        self._sources.pop(path, None)
        return entry

    async def finish_remove(self, entry: tuple[Any, Any] | None) -> None:
        """Second half of remove(): stop the detached reader and release what is held."""
        if entry:
            dev, task = entry
            await _cancel(task)
            dev.close()
        await self._release()

    async def close(self) -> None:
        for path in list(self._waiting):
            self._stop_waiting(path)
        # snapshots: add() may run while we await (a node arriving during shutdown)
        for _dev, task in list(self._devs.values()):
            await _cancel(task)
        if self._bg:
            await asyncio.gather(*list(self._bg), return_exceptions=True)
        await self._release()  # key-ups still reach uinput before we let go
        for path, (dev, task) in list(self._devs.items()):
            task.cancel()  # no-op for the ones stopped above; added meanwhile otherwise
            self._stop_waiting(path)
            if path in self._grabbed:
                with contextlib.suppress(OSError):
                    dev.ungrab()
            dev.close()
        self._devs.clear()
        self._grabbed.clear()

    async def vendor_report(self, report: bytes) -> None:
        res = identify_vendor(report)
        if res is None:
            return
        button, pressed = res
        if pressed and button is not None:
            if button not in self._top_down:
                self._top_down.append(button)
            await self._mapper.handle(button, 1)
        elif not pressed:
            while self._top_down:
                await self._mapper.handle(self._top_down.pop(), 0)

    async def tilt_report(self, report: bytes) -> None:
        """Naga if00 hidraw mouse report: wheel tilt left/right are bits 0x20/0x40 of
        byte 0, which the HID descriptor declares as padding, so evdev never sees them."""
        if not report:
            return
        for bit, button in _TILT_BITS:
            pressed = bool(report[0] & bit)
            if pressed != (button in self._tilt_down):
                (self._tilt_down.add if pressed else self._tilt_down.discard)(button)
                await self._mapper.handle_held(button, int(pressed))

    def _background(self, coro: Any) -> None:
        bg = asyncio.get_running_loop().create_task(coro)
        self._bg.add(bg)
        bg.add_done_callback(self._bg.discard)

    async def _release(self) -> None:
        self._top_down.clear()
        self._tilt_down.clear()
        try:
            await self._mapper.release_all()
        except Exception:
            logger.exception("release_all failed")

    async def _read(self, source: str, dev: Any) -> None:
        pending = False
        try:
            async for event in dev.async_read_loop():
                if dev.path not in self._grabbed:
                    continue  # not ours: the system gets this node's events itself
                try:
                    pending = await self._dispatch(source, event, pending)
                except Exception:
                    logger.exception("Error handling event from %s", dev.path)
        except OSError as e:
            if e.errno == errno.ENODEV:
                logger.info("%s removed", dev.path)
            else:
                logger.exception("Read error on %s", dev.path)
        except Exception:
            logger.exception("Read error on %s", dev.path)
        # Read loop ended: the device is gone or unusable.
        if self._devs.get(dev.path, (None,))[0] is dev:
            del self._devs[dev.path]
            self._stop_waiting(dev.path)
            self._grabbed.discard(dev.path)
            self._sources.pop(dev.path, None)
            dev.close()
            await self._release()

    async def _learned(self, source: str, code: int, value: int) -> bool:
        """Learning: True if this key event was taken (and must not be output).
        Only a press (value 1) is learned; releases and repeats are not."""
        if (source, code) in self._swallow:
            return True
        signal = InputSignal(source, E.EV_KEY, code)
        if self._learn is None or value != 1 or signal in self._map:
            return False
        callback, self._learn = self._learn, None
        self._swallow.add((source, code))
        result = callback(signal)
        if inspect.isawaitable(result):
            await result
        return True

    async def _dispatch(self, source: str, event: Any, pending: bool) -> bool:
        """Handle one event; returns whether forwarded output awaits a sync."""
        t, code, value = event.type, event.code, event.value
        if t == E.EV_SYN:
            if code == E.SYN_REPORT and pending:
                self._out.sync()
                return False
            return pending
        if t == E.EV_MSC:
            return pending
        if t == E.EV_KEY and self._ignored and InputSignal(source, t, code) in self._ignored:
            return pending
        if t == E.EV_KEY and (self._learn is not None or self._swallow):
            if await self._learned(source, code, value):
                if value == 0:
                    self._swallow.discard((source, code))
                return pending
        button = identify(self._map, source, t, code, value)
        if button is not None:
            await self._mapper.handle(button, value)
            return pending
        if t == E.EV_REL and code not in _WHEEL_AXES:
            self._out.rel(code, value)
            return True
        if t == E.EV_KEY:
            self._out.key(code, value)
            return True
        return pending


async def _cancel(task: asyncio.Task) -> None:
    if task is asyncio.current_task():
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


class HidrawReader:
    """Reads vendor input reports (if01 hidraw) and hands them to on_report."""

    def __init__(self, path: str, on_report: Callable[[bytes], Awaitable[None]], *,
                 opener: Callable[[str, int], int] = os.open) -> None:
        self.path = path
        self._on_report = on_report
        self._opener = opener
        self._fd = -1
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        self._fd = self._opener(self.path, os.O_RDONLY | os.O_NONBLOCK)
        loop = asyncio.get_running_loop()
        loop.add_reader(self._fd, self._readable)
        self._task = loop.create_task(self._run())

    def _readable(self) -> None:
        try:
            data = os.read(self._fd, 64)
        except BlockingIOError:
            return
        except OSError as e:
            logger.info("hidraw %s ended: %s", self.path, e)
            data = b""
        if not data:
            self._stop_reading()
            self._queue.put_nowait(None)
        else:
            self._queue.put_nowait(data)

    async def _run(self) -> None:
        while (data := await self._queue.get()) is not None:
            try:
                await self._on_report(data)
            except Exception:
                logger.exception("Error handling hidraw report from %s", self.path)

    def _stop_reading(self) -> None:
        if self._fd >= 0:
            asyncio.get_running_loop().remove_reader(self._fd)
            os.close(self._fd)
            self._fd = -1

    async def close(self) -> None:
        self._stop_reading()
        if self._task is not None:
            await _cancel(self._task)
