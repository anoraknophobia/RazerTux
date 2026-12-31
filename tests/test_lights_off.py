"""Mouse lighting off while the screen is locked."""
import asyncio

from dbus_fast import Message, MessageType
from test_daemon_devices import naga_transport
from test_session import DA, DA_PID, NAGA, NAGA_PID, QueueDev, da_transport, make_session

from razertux.config.model import LightingZone, Profile, Settings
from razertux.daemon import screenlock

BRIGHTNESS = (0x0F, 0x04)


def levels(t, start=0):
    """[(LED, level)] of the brightness writes since request ``start``."""
    return [(r.args[1], r.args[2]) for r in t.requests[start:] if (r.cmd_class, r.cmd_id) == BRIGHTNESS]


async def _connected(tmp_path, *, on=True, lighting=None, model=NAGA, pid=NAGA_PID, transport=None):
    t = transport or (naga_transport() if model == NAGA else da_transport())
    s, store, _ = make_session(tmp_path, model=model, transport=t)
    store.for_model(model).save_profile(Profile(id="p", name="p", lighting=lighting or {}))
    store.save_settings(Settings(active_profiles={model: "p"}, lights_off_locked=on))
    s.add_input(pid, "mouse", QueueDev("/dev/input/event30", product=pid))
    await s.settle()
    return s, store, t


async def test_lock_switches_off_and_unlock_restores(tmp_path):
    s, _, t = await _connected(tmp_path, lighting={"logo": LightingZone("static", (1, 2, 3), 77)})
    n = len(t.requests)
    s.set_locked(True)
    off = levels(t, n)
    assert len(off) >= 2 and all(level == 0 for _led, level in off)
    n = len(t.requests)
    s.set_locked(False)
    back = dict(levels(t, n))
    assert set(back) == {led for led, _ in off}
    assert back[0x04] == 77  # the profile's value
    assert all(level == 0x80 for led, level in back.items() if led != 0x04)  # what the mouse had
    assert s._dark == {}
    await s.close()


async def test_nothing_happens_when_switched_off(tmp_path):
    s, _, t = await _connected(tmp_path, on=False)
    n = len(t.requests)
    s.set_locked(True)
    s.set_locked(False)
    assert len(t.requests) == n
    await s.close()


async def test_experimental_mouse(tmp_path):
    s, _, t = await _connected(tmp_path, model=DA, pid=DA_PID)
    n = len(t.requests)
    s.set_locked(True)
    assert {level for _, level in levels(t, n)} == {0}
    n = len(t.requests)
    s.set_locked(False)
    assert {level for _, level in levels(t, n)} == {0x80}
    await s.close()


async def test_reapplied_profile_stays_dark(tmp_path):
    """The mouse wakes up while the screen is locked: the profile is applied again."""
    s, _, t = await _connected(tmp_path, lighting={"logo": LightingZone("static", (1, 2, 3), 77)})
    s.set_locked(True)
    n = len(t.requests)
    s._apply_active()
    assert [level for led, level in levels(t, n) if led == 0x04][-1] == 0
    s.set_locked(False)
    assert [level for led, level in levels(t) if led == 0x04][-1] == 77
    await s.close()


async def test_mouse_plugged_in_while_locked(tmp_path):
    t = naga_transport()
    s, store, _ = make_session(tmp_path, model=NAGA, transport=t)
    store.save_settings(Settings(lights_off_locked=True))
    s.set_locked(True)
    s.add_input(NAGA_PID, "mouse", QueueDev("/dev/input/event30", product=NAGA_PID))
    await s.settle()
    assert levels(t) and levels(t)[-1][1] == 0
    await s.close()


async def test_failed_restore_is_repeated(tmp_path):
    s, _, t = await _connected(tmp_path)
    s.set_locked(True)
    answer = t.responses.pop(BRIGHTNESS)  # asleep
    s.set_locked(False)
    assert s._dark
    t.responses[BRIGHTNESS] = answer
    n = len(t.requests)
    s._apply_active()
    assert s._dark == {} and {level for _, level in levels(t, n)} == {0x80}
    await s.close()


async def test_shutdown_while_locked_switches_on_again(tmp_path):
    s, _, t = await _connected(tmp_path)
    s.set_locked(True)
    n = len(t.requests)
    await s.close()
    assert {level for _, level in levels(t, n)} == {0x80}


async def test_paused_device_gets_nothing_until_resume(tmp_path):
    s, _, t = await _connected(tmp_path)
    await s.pause()
    n = len(t.requests)
    s.set_locked(True)
    assert levels(t, n) == []
    await s.resume()
    assert levels(t, n) and levels(t, n)[-1][1] == 0
    await s.close()


async def test_switching_the_option_off_while_locked_restores(tmp_path):
    s, store, t = await _connected(tmp_path)
    s.set_locked(True)
    store.save_settings(Settings(active_profiles={NAGA: "p"}, lights_off_locked=False))
    n = len(t.requests)
    await s.reload()
    assert {level for _, level in levels(t, n)} == {0x80}
    await s.close()


def _signal(interface, value, member="ActiveChanged"):
    return Message(message_type=MessageType.SIGNAL, path="/x", interface=interface,
                   member=member, signature="b", body=[value])


async def test_lock_signals():
    class Bus:
        handlers, rules = [], []

        def add_message_handler(self, h):
            self.handlers.append(h)

        async def call(self, msg):
            self.rules.append(msg.body[0])
            await asyncio.sleep(0)

    bus, seen = Bus(), []
    await screenlock.watch(bus, seen.append)
    assert len(bus.rules) == len(screenlock.INTERFACES)
    for msg in (_signal("org.freedesktop.ScreenSaver", False), _signal("org.freedesktop.ScreenSaver", True),
                _signal("org.freedesktop.ScreenSaver", True), _signal("org.example.Other", False),
                _signal("org.gnome.ScreenSaver", False, member="WakeUpScreen"),
                _signal("org.gnome.ScreenSaver", False)):
        assert bus.handlers[0](msg) is False
    assert seen == [True, False]
