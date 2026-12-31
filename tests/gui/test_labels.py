from evdev import ecodes as E

from razertux.config.model import (
    ComboAction, DefaultAction, DisabledAction, DpiStageAction, HypershiftAction,
    KeyAction, Macro, MacroAction,
)
from razertux.gui.labels import action_label
from razertux.hw.buttons import ButtonId


def L(a, button=ButtonId.SIDE_1, macros=None):
    return action_label(a, button, macros or {}, layout="de")


def test_labels():
    assert L(KeyAction(E.KEY_A)) == "A"
    assert L(ComboAction([E.KEY_LEFTCTRL, E.KEY_LEFTSHIFT, E.KEY_M])) == "Ctrl+Shift+M"
    assert L(DefaultAction()) == "Default"
    assert L(DisabledAction()) == "Off"
    assert L(HypershiftAction()) == "Hypershift"
    assert L(DpiStageAction("up")) == "DPI up"
    assert L(DpiStageAction("down")) == "DPI down"
    assert L(DpiStageAction("cycle")) == "Sensitivity stage cycle"


def test_macro_label_and_missing():
    macros = {"m1": Macro("m1", "Burst")}
    assert L(MacroAction("m1", "once"), macros=macros) == "Macro: Burst"
    assert L(MacroAction("zz", "once"), macros=macros) == "Macro: ? (missing)"


def test_top_defaults_show_what_the_buttons_do():
    from razertux.config.model import ScrollStageAction
    assert L(DefaultAction(), ButtonId.TOP_1) == "Scroll wheel stage cycle"  # as under Synapse
    assert L(DefaultAction(), ButtonId.TOP_2) == "Sensitivity stage cycle"
    assert L(ScrollStageAction("up"), ButtonId.SIDE_1) == "Scroll wheel stage up"
    assert L(ScrollStageAction("down"), ButtonId.SIDE_1) == "Scroll wheel stage down"


def test_every_button_has_a_human_name():
    from razertux.hw.buttons import ButtonId
    from razertux.gui.labels import button_name
    for b in ButtonId:
        name = button_name(b)
        for raw in ("forward", "back", "dpi_", "learn_", "clutch", "profile", "side_", "top_", "wheel_"):
            assert raw not in name, (b, name)
    assert button_name(ButtonId.LEARN_3) == "Learned button 3"


def test_text_and_command_labels(qapp):
    from razertux.config.model import CommandAction, TextAction
    assert action_label(TextAction("Hello\nWorld"), ButtonId.SIDE_1, {}) == "Text: Hello World"
    label = action_label(CommandAction("notify-send " + "x" * 50), ButtonId.SIDE_1, {})
    assert label.startswith("Command: notify-send") and label.endswith("…") and len(label) < 36
