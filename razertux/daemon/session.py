"""One connected mouse model: driver, input routing, mapper, profile, probe, status.

The daemon keeps one DeviceSession per device model (cable and dongle of the same
model share it; the node connected last is the one we talk to). Everything
the Naga V2 Pro needs beyond the generic driver (device mode, top buttons and firmware
notifications on the if01 hidraw node, scroll-wheel stage, invalid-DPI repair) only runs
when the driver is a NagaV2Pro.

Write protection: every connect starts with the read-only probe. An
experimental (unverified) mouse whose probe fails gets no device setting at all (DPI,
lighting, poll rate, power) until it is reconnected; a verified model only logs a
warning and behaves as before.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

from evdev import ecodes as E

from razertux.backup import BackupError, backup_path, load_backup, restore_backup, save_backup
from razertux.config.model import (
    DPI_MAX, DPI_MIN, MAX_STAGES, NAGA_MODEL, POLL_RATES, Action, DefaultAction, DeviceSettings,
    DisabledAction, Profile, Settings, validate,
)
from razertux.config.store import ModelStore
from razertux.devices.db import DeviceInfo
from razertux.engine.mapper import NAGA_DEFAULT_ACTIONS, Mapper
from razertux.hw.button_maps import NAGA_V2_PRO_IGNORED, InputSignal, map_for
from razertux.hw.buttons import (
    DRIVER_MODE, NORMAL_MODE, ButtonId, identify_vendor, parse_notification,
)
from razertux.i18n import tr
from razertux.openrazer.client import OpenRazerClient, OpenRazerError
from razertux.openrazer.device import OpenRazerDevice
from razertux.openrazer.routing import RoutedMouse
from razertux.razer.mouse import RazerMouse, make_mouse
from razertux.razer.naga_v2_pro import ZONE_LED, NagaV2Pro
from razertux.razer.probe import ProbeResult, diagnostics, probe
from razertux.razer.report import STATUS_FAIL
from razertux.razer.stored_buttons import layout
from razertux.razer.transport import (
    CONTROL_INTERFACE, HidrawTransport, RazerError, find_control_hidraw, find_mouse_hidraw,
    find_vendor_hidraw,
)

from .battery import BatteryMonitor, WarnState
from .commands import run_command
from .devices import HidrawReader, InputRouter
from .temporary_keys import TemporaryKeys

logger = logging.getLogger("razertux.daemon")

WIRELESS = ("wireless", "receiver")
_DISCONNECTED = {"connected": False, "connection": "", "battery": -1, "charging": False,
                 "dpi": -1}
_HW_ERRORS = (RazerError, OSError, ValueError, IndexError, OpenRazerError)
# a just-plugged device may not be listed by OpenRazer yet: ask again this often
REMATCH_DELAY = 2.0  # seconds
REMATCH_TRIES = 5
# a wireless mouse that does not answer yet (cold boot: not linked to the receiver):
# probe again after these pauses, then every last one while it stays connected
REPROBE_DELAYS = (2.0, 5.0, 10.0, 20.0, 30.0, 60.0)
# temporary keys of switched-off side buttons: look this often whether they are still set
TEMPORARY_KEY_CHECK = 15.0  # seconds


LOW_BATTERY_LOG = 20  # % at which a low battery is logged (not charging)


class NotConnected(Exception):
    """The session's mouse is not connected."""


class ReadOnly(Exception):
    """The session's mouse failed the probe: nothing is written to it."""


# -- helpers --------------------------------------------------------------------------

# if01 hidraw report ids that carry vendor data (08/09: Naga V3 Pro), and known periodic ones
_VENDOR_REPORT_IDS = (0x04, 0x05, 0x08, 0x09)
_KNOWN_REPORTS = {b"\x05\x31"}


def _refused(e: Exception) -> bool:
    """The mouse answered and refused the command (as opposed to not answering)."""
    response = getattr(e, "response", None)
    return response is not None and response.status == STATUS_FAIL


def load_scroll_stage(path: Path) -> int:
    """Last known scroll-wheel stage from state.json; -1 if unknown/unreadable."""
    try:
        stage = json.loads(Path(path).read_text(encoding="utf-8"))["scroll_stage"]
    except (OSError, ValueError, KeyError, TypeError):
        return -1
    return stage if isinstance(stage, int) else -1


def save_scroll_stage(path: Path, stage: int) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"scroll_stage": stage}) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def device_mode_for(profile: Profile | None) -> int:
    """Naga: driver mode whenever a profile is active. RazerTux handles the top buttons
    itself, as Synapse does (front: next scroll stage, back: next DPI stage by default):
    since Synapse ran, the firmware no longer steps the scroll stage in normal mode."""
    return DRIVER_MODE if profile is not None else NORMAL_MODE


def _stage_index(profile: Profile) -> int:
    """0-based index of the profile's active DPI stage (profile.active_stage is
    1-based, 0/out of range clamps)."""
    return min(max(profile.active_stage - 1, 0), len(profile.dpi_stages) - 1)


def _guarded(what: str, fn: Callable[..., Any], *args: Any) -> None:
    try:
        fn(*args)
    except Exception as e:  # HW errors, but also ValueError from bad profile data
        logger.warning("%s not set: %s", what, e)


def apply_device_settings(dev: NagaV2Pro, profile: Profile,
                          absent_zones: frozenset[str] | set[str] = frozenset()) -> None:
    """Write the profile's hardware settings to the Naga V2 Pro (all NOSTORE).

    Fixed order: poll rate, DPI stages (+ current DPI = active stage), then per
    lighting zone effect and brightness. Empty/None values never touch the mouse.
    Zones in absent_zones (LED not present) are skipped. Every command is guarded
    individually: a failure is logged and the next one still runs."""
    if profile.poll_rate is not None:
        _guarded("Polling rate", dev.set_poll_rate, profile.poll_rate)
    if profile.dpi_stages:
        idx = _stage_index(profile)
        stages = [tuple(s) for s in profile.dpi_stages]
        _guarded("DPI stages", dev.set_dpi_stages, idx + 1, stages)
        _guarded("DPI", dev.set_dpi, *stages[idx])
    for zone, led in ZONE_LED.items():
        cfg = profile.lighting.get(zone)
        if cfg is None or zone in absent_zones:
            continue
        _guarded(f"Lighting {zone}", dev.set_effect, led, cfg)
        _guarded(f"Brightness {zone}", dev.set_brightness, led, cfg.brightness)


def apply_generic_settings(dev: RazerMouse, profile: Profile) -> set[str]:
    """Same order as apply_device_settings, for any database mouse: only what
    dev.supports() is sent, the rest is skipped. Returns the persistent backup fields
    written (for the write-back)."""
    written: set[str] = set()
    if profile.poll_rate is not None and dev.supports("set_poll_rate"):
        written.add("poll_rate")
        _guarded("Polling rate", dev.set_poll_rate, profile.poll_rate)
    if profile.dpi_stages:
        idx = _stage_index(profile)
        stages = [tuple(s) for s in profile.dpi_stages]
        if dev.supports("set_dpi_stages"):
            written |= {"dpi_stages", "dpi"}
            _guarded("DPI stages", dev.set_dpi_stages, idx + 1, stages)
        if dev.supports("set_dpi"):
            written.add("dpi")
            _guarded("DPI", dev.set_dpi, *stages[idx])
    for zone, cfg in profile.lighting.items():
        if dev.supports(f"set_effect:{zone}:{cfg.effect}"):
            _guarded(f"Lighting {zone}", dev.set_effect, zone, cfg)
        else:
            logger.debug("Lighting %s/%s: not supported by %s", zone, cfg.effect,
                         dev.info.model)
        if dev.supports(f"set_brightness:{zone}"):
            _guarded(f"Brightness {zone}", dev.set_brightness, zone, cfg.brightness)
    return written | apply_scroll_options(dev, profile)


def apply_scroll_options(dev: RazerMouse, profile: Profile) -> set[str]:
    """Scroll wheel mode, acceleration and Smart Reel of mice that have them (also the Naga
    V3 Pro). Returns the persistent backup fields written."""
    written: set[str] = set()
    for key, setter, convert in (("mode", "scroll_mode", int), ("acceleration", "scroll_acceleration", bool),
                                 ("smart_reel", "scroll_smart_reel", bool)):
        if key in profile.scroll and dev.supports(f"set_{setter}"):
            written.add(setter)  # persistent (VARSTORE): the write-back covers it
            _guarded(f"Scroll wheel {key}", getattr(dev, f"set_{setter}"), convert(profile.scroll[key]))
    return written


def _safe(fn: Callable[[], Any], default: Any) -> Any:
    try:
        return fn()
    except _HW_ERRORS as e:
        logger.debug("Query failed: %s", e)
        return default


def _remaps(profile: Profile) -> bool:
    """Any button bound to something other than its factory behaviour (incl. macro,
    Hypershift)."""
    return any(not isinstance(a, DefaultAction)
               for layer in (profile.standard, profile.hypershift) for a in layer.values())


def needs_grab(profile: Profile | None, device_settings: DeviceSettings,
               info: DeviceInfo) -> bool:
    """Grab the mouse's input nodes only when we must.

    Rule 1: a verified model (Naga V2 Pro) is always grabbed while connected,
    exactly as before multi-device support. Rule 2: an experimental mouse is grabbed
    only if the profile binds any button to something other than DefaultAction (macro
    and Hypershift included) and remapping is switched on for it."""
    if info.verified:
        return True
    return device_settings.remap_enabled and profile is not None and _remaps(profile)


# -- session --------------------------------------------------------------------------

class DeviceSession:
    """One device model: RazerMouse, InputRouter, Mapper, active profile, probe result.

    The session owns its model's active profile (Settings.active_profiles[model]):
    reload() on every connect reads the device settings, macros and that profile."""

    def __init__(self, info: DeviceInfo, store: ModelStore, out: Any, *,
                 transport_factory: Callable[[str], Any] = HidrawTransport,
                 find_control: Callable[[tuple[int, ...]], str | None] = find_control_hidraw,
                 find_vendor: Callable[[tuple[int, ...]], str | None] = find_vendor_hidraw,
                 hidraw_reader: Callable[..., Any] = HidrawReader,
                 retry_delay: float = 0.2,
                 apply_device_settings: Callable[[Profile], None] | None = None,
                 settings: Callable[[], Settings] | None = None,
                 on_status: Callable[[], None] | None = None,
                 on_learned: Callable[[InputSignal], None] | None = None,
                 notify: Callable[[str, str], None] | None = None,
                 warn_openrazer: Callable[[], None] | None = None,
                 openrazer: OpenRazerClient | None = None,
                 on_command: Callable[[str], object] = run_command) -> None:
        self.info = info
        self.model = info.model
        self.store = store
        self.out = out
        self.backup_path = backup_path(info.model, store.root)
        self.on_learned = on_learned or (lambda signal: None)
        self._transport_factory = transport_factory
        self._find_control = find_control
        self._find_vendor = find_vendor
        self._hidraw_reader = hidraw_reader
        self._retry_delay = retry_delay
        self._apply = apply_device_settings or self._apply_to_mouse
        self._settings_source = settings or store.config.load_settings
        self._settings_cache: Settings | None = None
        self._on_status_cb = on_status or (lambda: None)
        self._notify = notify or (lambda title, body: None)
        self._warn_openrazer = warn_openrazer or (lambda: None)
        self._tasks: set[asyncio.Task] = set()

        self.device_settings = store.load_device_settings()
        self.profile: Profile | None = None
        self._macros: dict = {}
        self.validation: list[str] = []  # problems of the active profile (macros, ...)
        self.mapper = Mapper(store.default_profile(), {}, out, on_dpi_stage=self._on_dpi_stage,
                             on_scroll_stage=self._on_scroll_stage,
                             default_actions=self._default_actions(), on_command=on_command)
        self.router = InputRouter(self.mapper, out, grab=needs_grab(None, self.device_settings, info))
        self._temporary = TemporaryKeys()  # side buttons that are off in the mouse
        self._temporary_check: asyncio.Task | None = None
        self._refresh_map()
        self._learning = False
        self._grab_lock = asyncio.Lock()  # serialises grab changes (pause/resume/learning)
        self._paused = False  # device recorder: grabs released, mapping stopped
        # device recorder: the helper shares the control node, so while paused nothing is sent
        # on it (writes, mode, onboard stage reads, battery polls); True when something was
        # skipped and resume() must apply the active profile
        self._skipped_while_paused = False

        self._paths: set[str] = set()  # every input node of this model we were given
        self._mouse_path: str | None = None  # mouse node whose control channel we use
        # every mouse node -> USB product (charge cable and dongle can both be present;
        # unplugging one falls back to the other)
        self._mice: dict[str, int] = {}
        self._pid: int | None = None
        self._name_pid: int | None = None  # last connected PID, kept for the name
        self._connect_gen = 0  # newest _connect run (older overlapping runs give up)
        self._transport: Any = None
        self._mouse: RazerMouse | None = None
        self.probe_result: ProbeResult | None = None
        self._write_ok = True  # False: experimental mouse failed the probe (read-only)
        self._vendor: Any = None
        self._unknown_reports: set[bytes] = set()  # logged once each
        self._tilt: Any = None  # Naga if00 hidraw: wheel tilt (not in the evdev reports)
        self._hw = dict(_DISCONNECTED)
        self._mode: int | None = None  # device mode we last set (None: unknown)
        self._state_path = store.root / "state.json" if self._is_naga_model else None
        self._scroll_stage = load_scroll_stage(self._state_path) if self._state_path else -1
        self._locked = False  # the screen is locked (see set_locked)
        # zones switched off for the locked screen -> their brightness before (None: only the
        # profile's is known); an entry stays until it has been restored
        self._dark: dict[str, int | None] = {}
        self._absent_zones: set[str] = set()  # LEDs the mouse reported no brightness for
        # DPI stepping state, in memory only (reset on connect / profile switch)
        self._stages: list[tuple[int, int]] = []
        self._stage_idx = 0
        # backup fields of persistent settings we changed on the mouse
        self._written: set[str] = set()
        self._power_applied: dict[str, int] = {}  # skip rewriting unchanged values
        self._battery: BatteryMonitor | None = None
        self._poll_failed = False  # last wireless poll got no answer (mouse asleep?)
        self._battery_warn = WarnState()  # survives reconnects: one warning per discharge
        # "RazerTux + OpenRazer" mode: the mouse behind a per-group router (None while
        # disconnected); _access is the device_access the routing reflects
        self._openrazer = openrazer
        self._routed: RoutedMouse | None = None
        self._access = "razertux"
        self._remote_state = "unavailable"  # "ok" | "unknown" | "unavailable"
        self._rematch: asyncio.Task | None = None
        self._reprobe: asyncio.Task | None = None
        self._reprobe_delays = REPROBE_DELAYS

    @property
    def _is_naga_model(self) -> bool:
        return self.model == NAGA_MODEL

    @property
    def _naga(self) -> NagaV2Pro | None:
        return self._mouse if isinstance(self._mouse, NagaV2Pro) else None

    @property
    def connected(self) -> bool:
        return self._mouse is not None

    @property
    def writable(self) -> bool:
        return self._mouse is not None and self._write_ok

    # -- inputs ------------------------------------------------------------------------

    def owns(self, path: str) -> bool:
        return path in self._paths

    def add_input(self, pid: int, source: str, dev: Any) -> bool:
        """False if the device could not be grabbed (the watcher retries)."""
        if not self.router.add(source, dev):
            return False
        self._paths.add(dev.path)
        if source == "mouse":
            self._mice.pop(dev.path, None)
            self._mice[dev.path] = pid  # newest last
            self._mouse_path = dev.path
            self._spawn(self._connect(pid))
        return True

    def remove_input(self, path: str) -> None:
        """Bookkeeping happens now, the clean-up later: on a driver rebind (OpenRazer
        loading razermouse on the first plug) the new node can reuse this path before
        the spawned clean-up runs, and must not be removed or disconnected by it."""
        entry = self.router.detach(path)
        self._paths.discard(path)
        self._mice.pop(path, None)
        was_mouse = path == self._mouse_path
        if was_mouse:
            self._mouse_path = None
            self._connect_gen += 1  # a connect still waiting for this node gives up
        self._spawn(self._removed(entry, was_mouse, self._connect_gen))

    async def settle(self) -> None:
        """Wait for all background work (hotplug handling, OpenRazer writes) to finish."""
        while True:
            if self._tasks:
                await asyncio.gather(*list(self._tasks))
                continue
            if self._rematch is not None and not self._rematch.done():
                await asyncio.gather(self._rematch, return_exceptions=True)
                continue
            remote = self._routed.remote if self._routed is not None else None
            if remote is None or not remote.busy:
                return
            await remote.drain()

    async def close(self) -> None:
        """Clean shutdown: write-back, normal mode, release and ungrab."""
        self._stop_rematch()
        self._stop_reprobe()
        await self.settle()
        self._paused = False
        if self._dark:
            self.set_locked(False)
            await self.settle()  # OpenRazer writes are queued
        self._write_back()
        await self._disconnect(reset_mode=True)
        await self.router.close()

    # -- profile ---------------------------------------------------------------------

    async def activate(self, profile_id: str) -> None:
        known = {p.id for p in self.store.list_profiles()} | {"default"}
        if profile_id not in known:
            raise KeyError(profile_id)
        profile = self.store.load_profile(profile_id)
        await self._use(profile)
        config = self.store.config
        settings = config.load_settings()
        settings.active_profiles[self.model] = profile.id
        config.save_settings(settings)
        self._on_status()

    async def reload(self) -> None:
        """Re-read device settings, macros, settings and the active profile; apply."""
        self.reload_device_settings()
        self._macros = self.store.config.load_macros()
        self.mapper.set_macros(self._macros)
        settings = self._settings_cache = self._settings_source()
        profile = self.store.load_profile(settings.active_profiles.get(self.model, "default"))
        if not self._paused:
            await self._sync_access()  # device_access switched: re-route before applying
        await self._use(profile)
        self.apply_power(settings)
        self._on_status()

    def reload_device_settings(self) -> None:
        self.device_settings = self.store.load_device_settings()
        self._refresh_map()

    @property
    def active_profile_id(self) -> str:
        if self.profile is not None:
            return self.profile.id
        return self._settings_source().active_profiles.get(self.model, "default")

    def config_errors(self) -> list[str]:
        return list(dict.fromkeys([*self.store.errors, *self.validation]))

    def _take(self, profile: Profile) -> None:
        self.profile = profile
        if self._mouse is not None:
            self._sync_mode(profile)
            self._reset_stages(profile)
            self._apply_profile(profile)
            if (profile.dpi_stages and self._can("dpi") and self._writes_allowed()
                    and (self._routed is None or self._routed.owner("dpi") == "razertux")):
                # not every mouse (Naga V3 Pro) reports a DPI set by software: read it
                dpi = _safe(self._mouse.dpi, None)
                if dpi:
                    self._hw["dpi"] = dpi[0]

    async def _use(self, profile: Profile) -> None:
        await self.mapper.set_profile(profile)
        self.validation = validate(profile, self._macros)
        try:
            self._take(profile)
        except Exception:
            logger.exception("Device settings for %s not applied", profile.id)
        await self._update_grab()

    def _refresh_map(self) -> None:
        learned = self.device_settings.learned
        temporary = self._temporary.signals
        self.router.set_map({**map_for(self.info, learned, self.device_settings.plate),
                             **{signal: button for button, signal in temporary.items()}})
        # off in the mouse means silent, not the temporary key, wherever nothing is assigned
        self.mapper.set_default_actions(
            {**self._default_actions(), **dict.fromkeys(temporary, DisabledAction())})
        self.router.set_ignored(NAGA_V2_PRO_IGNORED if self._is_naga_model else frozenset())
        self.mapper.set_defaults({b: s.code for b, s in learned.items()
                                  if s.ev_type == E.EV_KEY})  # the key it sends

    def _default_actions(self) -> dict[ButtonId, Action]:
        return dict(NAGA_DEFAULT_ACTIONS) if self._is_naga_model else {}

    def _wants_grab(self, profile: Profile | None = None) -> bool:
        if self._paused:
            return False
        profile = self.profile if profile is None else profile
        return self._learning or needs_grab(profile, self.device_settings, self.info)

    async def _update_grab(self) -> None:
        async with self._grab_lock:
            while True:  # state may change while set_grab awaits: settle on the latest
                want = self._wants_grab()
                self._sync_temporary_keys()  # before a release: they must not get out
                if want == self.router.grabbed:
                    return
                logger.info("%s: input devices %s", self.info.name,
                            "grabbed" if want else "released")
                await self.router.set_grab(want)

    # -- side buttons that are off in the mouse ------------------------------------------

    def _sync_temporary_keys(self, *, stop: bool = False) -> None:
        """Switch on the buttons the active profile uses, but only while the input nodes are
        grabbed for it; all others off again."""
        if self._mouse is None or not self._write_ok:
            return
        used: set[ButtonId] = set()
        if (not stop and self.router.grabbed and not self._paused and self.profile is not None
                and needs_grab(self.profile, self.device_settings, self.info)):
            used = {button for layer in (self.profile.standard, self.profile.hypershift)
                    for button, action in layer.items()
                    if not isinstance(action, (DefaultAction, DisabledAction))}
        if self._temporary.want(used, self.device_settings.learned):
            self._refresh_map()
        if self._temporary.signals and self._temporary_check is None:
            self._temporary_check = asyncio.get_running_loop().create_task(self._renew_temporary_keys())
        elif not self._temporary.signals:
            self._stop_temporary_check()

    async def _renew_temporary_keys(self) -> None:
        while True:
            await asyncio.sleep(TEMPORARY_KEY_CHECK)
            self._temporary.renew()

    def _stop_temporary_check(self) -> None:
        if self._temporary_check is not None:
            self._temporary_check.cancel()
            self._temporary_check = None

    def read_stored(self) -> dict[str, Any]:
        """The assignments, DPI stages and polling rate stored in the mouse as a nameless
        profile, plus the signals its buttons send now. Nothing is written."""
        if self._mouse is None:
            raise NotConnected(self.model)
        if self._paused:  # the recorder's helper uses the control channel
            raise RazerError("device recorder is running")
        got = layout(self._mouse.stored_buttons())
        profile = Profile(id="", name="", standard=got.actions)
        active, stages = _safe(self._mouse.dpi_stages, (0, []))
        if (1 <= active <= len(stages) <= MAX_STAGES
                and all(DPI_MIN <= v <= DPI_MAX for stage in stages for v in stage)):
            profile.dpi_stages, profile.active_stage = [tuple(s) for s in stages], active
        rate = _safe(self._mouse.poll_rate, None)
        profile.poll_rate = rate if rate in POLL_RATES else None
        return {"profile": profile.to_dict(),
                "learned": DeviceSettings(learned=got.signals).to_dict()["learned"],
                "unknown": [b.value for b in got.unknown],
                "unrecognised": [b.value for b in got.unrecognised]}

    # -- pause (device recorder) ---------------------------------------------------------

    async def pause(self) -> None:
        """Release every grab and stop mapping, so a recorder can read the raw device.
        Learning ends. A Naga goes back to normal mode: in driver mode its top buttons and
        the wheel tilt send no input events. Profile switches and reloads keep the nodes
        released until resume(). Idempotent."""
        if self._paused:
            return
        naga = self._naga
        if naga is not None and self._mode == DRIVER_MODE:
            try:
                naga.set_device_mode(NORMAL_MODE)
                self._mode = NORMAL_MODE
            except _HW_ERRORS as e:
                self._mode = None  # unknown: resume() sets it again
                logger.warning("Normal mode for the recorder not set: %s", e)
        self._paused = True
        self.router.learn(None)
        self._learning = False
        await self._update_grab()
        self._on_status()

    async def resume(self) -> None:
        """Back to the grab state the active profile asks for, then apply what was held back
        while paused. Idempotent. If re-grabbing fails the session stays paused (the caller
        retries)."""
        if not self._paused:
            return
        self._paused = False
        try:
            await self._update_grab()
        except BaseException:
            self._paused = True
            raise
        if await self._sync_access():  # device_access switched while paused
            self._skipped_while_paused = True
        if self._skipped_while_paused and self._mouse is not None:
            self._skipped_while_paused = False
            self._sync_mode(self.profile)
            self._apply_active()
            self.apply_power(self._settings())
        else:
            self._sync_mode(self.profile)  # driver mode again after pause()
        self._on_status()

    @property
    def paused(self) -> bool:
        return self._paused

    # -- learning --------------------------------------------------------------------

    async def start_learning(self) -> None:
        """Report the next key press the button map does not know via on_learned
        (it is not output). The nodes are grabbed meanwhile."""
        self._learning = True
        self.router.learn(self._learned)
        await self._update_grab()

    async def stop_learning(self) -> None:
        self.router.learn(None)
        self._learning = False
        await self._update_grab()

    async def _learned(self, signal: InputSignal) -> None:
        self._learning = False
        await self._update_grab()  # back to the grab state before learning
        try:
            self.on_learned(signal)
        except Exception:
            logger.exception("Learning feedback failed")

    # -- status ----------------------------------------------------------------------

    @property
    def name(self) -> str:
        """Product name of the connected (or last connected) mouse of this model."""
        return self.info.name_for(self._name_pid)

    def status(self) -> dict[str, Any]:
        return {**self._hw, "scroll_stage": self._scroll_stage,
                "model": self.model, "name": self.name,
                "verified": self.info.verified, "writable": self.writable,
                "probe_ok": None if self.probe_result is None else self.probe_result.ok,
                "grabbed": self.router.grabbed, "learning": self._learning,
                "paused": self._paused, "device_access": self.access()}

    def diagnostics(self) -> str:
        if self.probe_result is None or self._pid is None:
            return ""
        return diagnostics(self.info, self._pid, self.probe_result, self.probe_result.raw)

    def _on_status(self) -> None:
        self._on_status_cb()

    # -- internals -------------------------------------------------------------------

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        async def guarded() -> None:
            try:
                await coro
            except Exception:
                logger.exception("Background task failed")

        task = asyncio.get_running_loop().create_task(guarded())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _settings(self) -> Settings:
        if self._settings_cache is None:
            self._settings_cache = self._settings_source()
        return self._settings_cache

    def _can(self, feature: str) -> bool:
        """The Naga driver keeps its own (verified) commands; others ask the database."""
        m = self._mouse
        if m is None:
            return False
        return isinstance(m, NagaV2Pro) or self._target().supports(feature)

    def _writes_allowed(self) -> bool:
        """False (nothing is written) when not connected, paused for the device recorder
        (applied on resume) or read-only after a failed probe; that case was logged once
        at connect."""
        if self._mouse is None:
            return False
        if self._paused:
            self._skipped_while_paused = True
            return False
        if not self._write_ok:
            logger.debug("%s write-protected: setting discarded", self.info.name)
            return False
        return True

    def _apply_profile(self, profile: Profile) -> None:
        if self._writes_allowed():
            self._apply(profile)
            self._sync_dark()

    # -- lighting off while the screen is locked ---------------------------------------

    def set_locked(self, locked: bool) -> None:
        """The desktop locked or unlocked the screen (Settings.lights_off_locked)."""
        if locked == self._locked:
            return
        self._locked = locked
        if self._mouse is not None and (self._dark or self._wants_dark()) and self._writes_allowed():
            self._sync_dark()

    def _wants_dark(self) -> bool:
        return self._locked and self._settings().lights_off_locked

    def _sync_dark(self) -> None:
        """Brightness 0 while locked, else back to what it was. Runs after every applied
        profile too: that has just switched the lighting on again (mouse woke up, profile
        changed) or belongs to a mouse that could not be reached before."""
        if self._wants_dark():
            self._darken()
        elif self._dark:
            self._relight()

    def _darken(self) -> None:
        mouse, target = self._mouse, self._target()
        lit = self.profile.lighting if self.profile is not None else {}
        readable = mouse.brightness_zones()
        for zone in dict.fromkeys([*lit, *readable]):
            if zone in self._absent_zones or not target.supports(f"set_brightness:{zone}"):
                continue
            if self._dark.get(zone) is None:
                level = _safe(lambda z=zone: mouse.brightness(z), None) if zone in readable else None
                if level is None and zone not in lit:
                    continue  # could not be switched on again
                self._dark[zone] = level
            _guarded(f"Brightness {zone}", target.set_brightness, zone, 0)

    def _relight(self) -> None:
        target = self._target()
        lit = self.profile.lighting if self.profile is not None else {}
        for zone, before in list(self._dark.items()):
            level = lit[zone].brightness if zone in lit else before
            if level is not None:
                try:
                    target.set_brightness(zone, level)
                except Exception as e:  # asleep: again with the next applied profile
                    logger.warning("Brightness %s not restored: %s", zone, e)
                    continue
            del self._dark[zone]

    def _apply_to_mouse(self, profile: Profile) -> None:
        naga = self._naga
        if naga is not None:
            if profile.poll_rate is not None:
                self._written.add("poll_rate")
            if profile.dpi_stages:
                self._written |= {"dpi_stages", "dpi"}
            apply_device_settings(self._target(), profile, self._absent_zones)
            self._written |= apply_scroll_options(self._target(), profile)
        elif self._mouse is not None:
            self._written |= apply_generic_settings(self._target(), profile)
        self._drop_owned()

    def apply_power(self, settings: Settings) -> None:
        """Idle time and the mouse's low power threshold (both persistent; None = keep).
        These settings are global, so only verified mice (the Naga) get them;
        experimental mice never do."""
        m = self._mouse
        if m is None or not self.info.verified:
            return
        for field, value in (("idle_time", settings.idle_time),
                             ("low_battery_threshold", settings.low_battery_threshold)):
            if value is None or self._power_applied.get(field) == value:
                continue
            if not self._can(f"set_{field}") or not self._writes_allowed():
                continue
            self._written.add(field)
            self._power_applied[field] = value
            try:
                getattr(self._target(), f"set_{field}")(value)
            except Exception as e:
                logger.warning("%s not set: %s", field, e)
        self._drop_owned()

    def _write_back(self, only: set[str] | None = None) -> None:
        """Write-back: persistent values we changed go back to the backup's (VARSTORE), so
        other systems (Windows/Synapse) find the mouse as it was. ``only`` limits it to
        these fields (the others stay marked as written)."""
        if self._mouse is None or not self._write_ok or not self._written:
            return
        fields = set(self._written) if only is None else self._written & only
        if not fields:
            return
        if "dpi_stages" in fields:
            fields.add("dpi")  # writing stages resets the current DPI
        try:
            backup = load_backup(self.backup_path)
        except (OSError, ValueError) as e:
            logger.warning("No readable backup (%s), %s stay in the mouse: %s",
                           self.backup_path, ", ".join(sorted(fields)), e)
            return
        failed = restore_backup(self._mouse, backup, fields=fields)
        logger.info("Original values written back: %s%s", ", ".join(sorted(fields - set(failed))),
                    f" (failed: {', '.join(failed)})" if failed else "")
        self._written -= fields

    def _sync_mode(self, profile: Profile | None) -> None:
        """Naga: driver mode while a profile is active (connect, switch, Reload)."""
        naga = self._naga
        mode = device_mode_for(profile)
        if naga is None or mode == self._mode:
            return
        if self._paused:
            self._skipped_while_paused = True
            return
        try:
            naga.set_device_mode(mode)
        except _HW_ERRORS as e:
            self._mode = None
            logger.warning("Device mode %#04x not set: %s", mode, e)
            return
        self._mode = mode
        logger.info("Device mode: %s", "driver (top buttons freely assignable)"
                    if mode == DRIVER_MODE else "normal (top buttons as shipped)")

    def _start_reader(self, path: str, on_report: Callable[[bytes], Awaitable[None]]) -> Any:
        reader = self._hidraw_reader(path, on_report)
        try:
            reader.start()
        except OSError as e:
            logger.warning("Cannot read %s: %s", path, e)
            return None
        return reader

    async def _vendor_report(self, report: bytes) -> None:
        """Naga if01 hidraw: firmware notifications in both modes; top-button reports
        only count in driver mode (in normal mode the firmware handles those buttons)."""
        note = parse_notification(report)
        if note is not None:
            kind, value = note
            if kind == "scroll_stage":
                self._set_scroll_stage(value)
            elif kind == "side_plate":
                if value == 0:  # no contact: releases of keys held now never arrive
                    logger.info("Side plate has no contact - releasing held side buttons")
                    await self.router.release_side_buttons()
            elif not DPI_MIN <= value <= DPI_MAX:
                self._fix_invalid_dpi(value)
            else:
                self._on_dpi_report(value)
            return
        self._log_unknown_report(report)
        if self._mode == DRIVER_MODE:
            await self.router.vendor_report(report)

    def _log_unknown_report(self, report: bytes) -> None:
        """Log each unknown vendor report once (buttons RazerTux does not know yet). Only
        vendor report ids: 01 carries typed keys and is never logged."""
        if len(report) < 2 or report[0] not in _VENDOR_REPORT_IDS or report[1] == 0:
            return
        key = bytes(report[:2])
        if key in _KNOWN_REPORTS or key in self._unknown_reports or identify_vendor(report):
            return
        self._unknown_reports.add(key)
        logger.info("Unknown report from the mouse: %s", bytes(report[:8]).hex(" "))

    def _foreign_dpi(self, dpi: int) -> bool:
        """The profile sets the DPI and the mouse runs a value that is none of its
        stages: the mouse lost the volatile settings (power loss, reconnect, another
        system or the shutdown write-back set its own value)."""
        profile = self.profile
        return bool(profile is not None and profile.dpi_stages and self._stages
                    and all(dpi != x for x, _y in self._stages))

    def _on_dpi_report(self, dpi: int) -> None:
        """Firmware DPI notification: a foreign value brings the profile back."""
        if self._foreign_dpi(dpi) and self._writes_allowed():
            logger.info("Mouse reports %d DPI, not a stage of the profile - re-applying", dpi)
            self._apply_active()
            read = _safe(self._target().dpi, None) if self._can("dpi") else None
            if read:
                dpi = read[0]
        if self._hw["dpi"] != dpi:
            self._hw["dpi"] = dpi
            self._on_status()

    def _drift(self) -> str | None:
        """What of the profile's volatile settings the mouse no longer runs (read now),
        or None."""
        profile = self.profile
        if profile is None or self._mouse is None:
            return None
        if profile.dpi_stages and self._can("dpi"):
            dpi = _safe(self._target().dpi, None)
            if dpi and self._foreign_dpi(dpi[0]):
                return f"DPI {dpi[0]}"
        if profile.poll_rate is not None and self._can("poll_rate"):
            rate = _safe(self._target().poll_rate, None)
            if isinstance(rate, int) and rate != profile.poll_rate:
                return f"polling rate {rate} Hz"
        return None

    def _fix_invalid_dpi(self, bad: int) -> None:
        """The Naga reported a DPI beyond its range (an invalid onboard stage):
        re-activate a valid stage and set that stage's DPI."""
        logger.warning("Mouse reports invalid DPI %d (allowed %d-%d) - correcting",
                       bad, DPI_MIN, DPI_MAX)
        naga = self._naga
        if naga is None or not self._writes_allowed():
            return
        xy = _safe(naga.repair_active_stage, None)
        if xy is None:
            last = self._hw["dpi"]
            if not DPI_MIN <= last <= DPI_MAX:
                logger.warning("No valid DPI known - please set the DPI in the Performance tab")
                return
            xy = (last, last)
        try:
            naga.set_dpi(*xy)
        except _HW_ERRORS as e:
            logger.warning("DPI %dx%d not set: %s", xy[0], xy[1], e)
            return
        self._hw["dpi"] = xy[0]
        self._on_status()

    def _set_scroll_stage(self, stage: int) -> None:
        if stage == self._scroll_stage or self._state_path is None:
            return
        self._scroll_stage = stage
        try:
            save_scroll_stage(self._state_path, stage)
        except OSError as e:
            logger.warning("Scroll wheel stage not saved (%s): %s", self._state_path, e)
        self._on_status()

    def set_scroll_stage(self, slot: int) -> None:
        """Switch the Naga to scroll wheel stage ``slot`` (1-6), like its front top button.
        Raises NotConnected, ReadOnly (probe failed or paused for the recorder) or
        ValueError (bad slot or a mouse without stages)."""
        if self._mouse is None:
            raise NotConnected(self.model)
        naga = self._naga
        if naga is None or naga.is_v3_pro:
            raise ValueError(f"{self.name} has no scroll wheel stages")
        if self._paused or not self._write_ok:
            raise ReadOnly(self.model)
        self._select_scroll_stage(naga, slot)
        logger.info("Scroll wheel stage %d set, the mouse now reads %s", slot,
                    _safe(naga.scroll_stage, "nothing"))
        self._set_scroll_stage(slot)  # the mouse confirms with 05 3a as well

    def _select_scroll_stage(self, naga: NagaV2Pro, slot: int) -> None:
        """Switch to a stage the user chose. If the mouse refuses it, the stage is missing in
        the mouse's stage list: write the full list, then try again."""
        try:
            try:
                naga.set_scroll_stage(slot)
            except RazerError as e:
                if not _refused(e):
                    raise
                logger.info("Scroll wheel stage %d refused (%s), writing the stage list", slot, e)
                naga.set_scroll_stage_list(slot)
                if _safe(naga.scroll_stage, slot) != slot:  # list stored, stage not selected
                    naga.set_scroll_stage(slot)
        except _HW_ERRORS as e:
            logger.warning("Scroll wheel stage %d not set: %s", slot, e)
            raise

    def set_custom_scroll(self, tension: int, steps: int) -> None:
        """Write the Naga's "Custom" scroll wheel stage (experimental); the mouse then
        uses it. Same errors as set_scroll_stage."""
        if self._mouse is None:
            raise NotConnected(self.model)
        naga = self._naga
        if naga is None or naga.is_v3_pro:
            raise ValueError(f"{self.name} has no scroll wheel stages")
        if self._paused or not self._write_ok:
            raise ReadOnly(self.model)
        naga.set_custom_scroll(tension, steps)
        logger.info("Custom scroll wheel stage written: tension %d, steps %d", tension, steps)
        if _safe(naga.scroll_stage, 6) != 6:  # not every mouse switches to Custom by itself
            self._select_scroll_stage(naga, 6)
        self._set_scroll_stage(6)

    def _apply_active(self) -> None:
        profile = self.profile
        if profile is None:
            return
        try:
            self._reset_stages(profile)
            self._apply_profile(profile)
        except Exception:
            logger.exception("Device settings for %s not applied", profile.id)

    def _reset_stages(self, profile: Profile) -> None:
        """Stage list to step through: the profile's, else the mouse's onboard stages."""
        if profile.dpi_stages:
            self._stages = [tuple(s) for s in profile.dpi_stages]
            self._stage_idx = _stage_index(profile)
            return
        self._stages, self._stage_idx = [], 0
        if self._mouse is None or not self._can("dpi_stages"):
            return
        if self._paused:
            self._skipped_while_paused = True
            return
        onboard = _safe(self._mouse.dpi_stages, None)
        if onboard and onboard[1]:
            active, stages = onboard
            self._stages = [tuple(s) for s in stages]
            self._stage_idx = min(max(active - 1, 0), len(stages) - 1)

    def _on_dpi_stage(self, direction: str) -> None:
        """DPI up/down button: step through the stages, clamped at both ends;
        cycle: next stage, wrapping from the last to the first."""
        if self._mouse is None or not self._stages or not self._can("set_dpi"):
            logger.info("DPI stage %s: no stages known or mouse not connected", direction)
            return
        if direction == "cycle":
            idx = (self._stage_idx + 1) % len(self._stages)
        else:
            idx = min(max(self._stage_idx + (1 if direction == "up" else -1), 0),
                      len(self._stages) - 1)
        if idx == self._stage_idx or not self._writes_allowed():
            return
        x, y = self._stages[idx]
        self._written.add("dpi")
        try:
            self._mouse.set_dpi(x, y)
        except Exception as e:
            logger.warning("DPI %dx%d not set: %s", x, y, e)
            return
        self._stage_idx = idx
        self._hw["dpi"] = x
        self._on_status()
        logger.info("DPI stage %d: %dx%d", idx + 1, x, y)

    def _on_scroll_stage(self, direction: str) -> None:
        """Top button bound to the scroll wheel stage: up/down clamp to 1-6, cycle wraps and
        skips stages the mouse refuses (a V2 Pro refused "Custom", #15)."""
        naga = self._naga
        if naga is None or not self._writes_allowed():
            return
        if naga.is_v3_pro:
            self._step_scroll_mode(naga, direction)
            return
        current = _safe(naga.scroll_stage, None)
        if not isinstance(current, int) or not 1 <= current <= 6:
            current = self._scroll_stage if 1 <= self._scroll_stage <= 6 else 1
        if direction == "cycle":
            slots = [(current - 1 + n) % 6 + 1 for n in range(1, 6)]
        else:
            slots = [min(max(current + (1 if direction == "up" else -1), 1), 6)]
        for slot in slots:
            if slot == current:
                return
            try:
                naga.set_scroll_stage(slot)
            except _HW_ERRORS as e:
                logger.warning("Scroll wheel stage %d not set: %s", slot, e)
                if not _refused(e):
                    return  # no answer: the next stage would not work either
                continue
            self._set_scroll_stage(slot)
            logger.info("Scroll wheel stage %d", slot)
            return

    def _step_scroll_mode(self, naga: NagaV2Pro, direction: str) -> None:
        """Naga V3 Pro: the stage button steps its three scroll wheel modes."""
        current = _safe(naga.scroll_mode, None)
        if current not in (0, 1, 2):
            current = 0
        if direction == "cycle":
            mode = (current + 1) % 3
        else:
            mode = min(max(current + (1 if direction == "up" else -1), 0), 2)
        if mode == current:
            return
        self._written.add("scroll_mode")
        try:
            naga.set_scroll_mode(mode)
        except _HW_ERRORS as e:
            logger.warning("Scroll wheel mode %d not set: %s", mode, e)
            return
        logger.info("Scroll wheel mode %d", mode)

    def restore_backup(self, backup: dict) -> list[str]:
        if self._mouse is None:
            raise NotConnected(self.model)
        if not self._write_ok:
            raise ReadOnly(self.model)
        failed = restore_backup(self._target(), backup)
        self._written.clear()
        self._power_applied = {}  # the mouse now holds the backup's values
        # DPI buttons should step through the restored onboard stages
        self._reset_stages(Profile(id="", name=""))
        return failed

    # -- OpenRazer routing (Settings.device_access) -----------------------------------

    def _target(self) -> Any:
        """What profile/power writes and battery/DPI reads go through."""
        return self._routed if self._routed is not None else self._mouse

    def _drop_owned(self) -> None:
        """Fields OpenRazer owns are never written back by RazerTux."""
        if self._routed is not None:
            self._written -= self._routed.owned_backup_fields()

    def access(self) -> str:
        """Effective device access: "razertux", "openrazer", "openrazer-unavailable"
        (daemon not running / failed) or "openrazer-unknown-device"."""
        if self._settings().device_access != "openrazer":
            return "razertux"
        remote = self._routed.remote if self._routed is not None else None
        if remote is not None and not remote.failed:
            return "openrazer"
        if self._remote_state == "unknown":
            return "openrazer-unknown-device"
        return "openrazer-unavailable"

    def openrazer_serial(self) -> str:
        remote = self._routed.remote if self._routed is not None else None
        return remote.dev.serial if remote is not None else ""

    async def _find_remote(self, pid: int) -> OpenRazerDevice | None:
        """The OpenRazer device for the USB PID we are connected through (None in
        RazerTux mode, without the daemon or for a device it does not know)."""
        client = self._openrazer
        if self._settings().device_access != "openrazer" or client is None:
            self._remote_state = "unavailable"
            return None
        try:
            up = await client.available()
            devices = await client.devices() if up else []
        except Exception as e:  # hung daemon, malformed answer: never lose the mouse
            logger.warning("%s: OpenRazer not usable (%s) - RazerTux manages everything",
                           self.info.name, e)
            self._remote_state = "unavailable"
            return None
        if not up:
            self._remote_state = "unavailable"
            logger.info("%s: OpenRazer not running - RazerTux manages everything",
                        self.info.name)
            return None
        match = [d for d in devices if d.pid == pid]
        if not match:
            self._remote_state = "unknown"
            logger.info("%s: unknown to OpenRazer - RazerTux manages everything",
                        self.info.name)
            return None
        remote = OpenRazerDevice(client.bus, match[0], on_failure=self._remote_failed)
        await remote.refresh()
        if remote.failed:
            self._remote_state = "unavailable"
            return None
        self._remote_state = "ok"
        logger.info("%s: OpenRazer device %s used for what it offers", self.info.name,
                    match[0].path)
        return remote

    def _remote_failed(self, remote: OpenRazerDevice) -> None:
        """An OpenRazer call failed or timed out: RazerTux takes over everything.
        Ignored for a device object that is no longer the current one."""
        if self._routed is None or self._routed.remote is not remote:
            return
        self._remote_state = "unavailable"
        self._routed.remote = None
        self._power_applied = {}
        self._apply_active()
        self.apply_power(self._settings())
        self._on_status()

    async def _sync_access(self, force: bool = False) -> bool:
        """Bring the routing in line with Settings.device_access (force: re-match even if
        unchanged). True if the routing was rebuilt; the caller applies the profile."""
        if self._mouse is None or self._routed is None or self._pid is None:
            return False
        mode = self._settings().device_access
        if not force and mode == self._access:
            return False
        routed, pid = self._routed, self._pid
        remote = await self._find_remote(pid) if mode == "openrazer" else None
        if self._routed is not routed or self._pid != pid:  # reconnected/gone meanwhile
            if remote is not None:
                remote.drop()
            return False
        old = routed.remote
        if remote is None and old is None and mode == self._access:
            return False  # nothing changes (RazerTux mode, or device still unknown)
        if old is not None:
            old.drop()
        if remote is not None:
            # values RazerTux changed that OpenRazer will own: back to the backup's first
            self._write_back(RoutedMouse(self._mouse, remote, self.model).owned_backup_fields())
        self._routed.remote = remote
        self._access = mode
        self._power_applied = {}
        return True

    async def _reprobe_later(self, pid: int, mouse: RazerMouse) -> None:
        """Probe again until the mouse answers, then connect it properly (backup,
        profile, battery). Read-only until then; ends with the connection."""
        delays = iter(self._reprobe_delays)
        delay = next(delays)
        while self._mouse is mouse:
            await asyncio.sleep(delay)
            delay = next(delays, delay)
            if self._mouse is not mouse:
                return
            if self._paused:
                continue
            try:
                result = probe(mouse)
            except Exception:  # noqa: BLE001 - keep trying, the connect logs any real problem
                continue
            if not result.unreachable:
                logger.info("%s answers now - connecting", self.info.name)
                self._reprobe = None  # _connect -> _disconnect must not cancel this task
                self._spawn(self._connect(pid))
                return

    def _stop_reprobe(self) -> None:
        task, self._reprobe = self._reprobe, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _stop_rematch(self) -> None:
        if self._rematch is not None:
            self._rematch.cancel()
            self._rematch = None

    async def _rematch_later(self) -> None:
        """OpenRazer did not list the device yet (it builds its object from its own udev
        event): ask again a few times."""
        for _ in range(REMATCH_TRIES):
            await asyncio.sleep(REMATCH_DELAY)
            if self._mouse is None or self._remote_state != "unknown":
                return
            await self.reroute()

    async def reroute(self) -> None:
        """OpenRazer appeared or vanished: re-match and re-apply (on resume if paused)."""
        if self._paused:
            self._skipped_while_paused = True
            self._access = ""  # force the re-match on resume
            return
        if await self._sync_access(force=True):
            self._apply_active()
            self.apply_power(self._settings())
            self._on_status()

    async def _removed(self, entry: Any, was_mouse: bool, gen: int) -> None:
        await self.router.finish_remove(entry)
        if was_mouse and gen == self._connect_gen:  # no newer node has taken over
            await self._disconnect(reset_mode=False)  # unplug resets the mode itself
            # e.g. charge cable pulled, dongle still connected (and no new node took over)
            if self._mice and self._mouse_path is None:
                self._mouse_path, pid = list(self._mice.items())[-1]
                logger.info("Switching to %s (%s)", self._mouse_path,
                            self.info.pids.get(pid, f"{pid:#06x}"))
                await self._connect(pid)
        if not self._paths and not self._is_naga_model:
            await self._release_resources()

    async def _release_resources(self) -> None:
        """Last node of an experimental/other mouse gone: the session stays listed
        (disconnected) but holds no input device, grab, held key or learning state."""
        self.router.learn(None)
        self._learning = False
        await self.router.close()
        await self.mapper.release_all()

    def _probe(self, mouse: RazerMouse) -> None:
        """Read-only probe before anything is written."""
        try:
            result = probe(mouse)
        except Exception as e:  # never let a probe bug take the session down
            result = ProbeResult(ok=False, problems=[f"probe crashed: {e}"])
        self.probe_result = result
        if result.ok:
            self._write_ok = True
        elif result.unreachable:
            self._write_ok = False
            logger.warning("%s does not answer yet (asleep or not linked to the receiver) - "
                           "trying again", self.info.name)
        elif self.info.verified:
            self._write_ok = True
            logger.warning("Probe of %s failed (%s) - verified model, settings "
                           "are written anyway", self.info.name, "; ".join(result.problems))
        else:
            self._write_ok = False
            logger.warning("Probe of %s failed (%s) - mouse stays write-protected "
                           "until reconnected", self.info.name, "; ".join(result.problems))

    async def _connect(self, pid: int) -> None:
        # two nodes of one model (cable + dongle) can start overlapping connects;
        # only the newest may open anything. Everything after the last await below
        # runs without yielding, so a superseded run never opens a transport.
        self._connect_gen += 1
        gen = self._connect_gen

        def superseded() -> bool:
            return gen != self._connect_gen

        await self._disconnect(reset_mode=False)
        if superseded():
            return
        await self.reload()  # fresh configuration, nothing touches the mouse yet
        if superseded():
            return
        remote = await self._find_remote(pid)  # None unless "RazerTux + OpenRazer" mode
        if superseded():
            return
        path = None
        for _ in range(10):  # hidraw nodes may appear after the input nodes
            path = self._find_control((pid,))  # the node we were told about
            if path:
                break
            await asyncio.sleep(self._retry_delay)
            if superseded():
                return
        if not path:
            logger.warning("Control channel (hidraw) of %s not found", self.info.name)
            return
        try:
            self._transport = self._transport_factory(path)
        except OSError as e:
            logger.warning("Cannot open %s: %s", path, e)
            return
        mouse = make_mouse(self.info, self._transport, pid)
        self._pid = self._name_pid = pid
        self._routed = RoutedMouse(mouse, remote, self.model)
        self._access = self._settings().device_access
        self._probe(mouse)
        self._mouse = mouse
        if self.probe_result is not None and self.probe_result.unreachable:
            self._reprobe = asyncio.get_running_loop().create_task(self._reprobe_later(pid, mouse))
        if self._write_ok:
            self._ensure_backup(mouse)  # before anything persistent is written
            if not self.info.verified and not self.backup_path.exists():
                # experimental mouse: nothing to restore from -> never write to it
                self._write_ok = False
                logger.warning("No backup of %s - mouse stays write-protected "
                               "until reconnected", self.info.name)
        self._power_applied = {}
        self._poll_failed = False
        self._mode = None
        naga = self._naga
        if naga is not None:
            self._sync_mode(self.profile)
            # the tilt bits are in the mouse reports (if00), wherever the control node is
            tilt_path = find_mouse_hidraw((pid,)) if pid in CONTROL_INTERFACE else path
            if tilt_path:
                self._tilt = self._start_reader(tilt_path, self.router.tilt_report)
            vendor_path = self._find_vendor((pid,))
            if vendor_path:
                self._vendor = self._start_reader(vendor_path, self._vendor_report)
            self._absent_zones = {z for z, led in ZONE_LED.items()
                                  if _safe(lambda led=led: naga.brightness(led), None) is None}
            if naga.is_v3_pro:  # scroll modes instead of stages
                self._scroll_stage = -1
                logger.info("Scroll wheel mode read from the mouse: %s",
                            _safe(naga.scroll_mode, "no answer"))
            else:
                stage = _safe(naga.scroll_stage, None)
                if isinstance(stage, int) and 1 <= stage <= 6:
                    self._set_scroll_stage(stage)
        self._hw = {"connected": True, "connection": self.info.pids.get(pid, ""),
                    "battery": _safe(self._routed.battery, -1) if self._can("battery") else -1,
                    "charging": bool(_safe(self._routed.charging, False)) if self._can("charging")
                    else False,
                    "dpi": -1}
        logger.info("Mouse connected: %s %s", self.info.name, self._hw)
        self._warn_openrazer()
        if self._remote_state == "unknown" and self._access == "openrazer":
            self._rematch = asyncio.get_running_loop().create_task(self._rematch_later())
        self._apply_active()
        if self._write_ok:
            self._temporary.attach(mouse)
            self._sync_temporary_keys()
        dpi = _safe(self._routed.dpi, None) if self._can("dpi") else None
        self._hw["dpi"] = dpi[0] if dpi else -1
        self.apply_power(self._settings())
        if self._can("battery"):  # wired too: the tray shows the charging level
            self._battery = BatteryMonitor(
                self._routed, 60, self._on_battery,
                threshold=lambda: LOW_BATTERY_LOG,
                notify=self._low_battery, state=self._battery_warn,
                on_poll=self._after_poll, suspended=lambda: self._paused)
            self._battery.poll()
            self._battery.start()
        self._on_status()

    def _ensure_backup(self, mouse: RazerMouse) -> None:
        """One-time backup of the mouse's own values on the first connect (never
        overwrites an existing one), so the write-back and Restore have a source."""
        if self.backup_path.exists():
            return
        try:
            save_backup(mouse, self.backup_path)
        except (BackupError, OSError, ValueError) as e:
            logger.warning("Backup %s not created: %s", self.backup_path, e)
            return
        logger.info("Original mouse state backed up: %s", self.backup_path)

    def _after_poll(self, ok: bool) -> None:
        """Wireless poll: after sleep the mouse answers again but has dropped the device
        mode and the volatile (NOSTORE) settings. Detected by an answer after failed
        polls, by a DPI or polling rate other than the profile's, or (Naga) by a device
        mode other than the one we set; then re-apply."""
        remote = self._routed.remote if self._routed is not None else None
        if remote is not None and not remote.failed:
            self._spawn(remote.refresh())  # cache for the next poll, also after a failed one
        if not ok:
            self._poll_failed = True
            return
        woke, self._poll_failed = self._poll_failed, False
        if self._mouse is None:
            return
        if woke:
            logger.info("Mouse reachable again - re-applying device mode and profile")
        elif (drift := self._drift()) is not None:
            logger.info("Mouse runs %s, not the profile's - re-applying", drift)
        else:
            naga = self._naga
            if naga is None:
                return
            mode = _safe(naga.device_mode, None)
            if mode is None or mode == device_mode_for(self.profile):
                return
            logger.info("Mouse dropped the device mode - re-applying device mode and profile")
        self._mode = None
        self._sync_mode(self.profile)
        self._apply_active()
        dpi = _safe(self._target().dpi, None) if self._can("dpi") else None
        if dpi and self._hw["dpi"] != dpi[0]:
            self._hw["dpi"] = dpi[0]
            self._on_status()

    def _on_battery(self, level: int, charging: bool) -> None:
        if (self._hw["battery"], self._hw["charging"]) != (level, charging):
            self._hw.update(battery=level, charging=charging)
            logger.info("Battery: %d %%%s", level, ", charging" if charging else "")
            self._on_status()

    def _low_battery(self, level: int) -> None:
        # the warning itself is the tray's battery OSD (20/15/10/5 %); the log keeps a trace
        logger.warning("Battery low (%s): %d %%", self.info.name, level)

    async def _disconnect(self, reset_mode: bool) -> None:
        if self._battery is not None:
            await self._battery.stop()
            self._battery = None
        for reader in (self._vendor, self._tilt):
            if reader is not None:
                await reader.close()
        self._vendor = self._tilt = None
        if reset_mode:
            self._sync_temporary_keys(stop=True)
        self._stop_temporary_check()
        self._temporary.detach()
        self._refresh_map()
        naga = self._naga
        if naga is not None and reset_mode:
            try:
                naga.set_device_mode(NORMAL_MODE)
            except _HW_ERRORS as e:
                logger.warning("Normal mode not restored: %s", e)
        if self._transport is not None:
            close = getattr(self._transport, "close", None)
            if close:
                close()
        was_connected = self._hw["connected"]
        self._stop_rematch()
        self._stop_reprobe()
        if self._routed is not None and self._routed.remote is not None:
            self._routed.remote.drop()
        self._transport = self._mouse = None
        self._routed = None
        self._write_ok = True
        self._mode = None
        self._hw = dict(_DISCONNECTED)
        if was_connected:
            self._on_status()
