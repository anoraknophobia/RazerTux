"""Side buttons as the mouse stores them: codec, driver commands, keys for switched-off
buttons, session and D-Bus."""
import json

import pytest
from dbus_fast import DBusError
from evdev import ecodes as E
from fake_transport import FakeTransport
from test_daemon_devices import ev
from test_dbus_service import call, make
from test_session import QueueDev, make_session, writes

from razertux.config.model import (
    ComboAction, DefaultAction, DeviceSettings, DisabledAction, KeyAction, Profile, WheelAction,
)
from razertux.daemon import session as session_module
from razertux.daemon.temporary_keys import TemporaryKeys
from razertux.devices.db import load_devices
from razertux.hw.button_maps import InputSignal
from razertux.hw.buttons import ButtonId as B
from razertux.razer import stored_buttons as SB
from razertux.razer.mouse import UnsupportedFeature, make_mouse
from razertux.razer.transport import RazerError

NX, PID = "naga_x", 0x0096
OFF = bytes(7)


def key(hid, mods=0):
    return bytes([2, 2, mods, hid, 0, 0, 0])


def if02(code):
    return InputSignal("if02", E.EV_KEY, code)


class NagaX:
    """Simulated button memory: slot 1 is stored, slot 0 in effect. Side 1 = mouse button 4,
    side 2 = P, side 3 = "=" (side 12's factory key), side 11 = off, others factory keys."""

    def __init__(self):
        stored = [bytes([1, 1, 4, 0, 0, 0, 0]), key(0x13), key(0x2E),
                  *(key(0x1E + n) for n in range(3, 10)), OFF, key(0x0E)]
        self.stored = {0x40 + n: raw for n, raw in enumerate(stored)}
        self.now = dict(self.stored)
        self.log = []  # (button, bytes, input node grabbed?)
        self.node = None
        self.t = FakeTransport.full()
        self.t.responses[(0x02, 0x8C)] = self.read
        self.t.responses[(0x02, 0x0C)] = self.write

    def read(self, a):
        return bytes(a[:3]) + (self.stored if a[0] == 1 else self.now)[a[1]]

    def write(self, a):
        assert a[0] == 0, "the stored profile must never be written"
        self.now[a[1]] = bytes(a[3:10])
        self.log.append((a[1], bytes(a[3:10]), bool(self.node and self.node.grabbed)))
        return a

    def mouse(self):
        return make_mouse(load_devices()[NX], self.t, PID)


# -- codec ------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, action, signal", [
    (OFF, DisabledAction(), None),
    (key(0x13), KeyAction(E.KEY_P), if02(E.KEY_P)),
    (key(0x27), KeyAction(E.KEY_0), if02(E.KEY_0)),
    (key(0x2D), KeyAction(E.KEY_MINUS), if02(E.KEY_MINUS)),
    (key(0x39), KeyAction(E.KEY_CAPSLOCK), if02(E.KEY_CAPSLOCK)),
    (key(0x45), KeyAction(E.KEY_F12), if02(E.KEY_F12)),
    (key(0x52), KeyAction(E.KEY_UP), if02(E.KEY_UP)),
    (key(0x63), KeyAction(E.KEY_KPDOT), if02(E.KEY_KPDOT)),
    (key(0x67), KeyAction(E.KEY_KPEQUAL), if02(E.KEY_KPEQUAL)),
    (key(0x73), KeyAction(E.KEY_F24), if02(E.KEY_F24)),
    (key(0, 0x02), KeyAction(E.KEY_LEFTSHIFT), if02(E.KEY_LEFTSHIFT)),
    (key(0x06, 0x01), ComboAction([E.KEY_LEFTCTRL, E.KEY_C]), None),
    (bytes([1, 1, 5]), KeyAction(E.BTN_EXTRA), InputSignal("mouse", E.EV_KEY, E.BTN_EXTRA)),
    (bytes([1, 1, 1]), KeyAction(E.BTN_LEFT), None),  # the left button sends that already
    (bytes([1, 1, 0x0A]), WheelAction("down"), None),
    (bytes([0x0A, 2, 0, 0xE9]), KeyAction(E.KEY_VOLUMEUP), None),
    (bytes([3, 3, 0x12, 0x34, 1, 0, 0]), None, None),  # macro
    (bytes([6, 1, 6]), None, None),                    # DPI
    (key(0xFF), None, None), (key(0), None, None),
    (bytes([2, 2, 0]), None, None), (b"\x02", None, None), (b"", None, None),
])
def test_decode(raw, action, signal):
    assert SB.decode(raw) == (action, signal)


def test_layout_teaches_only_signals_that_belong_to_one_button():
    got = SB.layout({B.SIDE_1: key(0x13), B.SIDE_2: key(0x04), B.SIDE_3: key(0x04),
                     B.SIDE_4: OFF, B.SIDE_5: bytes([6, 1, 6]), B.SIDE_6: key(0x06, 1)})
    assert got.signals == {B.SIDE_1: if02(E.KEY_P)}
    assert got.actions[B.SIDE_2] == got.actions[B.SIDE_3] == KeyAction(E.KEY_A)
    assert got.actions[B.SIDE_4] == DisabledAction()
    assert got.actions[B.SIDE_5] == DefaultAction() and got.unknown == [B.SIDE_5]
    assert got.unrecognised == [B.SIDE_2, B.SIDE_3, B.SIDE_6]


def test_free_key_prefers_the_factory_key_and_never_one_in_use():
    raw = NagaX().stored
    stored = {b: raw[n] for b, n in SB.BUTTON_IDS[NX].items()}
    assert SB.free_keys(stored, {}) == {B.SIDE_11: E.KEY_MINUS}
    for busy in (key(0x2D), key(0x2D, 1)):
        assert SB.free_keys({**stored, B.SIDE_5: busy}, {}) == {B.SIDE_11: E.KEY_F13}
    assert SB.free_keys(stored, {B.LEARN_1: if02(E.KEY_MINUS)}) == {B.SIDE_11: E.KEY_F13}
    off = SB.free_keys({**stored, B.SIDE_12: OFF}, {})
    assert off == {B.SIDE_11: E.KEY_MINUS, B.SIDE_12: E.KEY_F13}  # side 3 sends "="


# -- driver -----------------------------------------------------------------------------

def test_driver_reads_all_side_buttons_without_writing():
    m = NagaX()
    got = m.mouse().stored_buttons()
    assert list(got) == [B(f"side_{n}") for n in range(1, 13)]
    assert got[B.SIDE_2] == key(0x13) and got[B.SIDE_11] == OFF
    assert [tuple(r.args[:3]) for r in m.t.requests] == [(1, 0x40 + n, 0) for n in range(12)]
    assert {raw[1] for raw in m.t.raw} == {0x1F} and writes(m.t) == []


def test_driver_sets_only_the_slot_in_effect():
    m = NagaX()
    mouse = m.mouse()
    mouse.set_temporary_key(B.SIDE_11, E.KEY_MINUS)
    assert m.now[0x4A] == key(0x2D) and mouse.button_in_effect(B.SIDE_11) == key(0x2D)
    mouse.set_temporary_key(B.SIDE_11, None)
    assert m.now == m.stored


def test_driver_refuses_other_mice_and_foreign_answers():
    t = FakeTransport.full()
    other = make_mouse(load_devices()["death_adder_v2"], t)
    for fn in (other.stored_buttons, lambda: other.set_temporary_key(B.SIDE_1, E.KEY_A)):
        with pytest.raises(UnsupportedFeature):
            fn()
    assert t.sent == []
    m = NagaX()
    m.t.responses[(0x02, 0x8C)] = bytes(10)
    with pytest.raises(ValueError):
        m.mouse().stored_buttons()


# -- temporary keys ---------------------------------------------------------------------

def test_temporary_keys_on_off_and_unchanged():
    m, keys = NagaX(), TemporaryKeys()
    keys.attach(m.mouse())
    assert keys.want({B.SIDE_11, B.SIDE_2}, {}) is True  # side 2 is not off: left alone
    assert keys.signals == {B.SIDE_11: if02(E.KEY_MINUS)}
    assert keys.want({B.SIDE_11}, {}) is False and len(m.log) == 1
    assert keys.want(set(), {}) is True and keys.signals == {} and m.now == m.stored


def test_temporary_keys_follow_a_newly_taught_signal():
    m, keys = NagaX(), TemporaryKeys()
    keys.attach(m.mouse())
    keys.want({B.SIDE_11}, {})
    assert keys.want({B.SIDE_11}, {B.LEARN_1: if02(E.KEY_MINUS)}) is True
    assert keys.signals == {B.SIDE_11: if02(E.KEY_F13)} and m.now[0x4A] == key(0x68)


def test_key_left_on_by_a_crash_is_switched_off():
    m, keys = NagaX(), TemporaryKeys()
    m.now[0x4A] = key(0x2D)
    keys.attach(m.mouse())
    keys.want(set(), {})
    assert m.now == m.stored


def test_renew_after_the_mouse_lost_the_key():
    m, keys = NagaX(), TemporaryKeys()
    keys.attach(m.mouse())
    keys.want({B.SIDE_11}, {})
    keys.renew()
    assert len(m.log) == 1  # still there: nothing written
    m.now = dict(m.stored)
    keys.renew()
    assert m.now[0x4A] == key(0x2D)


def test_refused_write_is_retried_and_harmless():
    m, keys = NagaX(), TemporaryKeys()

    def refuse(_a):
        raise RazerError("refused")
    m.t.responses[(0x02, 0x0C)] = refuse
    keys.attach(m.mouse())
    assert keys.want({B.SIDE_11}, {}) is False and keys.signals == {}
    m.t.responses[(0x02, 0x0C)] = m.write
    assert keys.want({B.SIDE_11}, {}) is True


# -- session ----------------------------------------------------------------------------

async def nx_session(tmp_path, m, active="uses", remap=True):
    s, store, _ = make_session(tmp_path, NX, m.t)
    ms = store.for_model(NX)
    ms.save_profile(Profile(id="uses", name="uses", standard={B.SIDE_11: KeyAction(E.KEY_A)}))
    ms.save_profile(Profile(id="hyper", name="hyper", hypershift={B.SIDE_11: KeyAction(E.KEY_A)}))
    ms.save_profile(Profile(id="other", name="other", standard={
        B.SIDE_11: DisabledAction(), B.SIDE_5: KeyAction(E.KEY_B)}))
    ms.save_device_settings(DeviceSettings(remap_enabled=remap))
    settings = store.load_settings()
    settings.active_profiles[NX] = active
    store.save_settings(settings)
    await plug(s, m)
    return s, ms


async def plug(s, m):
    m.node = QueueDev("/dev/input/event31", product=PID)
    s.add_input(PID, "if02", m.node)
    s.add_input(PID, "mouse", QueueDev("/dev/input/event30", product=PID))
    await s.settle()


async def press(m, code):
    await m.node.push(ev(E.EV_KEY, code, 1), ev(E.EV_KEY, code, 2), ev(E.EV_KEY, code, 0))


async def test_key_is_on_only_while_grabbed_and_used(tmp_path):
    m = NagaX()
    s, ms = await nx_session(tmp_path, m)
    on, off = (0x4A, key(0x2D), True), (0x4A, OFF, True)
    assert m.log == [on]
    await s.reload()
    assert m.log == [on]
    await s.activate("other")
    assert m.log == [on, off]
    await s.activate("uses")
    ms.save_device_settings(DeviceSettings(remap_enabled=False))
    await s.reload()  # off again before the nodes are released
    assert m.log == [on, off, on, off] and not m.node.grabbed
    await s.close()
    assert len(m.log) == 4


async def test_switched_off_button_runs_its_action(tmp_path):
    m = NagaX()
    s, _ = await nx_session(tmp_path, m)
    await press(m, E.KEY_MINUS)
    assert any(E.KEY_A in e for e in s.out.events)
    assert not any(E.KEY_MINUS in e for e in s.out.events)
    await s.close()


async def test_switched_off_button_stays_silent_on_a_layer_without_action(tmp_path):
    m = NagaX()
    s, _ = await nx_session(tmp_path, m, active="hyper")
    assert m.now[0x4A] == key(0x2D)
    await press(m, E.KEY_MINUS)
    assert not any(E.KEY_MINUS in e or E.KEY_A in e for e in s.out.events)
    await s.close()


async def test_pause_resume_and_close(tmp_path):
    m = NagaX()
    s, _ = await nx_session(tmp_path, m)
    await s.pause()
    assert m.now == m.stored
    with pytest.raises(RazerError):
        s.read_stored()  # the recorder owns the control channel
    await s.resume()
    assert m.now[0x4A] == key(0x2D)
    await s.close()
    assert m.now == m.stored and all(grabbed for *_, grabbed in m.log)


async def test_nothing_is_written_without_need(tmp_path):
    for n, kw in enumerate(({"active": "other"}, {"remap": False})):
        m = NagaX()
        s, _ = await nx_session(tmp_path / str(n), m, **kw)
        await s.close()
        assert m.log == []


async def test_replug_and_lost_key(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(session_module, "TEMPORARY_KEY_CHECK", 0.01)
    m = NagaX()
    s, _ = await nx_session(tmp_path, m)
    m.now = dict(m.stored)  # power lost in standby, no replug seen
    await asyncio.sleep(0.05)
    assert m.now[0x4A] == key(0x2D)
    s.remove_input("/dev/input/event30")
    s.remove_input("/dev/input/event31")
    await s.settle()
    m.now = dict(m.stored)
    n = len(m.log)
    await asyncio.sleep(0.05)
    assert len(m.log) == n  # unplugged: nothing is sent
    await plug(s, m)
    assert m.now[0x4A] == key(0x2D)
    await s.close()


async def test_read_stored_gives_a_profile_and_writes_nothing(tmp_path):
    m = NagaX()
    m.t.responses[(0x04, 0x86)] = bytes([1, 1, 1, 0, 3, 0x20, 3, 0x20, 0, 0])
    s, _ = await nx_session(tmp_path, m, active="other")
    before = writes(m.t)
    got = json.loads(json.dumps(s.read_stored()))
    p = Profile.from_dict(got["profile"])
    assert p.standard[B.SIDE_1] == KeyAction(E.BTN_SIDE)
    assert p.standard[B.SIDE_11] == DisabledAction()
    assert (p.dpi_stages, p.active_stage, p.poll_rate) == ([(800, 800)], 1, 1000)
    learned = DeviceSettings.from_dict({"learned": got["learned"]}).learned
    assert learned[B.SIDE_3] == if02(E.KEY_EQUAL) and B.SIDE_11 not in learned
    assert got["unknown"] == got["unrecognised"] == [] and writes(m.t) == before
    m.t.responses[(0x04, 0x86)] = bytes([1, 3, 1, 0, 3, 0x20, 3, 0x20, 0, 0])  # stage 3 of 1
    assert s.read_stored()["profile"]["dpi_stages"] == []
    await s.close()


async def test_dbus_read_stored(tmp_path, monkeypatch):
    _d, svc, _store, _bus = make(tmp_path)
    with pytest.raises(DBusError) as e:
        await call(svc, "ReadStored", "death_adder_v2")
    assert e.value.type.endswith("NotConnected")
    session = svc.session("death_adder_v2")
    monkeypatch.setattr(session, "read_stored", lambda: {"unknown": []})
    assert json.loads(await call(svc, "ReadStored", "death_adder_v2")) == {"unknown": []}
    for error, name in ((UnsupportedFeature("x"), "Unsupported"), (RazerError("x"), "ReadFailed")):
        def fail(error=error):
            raise error
        monkeypatch.setattr(session, "read_stored", fail)
        with pytest.raises(DBusError) as e:
            await call(svc, "ReadStored", "death_adder_v2")
        assert e.value.type.endswith(name)
