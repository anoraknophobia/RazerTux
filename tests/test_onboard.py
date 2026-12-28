"""Assignments stored in the mouse: driver read, decoding, learned signals, D-Bus answer."""
import json

import pytest
from dbus_fast import DBusError
from evdev import ecodes as E
from fake_transport import FakeTransport
from test_dbus_service import call, make
from test_session import QueueDev, make_session, writes

from razertux.config.model import (
    ComboAction, DefaultAction, DeviceSettings, DisabledAction, KeyAction, Profile, WheelAction,
    validate,
)
from razertux.devices.db import load_devices
from razertux.hw.button_maps import InputSignal, identify, map_for
from razertux.hw.buttons import ButtonId as B
from razertux.onboard import convert, fill_profile, merge_learned, wake_keys
from razertux.razer.mouse import UnsupportedFeature, make_mouse

PID = 0x0096
# category length data... of ids 0x40-0x4B, read from a real Naga X
STORED = ["01010400000000", "01010500000000", "02020013000000", "0202002e000000",
          "02020010000000", "0202000c000000", "0202004b000000", "0202004e000000",
          "02020011000000", "02020036000000", "00000000000000", "0202000e000000"]


def naga_x_transport():
    t = FakeTransport.full()
    t.responses[(0x02, 0x8C)] = lambda a: (a[:2] + b"\x00" + bytes.fromhex(STORED[a[1] - 0x40]))
    t.responses[(0x04, 0x86)] = bytes([1, 1, 1, 0, 3, 0x20, 3, 0x20, 0, 0])
    return t


def stored():
    return {B(f"side_{n}"): bytes.fromhex(raw) for n, raw in enumerate(STORED, 1)}


def test_driver_reads_the_side_buttons_and_writes_nothing():
    t = naga_x_transport()
    assert make_mouse(load_devices()["naga_x"], t, PID).onboard_buttons() == stored()
    assert [tuple(r.args[:3]) for r in t.requests] == [(1, 0x40 + i, 0) for i in range(12)]
    assert writes(t) == []


def test_driver_refuses_other_models_and_wrong_answers():
    t = naga_x_transport()
    with pytest.raises(UnsupportedFeature):
        make_mouse(load_devices()["death_adder_v2"], t).onboard_buttons()
    assert t.sent == []
    t.responses[(0x02, 0x8C)] = bytes(10)
    with pytest.raises(ValueError):
        make_mouse(load_devices()["naga_x"], t, PID).onboard_buttons()


def test_convert_real_mouse():
    r = convert(stored())
    keys = [E.BTN_SIDE, E.BTN_EXTRA, E.KEY_P, E.KEY_EQUAL, E.KEY_M, E.KEY_I, E.KEY_PAGEUP,
            E.KEY_PAGEDOWN, E.KEY_N, E.KEY_COMMA, None, E.KEY_K]
    assert list(r.standard.values()) == [KeyAction(k) if k else DisabledAction() for k in keys]
    assert r.unknown == r.fixed == [] and B.SIDE_11 not in r.signals


def test_buttons_are_recognised_by_the_keys_the_mouse_now_sends():
    """Side 4 sends "=", the factory key of side 12."""
    table = map_for(load_devices()["naga_x"], merge_learned({}, convert(stored())))
    assert identify(table, "if02", E.EV_KEY, E.KEY_EQUAL, 1) == B.SIDE_4
    assert identify(table, "if02", E.EV_KEY, E.KEY_K, 1) == B.SIDE_12
    assert identify(table, "mouse", E.EV_KEY, E.BTN_SIDE, 1) == B.SIDE_1
    assert identify(table, "mouse", E.EV_KEY, E.BTN_LEFT, 1) == B.LEFT


@pytest.mark.parametrize("raw, action", [
    ("02020106000000", ComboAction([E.KEY_LEFTCTRL, E.KEY_C])),
    ("02020200000000", KeyAction(E.KEY_LEFTSHIFT)),
    ("02020045000000", KeyAction(E.KEY_F12)),
    ("02020052000000", KeyAction(E.KEY_UP)),
    ("02020063000000", KeyAction(E.KEY_KPDOT)),
    ("02020068000000", KeyAction(E.KEY_F13)),
    ("0a0200e9000000", KeyAction(E.KEY_VOLUMEUP)),
    ("01010900000000", WheelAction("up")),
    ("01010100000000", KeyAction(E.BTN_LEFT)),
])
def test_decode(raw, action):
    r = convert({B.SIDE_1: bytes.fromhex(raw)})
    assert r.standard == {B.SIDE_1: action} and r.unknown == []


@pytest.mark.parametrize("raw", ["03031234010000", "06010600000000", "020200ff000000",
                                 "02020000000000", "0209", "02", ""])
def test_unknown_assignments_stay_with_the_mouse(raw):
    r = convert({B.SIDE_1: bytes.fromhex(raw)})
    assert r.standard == {B.SIDE_1: DefaultAction()}
    assert r.unknown == r.fixed == [B.SIDE_1] and r.signals == {}


def test_ambiguous_signals_are_not_taught():
    p = bytes.fromhex("02020013000000")
    left = bytes.fromhex("01010100000000")
    r = convert({B.SIDE_1: p, B.SIDE_2: p, B.SIDE_3: left})
    assert r.signals == {} and r.fixed == [B.SIDE_1, B.SIDE_2, B.SIDE_3]


def test_merge_learned_replaces_old_entries_and_keeps_others():
    p = InputSignal("if02", E.EV_KEY, E.KEY_P)
    other = InputSignal("if01", E.EV_KEY, E.KEY_F13)
    old = {B.SIDE_11: InputSignal("if02", E.EV_KEY, E.KEY_X), B.LEARN_1: p, B.LEARN_2: other}
    new = merge_learned(old, convert(stored()))
    assert new[B.SIDE_3] == p and new[B.LEARN_2] == other
    assert B.LEARN_1 not in new and B.SIDE_11 not in new


def test_fill_profile_leaves_out_implausible_values():
    p = Profile(id="x", name="x")
    fill_profile(p, convert(stored()), [[800, 800]], 1, 1000)
    assert (p.dpi_stages, p.active_stage, p.poll_rate) == ([(800, 800)], 1, 1000)
    assert validate(p) == []
    p = Profile(id="x", name="x")
    fill_profile(p, convert(stored()), [[800, 800]], 2, None)
    assert (p.dpi_stages, p.active_stage, p.poll_rate) == ([], 0, None)


async def test_session_reads_without_writing(tmp_path):
    s, _store, t = make_session(tmp_path, "naga_x", naga_x_transport())
    s.add_input(PID, "mouse", QueueDev("/dev/input/event30", product=PID))
    await s.settle()
    before = writes(t)
    data = json.loads(json.dumps(s.read_onboard()))
    assert data["buttons"]["side_4"] == STORED[3]
    assert data["dpi_stages"] == [[800, 800]] and data["active_stage"] == 1
    assert data["poll_rate"] == 1000
    assert writes(t) == before
    await s.close()


async def test_dbus_method_and_errors(tmp_path, monkeypatch):
    d, svc, _store, _bus = make(tmp_path)
    with pytest.raises(DBusError) as e:
        await call(svc, "ReadOnboard", "death_adder_v2")
    assert e.value.type.endswith("NotConnected")
    session = svc.session("death_adder_v2")
    monkeypatch.setattr(session, "read_onboard", lambda: {"buttons": {}})
    assert json.loads(await call(svc, "ReadOnboard", "death_adder_v2")) == {"buttons": {}}
    for exc, name in ((UnsupportedFeature("x"), "Unsupported"), (OSError("x"), "ReadFailed")):
        def fail(exc=exc):
            raise exc
        monkeypatch.setattr(session, "read_onboard", fail)
        with pytest.raises(DBusError) as e:
            await call(svc, "ReadOnboard", "death_adder_v2")
        assert e.value.type.endswith(name)


# -- buttons that are off in the mouse --------------------------------------------------

MINUS = InputSignal("if02", E.EV_KEY, E.KEY_MINUS)
ON, OFF = bytes.fromhex("0202002d000000"), bytes(7)


def test_wake_keys_factory_key_or_a_spare_one():
    assert wake_keys(stored(), {}) == {B.SIDE_11: (0x2D, MINUS)}
    f13 = (0x68, InputSignal("if02", E.EV_KEY, E.KEY_F13))
    taken = {**stored(), B.SIDE_3: ON}
    assert wake_keys(taken, {}) == {B.SIDE_11: f13}
    taken[B.SIDE_3] = bytes.fromhex("0202012d000000")  # Ctrl+-
    assert wake_keys(taken, {}) == {B.SIDE_11: f13}
    assert wake_keys(stored(), {B.LEARN_1: MINUS}) == {B.SIDE_11: f13}
    assert wake_keys(stored(), {B.SIDE_11: MINUS}) == {B.SIDE_11: (0x2D, MINUS)}


class Memory:
    """Button memory of a Naga X; every write is logged with the grab state at that time."""

    def __init__(self, direct=OFF):
        self.slots = {(p, 0x40 + i): bytes.fromhex(raw) for p in (0, 1) for i, raw in enumerate(STORED)}
        self.slots[0, 0x4A] = direct
        self.log, self.grabbed = [], lambda: None
        self.t = naga_x_transport()
        self.t.responses[(0x02, 0x8C)] = lambda a: a[:3] + self.slots[a[0], a[1]]
        self.t.responses[(0x02, 0x0C)] = self.write

    def write(self, a):
        assert a[0] == 0, "stored profile written"
        self.slots[a[0], a[1]] = a[3:10]
        self.log.append((a[1], a[3:10], self.grabbed()))
        return a


async def awake_session(tmp_path, mem, *, remap=True, active="on"):
    s, store, _ = make_session(tmp_path, "naga_x", mem.t)
    ms = store.for_model("naga_x")
    ms.save_profile(Profile(id="on", name="on", standard={B.SIDE_11: KeyAction(E.KEY_A)}))
    ms.save_profile(Profile(id="off", name="off", standard={B.SIDE_11: DisabledAction(),
                                                            B.SIDE_3: KeyAction(E.KEY_B)}))
    ms.save_profile(Profile(id="hs", name="hs", hypershift={B.SIDE_11: KeyAction(E.KEY_A)}))
    ms.save_device_settings(DeviceSettings(remap_enabled=remap))
    settings = store.load_settings()
    settings.active_profiles["naga_x"] = active
    store.save_settings(settings)
    kbd = QueueDev("/dev/input/event31", product=PID)
    mem.grabbed = lambda: kbd.grabbed
    s.add_input(PID, "if02", kbd)
    s.add_input(PID, "mouse", QueueDev("/dev/input/event30", product=PID))
    await s.settle()
    return s, ms, kbd


async def test_off_button_is_switched_on_only_while_grabbed_and_used(tmp_path):
    mem = Memory()
    s, ms, _kbd = await awake_session(tmp_path, mem)
    assert mem.log == [(0x4A, ON, True)]
    await s.reload()
    assert len(mem.log) == 1  # nothing rewritten
    await s.activate("off")
    assert mem.log[1:] == [(0x4A, OFF, True)]
    await s.activate("on")
    ms.save_device_settings(DeviceSettings(remap_enabled=False))
    await s.reload()
    assert mem.log[2:] == [(0x4A, ON, True), (0x4A, OFF, True)]  # off before the release
    assert not s.router.grabbed
    await s.close()
    assert len(mem.log) == 4


async def test_off_button_is_mapped(tmp_path):
    from test_daemon_devices import ev
    mem = Memory()
    s, _ms, kbd = await awake_session(tmp_path, mem)
    await kbd.push(ev(E.EV_KEY, E.KEY_MINUS, 1), ev(E.EV_KEY, E.KEY_MINUS, 0))
    keys = [e for e in s.out.events if E.KEY_A in e]
    assert len(keys) == 2 and not any(E.KEY_MINUS in e for e in s.out.events)
    s.out.events.clear()
    await s.activate("hs")  # only the Hypershift layer uses it: silent otherwise
    await kbd.push(ev(E.EV_KEY, E.KEY_MINUS, 1), ev(E.EV_KEY, E.KEY_MINUS, 0))
    assert not any(E.KEY_MINUS in e or E.KEY_A in e for e in s.out.events)
    await s.close()


async def test_off_button_is_switched_off_on_close_and_pause(tmp_path):
    mem = Memory()
    s, _ms, _kbd = await awake_session(tmp_path, mem)
    await s.pause()
    assert mem.log[1:] == [(0x4A, OFF, True)]
    await s.resume()
    assert mem.log[2:] == [(0x4A, ON, True)]
    await s.close()
    assert mem.log[3:] == [(0x4A, OFF, True)]


async def test_button_left_on_by_a_crash_is_switched_off(tmp_path):
    mem = Memory(direct=ON)
    s, _ms, _kbd = await awake_session(tmp_path, mem, active="off")
    assert mem.slots[0, 0x4A] == OFF
    await s.close()


async def test_nothing_is_written_without_need(tmp_path):
    for n, kw in enumerate(({"remap": False}, {"active": "off"})):
        mem = Memory()
        s, _ms, _kbd = await awake_session(tmp_path / str(n), mem, **kw)
        await s.close()
        assert mem.log == []


async def test_replug_switches_it_on_again(tmp_path):
    mem = Memory()
    s, _ms, _kbd = await awake_session(tmp_path, mem)
    s.remove_input("/dev/input/event30")
    s.remove_input("/dev/input/event31")
    await s.settle()
    mem.slots[0, 0x4A] = OFF
    kbd = QueueDev("/dev/input/event31", product=PID)
    mem.grabbed = lambda: kbd.grabbed
    s.add_input(PID, "if02", kbd)
    s.add_input(PID, "mouse", QueueDev("/dev/input/event30", product=PID))
    await s.settle()
    assert mem.log[1:] == [(0x4A, ON, True)]
    await s.close()


async def test_refused_write_leaves_the_session_working(tmp_path):
    mem = Memory()
    del mem.t.responses[(0x02, 0x0C)]
    s, _ms, _kbd = await awake_session(tmp_path, mem)
    assert s.connected and s.router.grabbed and mem.slots[0, 0x4A] == OFF
    await s.close()
