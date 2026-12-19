import pytest

from razertux.config.model import Settings
from razertux.gui.scroll_tab import SYNAPSE_PRESETS, ScrollTab


@pytest.fixture
def tab(qapp):
    t = ScrollTab()
    t.changes = []
    t.changed.connect(lambda: t.changes.append(1))
    return t


def test_six_stages_with_fixed_names(tab):
    from PySide6.QtWidgets import QLineEdit
    tab.load(Settings("default", scroll_stage_names={1: "Fein"}))  # old user names are ignored
    assert [r.title.text() for r in tab.rows] == [f"Stage {n}" for n in range(1, 7)]
    assert [r.name.text() for r in tab.rows] == ["Ultra-fine", "Standard", "Distinct",
                                                "Adaptive", "Smooth Scroll", "Custom"]
    assert tab.findChildren(QLineEdit) == []  # names cannot be edited
    assert tab.changes == []


def test_custom_stage_has_no_wip_marker_any_more(tab):
    tab.load(Settings("default"))
    texts = " ".join(w.text() for w in tab.findChildren(type(tab.hint)))
    assert "WIP" not in texts and "experimental" not in texts
    assert tab.custom_card.isVisibleTo(tab) or tab.naga_cards.isHidden()


def test_click_on_a_stage_requests_it(tab, qapp):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest
    tab.load(Settings("default"))
    asked = []
    tab.stageRequested.connect(asked.append)
    tab.show()
    for slot in (3, 1, 6):
        QTest.mouseClick(tab.rows[slot - 1], Qt.MouseButton.LeftButton, pos=QPoint(10, 10))
    assert asked == [3, 1, 6]  # "Custom" too: the mouse uses its stored values
    assert all(r.selectable for r in tab.rows)
    tab.hide()


def test_active_stage_highlight_and_big_name(tab):
    tab.load(Settings("default", scroll_stage_names={2: "Fein"}))
    tab.set_status({"scroll_stage": 6})
    assert [r.property("active") for r in tab.rows] == [False] * 5 + [True]
    assert tab.active_name.text() == "Custom"
    assert "6" in tab.active_slot.text()
    tab.set_status({"scroll_stage": 2})
    assert tab.rows[1].property("active") and not tab.rows[5].property("active")
    assert tab.active_name.text() == "Standard"
    assert tab.tension_value.text() == "60" and tab.steps_value.text() == "24"


def test_unknown_stage(tab):
    tab.load(Settings("default"))
    for status in ({"scroll_stage": -1}, {}, {"scroll_stage": 9}):
        tab.set_status(status)
        assert tab.active_name.text() == "unknown"
        assert not any(r.property("active") for r in tab.rows)


def test_hint_and_reference(tab):
    names = tab.findChildren(type(tab.hint))
    texts = " ".join(w.text() for w in names)
    assert "rename" not in texts and "Click a stage" in texts
    assert "front top button" in tab.hint.text() and "Razer Synapse" in tab.hint.text()
    assert [p[0] for p in SYNAPSE_PRESETS] == ["Ultra-fine", "Standard", "Distinct",
                                                "Adaptive", "Smooth Scroll", "Custom"]
    t = tab.reference
    assert t.rowCount() == 6 and t.columnCount() == 3
    assert [t.item(0, c).text() for c in range(3)] == ["Ultra-fine", "65", "96"]
    assert [t.item(4, c).text() for c in range(3)] == ["Smooth Scroll", "0", "32"]
    assert t.editTriggers() == t.EditTrigger.NoEditTriggers


def _info(model):
    from razertux.devices.db import load_devices
    return load_devices()[model]


def test_basilisk_shows_scroll_options_but_no_naga_cards(tab):
    tab.set_device(_info("basilisk_v3"))
    assert not tab.options_card.isHidden() and tab.naga_cards.isHidden()
    assert tab.mode_buttons[2].isHidden()  # precision: Naga V3 Pro only


def test_naga_keeps_its_cards_without_options(tab):
    tab.set_device(_info("naga_v2_pro"))
    assert tab.options_card.isHidden() and not tab.naga_cards.isHidden()


def test_naga_v3_pro_has_three_modes_instead_of_stages(tab, monkeypatch):
    from razertux.config.model import Profile
    monkeypatch.setattr("razertux.gui.scroll_tab._naga_v3_pro_connected", lambda: True)
    tab.set_device(_info("naga_v2_pro"))
    assert tab.naga_cards.isHidden() and not tab.options_card.isHidden()
    for w in (tab.mode_buttons[2], tab.mode_row, tab.accel_row, tab.reel_row):
        assert not w.isHidden()
    p = Profile(id="p", name="P")
    tab.load_profile(p)
    tab.mode_buttons[2].click()
    assert p.scroll == {"mode": 2}
    monkeypatch.setattr("razertux.gui.scroll_tab._naga_v3_pro_connected", lambda: False)
    tab.set_status({"scroll_stage": 2})  # a V2 Pro was plugged in instead
    assert tab.options_card.isHidden() and not tab.naga_cards.isHidden()


def test_options_follow_the_device_features(tab):
    from dataclasses import replace
    info = _info("basilisk_v3")
    tab.set_device(replace(info, features=info.features - {"scroll_smart_reel", "scroll_acceleration"}))
    assert not tab.mode_row.isHidden()
    assert tab.accel_row.isHidden() and tab.reel_row.isHidden()


def test_profile_options_roundtrip(tab):
    from razertux.config.model import Profile
    tab.set_device(_info("basilisk_v3"))
    p = Profile(id="p", name="P")
    tab.load_profile(p)
    assert tab.mode_buttons[None].isChecked() and tab.changes == []
    tab.mode_buttons[1].click()
    tab.accel_buttons[False].click()
    tab.reel_buttons[True].click()
    assert p.scroll == {"mode": 1, "acceleration": False, "smart_reel": True}
    assert len(tab.changes) == 3
    tab.reel_buttons[None].click()
    assert p.scroll == {"mode": 1, "acceleration": False}
    tab.load_profile(Profile(id="q", name="Q", scroll={"mode": 0, "acceleration": True}))
    assert tab.mode_buttons[0].isChecked() and tab.accel_buttons[True].isChecked()
    assert tab.reel_buttons[None].isChecked()


def test_custom_sliders_edit_settings_and_apply_asks_for_the_write(tab):
    s = Settings("default", custom_scroll={"tension": 40, "steps": 90})
    tab.load(s)
    assert (tab.tension_slider.value(), tab.steps_slider.value()) == (40, 90)
    assert tab.changes == []  # loading is not an edit
    assert (tab.tension_slider.minimum(), tab.tension_slider.maximum()) == (0, 100)
    assert (tab.steps_slider.minimum(), tab.steps_slider.maximum()) == (8, 96)
    tab.steps_slider.setValue(24)
    assert s.custom_scroll == {"tension": 40, "steps": 24} and tab.changes == [1]
    assert tab.steps_label.text() == "24"
    tab.set_status({"scroll_stage": 6})
    assert (tab.tension_value.text(), tab.steps_value.text()) == ("40", "24")  # our values
    asked = []
    tab.customRequested.connect(lambda t, st: asked.append((t, st)))
    tab.apply_custom.click()
    assert asked == [(40, 24)]
