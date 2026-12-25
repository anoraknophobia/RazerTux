"""One DeviceSession per connected mouse. Fakes only: no /dev, no uinput."""
import asyncio
import json
import logging

import pytest
from evdev import ecodes as E
from fake_transport import FakeTransport
from test_daemon_devices import FakeDev, RecOut, UdevDev, _props, ev, naga_transport

from razertux.config.model import (
    DefaultAction, DeviceSettings, HypershiftAction, KeyAction, MacroAction, Profile, Settings,
)
from razertux.config.store import ConfigStore
from razertux.daemon.devices import DeviceWatcher
from razertux.daemon.main import Daemon
from razertux.daemon.session import DeviceSession, needs_grab
from razertux.devices.db import load_devices
from razertux.hw.button_maps import InputSignal
from razertux.hw.buttons import ButtonId

NAGA, DA = "naga_v2_pro", "death_adder_v2"
NAGA_PID, DA_PID = 0x00A7, 0x0084
DA_LINK = "/dev/input/by-id/usb-Razer_Razer_DeathAdder_V2-"


def info(model):
    return load_devices()[model]


def da_transport():
    return FakeTransport.full()  # plausible firmware/dpi/poll answers, writes echoed


def bad_probe_transport():
    t = FakeTransport.full()
    t.responses[(0x04, 0x85)] = bytes([0, 0xFF, 0xFF, 0xFF, 0xFF, 0, 0])  # DPI 65535
    return t


def writes(t):
    return [(r.cmd_class, r.cmd_id) for r in t.requests if not r.cmd_id & 0x80]


class QueueDev(FakeDev):
    """Input node whose events arrive when the test pushes them."""

    def __init__(self, path, **kw):
        super().__init__(path, **kw)
        self.queue = asyncio.Queue()
        self.grab_calls = []

    def grab(self):
        self.grabbed = True
        self.grab_calls.append("grab")

    def ungrab(self):
        self.grabbed = False
        self.ungrabbed = True
        self.grab_calls.append("ungrab")

    async def async_read_loop(self):
        while True:
            yield await self.queue.get()

    async def push(self, *events):
        for e in events:
            self.queue.put_nowait(e)
        for _ in range(5):
            await asyncio.sleep(0)


def da_profile(pid="dpi", **kw):
    base = dict(id=pid, name=pid, dpi_stages=[(1200, 1200)], active_stage=1, poll_rate=500)
    base.update(kw)
    return Profile(**base)


def remap_profile(pid="remap"):
    return Profile(id=pid, name=pid, standard={ButtonId.BACK: KeyAction(E.KEY_A)})


def make_session(tmp_path, model=DA, transport=None, **kw):
    store = ConfigStore(tmp_path)
    t = transport if transport is not None else da_transport()
    s = DeviceSession(info(model), store.for_model(model), RecOut(),
                      transport_factory=lambda path: t,
                      find_control=lambda pids: "/dev/hidraw9",
                      find_vendor=lambda pids: None, retry_delay=0, **kw)
    return s, store, t


# -- needs_grab ---------------------------------------------

def test_needs_grab_verified_mouse_always_grabbed():
    """The Naga keeps today's behaviour: grabbed while connected, whatever the profile."""
    assert needs_grab(Profile(id="e", name="e"), DeviceSettings(), info(NAGA)) is True
    assert needs_grab(None, DeviceSettings(remap_enabled=False), info(NAGA)) is True


def test_needs_grab_experimental_only_when_profile_remaps_and_remap_enabled():
    da = info(DA)
    default = Profile(id="d", name="d", standard={b: DefaultAction() for b in ButtonId})
    on, off = DeviceSettings(remap_enabled=True), DeviceSettings(remap_enabled=False)
    assert needs_grab(default, on, da) is False
    assert needs_grab(None, on, da) is False
    assert needs_grab(remap_profile(), on, da) is True
    assert needs_grab(remap_profile(), off, da) is False
    macro = Profile(id="m", name="m", hypershift={ButtonId.BACK: MacroAction("x", "once")})
    assert needs_grab(macro, on, da) is True
    hs = Profile(id="h", name="h", standard={ButtonId.FORWARD: HypershiftAction()})
    assert needs_grab(hs, on, da) is True


# -- session ------------------------------------------------------------------------

async def test_profile_without_remap_grabs_nothing(tmp_path):
    s, store, _ = make_session(tmp_path)
    store.for_model(DA).save_profile(remap_profile())
    dev = QueueDev("/dev/input/event30", product=DA_PID)
    assert s.add_input(DA_PID, "mouse", dev) is True
    await s.settle()
    assert not dev.grabbed and s.status()["grabbed"] is False
    await s.activate("remap")  # remap_enabled defaults off for experimental mice
    assert not dev.grabbed
    ds = DeviceSettings(remap_enabled=True)
    store.for_model(DA).save_device_settings(ds)
    await s.reload()
    assert dev.grabbed  # the active profile remaps a button
    await s.activate("default")
    assert not dev.grabbed and dev.grab_calls == ["grab", "ungrab"]
    await s.close()


async def test_failed_probe_makes_experimental_mouse_read_only(tmp_path, caplog):
    t = bad_probe_transport()
    s, store, _ = make_session(tmp_path, transport=t)
    store.for_model(DA).save_profile(da_profile())
    with caplog.at_level(logging.WARNING):
        s.add_input(DA_PID, "mouse", QueueDev("/dev/input/event30", product=DA_PID))
        await s.settle()
    status = s.status()
    assert status["connected"] is True and status["writable"] is False
    await s.activate("dpi")
    await s.reload()
    s._on_dpi_stage("up")
    assert writes(t) == []  # no 0x04/0x05, no poll rate, no lighting
    assert (0x04, 0x05) not in t.sent
    assert not (tmp_path / "backups" / f"{DA}.json").exists()  # backup only after a good probe
    assert "Result: FAILED" in s.diagnostics()
    assert sum("write-protected" in r.getMessage() for r in caplog.records) == 1
    await s.close()
    assert writes(t) == []


async def test_good_probe_backs_up_then_applies(tmp_path):
    t = da_transport()
    s, store, _ = make_session(tmp_path, transport=t)
    store.for_model(DA).save_profile(da_profile())
    store.save_settings(Settings(active_profiles={DA: "dpi"}))
    s.add_input(DA_PID, "mouse", QueueDev("/dev/input/event30", product=DA_PID))
    await s.settle()
    assert s.status()["writable"] is True
    backup = json.loads((tmp_path / "backups" / f"{DA}.json").read_text())
    assert backup["dpi"] == [800, 800]
    assert (0x04, 0x05) in writes(t) and (0x00, 0x05) in writes(t)
    first_write = next(i for i, r in enumerate(t.requests) if not r.cmd_id & 0x80)
    assert all(r.cmd_id & 0x80 for r in t.requests[:first_write])
    await s.close()


async def test_learning_reports_unassigned_key_and_swallows_it(tmp_path):
    learned = []
    s, store, _ = make_session(tmp_path, on_learned=learned.append)
    kbd = QueueDev("/dev/input/event31", product=DA_PID)
    s.add_input(DA_PID, "if01", kbd)
    await s.settle()
    assert not kbd.grabbed
    await s.start_learning()
    assert kbd.grabbed  # grabbed for the duration of learning
    await kbd.push(ev(E.EV_MSC, E.MSC_SCAN, 0x70068), ev(E.EV_KEY, E.KEY_F13, 1),
                   ev(E.EV_SYN, 0, 0), ev(E.EV_KEY, E.KEY_F13, 0), ev(E.EV_SYN, 0, 0))
    assert learned == [InputSignal("if01", E.EV_KEY, E.KEY_F13)]
    assert s.out.events == []  # neither press nor release reached uinput
    assert not kbd.grabbed  # previous grab state restored
    await s.start_learning()  # the same key can be learned again (nothing left swallowed)
    await kbd.push(ev(E.EV_KEY, E.KEY_F13, 1), ev(E.EV_SYN, 0, 0))
    assert len(learned) == 2 and s.out.events == []
    await s.close()


async def test_learning_ignores_assigned_buttons_and_stop_restores_grab(tmp_path):
    learned = []
    s, store, _ = make_session(tmp_path, on_learned=learned.append)
    mouse = QueueDev("/dev/input/event30", product=DA_PID)
    s.add_input(DA_PID, "mouse", mouse)
    await s.settle()
    await s.start_learning()
    await mouse.push(ev(E.EV_KEY, E.BTN_LEFT, 1), ev(E.EV_SYN, 0, 0),
                     ev(E.EV_KEY, E.BTN_LEFT, 0), ev(E.EV_SYN, 0, 0))
    assert learned == []  # BTN_LEFT is already in the map
    assert ("key", E.BTN_LEFT, 1) in s.out.events  # and still works
    await s.stop_learning()
    assert not mouse.grabbed
    await s.close()


# -- daemon: several mice --------------------------------------------------------------

class Hw:
    """One control hidraw + FakeTransport per PID."""

    def __init__(self, transports):
        self.transports = transports

    def find_control(self, pids):
        return f"/dev/hidraw-{pids[0]:04x}"

    def transport(self, path):
        return self.transports[int(path.rsplit("-", 1)[1], 16)]


def two_mouse_daemon(tmp_path, da=None):
    hw = Hw({NAGA_PID: naga_transport(), DA_PID: da or da_transport()})
    store = ConfigStore(tmp_path)
    store.for_model(NAGA).save_profile(Profile(id="game", name="Spiel",
                                               standard={ButtonId.SIDE_1: KeyAction(E.KEY_A)}))
    store.for_model(DA).save_profile(da_profile())
    store.save_settings(Settings(active_profiles={NAGA: "game", DA: "dpi"}))
    d = Daemon(store, RecOut(), transport_factory=hw.transport, find_control=hw.find_control,
               find_vendor=lambda pids: None, openrazer_loaded=lambda: False, retry_delay=0)
    return d, hw


def dpi_values(t):
    return [(r.args[1] << 8 | r.args[2]) for r in t.requests
            if (r.cmd_class, r.cmd_id) == (0x04, 0x05)]


async def test_two_mice_get_two_sessions_with_separate_profiles(tmp_path):
    d, hw = two_mouse_daemon(tmp_path)
    await d.start()
    naga = FakeDev("/dev/input/event18", product=NAGA_PID)
    da = FakeDev("/dev/input/event30", name="Razer Razer DeathAdder V2", product=DA_PID)
    assert d.on_added("mouse", naga) is True
    assert d.on_added("mouse", da) is True
    await d.settle()
    assert set(d.sessions) == {NAGA, DA}
    assert d.sessions[NAGA].profile.id == "game" and d.sessions[DA].profile.id == "dpi"
    assert dpi_values(hw.transports[DA_PID]) == [1200]
    assert 1200 not in dpi_values(hw.transports[NAGA_PID])
    assert d.sessions[NAGA].status()["connected"] and d.sessions[DA].status()["connected"]
    assert d.hw_status()["connection"] == "wired"  # D-Bus status is the Naga's
    await d.shutdown()


async def test_unplugging_deathadder_keeps_naga_grabbed(tmp_path):
    d, hw = two_mouse_daemon(tmp_path)
    await d.start()
    naga = FakeDev("/dev/input/event18", product=NAGA_PID)
    da = FakeDev("/dev/input/event30", name="Razer Razer DeathAdder V2", product=DA_PID)
    d.on_added("mouse", naga)
    d.on_added("mouse", da)
    await d.settle()
    released = []
    orig = d.sessions[NAGA].mapper.release_all

    async def spy():
        released.append(1)
        await orig()
    d.sessions[NAGA].mapper.release_all = spy
    d.on_removed("/dev/input/event30")
    await d.settle()
    assert naga.grabbed and not naga.ungrabbed and not naga.closed
    assert released == []  # the Naga's held keys are not touched
    assert d.sessions[NAGA].status()["connected"] is True
    assert d.sessions[DA].status()["connected"] is False
    await d.shutdown()


async def test_unplugged_deathadder_stays_listed_but_releases_resources(tmp_path):
    d, hw = two_mouse_daemon(tmp_path)
    await d.start()
    da = QueueDev("/dev/input/event30", name="Razer Razer DeathAdder V2", product=DA_PID)
    d.on_added("mouse", da)
    await d.settle()
    await d.sessions[DA].start_learning()
    released = []
    orig = d.sessions[DA].mapper.release_all

    async def spy():
        released.append(1)
        await orig()
    d.sessions[DA].mapper.release_all = spy
    d.on_removed("/dev/input/event30")
    await d.settle()
    session = d.sessions[DA]
    assert DA in d.sessions
    devices = d.service.list_devices()
    assert [DA, session.info.name, "", False] in devices
    assert released  # held keys let go
    assert session.router.paths == set()
    assert session.status()["learning"] is False and session.router._learn is None
    assert da.closed
    # plugging it in again works
    d.on_added("mouse", FakeDev("/dev/input/event31", name="Razer Razer DeathAdder V2",
                                product=DA_PID))
    await d.settle()
    assert d.sessions[DA] is session and session.status()["connected"] is True
    await d.shutdown()


async def test_unknown_pid_creates_no_session(tmp_path):
    d, _ = two_mouse_daemon(tmp_path)
    await d.start()
    stranger = FakeDev("/dev/input/event40", name="Razer Something", product=0x9999)
    d.on_added("mouse", stranger)
    await d.settle()
    assert set(d.sessions) == {NAGA} and not stranger.grabbed and stranger.closed
    await d.shutdown()


def test_watcher_reports_every_db_mouse_but_not_unknown_pids():
    devs = [UdevDev(_props("00", devname="/dev/input/event30", pid="0084",
                           links=DA_LINK + "event-mouse")),
            UdevDev(_props("00", devname="/dev/input/event40", pid="9999",
                           links=DA_LINK + "event-mouse"))]
    added = []
    w = DeviceWatcher(lambda s, dv: added.append((s, dv.path)), lambda p: None,
                      list_devices=lambda: devs, open_device=FakeDev)
    w.scan()
    assert added == [("mouse", "/dev/input/event30")]


async def test_deathadder_with_failed_probe_gets_no_writes_from_daemon(tmp_path):
    t = bad_probe_transport()
    d, hw = two_mouse_daemon(tmp_path, da=t)
    await d.start()
    d.on_added("mouse", FakeDev("/dev/input/event30", product=DA_PID))
    await d.settle()
    await d.sessions[DA].activate("dpi")
    await d.service.reload()
    await d.settle()
    await d.shutdown()
    assert writes(t) == []


async def test_naga_with_failed_probe_only_warns(tmp_path, caplog):
    t = naga_transport()
    t.responses[(0x04, 0x85)] = bytes([0, 0xFF, 0xFF, 0xFF, 0xFF, 0, 0])
    store = ConfigStore(tmp_path)
    store.save_profile(Profile(id="p", name="p", poll_rate=500))
    store.save_settings(Settings(active_profile="p"))
    d = Daemon(store, RecOut(), transport_factory=lambda p: t,
               find_control=lambda pids: "/dev/hidraw2", find_vendor=lambda pids: None,
               openrazer_loaded=lambda: False, retry_delay=0)
    await d.start()
    with caplog.at_level(logging.WARNING):
        d.on_added("mouse", FakeDev("/dev/input/event18"))
        await d.settle()
    assert (0x00, 0x05) in writes(t)  # still written: no lock-out of the verified mouse
    assert d.sessions[NAGA].status()["writable"] is True
    assert "Probe" in caplog.text
    await d.shutdown()


# -- fix round 1 ---------------------------------------------------------------------

async def test_failed_backup_makes_experimental_mouse_read_only(tmp_path, monkeypatch):
    from razertux.backup import BackupError
    from razertux.daemon import session as sess

    def boom(mouse, path):
        raise BackupError("kaputt")
    monkeypatch.setattr(sess, "save_backup", boom)
    t = da_transport()
    s, store, _ = make_session(tmp_path, transport=t)
    store.for_model(DA).save_profile(da_profile())
    store.save_settings(Settings(active_profiles={DA: "dpi"}))
    s.add_input(DA_PID, "mouse", QueueDev("/dev/input/event30", product=DA_PID))
    await s.settle()
    assert s.status()["connected"] is True and s.status()["writable"] is False
    await s.activate("dpi")
    await s.close()
    assert writes(t) == []


async def test_no_write_back_after_replug_with_failed_probe(tmp_path):
    good, bad = da_transport(), bad_probe_transport()
    current = [good]
    store = ConfigStore(tmp_path)
    s = DeviceSession(info(DA), store.for_model(DA), RecOut(),
                      transport_factory=lambda path: current[0],
                      find_control=lambda pids: "/dev/hidraw9",
                      find_vendor=lambda pids: None, retry_delay=0)
    store.for_model(DA).save_profile(da_profile())
    store.save_settings(Settings(active_profiles={DA: "dpi"}))
    s.add_input(DA_PID, "mouse", QueueDev("/dev/input/event30", product=DA_PID))
    await s.settle()
    assert (0x04, 0x05) in writes(good)  # persistent DPI/poll rate written
    s.remove_input("/dev/input/event30")
    await s.settle()
    current[0] = bad
    s.add_input(DA_PID, "mouse", QueueDev("/dev/input/event31", product=DA_PID))
    await s.settle()
    assert s.status()["writable"] is False
    await s.close()
    assert writes(bad) == []  # no write-back to a mouse that failed the probe


async def test_power_settings_never_reach_experimental_mice(tmp_path):
    model, pid = "basilisk_ultimate", 0x0086
    t = FakeTransport.full()
    s, store, _ = make_session(tmp_path, model=model, transport=t)
    assert s.status()["verified"] is False
    store.save_settings(Settings(idle_time=600, low_battery_threshold=10))
    s.add_input(pid, "mouse", QueueDev("/dev/input/event30", product=pid))
    await s.settle()
    assert s.status()["writable"] is True
    await s.reload()
    assert (0x07, 0x03) not in t.sent and (0x07, 0x01) not in t.sent
    await s.close()


async def test_learning_takes_only_a_press(tmp_path):
    learned = []
    s, store, _ = make_session(tmp_path, on_learned=learned.append)
    kbd = QueueDev("/dev/input/event31", product=DA_PID)
    s.add_input(DA_PID, "if01", kbd)
    await s.settle()
    await s.start_learning()
    await kbd.push(ev(E.EV_KEY, E.KEY_F14, 0), ev(E.EV_KEY, E.KEY_F14, 2), ev(E.EV_SYN, 0, 0))
    assert learned == []
    await kbd.push(ev(E.EV_KEY, E.KEY_F13, 1), ev(E.EV_SYN, 0, 0))
    assert learned == [InputSignal("if01", E.EV_KEY, E.KEY_F13)]
    await s.close()


async def test_reload_picks_up_a_plate_change(tmp_path):
    from razertux.hw.button_maps import identify
    s, store, _ = make_session(tmp_path, model=NAGA)
    ms = store.for_model(NAGA)
    ds = ms.load_device_settings()
    ds.plate = 6
    ms.save_device_settings(ds)
    await s.reload()
    assert identify(s.router._map,
                    "if02", E.EV_KEY, E.KEY_7, 1) is None
    ds.plate = 12
    ms.save_device_settings(ds)
    await s.reload()
    assert identify(s.router._map,
                    "if02", E.EV_KEY, E.KEY_7, 1) == ButtonId.SIDE_7
    await s.close()


# -- scroll options -----------------------------------------------------------

BV3, BV3_PID = "basilisk_v3", 0x0099


def scroll_transport():
    t = FakeTransport.full()
    for k in ((0x02, 0x14), (0x02, 0x16), (0x02, 0x17)):
        t.responses[k] = lambda a: a
    t.responses[(0x02, 0x94)] = bytes([1, 1])
    t.responses[(0x02, 0x96)] = bytes([1, 0])
    t.responses[(0x02, 0x97)] = bytes([1, 1])
    return t


async def _scroll_session(tmp_path, scroll, transport=None):
    pid = next(iter(info(BV3).pids))
    t = transport or scroll_transport()
    s, store, _ = make_session(tmp_path, model=BV3, transport=t)
    store.for_model(BV3).save_profile(Profile(id="default", name="default", scroll=scroll))
    store.save_settings(Settings(active_profiles={BV3: "default"}))
    s.add_input(pid, "mouse", QueueDev("/dev/input/event40", product=pid))
    await s.settle()
    return s, t


async def test_scroll_options_are_sent_only_when_set(tmp_path):
    s, t = await _scroll_session(tmp_path, {"mode": 1, "smart_reel": True})
    w = writes(t)
    assert (0x02, 0x14) in w and (0x02, 0x17) in w and (0x02, 0x16) not in w
    assert {"scroll_mode", "scroll_smart_reel"} <= s._written
    assert "scroll_acceleration" not in s._written
    await s.close()


async def test_empty_scroll_dict_writes_nothing(tmp_path):
    s, t = await _scroll_session(tmp_path, {})
    assert not {(0x02, 0x14), (0x02, 0x16), (0x02, 0x17)} & set(writes(t))
    await s.close()


async def test_scroll_options_not_sent_when_read_only(tmp_path):
    t = scroll_transport()
    t.responses[(0x04, 0x85)] = bytes([0, 0xFF, 0xFF, 0xFF, 0xFF, 0, 0])  # probe fails
    s, t = await _scroll_session(tmp_path, {"mode": 1, "acceleration": True}, t)
    assert s.status()["writable"] is False
    assert not {(0x02, 0x14), (0x02, 0x16)} & set(writes(t))
    await s.close()


# -- overlapping connects (cable + dongle re-enumerating) ------------------------

async def test_overlapping_connects_leave_exactly_one_transport_reader_monitor(tmp_path,
                                                                                monkeypatch):
    from test_daemon_devices import FakeReader

    from razertux.daemon import session as session_mod

    class ClosingTransport:
        def __init__(self, path):
            self.inner, self.closed = naga_transport(), False

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def close(self):
            self.closed = True

    monitors = []

    class FakeMonitor:
        def __init__(self, *a, **kw):
            self.running = False
            monitors.append(self)

        def poll(self):
            pass

        def start(self):
            self.running = True

        async def stop(self):
            self.running = False

    monkeypatch.setattr(session_mod, "BatteryMonitor", FakeMonitor)
    transports, readers, ready = [], [], [False]

    def factory(path):
        transports.append(ClosingTransport(path))
        return transports[-1]

    def reader(path, cb):
        readers.append(FakeReader(path, cb))
        return readers[-1]

    store = ConfigStore(tmp_path)
    s = DeviceSession(info(NAGA), store.for_model(NAGA), RecOut(), transport_factory=factory,
                      find_control=lambda pids: "/dev/hidraw2" if ready[0] else None,
                      find_vendor=lambda pids: "/dev/hidraw3", hidraw_reader=reader,
                      retry_delay=0.01)
    assert s.add_input(0xA7, "mouse", FakeDev("/dev/input/event18", product=0xA7))
    await asyncio.sleep(0.015)  # first connect is waiting for hidraw
    assert s.add_input(0xA8, "mouse", FakeDev("/dev/input/event19", product=0xA8))
    await asyncio.sleep(0.03)   # both are waiting now
    ready[0] = True
    await s.settle()

    assert [t.closed for t in transports].count(False) == 1
    assert s._transport is not None and not s._transport.closed
    open_readers = [r.path for r in readers if r.started and not r.closed]
    assert sorted(open_readers) == ["/dev/hidraw2", "/dev/hidraw3"]  # tilt + vendor
    assert [m.running for m in monitors].count(True) == 1
    assert s.status()["connected"] and s._pid == 0xA8  # the newest node wins
    await s.close()


async def test_naga_tilt_from_control_hidraw_reaches_the_mapper(tmp_path):
    from test_daemon_devices import FakeReader

    readers = {}

    def reader(path, cb):
        readers[path] = FakeReader(path, cb)
        return readers[path]

    out = RecOut()
    store = ConfigStore(tmp_path)
    s = DeviceSession(info(NAGA), store.for_model(NAGA), out,
                      transport_factory=lambda p: naga_transport(),
                      find_control=lambda pids: "/dev/hidraw2",
                      find_vendor=lambda pids: "/dev/hidraw4", hidraw_reader=reader,
                      retry_delay=0)
    assert s.add_input(0xA7, "mouse", FakeDev("/dev/input/event18", product=0xA7))
    await s.settle()
    tilt = readers["/dev/hidraw2"]
    assert tilt.started
    await tilt.report([0x20, 0, 0, 0, 0, 0, 0, 0])
    await asyncio.sleep(0)  # the held tilt scrolls in a task
    await tilt.report([0] * 8)
    assert (E.REL_HWHEEL, -1) in out.rels
    await s.close()
    assert tilt.closed


async def test_naga_v3_pro_dongle_tilt_is_read_from_the_mouse_interface(tmp_path, monkeypatch):
    """00E8: control is interface 3, the tilt bits stay in the interface 0 reports (#13)."""
    import razertux.daemon.session as session_mod
    from test_daemon_devices import FakeReader

    readers, opened = {}, []

    def reader(path, cb):
        readers[path] = FakeReader(path, cb)
        return readers[path]

    def factory(path):
        opened.append(path)
        return naga_transport()

    monkeypatch.setattr(session_mod, "find_mouse_hidraw",
                        lambda pids: "/dev/hidraw2" if pids == (0xE8,) else None)
    store = ConfigStore(tmp_path)
    s = DeviceSession(info(NAGA), store.for_model(NAGA), RecOut(), transport_factory=factory,
                      find_control=lambda pids: "/dev/hidraw5",
                      find_vendor=lambda pids: "/dev/hidraw3", hidraw_reader=reader,
                      retry_delay=0)
    assert s.add_input(0xE8, "mouse", FakeDev("/dev/input/event18", product=0xE8))
    await s.settle()
    assert opened == ["/dev/hidraw5"]
    assert sorted(readers) == ["/dev/hidraw2", "/dev/hidraw3"]  # tilt + vendor
    await s.close()


async def test_node_removed_while_connect_waits_opens_nothing(tmp_path):
    ready, opened = [False], []
    store = ConfigStore(tmp_path)
    s = DeviceSession(info(DA), store.for_model(DA), RecOut(),
                      transport_factory=lambda p: opened.append(p) or da_transport(),
                      find_control=lambda pids: "/dev/hidraw9" if ready[0] else None,
                      find_vendor=lambda pids: None, retry_delay=0.01)
    assert s.add_input(DA_PID, "mouse", FakeDev("/dev/input/event30", product=DA_PID))
    await asyncio.sleep(0.015)
    s.remove_input("/dev/input/event30")
    await asyncio.sleep(0)
    ready[0] = True
    await s.settle()
    assert opened == [] and not s.status()["connected"]
    await s.close()


async def test_late_removal_of_reused_node_keeps_new_connection(tmp_path):
    """Driver rebind (OpenRazer loads razermouse on the first plug): the old node's
    removal and the new node with the same path arrive in one udev batch. The removal
    belongs to the old device only; the new mouse stays connected and routed."""
    s, store, _ = make_session(tmp_path)
    old = QueueDev("/dev/input/event30", product=DA_PID)
    s.add_input(DA_PID, "mouse", old)
    await s.settle()
    assert s.status()["connected"] is True
    new = QueueDev("/dev/input/event30", product=DA_PID)
    s.remove_input("/dev/input/event30")  # old node gone ...
    assert s.add_input(DA_PID, "mouse", new)  # ... same path, new device, no await between
    await s.settle()
    assert s.status()["connected"] is True
    assert s.owns("/dev/input/event30")
    assert s.router._devs["/dev/input/event30"][0] is new
    await s.close()


async def test_shutdown_closes_every_session_even_if_one_fails(tmp_path, caplog):
    d, hw = two_mouse_daemon(tmp_path)
    await d.start()
    assert d.on_added("mouse", FakeDev("/dev/input/event18", product=NAGA_PID))
    assert d.on_added("mouse", FakeDev("/dev/input/event30", name="Razer Razer DeathAdder V2",
                                       product=DA_PID))
    await d.settle()
    first, second = list(d.sessions.values())
    closed, out_closed = [], []

    async def boom():
        raise RuntimeError("kaputt")
    first.close = boom
    orig = second.close

    async def ok():
        closed.append(second.model)
        await orig()
    second.close = ok
    orig_out = d.out.close
    d.out.close = lambda: (out_closed.append(True), orig_out())
    with caplog.at_level(logging.ERROR):
        await d.shutdown()
    assert closed == [second.model] and out_closed == [True]
    assert "kaputt" in caplog.text


# -- pause (device recorder) ------------------------------------------------------------

async def test_pause_releases_grab_and_resume_restores_it(tmp_path):
    s, store, _ = make_session(tmp_path, model=NAGA, transport=naga_transport())
    kbd = QueueDev("/dev/input/event40", product=NAGA_PID)
    s.add_input(NAGA_PID, "mouse", kbd)
    await s.settle()
    assert kbd.grabbed  # the Naga is always grabbed
    await s.pause()
    await s.pause()  # idempotent
    assert not kbd.grabbed and s.status()["paused"] is True
    await s.resume()
    await s.resume()  # idempotent
    assert kbd.grabbed and s.status()["paused"] is False
    assert kbd.grab_calls == ["grab", "ungrab", "grab"]
    await s.close()


async def test_pause_stops_learning_and_profile_switch_stays_released(tmp_path):
    s, store, _ = make_session(tmp_path, model=NAGA, transport=naga_transport())
    store.for_model(NAGA).save_profile(remap_profile("remap"))
    dev = QueueDev("/dev/input/event40", product=NAGA_PID)
    s.add_input(NAGA_PID, "mouse", dev)
    await s.settle()
    await s.start_learning()
    await s.pause()
    assert not dev.grabbed and s.status()["learning"] is False
    await s.activate("remap")
    await s.reload()
    assert not dev.grabbed  # no re-grab while paused
    await s.resume()
    assert dev.grabbed
    await s.close()


async def test_node_added_while_paused_is_not_grabbed(tmp_path):
    s, store, _ = make_session(tmp_path, model=NAGA, transport=naga_transport())
    await s.pause()
    dev = QueueDev("/dev/input/event41", product=NAGA_PID)
    s.add_input(NAGA_PID, "mouse", dev)
    await s.settle()
    assert not dev.grabbed
    await s.resume()
    assert dev.grabbed
    await s.close()


async def test_pause_resume_race_ends_consistent(tmp_path):
    s, store, _ = make_session(tmp_path, model=NAGA, transport=naga_transport())
    dev = QueueDev("/dev/input/event42", product=NAGA_PID)
    s.add_input(NAGA_PID, "mouse", dev)
    await s.settle()
    await asyncio.gather(s.pause(), s.resume(), s.pause(), s.resume())
    assert dev.grabbed and s.router.grabbed
    await asyncio.gather(s.resume(), s.pause())
    assert not dev.grabbed and not s.router.grabbed
    await s.close()


async def test_resume_keeps_the_pause_when_the_grab_fails(tmp_path):
    s, store, _ = make_session(tmp_path, model=NAGA, transport=naga_transport())
    dev = QueueDev("/dev/input/event43", product=NAGA_PID)
    s.add_input(NAGA_PID, "mouse", dev)
    await s.settle()
    await s.pause()
    real = s.router.set_grab

    async def broken(want):
        raise OSError("device busy")
    s.router.set_grab = broken
    try:
        await s.resume()
    except OSError:
        pass
    else:
        raise AssertionError("the grab failure must reach the caller (it retries)")
    assert s.paused is True and s.status()["paused"] is True
    s.router.set_grab = real
    await s.resume()  # the retry really resumes
    assert s.paused is False and dev.grabbed
    await s.close()


async def test_pause_suspends_control_channel_writes_until_resume(tmp_path):
    t = da_transport()
    s, store, _ = make_session(tmp_path, transport=t)
    store.for_model(DA).save_profile(da_profile())
    s.add_input(DA_PID, "mouse", QueueDev("/dev/input/event30", product=DA_PID))
    await s.settle()
    await s.pause()
    before = len(t.requests)
    await s.activate("dpi")  # profile switch while the recorder reads the device
    await s.reload()
    s._on_dpi_stage("up")
    assert t.requests[before:] == []  # nothing on the shared control node while paused
    await s.resume()
    assert any(not r.cmd_id & 0x80 for r in t.requests[before:])  # the profile is applied now
    await s.close()


async def test_resume_without_skipped_writes_sends_nothing(tmp_path):
    t = da_transport()
    s, store, _ = make_session(tmp_path, transport=t)
    s.add_input(DA_PID, "mouse", QueueDev("/dev/input/event30", product=DA_PID))
    await s.settle()
    before = len(t.requests)
    await s.pause()
    await s.resume()
    assert t.requests[before:] == []
    await s.close()


# -- mouse not answering yet (issue #4: cold boot, receiver not linked) ------------

async def test_pause_puts_the_naga_in_normal_mode_and_resume_back(tmp_path):
    """In driver mode the top buttons and the tilt send no input events, so the device
    recorder would miss them (#13)."""
    t = naga_transport()
    store = ConfigStore(tmp_path)
    s = DeviceSession(info(NAGA), store.for_model(NAGA), RecOut(), transport_factory=lambda p: t,
                      find_control=lambda pids: "/dev/hidraw9",
                      find_vendor=lambda pids: None, retry_delay=0)

    def modes():
        return [q.args[0] for q in t.requests if (q.cmd_class, q.cmd_id) == (0x00, 0x04)]

    assert s.add_input(0xA7, "mouse", FakeDev("/dev/input/event18", product=0xA7))
    await s.settle()
    assert modes() == [3]
    await s.pause()
    await s.pause()
    assert modes() == [3, 0]
    await s.resume()
    await s.resume()
    assert modes() == [3, 0, 3]
    await s.close()


async def test_dpi_status_follows_a_profile_switch_without_a_mouse_report(tmp_path):
    """The Naga V3 Pro sends no 05 02 report after a DPI set by software (#13)."""
    t = naga_transport()
    now = [bytes([0, 0x03, 0x20, 0x03, 0x20, 0, 0])]
    t.responses[(0x04, 0x05)] = lambda a: now.__setitem__(0, bytes(a[:7])) or a
    t.responses[(0x04, 0x85)] = lambda a: now[0]
    s, store, _ = make_session(tmp_path, model=NAGA, transport=t)
    store.for_model(NAGA).save_profile(Profile(id="fast", name="fast", dpi_stages=[(3200, 3200)]))
    s.add_input(NAGA_PID, "mouse", QueueDev("/dev/input/event40", product=NAGA_PID))
    await s.settle()
    assert s.status()["dpi"] == 800
    await s.activate("fast")
    assert s.status()["dpi"] == 3200
    await s.close()


async def test_unknown_vendor_reports_are_logged_once_and_typed_keys_never(tmp_path, caplog):
    s, _store, _ = make_session(tmp_path, model=NAGA, transport=naga_transport())
    with caplog.at_level("INFO", logger="razertux.daemon"):
        for rep in ("04 5a 00", "04 5a 00", "04 00", "04 52", "05 31 01", "05 02 03 20 03 20",
                    "08 11 22", "01 00 1e 00", "01 02 1e 00"):
            await s._vendor_report(bytes.fromhex(rep))
    lines = [r.getMessage() for r in caplog.records if "Unknown report" in r.getMessage()]
    assert lines == ["Unknown report from the mouse: 04 5a 00", "Unknown report from the mouse: 08 11 22"]
    await s.close()


async def test_refused_scroll_stage_is_logged(tmp_path, caplog):
    import pytest

    from razertux.razer.transport import RazerError

    t = naga_transport()
    t.responses.pop((0x15, 0x00), None)  # the mouse does not know the command
    s, _store, _ = make_session(tmp_path, model=NAGA, transport=t)
    s.add_input(NAGA_PID, "mouse", QueueDev("/dev/input/event40", product=NAGA_PID))
    await s.settle()
    with pytest.raises(RazerError):
        s.set_scroll_stage(2)
    assert "Scroll wheel stage 2 not set" in caplog.text
    await s.close()


def _refusing_stage_transport(active, refused, status):
    """A V2 Pro on stage `active` that answers the stages in `refused` with `status`."""
    from razertux.razer.report import RazerResponse
    from razertux.razer.transport import RazerError

    t = naga_transport()
    state = {"stage": active, "tried": []}

    def set_stage(a):
        state["tried"].append(a[1])
        if a[1] in refused:
            raise RazerError(f"command 0x15/0x00 failed with status {status:#04x}",
                             response=RazerResponse(status, 0x15, 0x00, 2, bytes(a)))
        state["stage"] = a[1]
        return a

    t.responses[(0x15, 0x80)] = lambda a: bytes([1, state["stage"]])
    t.responses[(0x15, 0x00)] = set_stage
    return t, state


async def test_scroll_stage_cycle_skips_a_stage_the_mouse_refuses(tmp_path, caplog):
    """A V2 Pro that refuses "Custom" (6) must not stay on stage 5 for good (#15)."""
    t, state = _refusing_stage_transport(5, {6}, 0x03)
    s, _store, _ = make_session(tmp_path, model=NAGA, transport=t)
    s.add_input(NAGA_PID, "mouse", QueueDev("/dev/input/event40", product=NAGA_PID))
    await s.settle()
    s._on_scroll_stage("up")  # clamps: nothing above the refused stage
    assert state["stage"] == 5
    s._on_scroll_stage("cycle")
    assert state["stage"] == 1
    assert s.status()["scroll_stage"] == 1
    assert "Scroll wheel stage 6 not set" in caplog.text
    await s.close()


async def test_scroll_stage_cycle_gives_up_when_the_mouse_does_not_answer(tmp_path):
    """Only a refusal skips a stage; a sleeping mouse is not asked six times."""
    t, state = _refusing_stage_transport(2, {1, 2, 3, 4, 5, 6}, 0x04)
    s, _store, _ = make_session(tmp_path, model=NAGA, transport=t)
    s.add_input(NAGA_PID, "mouse", QueueDev("/dev/input/event40", product=NAGA_PID))
    await s.settle()
    s._on_scroll_stage("cycle")
    assert state["tried"] == [3]
    await s.close()


def _five_stage_transport(active, accepts_list=True):
    """The V2 Pro of #15: its stage list lacks "Custom", so 0x15/0x00 refuses stage 6 until
    the list is written (0x15/0x07: store, active stage, count, one preset per stage)."""
    from razertux.razer.report import RazerResponse
    from razertux.razer.transport import RazerError

    t = naga_transport()
    state = {"stage": active, "presets": [0x83, 0x81, 0x82, 0x84, 0x85]}

    def refuse(cmd_id, a):
        raise RazerError(f"command 0x15/{cmd_id:#04x} failed with status 0x03",
                         response=RazerResponse(0x03, 0x15, cmd_id, 2, bytes(a)))

    def set_stage(a):
        if a[1] > len(state["presets"]):
            refuse(0x00, a)
        state["stage"] = a[1]
        return a

    def set_list(a):
        if not accepts_list:
            refuse(0x07, a)
        state["stage"], state["presets"] = a[1], list(a[3:3 + a[2]])
        return a

    t.responses[(0x15, 0x80)] = lambda a: bytes([1, state["stage"]])
    t.responses[(0x15, 0x00)] = set_stage
    t.responses[(0x15, 0x07)] = set_list
    for cmd_id in (0x09, 0x03, 0x04):
        t.responses[(0x15, cmd_id)] = lambda a: a
    return t, state


async def _stage_session(tmp_path, t):
    s, _store, _ = make_session(tmp_path, model=NAGA, transport=t)
    s.add_input(NAGA_PID, "mouse", QueueDev("/dev/input/event40", product=NAGA_PID))
    await s.settle()
    return s


async def test_choosing_a_refused_stage_writes_the_stage_list(tmp_path):
    t, state = _five_stage_transport(3)
    s = await _stage_session(tmp_path, t)
    s.set_scroll_stage(6)
    assert state == {"stage": 6, "presets": [0x83, 0x81, 0x82, 0x84, 0x85, 0x86]}
    assert s.status()["scroll_stage"] == 6
    s._on_scroll_stage("cycle")
    s._on_scroll_stage("down")
    assert state["stage"] == 1
    await s.close()


async def test_an_accepted_stage_leaves_the_stage_list_alone(tmp_path):
    t, _state = _five_stage_transport(3)
    s = await _stage_session(tmp_path, t)
    s.set_scroll_stage(5)
    s._on_scroll_stage("cycle")  # the button skips 6, it never rewrites the list
    assert (0x15, 0x07) not in t.sent
    await s.close()


async def test_refused_stage_list_reports_the_error(tmp_path, caplog):
    import pytest

    from razertux.razer.transport import RazerError

    t, state = _five_stage_transport(3, accepts_list=False)
    s = await _stage_session(tmp_path, t)
    for write in (lambda: s.set_scroll_stage(6), lambda: s.set_custom_scroll(50, 90)):
        with pytest.raises(RazerError):
            write()
        assert (state["stage"], s.status()["scroll_stage"]) == (3, 3)
    assert "Scroll wheel stage 6 not set" in caplog.text
    await s.close()


async def test_custom_values_switch_a_mouse_that_stayed_on_its_stage(tmp_path):
    """Writing Custom does not switch every mouse to it: RazerTux showed stage 6 while the
    mouse stayed on 3 (#15)."""
    t, state = _five_stage_transport(3)
    s = await _stage_session(tmp_path, t)
    s.set_custom_scroll(50, 90)
    assert (state["stage"], s.status()["scroll_stage"]) == (6, 6)
    await s.close()


class _VirtualNaga:
    """Simulated V2 Pro firmware behind the real HidrawTransport: takes and returns the raw
    90-byte reports (checksum checked). Only the stage commands have a memory."""

    def __init__(self, presets, stage, on_list="select"):
        self.presets, self.stage, self.on_list = list(presets), stage, on_list
        self.base = naga_transport()
        self.answer = b""

    def set_feature(self, _fd, buf):
        from razertux.razer.report import build_report
        from razertux.razer.transport import RazerError

        raw = bytes(buf[1:])
        assert buf[0] == 0 and raw == build_report(raw[6], raw[7], raw[8:8 + raw[5]],
                                                   size=raw[5], txn=raw[1])
        status, args = 0x02, raw[8:88]
        if raw[6] == 0x15:
            status, args = self._stages(raw[7], args)
        else:
            try:
                args = self.base.query(raw).args
            except RazerError:
                status = 0x05
        self.answer = bytes([status]) + raw[1:8] + bytes(args).ljust(80, b"\0")[:80] + bytes(2)

    def _stages(self, cmd_id, args):
        if cmd_id == 0x80:
            return 0x02, bytes([1, self.stage])
        if cmd_id == 0x00:
            if args[1] > len(self.presets):
                return 0x03, args
            self.stage = args[1]
        if cmd_id == 0x07:
            if self.on_list == "refuse":
                return 0x03, args
            if self.on_list != "ignore":
                self.presets = list(args[3:3 + args[2]])
            if self.on_list == "select":
                self.stage = args[1]
        return 0x02, args

    def get_feature(self, _fd, length):
        return (b"\0" + self.answer)[:length]


@pytest.mark.parametrize("on_list,works", [("select", True), ("store only", True),
                                           ("ignore", False), ("refuse", False)])
async def test_issue_15_replayed_on_a_virtual_naga(tmp_path, on_list, works):
    """The clicks of #15: stage 6, stage 3, stage 6, write Custom, then the top button. The
    stage shown is always the one the mouse is on, whatever it does with the stage list."""
    from razertux.razer.transport import HidrawTransport, RazerError

    fw = _VirtualNaga([0x83, 0x81, 0x82, 0x84, 0x85], 3, on_list)
    t = HidrawTransport("/dev/null")
    t._io = fw
    s = await _stage_session(tmp_path, t)

    def click(write):
        try:
            write()
            ok = True
        except RazerError:
            ok = False
        assert s.status()["scroll_stage"] == fw.stage
        return ok

    assert click(lambda: s.set_scroll_stage(6)) is works
    assert click(lambda: s.set_scroll_stage(3))
    assert click(lambda: s.set_scroll_stage(6)) is works
    assert click(lambda: s.set_scroll_stage(3))
    assert click(lambda: s.set_custom_scroll(50, 90)) is works
    assert fw.stage == (6 if works else 3)
    seen = []
    for _ in range(6):
        s._on_scroll_stage("cycle")
        assert s.status()["scroll_stage"] == fw.stage
        seen.append(fw.stage)
    assert seen == ([1, 2, 3, 4, 5, 6] if works else [4, 5, 1, 2, 3, 4])
    await s.close()


def _v3_scroll_transport(mode=0):
    t = naga_transport()
    state = {"mode": mode}
    t.responses[(0x02, 0xB0)] = lambda a: bytes([1, state["mode"]])
    t.responses[(0x02, 0x30)] = lambda a: state.update(mode=a[1]) or a
    t.responses[(0x02, 0x96)] = t.responses[(0x02, 0x97)] = bytes([1, 0])
    t.responses[(0x02, 0x16)] = t.responses[(0x02, 0x17)] = lambda a: a
    return t, state


async def test_naga_v3_pro_profile_sets_scroll_mode_not_stages(tmp_path):
    """The V3 Pro accepts the V2 Pro's stage commands but ignores them (#13)."""
    import pytest

    t, state = _v3_scroll_transport()
    s, store, _ = make_session(tmp_path, model=NAGA, transport=t)
    store.for_model(NAGA).save_profile(Profile(
        id="p", name="p", scroll={"mode": 2, "acceleration": True, "smart_reel": True}))
    s.add_input(0xE7, "mouse", QueueDev("/dev/input/event40", product=0xE7))
    await s.settle()
    await s.activate("p")
    assert state["mode"] == 2
    sizes = {(r.cmd_class, r.cmd_id): (r.size, bytes(r.args[:2])) for r in t.requests}
    assert sizes[(0x02, 0x30)] == (2, b"\x01\x02")
    assert sizes[(0x02, 0x16)] == (2, b"\x01\x01")
    assert sizes[(0x02, 0x17)] == (0x50, b"\x01\x01")
    assert {"scroll_mode", "scroll_acceleration", "scroll_smart_reel"} <= s._written
    s._on_scroll_stage("cycle")
    assert state["mode"] == 0  # wraps
    s._on_scroll_stage("down")
    assert state["mode"] == 0  # clamps
    s._on_scroll_stage("up")
    assert state["mode"] == 1
    for write in (lambda: s.set_scroll_stage(2), lambda: s.set_custom_scroll(50, 90)):
        with pytest.raises(ValueError):
            write()
    assert not [c for c in t.sent if c[0] == 0x15]
    assert s.status()["scroll_stage"] == -1
    await s.close()


async def test_naga_v2_pro_never_gets_the_v3_scroll_commands(tmp_path):
    t = naga_transport()
    s, store, _ = make_session(tmp_path, model=NAGA, transport=t)
    store.for_model(NAGA).save_profile(Profile(
        id="p", name="p", scroll={"mode": 2, "acceleration": True, "smart_reel": True}))
    s.add_input(NAGA_PID, "mouse", QueueDev("/dev/input/event40", product=NAGA_PID))
    await s.settle()
    await s.activate("p")
    assert not [c for c in t.sent if c[0] == 0x02]
    await s.close()


class SleepyTransport(FakeTransport):
    """Answers every query with status 0x04 (timeout) while `asleep`."""

    def __init__(self):
        full = FakeTransport.full()
        super().__init__(full.responses)
        self.asleep = True

    def query(self, report):
        from razertux.razer.report import STATUS_TIMEOUT, RazerResponse, parse_report
        from razertux.razer.transport import RazerError
        if self.asleep:
            req = parse_report(report)
            self.sent.append((req.cmd_class, req.cmd_id))
            self.requests.append(req)
            raise RazerError("timeout", response=RazerResponse(
                STATUS_TIMEOUT, req.cmd_class, req.cmd_id, req.size, bytes(req.size)))
        return super().query(report)


async def _wait(cond, steps=200):
    for _ in range(steps):
        if cond():
            return True
        await asyncio.sleep(0.005)
    return cond()


async def test_unreachable_mouse_is_probed_again_and_then_connected(tmp_path, caplog):
    t = SleepyTransport()
    s, store, _ = make_session(tmp_path, transport=t)
    s._reprobe_delays = (0.01,)
    store.for_model(DA).save_profile(da_profile())
    store.save_settings(Settings(active_profiles={DA: "dpi"}))
    with caplog.at_level(logging.INFO):
        s.add_input(DA_PID, "mouse", QueueDev("/dev/input/event30", product=DA_PID))
        await s.settle()
        assert s.probe_result.unreachable and s.status()["writable"] is False
        assert writes(t) == []
        assert not any("until reconnected" in r.getMessage() for r in caplog.records)
        await asyncio.sleep(0.05)  # still asleep: keeps trying, writes nothing
        assert writes(t) == [] and s._reprobe is not None
        t.asleep = False
        assert await _wait(lambda: s.probe_result.ok)
        await s.settle()
    assert s.status()["writable"] is True and s.status()["connected"] is True
    assert (tmp_path / "backups" / f"{DA}.json").exists()  # backup after the good probe
    assert (0x04, 0x05) in t.sent  # the profile's DPI is applied now
    assert any("answers now" in r.getMessage() for r in caplog.records)
    await s.close()


async def test_reprobe_stops_when_the_mouse_is_unplugged_or_closed(tmp_path):
    t = SleepyTransport()
    s, store, _ = make_session(tmp_path, transport=t)
    s._reprobe_delays = (0.01,)
    dev = QueueDev("/dev/input/event30", product=DA_PID)
    s.add_input(DA_PID, "mouse", dev)
    await s.settle()
    task = s._reprobe
    assert task is not None
    s.remove_input("/dev/input/event30")
    await s.settle()
    assert s._reprobe is None and await _wait(task.done)
    s.add_input(DA_PID, "mouse", QueueDev("/dev/input/event31", product=DA_PID))
    await s.settle()
    task = s._reprobe
    await s.close()
    assert s._reprobe is None and await _wait(task.done)


async def test_other_probe_failures_are_not_retried(tmp_path):
    s, store, _ = make_session(tmp_path, transport=bad_probe_transport())
    s.add_input(DA_PID, "mouse", QueueDev("/dev/input/event30", product=DA_PID))
    await s.settle()
    assert s.probe_result.ok is False and not s.probe_result.unreachable
    assert s._reprobe is None
    await s.close()
