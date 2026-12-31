"""Dialog to pick what a button does."""
from __future__ import annotations

from collections.abc import Callable

from evdev import ecodes as E

from PySide6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication, Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QMenu, QPlainTextEdit, QPushButton, QSpinBox, QToolButton, QVBoxLayout, QWidget,
)

from razertux.config.model import (
    Action, ComboAction, DefaultAction, DisabledAction, DpiStageAction, ScrollStageAction,
    WHEEL_DIRECTIONS, CommandAction, HypershiftAction, KeyAction, Macro, MacroAction, TextAction,
    WheelAction,
)
from razertux.engine.typing_steps import MAX_TEXT, text_steps
from razertux.gui.keynames import (
    MODIFIER_CODES, SPECIAL_KEYS, combo_label, key_label, keycode_from_qt,
)
from razertux.gui.labels import WHEEL_BUTTONS, button_name, wheel_label
from razertux.hw.buttons import ButtonId

_TYPES = [
    ("default", QT_TRANSLATE_NOOP("ActionDialog", "Default")),
    ("disabled", QT_TRANSLATE_NOOP("ActionDialog", "Disabled")),
    ("key", QT_TRANSLATE_NOOP("ActionDialog", "Key")),
    ("combo", QT_TRANSLATE_NOOP("ActionDialog", "Key combination")),
    ("macro", QT_TRANSLATE_NOOP("ActionDialog", "Macro")),
    ("text", QT_TRANSLATE_NOOP("ActionDialog", "Type text")),
    ("command", QT_TRANSLATE_NOOP("ActionDialog", "Run a command")),
    ("wheel", QT_TRANSLATE_NOOP("ActionDialog", "Mouse wheel")),
    ("hypershift", QT_TRANSLATE_NOOP("ActionDialog", "Hypershift key")),
    ("dpi_up", QT_TRANSLATE_NOOP("ActionDialog", "Sensitivity stage up")),
    ("dpi_down", QT_TRANSLATE_NOOP("ActionDialog", "Sensitivity stage down")),
    ("dpi_cycle", QT_TRANSLATE_NOOP("ActionDialog", "Sensitivity stage cycle")),
    ("scroll_up", QT_TRANSLATE_NOOP("ActionDialog", "Scroll wheel stage up")),
    ("scroll_down", QT_TRANSLATE_NOOP("ActionDialog", "Scroll wheel stage down")),
    ("scroll_cycle", QT_TRANSLATE_NOOP("ActionDialog", "Scroll wheel stage cycle")),
]
# modifier check boxes of "Key combination": (code added when ticked, codes it stands for)
MODIFIER_BOXES = (
    (E.KEY_LEFTCTRL, frozenset({E.KEY_LEFTCTRL, E.KEY_RIGHTCTRL})),
    (E.KEY_LEFTSHIFT, frozenset({E.KEY_LEFTSHIFT, E.KEY_RIGHTSHIFT})),
    (E.KEY_LEFTALT, frozenset({E.KEY_LEFTALT, E.KEY_RIGHTALT})),
    (E.KEY_LEFTMETA, frozenset({E.KEY_LEFTMETA, E.KEY_RIGHTMETA})),
)
_MODES = [
    ("once", QT_TRANSLATE_NOOP("ActionDialog", "Play once")),
    ("repeat_n", QT_TRANSLATE_NOOP("ActionDialog", "Repeat n times")),
    ("while_held", QT_TRANSLATE_NOOP("ActionDialog", "While pressed")),
    ("toggle", QT_TRANSLATE_NOOP("ActionDialog", "Toggle (on/off)")),
]


class KeyCapture(QPushButton):
    """Button that records a key or key combination ("Click to record").

    press()/release() take evdev codes so tests can drive it without events.
    """

    changed = Signal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.combo_mode = False
        self.codes: list[int] = []
        # modifiers ticked by hand (combo mode): they stay in every new recording, so
        # Meta+1 works although the desktop grabs Meta+1 before the dialog sees it
        self.sticky_mods: list[int] = []
        self._held: set[int] = set()
        self._pressed: list[int] = []
        self._done = True
        self.setAutoDefault(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._refresh()

    def set_codes(self, codes: list[int]) -> None:
        self.codes = list(codes)
        self._refresh()

    def clear_codes(self) -> None:
        self.codes, self._held, self._pressed, self._done = [], set(), [], True
        self.sticky_mods = []
        self._refresh()

    def _with_sticky(self, mods: list[int]) -> list[int]:
        return [m for m in self.sticky_mods if m not in mods] + mods if self.combo_mode else mods

    def pick_key(self, code: int) -> None:
        """A key from the list: replaces the key, keeps the modifiers (combo mode)."""
        mods = [c for c in self.codes if c in MODIFIER_CODES] if self.combo_mode else []
        self.codes, self._held, self._pressed, self._done = mods + [code], set(), [], True
        self._refresh()

    def _refresh(self) -> None:
        if self.hasFocus() and not self._done:
            self.setText(self.tr("Press a key now …"))
        elif self.codes:
            self.setText(combo_label(self.codes))
        else:
            self.setText(self.tr("Click to record"))
        self.changed.emit()

    def press(self, code: int) -> None:
        if self._done:  # a new recording starts with the first press
            self.codes, self._held, self._pressed, self._done = [], set(), [], False
        self._held.add(code)
        self._pressed.append(code)
        if code not in MODIFIER_CODES:
            mods = [c for c in self._pressed if c in MODIFIER_CODES]
            self.codes = (self._with_sticky(mods) if self.combo_mode else []) + [code]
            self._done = True
        else:
            self.codes = self._with_sticky(list(self._pressed))
        self._refresh()

    def release(self, code: int) -> None:
        self._held.discard(code)
        if not self._held and not self._done:  # only modifiers were pressed
            if not self.combo_mode:
                self.codes = self.codes[:1]
            self._done = True
            self._refresh()

    def focusNextPrevChild(self, next_: bool) -> bool:  # Tab is recordable
        return False

    def keyPressEvent(self, e: QKeyEvent) -> None:
        if e.isAutoRepeat():
            return
        self.press(keycode_from_qt(e))
        e.accept()

    def keyReleaseEvent(self, e: QKeyEvent) -> None:
        if not e.isAutoRepeat():
            self.release(keycode_from_qt(e))
        e.accept()

    def focusInEvent(self, e) -> None:
        super().focusInEvent(e)
        self._done = True
        self.setText(self.tr("Press a key …"))

    def focusOutEvent(self, e) -> None:
        super().focusOutEvent(e)
        self._refresh()


class ActionDialog(QDialog):
    def __init__(self, parent: QWidget | None, current: Action, macros: dict[str, Macro],
                 *, button: ButtonId | None = None, layer: str = "standard",
                 on_learn: Callable[[], object] | None = None, scroll_stages: bool = False):
        """on_learn: offer "Learn button …" (an unchecked or experimental key).
        scroll_stages: offer the scroll wheel stage actions (mice with stages: Naga V2 Pro)."""
        super().__init__(parent)
        self.setWindowTitle(self.tr("Assignment: %1").replace("%1", button_name(button))
                            if button else self.tr("Assignment"))
        self._macros = macros
        allow_hypershift = layer == "standard" and button not in WHEEL_BUTTONS

        self.type_combo = QComboBox()
        for key, text in _TYPES:
            if key == "hypershift" and not allow_hypershift:
                continue
            if key.startswith("scroll_") and not (scroll_stages or isinstance(current, ScrollStageAction)):
                continue
            self.type_combo.addItem(self.tr(text), key)
        self.capture = KeyCapture()
        self.capture.changed.connect(self._update)
        self.special_btn = QToolButton()
        self.special_btn.setText(self.tr("Special keys"))
        self.special_btn.setToolTip(self.tr("Media, browser and other keys you cannot record"))
        self.special_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.special_btn)
        for group, keys in SPECIAL_KEYS:
            sub = menu.addMenu(QCoreApplication.translate("keynames", group))
            for code, _name in keys:
                sub.addAction(key_label(code)).triggered.connect(
                    lambda _=False, c=code: self.capture.pick_key(c))
        self.special_btn.setMenu(menu)
        input_row = QWidget()
        row = QHBoxLayout(input_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.capture, 1)
        row.addWidget(self.special_btn)
        self.mod_boxes: list[tuple[QCheckBox, int, frozenset[int]]] = []
        mods_row = QWidget()
        row = QHBoxLayout(mods_row)
        row.setContentsMargins(0, 0, 0, 0)
        for code, group in MODIFIER_BOXES:
            box = QCheckBox(key_label(code))
            box.toggled.connect(lambda on, c=code, g=group: self._modifier_toggled(c, g, on))
            self.mod_boxes.append((box, code, group))
            row.addWidget(box)
        row.addStretch(1)
        self.macro_combo = QComboBox()
        for mid, m in macros.items():
            self.macro_combo.addItem(m.name, mid)
        self.mode_combo = QComboBox()
        for key, text in _MODES:
            self.mode_combo.addItem(self.tr(text), key)
        self.wheel_combo = QComboBox()
        for d in WHEEL_DIRECTIONS:
            self.wheel_combo.addItem(wheel_label(d), d)
        self.text_edit = QPlainTextEdit()
        self.text_edit.setTabChangesFocus(True)
        self.text_edit.setMinimumHeight(80)
        self.text_edit.textChanged.connect(self._update)
        self.command_edit = QLineEdit()
        self.command_edit.setPlaceholderText("firefox https://example.org")
        self.command_edit.textChanged.connect(self._update)
        self.count_spin = QSpinBox()
        self.count_spin.setRange(1, 999)
        self.hint = QLabel()
        self.hint.setWordWrap(True)

        form = QFormLayout()
        form.addRow(self.tr("Action:"), self.type_combo)
        self._rows = {
            "mods": (QLabel(self.tr("Modifiers:")), mods_row),
            "capture": (QLabel(self.tr("Input:")), input_row),
            "macro": (QLabel(self.tr("Macro:")), self.macro_combo),
            "mode": (QLabel(self.tr("Mode:")), self.mode_combo),
            "count": (QLabel(self.tr("Count:")), self.count_spin),
            "wheel": (QLabel(self.tr("Direction:")), self.wheel_combo),
            "text": (QLabel(self.tr("Text:")), self.text_edit),
            "command": (QLabel(self.tr("Command:")), self.command_edit),
        }
        for label, field in self._rows.values():
            form.addRow(label, field)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                        | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Ok).setText(self.tr("Apply"))
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(self.tr("Cancel"))
        self.ok_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.learn_btn: QPushButton | None = None
        if on_learn is not None:
            self.learn_btn = self.buttons.addButton(self.tr("Learn button …"),
                                                    QDialogButtonBox.ButtonRole.ActionRole)
            self.learn_btn.setToolTip(self.tr("Show RazerTux which signal this button sends"))
            self.learn_btn.clicked.connect(lambda _=False: on_learn())
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(self.hint)
        lay.addWidget(self.buttons)

        self.type_combo.currentIndexChanged.connect(self._update)
        self.mode_combo.currentIndexChanged.connect(self._update)
        self.macro_combo.currentIndexChanged.connect(self._update)
        self._load(current)
        self._update()

    # -- test/driver helpers -------------------------------------------------
    def select_type(self, key: str) -> None:
        self.type_combo.setCurrentIndex(self.type_combo.findData(key))

    def select_macro(self, macro_id: str) -> None:
        self.macro_combo.setCurrentIndex(self.macro_combo.findData(macro_id))

    def select_wheel(self, direction: str) -> None:
        self.wheel_combo.setCurrentIndex(self.wheel_combo.findData(direction))

    def select_mode(self, mode: str) -> None:
        self.mode_combo.setCurrentIndex(self.mode_combo.findData(mode))

    def _type(self) -> str:
        return self.type_combo.currentData()

    def _load(self, a: Action) -> None:
        match a:
            case DisabledAction():
                self.select_type("disabled")
            case KeyAction(code):
                self.select_type("key")
                self.capture.set_codes([code])
            case ComboAction(codes):
                self.select_type("combo")
                self.capture.set_codes(codes)
            case MacroAction(mid, mode, count):
                self.select_type("macro")
                self.select_macro(mid)
                self.select_mode(mode)
                self.count_spin.setValue(max(count, 1))
            case HypershiftAction():
                self.select_type("hypershift")
            case WheelAction(direction):
                self.select_type("wheel")
                self.select_wheel(direction)
            case TextAction(text):
                self.select_type("text")
                self.text_edit.setPlainText(text)
            case CommandAction(command):
                self.select_type("command")
                self.command_edit.setText(command)
            case DpiStageAction(direction):
                self.select_type(f"dpi_{direction}")
            case ScrollStageAction(direction):
                self.select_type(f"scroll_{direction}")
            case _:
                self.select_type("default")

    def _update(self, *_: object) -> None:
        t = self._type()
        was_combo = self.capture.combo_mode
        self.capture.combo_mode = t == "combo"
        if was_combo != self.capture.combo_mode:
            self.capture.clear_codes()
        self._sync_modifier_boxes()
        show = {"capture": t in ("key", "combo"), "mods": t == "combo", "macro": t == "macro",
                "wheel": t == "wheel", "text": t == "text", "command": t == "command",
                "mode": t == "macro", "count": t == "macro" and self.mode_combo.currentData() == "repeat_n"}
        for name, (label, field) in self._rows.items():
            label.setVisible(show[name])
            field.setVisible(show[name])
        self.hint.setText(self._hint(t))
        self.ok_button.setEnabled(self.result_action() is not None)

    def _hint(self, t: str) -> str:
        if t == "macro" and not self._macros:
            return self.tr("No macros yet (see the “Macros” tab).")
        if t == "command":
            return self.tr("Runs like a line in a terminal, with your user's rights.")
        if t == "text":
            text = self.text_edit.toPlainText()
            if len(text) > MAX_TEXT:
                return self.tr("At most %1 characters.").replace("%1", str(MAX_TEXT))
            missing = text_steps(text)[1]
            if missing:
                return self.tr("Your keyboard layout cannot type these characters, they are left "
                               "out: %1").replace("%1", " ".join(missing))
            return self.tr("The text is saved unencrypted: no passwords.")
        return ""

    def _sync_modifier_boxes(self) -> None:
        for box, _code, group in self.mod_boxes:
            box.blockSignals(True)
            box.setChecked(any(c in group for c in self.capture.codes))
            box.blockSignals(False)

    def _modifier_toggled(self, code: int, group: frozenset[int], on: bool) -> None:
        cap = self.capture
        cap.sticky_mods = [m for m in cap.sticky_mods if m not in group] + ([code] if on else [])
        codes = [c for c in cap.codes if c not in group]
        mods = [c for c in codes if c in MODIFIER_CODES] + ([code] if on else [])
        cap.set_codes(mods + [c for c in codes if c not in MODIFIER_CODES])

    def result_action(self) -> Action | None:
        """The chosen action, or None while the input is incomplete."""
        match self._type():
            case "default":
                return DefaultAction()
            case "disabled":
                return DisabledAction()
            case "hypershift":
                return HypershiftAction()
            case "wheel":
                return WheelAction(self.wheel_combo.currentData())
            case "text":
                text = self.text_edit.toPlainText()
                return TextAction(text) if text and len(text) <= MAX_TEXT else None
            case "command":
                command = self.command_edit.text().strip()
                return CommandAction(command) if command else None
            case "dpi_up":
                return DpiStageAction("up")
            case "dpi_down":
                return DpiStageAction("down")
            case "dpi_cycle":
                return DpiStageAction("cycle")
            case "scroll_up" | "scroll_down" | "scroll_cycle":
                return ScrollStageAction(self._type().removeprefix("scroll_"))
            case "key":
                return KeyAction(self.capture.codes[0]) if self.capture.codes else None
            case "combo":
                codes = self.capture.codes
                if not codes:
                    return None
                return ComboAction(list(codes)) if len(codes) > 1 else KeyAction(codes[0])
            case "macro":
                mid = self.macro_combo.currentData()
                if mid is None:
                    return None
                mode = self.mode_combo.currentData()
                return MacroAction(mid, mode, self.count_spin.value() if mode == "repeat_n" else 1)
        return None

    @classmethod
    def pick(cls, parent: QWidget | None, current: Action, macros: dict[str, Macro],
             *, button: ButtonId | None = None, layer: str = "standard",
             on_learn: Callable[[], object] | None = None,
             scroll_stages: bool = False) -> Action | None:
        d = cls(parent, current, macros, button=button, layer=layer, on_learn=on_learn,
                scroll_stages=scroll_stages)
        return d.result_action() if d.exec() == QDialog.DialogCode.Accepted else None
