from evdev import ecodes as E

from razertux.config.model import (
    ComboAction, DefaultAction, DisabledAction, DpiStageAction, HypershiftAction,
    KeyAction, Macro, MacroAction,
)
from razertux.gui.action_dialog import ActionDialog
from razertux.hw.buttons import ButtonId

CTRL, SHIFT, M = E.KEY_LEFTCTRL, E.KEY_LEFTSHIFT, E.KEY_M


def dlg(qapp, current=None, macros=None, button=ButtonId.SIDE_1, layer="standard"):
    return ActionDialog(None, current or DefaultAction(), macros or {},
                        button=button, layer=layer)


def type_names(d):
    return [d.type_combo.itemText(i) for i in range(d.type_combo.count())]


def test_returns_combo_from_simulated_input(qapp):
    d = dlg(qapp)
    d.select_type("combo")
    for c in (CTRL, SHIFT, M):
        d.capture.press(c)
    for c in (M, SHIFT, CTRL):
        d.capture.release(c)
    assert d.result_action() == ComboAction([CTRL, SHIFT, M])


def test_returns_single_key(qapp):
    d = dlg(qapp)
    d.select_type("key")
    d.capture.press(E.KEY_A)
    d.capture.release(E.KEY_A)
    assert d.result_action() == KeyAction(E.KEY_A)


def test_modifier_alone_is_a_key(qapp):
    d = dlg(qapp)
    d.select_type("key")
    d.capture.press(SHIFT)
    d.capture.release(SHIFT)
    assert d.result_action() == KeyAction(SHIFT)


def test_rerecord_replaces_previous(qapp):
    d = dlg(qapp)
    d.select_type("combo")
    d.capture.press(E.KEY_A)
    d.capture.release(E.KEY_A)
    d.capture.press(CTRL)
    d.capture.press(M)
    assert d.result_action() == ComboAction([CTRL, M])


def test_simple_types(qapp):
    d = dlg(qapp)
    for t, expected in [("default", DefaultAction()), ("disabled", DisabledAction()),
                        ("hypershift", HypershiftAction()),
                        ("dpi_up", DpiStageAction("up")), ("dpi_down", DpiStageAction("down")),
                        ("dpi_cycle", DpiStageAction("cycle"))]:
        d.select_type(t)
        assert d.result_action() == expected


def test_macro_mode_and_count(qapp):
    macros = {"m1": Macro("m1", "Burst")}
    d = dlg(qapp, macros=macros)
    d.select_type("macro")
    d.select_macro("m1")
    d.select_mode("repeat_n")
    d.count_spin.setValue(4)
    assert d.result_action() == MacroAction("m1", "repeat_n", 4)


def test_prefills_current(qapp):
    d = dlg(qapp, KeyAction(E.KEY_B))
    assert d.result_action() == KeyAction(E.KEY_B)
    d = dlg(qapp, MacroAction("m1", "toggle"), macros={"m1": Macro("m1", "X")})
    assert d.result_action() == MacroAction("m1", "toggle", 1)


def test_incomplete_input_is_not_ok(qapp):
    d = dlg(qapp)
    d.select_type("key")
    assert d.result_action() is None
    assert not d.ok_button.isEnabled()


def test_hypershift_option_rules(qapp):
    assert "Hypershift key" in type_names(dlg(qapp))
    assert "Hypershift key" not in type_names(dlg(qapp, layer="hypershift"))
    assert "Hypershift key" not in type_names(dlg(qapp, button=ButtonId.WHEEL_UP))
    assert "Hypershift key" not in type_names(dlg(qapp, button=ButtonId.WHEEL_LEFT))


def test_dpi_options_offered(qapp):
    names = type_names(dlg(qapp))
    assert "Sensitivity stage up" in names and "Sensitivity stage down" in names


def test_macro_without_macros_disabled(qapp):
    d = dlg(qapp)
    d.select_type("macro")
    assert d.result_action() is None


def test_rerecord_does_not_leak_old_modifiers(qapp):
    d = dlg(qapp)
    d.select_type("combo")
    d.capture.press(CTRL)
    d.capture.press(E.KEY_Z)
    assert d.result_action() == ComboAction([CTRL, E.KEY_Z])
    d.capture.press(M)  # new recording, no release in between
    assert d.result_action() == KeyAction(M)


def test_rerecord_modifier_alone_after_combo(qapp):
    d = dlg(qapp)
    d.select_type("combo")
    d.capture.press(CTRL)
    d.capture.press(E.KEY_Z)
    d.capture.release(E.KEY_Z)
    d.capture.release(CTRL)
    d.capture.press(SHIFT)
    d.capture.release(SHIFT)
    assert d.result_action() == KeyAction(SHIFT)


def test_cycle_action_loads(qapp):
    d = dlg(qapp, current=DpiStageAction("cycle"))
    assert d.type_combo.currentData() == "dpi_cycle"
    assert d.result_action() == DpiStageAction("cycle")


META = E.KEY_LEFTMETA


def box(d, code):
    return next(b for b, c, _ in d.mod_boxes if c == code)


def test_special_key_list_sets_a_key(qapp):
    d = dlg(qapp)
    d.select_type("key")
    d.capture.pick_key(E.KEY_PLAYPAUSE)
    assert d.result_action() == KeyAction(E.KEY_PLAYPAUSE)


def test_special_key_menu_offers_media_and_browser_keys(qapp):
    d = dlg(qapp)
    texts = [a.text() for sub in d.special_btn.menu().actions() for a in sub.menu().actions()]
    for name in ("Play/Pause", "Next track", "Volume up", "Mute", "Back", "Forward", "Print"):
        assert name in texts


def test_mouse_buttons_4_and_5_can_be_picked(qapp):
    d = dlg(qapp)
    d.select_type("key")
    group = next(a.menu() for a in d.special_btn.menu().actions() if a.text() == "Mouse")
    for action, name, code in zip(group.actions(), ("Mouse Button 4", "Mouse Button 5"),
                                  (E.BTN_SIDE, E.BTN_EXTRA), strict=True):
        assert action.text() == name
        action.trigger()
        assert d.result_action() == KeyAction(code)


def test_special_key_keeps_modifiers_in_combo(qapp):
    d = dlg(qapp)
    d.select_type("combo")
    d.capture.press(CTRL)
    d.capture.release(CTRL)
    d.capture.pick_key(E.KEY_VOLUMEUP)
    assert d.result_action() == ComboAction([CTRL, E.KEY_VOLUMEUP])


def test_ticked_modifier_stays_for_the_recorded_key(qapp):
    """Meta+1: the desktop grabs it, so tick Meta and press only 1."""
    d = dlg(qapp)
    d.select_type("combo")
    box(d, META).setChecked(True)
    d.capture.press(E.KEY_1)
    d.capture.release(E.KEY_1)
    assert d.result_action() == ComboAction([META, E.KEY_1])
    d.capture.press(E.KEY_2)  # re-record keeps the ticked modifier
    assert d.result_action() == ComboAction([META, E.KEY_2])
    box(d, META).setChecked(False)
    assert d.result_action() == KeyAction(E.KEY_2)


def test_modifier_boxes_follow_recording_and_loaded_combo(qapp):
    d = dlg(qapp, ComboAction([CTRL, SHIFT, M]))
    assert box(d, CTRL).isChecked() and box(d, SHIFT).isChecked()
    assert not box(d, META).isChecked()
    box(d, SHIFT).setChecked(False)
    assert d.result_action() == ComboAction([CTRL, M])
    box(d, META).setChecked(True)
    assert d.result_action() == ComboAction([CTRL, META, M])


def test_modifier_boxes_only_in_combo_mode(qapp):
    d = dlg(qapp)
    d.show()
    d.select_type("key")
    assert not box(d, CTRL).isVisibleTo(d)
    d.select_type("combo")
    assert box(d, CTRL).isVisibleTo(d)
    d.hide()


def test_mouse_wheel_action(qapp):
    from razertux.config.model import WheelAction
    d = dlg(qapp)
    d.select_type("wheel")
    assert d.result_action() == WheelAction("up")
    d.select_wheel("down")
    assert d.result_action() == WheelAction("down")
    d = dlg(qapp, WheelAction("right"))
    assert d.result_action() == WheelAction("right")


def test_wheel_action_label(qapp):
    from razertux.config.model import WheelAction
    from razertux.gui.labels import action_label
    assert action_label(WheelAction("down"), ButtonId.SIDE_1, {}) == "Scroll Down"


def test_text_action(qapp, monkeypatch):
    from razertux.config.model import TextAction
    monkeypatch.setenv("NAGA_XKB_LAYOUT", "de")
    d = dlg(qapp)
    d.select_type("text")
    assert d.result_action() is None and not d.ok_button.isEnabled()
    d.text_edit.setPlainText("Grüße\n")
    assert d.result_action() == TextAction("Grüße\n") and d.ok_button.isEnabled()
    assert "unencrypted" in d.hint.text()
    d.text_edit.setPlainText("Ж")
    assert "Ж" in d.hint.text()
    d.text_edit.setPlainText("a" * 2001)
    assert d.result_action() is None and "2000" in d.hint.text()
    assert dlg(qapp, TextAction("hi")).result_action() == TextAction("hi")


def test_command_action(qapp):
    from razertux.config.model import CommandAction
    d = dlg(qapp)
    d.select_type("command")
    assert d.result_action() is None
    d.command_edit.setText("  firefox  ")
    assert d.result_action() == CommandAction("firefox")
    assert dlg(qapp, CommandAction("x -y")).result_action() == CommandAction("x -y")
