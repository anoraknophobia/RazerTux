"""A button that is down while the mouse is taken over must not get stuck on the desktop.

After a grab nobody else sees the release: KWin then counts the button as held for good and
drops every further click of it, also those of our virtual mouse."""
import asyncio

from evdev import ecodes as E
from test_daemon_devices import RecOut
from test_session import QueueDev

from razertux.config.model import Profile
from razertux.daemon import devices
from razertux.daemon.devices import InputRouter
from razertux.engine.mapper import Mapper


class HeldDev(QueueDev):
    def __init__(self, path="/dev/input/event30", held=(), **kw):
        super().__init__(path, **kw)
        self.held = list(held)

    def active_keys(self):
        return list(self.held)


def make_router(monkeypatch, **kw):
    monkeypatch.setattr(devices, "HELD_CHECK", 0.001)
    out = RecOut()
    return InputRouter(Mapper(Profile(id="p", name="p"), {}, out), out, **kw)


async def test_new_node_is_grabbed_only_after_the_button_is_released(monkeypatch):
    router = make_router(monkeypatch)
    dev = HeldDev(held=[E.BTN_LEFT])
    assert router.add("mouse", dev) is True
    await asyncio.sleep(0.01)
    assert dev.grab_calls == []
    dev.held.clear()
    await asyncio.sleep(0.01)
    assert dev.grab_calls == ["grab"]
    await router.close()


async def test_switching_the_grab_on_waits_too(monkeypatch):
    router = make_router(monkeypatch, grab=False)
    dev = HeldDev(held=[E.BTN_LEFT])
    router.add("mouse", dev)
    await router.set_grab(True)
    assert dev.grab_calls == []
    dev.held.clear()
    await asyncio.sleep(0.01)
    assert dev.grab_calls == ["grab"]
    await router.close()


async def test_pressed_at_the_very_moment_of_the_grab(monkeypatch):
    router = make_router(monkeypatch)

    class Late(HeldDev):
        def grab(self):
            super().grab()
            if len(self.grab_calls) == 1:
                self.held.append(E.BTN_LEFT)

    dev = Late()
    router.add("mouse", dev)
    assert dev.grab_calls == ["grab", "ungrab"]
    dev.held.clear()
    await asyncio.sleep(0.01)
    assert dev.grab_calls == ["grab", "ungrab", "grab"]
    await router.close()


async def test_no_late_grab_after_release_removal_or_close(monkeypatch):
    for end in ("off", "remove", "close"):
        router = make_router(monkeypatch)
        dev = HeldDev(held=[E.BTN_LEFT])
        router.add("mouse", dev)
        if end == "off":
            await router.set_grab(False)
        elif end == "remove":
            await router.remove(dev.path)
        else:
            await asyncio.wait_for(router.close(), 1)
        dev.held.clear()
        await asyncio.sleep(0.01)
        assert dev.grab_calls == [], end
        await router.close()


async def test_busy_after_waiting_is_tried_again(monkeypatch):
    monkeypatch.setattr(devices, "BUSY_RETRY", 0.001)
    router = make_router(monkeypatch)

    class Busy(HeldDev):
        fails = 2

        def grab(self):
            if self.fails:
                self.fails -= 1
                raise OSError(16, "busy")
            super().grab()

    dev = Busy(held=[E.BTN_LEFT])
    router.add("mouse", dev)
    dev.held.clear()
    await asyncio.sleep(0.03)
    assert dev.grab_calls == ["grab"]
    await router.close()


async def test_second_switch_on_while_waiting_grabs_once(monkeypatch):
    router = make_router(monkeypatch)
    dev = HeldDev(held=[E.BTN_LEFT])
    router.add("mouse", dev)
    dev.held.clear()
    await router.set_grab(True)
    await asyncio.sleep(0.01)
    assert dev.grab_calls == ["grab"]
    await router.close()
