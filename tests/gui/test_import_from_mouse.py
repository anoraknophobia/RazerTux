"""Profile menu "Import from mouse …"."""
import json

import pytest
from evdev import ecodes as E
from fake_daemon import FakeTransport

from razertux.config.model import DisabledAction, KeyAction, Settings
from razertux.config.store import ConfigStore
from razertux.gui.dbus_client import DaemonClient, DaemonError
from razertux.gui.main_window import MainWindow
from razertux.hw.buttons import ButtonId

NX, DA = "naga_x", "death_adder_v2"
ANSWER = {"buttons": {"side_3": "02020013000000", "side_11": "00000000000000",
                      "side_12": "03031234010000"},
          "dpi_stages": [[800, 800]], "active_stage": 1, "poll_rate": 1000}


@pytest.fixture
def env(qapp, tmp_path):
    store = ConfigStore(tmp_path)
    store.save_settings(Settings(last_model=NX))
    t = FakeTransport()
    t.devices = [[NX, "Razer Naga X", "wired", True], [DA, "Razer DeathAdder V2", "wired", True]]
    t.profiles[NX], t.active[NX], t.statuses[NX] = [("default", "Standard")], "default", {"connected": True}
    t.answer = lambda: [json.dumps(ANSWER)]
    old = t.call
    t.call = lambda member, sig="", args=(): (t.answer() if member == "ReadOnboard"
                                              else old(member, sig, args))
    w = MainWindow(store, DaemonClient(t))
    w.messages = []
    w._warn = lambda title, text: w.messages.append(text)
    w._ask_name = lambda title, default="": default
    yield w, store.for_model(NX), t
    w.close()


def test_import_creates_and_shows_a_profile(env):
    w, profiles, _ = env
    w.header.import_mouse_action.trigger()
    p = profiles.load_profile(w.profile.id)
    assert p.name == "From mouse" and not w.is_dirty
    assert p.standard[ButtonId.SIDE_3] == KeyAction(E.KEY_P)
    assert p.standard[ButtonId.SIDE_11] == DisabledAction()
    assert p.dpi_stages == [(800, 800)] and p.poll_rate == 1000
    assert profiles.load_device_settings().learned[ButtonId.SIDE_3].code == E.KEY_P
    assert len(w.messages) == 1 and "Button 12" in w.messages[0]
    assert "Button 11" not in w.messages[0]  # off in the mouse: the daemon switches it on


def test_cancel_and_errors_change_nothing(env):
    w, profiles, t = env
    before = [p.id for p in profiles.list_profiles()]
    w._ask_name = lambda title, default="": None
    w.import_from_mouse()
    assert w.messages == []

    def refuse():
        raise DaemonError("x.ReadFailed", "no answer")
    for answer in (refuse, lambda: ["{broken"], lambda: ['{"buttons": {"nope": ""}}']):
        t.answer = answer
        w.import_from_mouse()
    assert len(w.messages) == 3 and "no answer" in w.messages[0]
    assert [p.id for p in profiles.list_profiles()] == before
    assert profiles.load_device_settings().learned == {}


def test_offered_only_for_mice_that_can(env):
    w, *_ = env
    assert w.header.import_mouse_action.isVisible()
    w.choose_mouse(DA)
    assert not w.header.import_mouse_action.isVisible()
