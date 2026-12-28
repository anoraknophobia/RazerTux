"""Profile menu "Read from mouse …": the assignments stored in the mouse as a new profile."""
import json

import pytest
from evdev import ecodes as E
from fake_daemon import FakeTransport

from razertux.config.model import (
    DefaultAction, DeviceSettings, DisabledAction, KeyAction, Profile, Settings,
)
from razertux.config.store import ConfigStore
from razertux.gui.dbus_client import DaemonClient, DaemonError
from razertux.gui.main_window import MainWindow
from razertux.hw.button_maps import InputSignal
from razertux.hw.buttons import ButtonId as B

NX, DA = "naga_x", "death_adder_v2"
P, X = InputSignal("if02", E.EV_KEY, E.KEY_P), InputSignal("if02", E.EV_KEY, E.KEY_X)


def answer(**kw):
    p = Profile(id="", name="", dpi_stages=[(800, 800)], active_stage=1, poll_rate=500, standard={
        B.SIDE_3: KeyAction(E.KEY_P), B.SIDE_11: DisabledAction(), B.SIDE_12: DefaultAction()})
    return {"profile": p.to_dict(), "learned": DeviceSettings(learned={B.SIDE_3: P}).to_dict()["learned"],
            "unknown": [], "unrecognised": [], **kw}


@pytest.fixture
def win(qapp, tmp_path):
    store = ConfigStore(tmp_path)
    store.save_settings(Settings(last_model=NX))
    t = FakeTransport()
    t.devices = [[NX, "Razer Naga X", "wired", True], [DA, "Razer DeathAdder V2", "wired", True]]
    t.profiles[NX], t.active[NX], t.statuses[NX] = [("default", "Standard")], "default", {"connected": True}
    t.stored = lambda: answer()
    t.replies["ReadStored"] = lambda: [json.dumps(t.stored())]
    w = MainWindow(store, DaemonClient(t))
    w.fake, w.messages = t, []
    w._warn = lambda title, text: w.messages.append(text)
    w._ask_name = lambda title, default="": default
    yield w
    w.close()


def test_new_profile_and_taught_buttons(win):
    ds = win.profiles.load_device_settings()
    ds.learned = {B.LEARN_1: P, B.LEARN_2: X, B.SIDE_12: InputSignal("if02", E.EV_KEY, E.KEY_Y)}
    win.profiles.save_device_settings(ds)
    win.header.read_mouse_action.trigger()
    p = win.profiles.load_profile(win.profile.id)
    assert p.name == "From mouse" and not win.is_dirty and win.messages == []
    assert p.standard[B.SIDE_3] == KeyAction(E.KEY_P) and p.standard[B.SIDE_11] == DisabledAction()
    assert B.LEFT in p.standard  # the other buttons as in a new profile
    assert p.dpi_stages == [(800, 800)] and p.poll_rate == 500
    # stale entries go: a signal belongs to one button, a read button has its new signal
    assert win.profiles.load_device_settings().learned == {B.LEARN_2: X, B.SIDE_3: P}


def test_buttons_razertux_cannot_change_are_named(win):
    win.fake.stored = lambda: answer(unknown=["side_12"], unrecognised=["side_3"])
    win.read_from_mouse()
    assert len(win.messages) == 1
    assert "Button 12" in win.messages[0] and "Button 3" in win.messages[0]


def test_cancel_and_errors_leave_everything_as_it_was(win):
    before = [p.id for p in win.profiles.list_profiles()]
    win._ask_name = lambda title, default="": None
    win.read_from_mouse()
    assert win.messages == []

    def refuse():
        raise DaemonError("x.ReadFailed", "no answer")
    for stored in (refuse, lambda: {}, lambda: answer(learned={"nope": {}}), lambda: []):
        win.fake.stored = stored
        win.read_from_mouse()
    assert len(win.messages) == 4 and "no answer" in win.messages[0]
    win.fake.up = False
    win.read_from_mouse()
    assert len(win.messages) == 5
    assert [p.id for p in win.profiles.list_profiles()] == before
    assert win.profiles.load_device_settings().learned == {}


def test_only_for_mice_we_can_read(win):
    assert win.header.read_mouse_action.isVisible()
    win.choose_mouse(DA)
    assert not win.header.read_mouse_action.isVisible()
