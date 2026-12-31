"""Razer keyboards (untested): picture, page, device bar pill and recorder hand-over."""
import pytest

from razertux.config.model import Profile, Settings, default_profile
from razertux.config.store import ConfigStore
from razertux.gui import keyboard_view as kv
from razertux.gui.dbus_client import DaemonClient
from razertux.gui.main_window import MainWindow
from razertux.recorder.discover import FoundDevice

from fake_daemon import FakeTransport

MINI = 0x0257  # Razer Huntsman Mini (database kind "keyboard")
NAGA = 0x00A7


def found(pid, product="Razer Keyboard", bus="3-1"):
    return FoundDevice(0x1532, pid, "0200", "Razer", product, [], bus=bus)


@pytest.mark.parametrize("name,form", [
    ("Razer BlackWidow V3", "full"), ("Razer Huntsman Mini", "60"),
    ("Razer BlackWidow V3 Tenkeyless", "tkl"), ("Razer Huntsman V2 TKL", "tkl"),
    ("Razer BlackWidow V4 75%", "75"), ("Razer Blade 15 (2021)", "75")])
def test_form_factor_from_the_name(name, form):
    assert kv.form_factor(name) == form


def test_generic_layouts_have_the_usual_key_counts():
    assert len(kv.keys_for("full")) == 104
    assert len(kv.keys_for("tkl")) == 87
    assert len(kv.keys_for("60")) == 61
    for form in kv.FORM_FACTORS:  # no two keys overlap
        keys = kv.keys_for(form)
        for i, (x, y, w, h) in enumerate(keys):
            for x2, y2, w2, h2 in keys[i + 1:]:
                assert x + w <= x2 + 1e-9 or x2 + w2 <= x + 1e-9 or y + h <= y2 + 1e-9 \
                    or y2 + h2 <= y + 1e-9, (form, (x, y), (x2, y2))


def test_svg_is_laser_line_art():
    svg = kv.keyboard_svg("tkl")
    assert svg.count("<rect") == 87 + 1 and "fill=" not in svg and "@ACC@" in svg


def test_only_keyboards_are_listed():
    devs = [found(MINI), found(NAGA, "Razer Naga V2 Pro"), found(0x0FFF, "Unknown")]
    assert [d.pid for d in kv.connected_keyboards(lambda: devs)] == [MINI]


def test_page_shows_name_size_and_records(qapp):
    page = kv.KeyboardPage()
    page.set_device(found(MINI))
    assert page.title.text() == "Razer Huntsman Mini"
    assert "1532:0257" in page.details.text() and "60 %" in page.details.text()
    assert page.picture.form == "60"
    asked = []
    page.recordRequested.connect(asked.append)
    page.record_btn.click()
    assert [d.pid for d in asked] == [MINI]


@pytest.fixture
def win(qapp, tmp_path, monkeypatch):
    store = ConfigStore(tmp_path)
    store.save_profile(default_profile())
    store.save_profile(Profile(id="p2", name="Zwei"))
    store.save_settings(Settings(active_profile="p2"))
    w = MainWindow(store, DaemonClient(FakeTransport()))
    w.keyboard_timer.stop()
    yield w
    w.close()


def test_keyboard_pill_shows_the_page_and_back(win, monkeypatch):
    from razertux.gui import main_window
    devices = [found(MINI)]
    win.list_razer_devices = lambda: devices
    win.refresh_keyboards()
    pill = win.device_bar.keyboard_pills["kbd:0257:3-1"]
    pill.click()
    assert win.stack.currentWidget() is win.keyboard_page
    assert not win.save_btn.isVisibleTo(win) and win.device_bar.banner.isHidden()
    assert win.profile_combo.isHidden() and win.header.battery_label.isHidden()
    opened = []
    monkeypatch.setattr(main_window, "open_recorder",
                        lambda parent, client, device=None: opened.append(device))
    win.keyboard_page.record_btn.click()
    assert [d.pid for d in opened] == [MINI]
    win.device_bar.pills["naga_v2_pro"].click()  # the same mouse: back to its tabs
    assert win.stack.currentWidget() is win.tabs and win.save_btn.isVisibleTo(win)
    assert not win.profile_combo.isHidden()
    assert win.model == "naga_v2_pro"


def test_unplugged_keyboard_goes_back_to_the_mouse(win):
    devices = [found(MINI)]
    win.list_razer_devices = lambda: devices
    win.refresh_keyboards()
    win.device_bar.keyboard_pills["kbd:0257:3-1"].click()
    devices.clear()
    win.refresh_keyboards()
    assert win.device_bar.keyboard_pills == {}
    assert win.stack.currentWidget() is win.tabs


def test_scan_errors_are_ignored(win):
    def boom():
        raise OSError("no /sys")
    win.list_razer_devices = boom
    win.refresh_keyboards()
    assert win.device_bar.keyboard_pills == {}


def test_recorder_preselects_the_keyboard(qapp):
    from razertux.gui import recorder_wizard as rw
    devs = [found(NAGA, "Razer Naga V2 Pro", bus="1-1"), found(MINI, bus="3-1")]
    w = rw.RecorderWizard(None, list_devices=lambda: devs)
    try:
        w.preselect(found(MINI, bus="3-1"))
        assert w.pages["choose"].selected().pid == MINI
    finally:
        w.close()


def test_add_unknown_device_button_opens_the_recorder(win, monkeypatch):
    from razertux.gui import main_window
    opened = []
    monkeypatch.setattr(main_window, "open_recorder",
                        lambda parent, client, device=None: opened.append(device))
    btn = win.header.add_device_btn
    assert btn.text() == "+  Add unknown device" and btn.objectName() == "accentButton"
    btn.click()
    assert opened == [None]


HUNTSMAN = 0x0227


def _light_page(state, errors=""):
    sent = []

    def set_light(pid, rgb, level):
        sent.append((pid, rgb, level))
        return errors

    page = kv.KeyboardPage(get_light=lambda pid: state, set_light=set_light)
    return page, sent


def test_lighting_shows_state_and_sends_colour(qapp):
    from PySide6.QtGui import QColor
    page, sent = _light_page({"access": "direct", "colour": True, "brightness": True,
                              "level": 40, "rgb": [1, 2, 3], "reason": ""})
    page.set_device(found(HUNTSMAN, "Razer Huntsman"))
    lit = page.lighting
    assert not lit.controls.isHidden() and not lit.colour_btn.isHidden()
    assert lit.brightness.value() == 40 and lit.rgb == (1, 2, 3)
    assert sent == []  # loading writes nothing
    lit._pick_color = lambda cur: QColor(10, 20, 30)
    lit.colour_btn.click()
    assert sent == [(HUNTSMAN, [10, 20, 30], -1)]


def test_lighting_brightness_is_sent_once_after_the_slider_stops(qapp):
    page, sent = _light_page({"access": "openrazer", "colour": True, "brightness": True,
                              "level": 100, "rgb": [], "reason": ""})
    page.set_device(found(HUNTSMAN, "Razer Huntsman"))
    lit = page.lighting
    for v in (90, 80, 70):
        lit.brightness.setValue(v)
    assert sent == [] and lit._send_timer.isActive()
    lit._send_timer.timeout.emit()
    assert sent == [(HUNTSMAN, [], 70)]
    assert "OpenRazer" in lit.status.text()


def test_lighting_without_access_explains_why(qapp):
    page, sent = _light_page({"access": "none", "colour": True, "brightness": True,
                              "level": -1, "rgb": [], "reason": "no_access"})
    page.set_device(found(HUNTSMAN, "Razer Huntsman"))
    assert page.lighting.controls.isHidden()
    assert "No access" in page.lighting.status.text()
    page2, _ = _light_page(None)
    page2.set_device(found(HUNTSMAN, "Razer Huntsman"))
    assert "not running" in page2.lighting.status.text()


def test_lighting_error_is_shown(qapp):
    from PySide6.QtGui import QColor
    page, sent = _light_page({"access": "direct", "colour": True, "brightness": False,
                              "level": -1, "rgb": [], "reason": ""}, errors="busy")
    page.set_device(found(HUNTSMAN, "Razer Huntsman"))
    assert page.lighting.brightness.isHidden()
    page.lighting._pick_color = lambda cur: QColor(1, 1, 1)
    page.lighting.colour_btn.click()
    assert "busy" in page.lighting.status.text()


def test_daemon_client_keyboard_light_calls():
    from fake_daemon import FakeTransport as FT
    t = FT()
    client = DaemonClient(t)
    assert client.keyboard_light(HUNTSMAN)["access"] == "direct"
    assert client.set_keyboard_light(HUNTSMAN, [1, 2, 3], -1) == ""
    assert t.calls[-1] == ("SetKeyboardLight", (HUNTSMAN, [1, 2, 3], -1))
    t.up = False
    assert client.keyboard_light(HUNTSMAN) is None
    assert client.set_keyboard_light(HUNTSMAN, [], 5) != ""


def _effect_page(state):
    sent = []
    page = kv.KeyboardPage(get_light=lambda pid: state,
                           set_light=lambda pid, rgb, level: sent.append((rgb, level)) or "",
                           set_effect=lambda pid, effect, rgb: sent.append((effect, rgb)) or "")
    page.set_device(found(0x0227))
    return page.lighting, sent


def test_effects_are_offered_and_sent(qapp):
    from PySide6.QtGui import QColor
    lit, sent = _effect_page({"access": "direct", "colour": True, "brightness": True, "level": 50,
                              "rgb": [1, 2, 3], "reason": "", "effect": "breath",
                              "effects": ["none", "static", "spectrum", "breath"]})
    combo = lit.effect_combo
    assert [combo.itemData(i) for i in range(combo.count())] == ["static", "breath", "spectrum", "none"]
    assert combo.currentData() == "breath" and not lit.colour_btn.isHidden()
    lit._pick_color = lambda cur: QColor(9, 9, 9)
    lit.colour_btn.click()
    combo.setCurrentIndex(combo.findData("spectrum"))
    combo.activated.emit(combo.currentIndex())
    assert lit.colour_btn.isHidden()
    assert sent == [("breath", [9, 9, 9]), ("spectrum", [])]


def test_service_from_before_the_update_still_sets_the_colour(qapp):
    from PySide6.QtGui import QColor
    lit, sent = _effect_page({"access": "direct", "colour": True, "brightness": True, "level": 50,
                              "rgb": [], "reason": ""})
    assert lit.effect_combo.isHidden() and not lit.colour_btn.isHidden()
    lit._pick_color = lambda cur: QColor(9, 9, 9)
    lit.colour_btn.click()
    assert sent == [([9, 9, 9], -1)]
