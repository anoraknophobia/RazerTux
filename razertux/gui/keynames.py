"""Key codes <-> readable, layout-aware names.

evdev key codes are physical positions. The label on the keycap depends on
the keyboard layout (razertux.hw.keymap). If libxkbcommon is missing, or a code
has no xkb symbol, we fall back to the evdev name. Tests pass the layout
explicitly via the `layout` argument.
"""
from __future__ import annotations

from evdev import ecodes as E
from PySide6.QtCore import QCoreApplication, QT_TRANSLATE_NOOP
from PySide6.QtGui import QKeyEvent

from razertux.hw.keymap import Xkb, system_layout, xkb

MODIFIER_CODES = frozenset({
    E.KEY_LEFTCTRL, E.KEY_RIGHTCTRL, E.KEY_LEFTSHIFT, E.KEY_RIGHTSHIFT,
    E.KEY_LEFTALT, E.KEY_RIGHTALT, E.KEY_LEFTMETA, E.KEY_RIGHTMETA,
})

_MODIFIER_NAMES = {
    E.KEY_LEFTCTRL: QT_TRANSLATE_NOOP("keynames", "Ctrl"), E.KEY_RIGHTCTRL: QT_TRANSLATE_NOOP("keynames", "Ctrl"), E.KEY_LEFTSHIFT: QT_TRANSLATE_NOOP("keynames", "Shift"),
    E.KEY_RIGHTSHIFT: QT_TRANSLATE_NOOP("keynames", "Shift"), E.KEY_LEFTALT: QT_TRANSLATE_NOOP("keynames", "Alt"), E.KEY_RIGHTALT: QT_TRANSLATE_NOOP("keynames", "AltGr"),
    E.KEY_LEFTMETA: QT_TRANSLATE_NOOP("keynames", "Meta"), E.KEY_RIGHTMETA: QT_TRANSLATE_NOOP("keynames", "Meta"),
}
_SPECIAL_NAMES = {
    E.KEY_ENTER: QT_TRANSLATE_NOOP("keynames", "Enter"), E.KEY_ESC: QT_TRANSLATE_NOOP("keynames", "Esc"), E.KEY_BACKSPACE: QT_TRANSLATE_NOOP("keynames", "Backspace"),
    E.KEY_TAB: QT_TRANSLATE_NOOP("keynames", "Tab"), E.KEY_SPACE: QT_TRANSLATE_NOOP("keynames", "Space"), E.KEY_DELETE: QT_TRANSLATE_NOOP("keynames", "Del"),
    E.KEY_INSERT: QT_TRANSLATE_NOOP("keynames", "Ins"), E.KEY_HOME: QT_TRANSLATE_NOOP("keynames", "Home"), E.KEY_END: QT_TRANSLATE_NOOP("keynames", "End"),
    E.KEY_PAGEUP: QT_TRANSLATE_NOOP("keynames", "PgUp"), E.KEY_PAGEDOWN: QT_TRANSLATE_NOOP("keynames", "PgDn"),
    E.KEY_UP: QT_TRANSLATE_NOOP("keynames", "Up"), E.KEY_DOWN: QT_TRANSLATE_NOOP("keynames", "Down"), E.KEY_LEFT: QT_TRANSLATE_NOOP("keynames", "Left"), E.KEY_RIGHT: QT_TRANSLATE_NOOP("keynames", "Right"),
    E.KEY_CAPSLOCK: QT_TRANSLATE_NOOP("keynames", "Caps Lock"), E.KEY_SYSRQ: QT_TRANSLATE_NOOP("keynames", "Print"), E.KEY_SCROLLLOCK: QT_TRANSLATE_NOOP("keynames", "Scroll Lock"),
    E.KEY_PAUSE: QT_TRANSLATE_NOOP("keynames", "Pause"), E.KEY_NUMLOCK: QT_TRANSLATE_NOOP("keynames", "Num"), E.KEY_COMPOSE: QT_TRANSLATE_NOOP("keynames", "Menu"),
}
# keys most mice users cannot press on their keyboard (or that the desktop grabs
# before the record button sees them, like media keys and Fn combinations)
SPECIAL_KEYS = (
    (QT_TRANSLATE_NOOP("keynames", "Media"), (
        (E.KEY_PLAYPAUSE, QT_TRANSLATE_NOOP("keynames", "Play/Pause")),
        (E.KEY_NEXTSONG, QT_TRANSLATE_NOOP("keynames", "Next track")),
        (E.KEY_PREVIOUSSONG, QT_TRANSLATE_NOOP("keynames", "Previous track")),
        (E.KEY_STOPCD, QT_TRANSLATE_NOOP("keynames", "Stop")),
        (E.KEY_VOLUMEUP, QT_TRANSLATE_NOOP("keynames", "Volume up")),
        (E.KEY_VOLUMEDOWN, QT_TRANSLATE_NOOP("keynames", "Volume down")),
        (E.KEY_MUTE, QT_TRANSLATE_NOOP("keynames", "Mute")),
        (E.KEY_MICMUTE, QT_TRANSLATE_NOOP("keynames", "Microphone mute")),
    )),
    (QT_TRANSLATE_NOOP("keynames", "Browser"), (
        (E.KEY_BACK, QT_TRANSLATE_NOOP("keynames", "Back")),
        (E.KEY_FORWARD, QT_TRANSLATE_NOOP("keynames", "Forward")),
        (E.KEY_REFRESH, QT_TRANSLATE_NOOP("keynames", "Reload")),
        (E.KEY_HOMEPAGE, QT_TRANSLATE_NOOP("keynames", "Home page")),
    )),
    (QT_TRANSLATE_NOOP("keynames", "Mouse"), (
        (E.BTN_SIDE, QT_TRANSLATE_NOOP("keynames", "Mouse Button 4")),
        (E.BTN_EXTRA, QT_TRANSLATE_NOOP("keynames", "Mouse Button 5")),
    )),
    (QT_TRANSLATE_NOOP("keynames", "System"), (
        (E.KEY_SYSRQ, QT_TRANSLATE_NOOP("keynames", "Print")),
        (E.KEY_CALC, QT_TRANSLATE_NOOP("keynames", "Calculator")),
    )),
)
_SPECIAL_NAMES.update((code, name) for _, keys in SPECIAL_KEYS for code, name in keys)
_BUTTON_NAMES = {
    E.BTN_LEFT: QT_TRANSLATE_NOOP("keynames", "Left Click"), E.BTN_RIGHT: QT_TRANSLATE_NOOP("keynames", "Right Click"),
    E.BTN_MIDDLE: QT_TRANSLATE_NOOP("keynames", "Middle Click"), E.BTN_SIDE: QT_TRANSLATE_NOOP("keynames", "Mouse Button 4"),
    E.BTN_EXTRA: QT_TRANSLATE_NOOP("keynames", "Mouse Button 5"),
}


def _tr(text: str) -> str:
    return QCoreApplication.translate("keynames", text)


_DEAD_KEYS = {
    "circumflex": QT_TRANSLATE_NOOP("keynames", "Circumflex"),
    "acute": QT_TRANSLATE_NOOP("keynames", "Acute"),
    "grave": QT_TRANSLATE_NOOP("keynames", "Grave"),
    "tilde": QT_TRANSLATE_NOOP("keynames", "Tilde"),
    "diaeresis": QT_TRANSLATE_NOOP("keynames", "Diaeresis"),
    "cedilla": QT_TRANSLATE_NOOP("keynames", "Cedilla"),
    "abovering": QT_TRANSLATE_NOOP("keynames", "Ring"),
}
_KP_NAMES = {
    "End": QT_TRANSLATE_NOOP("keynames", "End"), "Home": QT_TRANSLATE_NOOP("keynames", "Home"),
    "Prior": QT_TRANSLATE_NOOP("keynames", "PgUp"), "Next": QT_TRANSLATE_NOOP("keynames", "PgDn"),
    "Insert": QT_TRANSLATE_NOOP("keynames", "Ins"), "Delete": QT_TRANSLATE_NOOP("keynames", "Del"),
    "Left": QT_TRANSLATE_NOOP("keynames", "Left"), "Right": QT_TRANSLATE_NOOP("keynames", "Right"),
    "Up": QT_TRANSLATE_NOOP("keynames", "Up"), "Down": QT_TRANSLATE_NOOP("keynames", "Down"),
    "Begin": QT_TRANSLATE_NOOP("keynames", "Center"), "Add": "+", "Subtract": "-",
    "Multiply": "*", "Divide": "/", "Decimal": ",", "Enter": "Enter",
}


def _sym_label(name: str) -> str:
    """Readable name for a keysym that has no printable text."""
    if name.startswith("dead_"):
        base = name[5:]
        return _tr(_DEAD_KEYS[base]) if base in _DEAD_KEYS else base.capitalize()
    if name.startswith("KP_"):
        base = name[3:]
        return _tr("Num") + " " + (_tr(_KP_NAMES[base]) if base in _KP_NAMES else base)
    return name


def keycode_from_qt(event: QKeyEvent) -> int:
    """evdev code of a Qt key event (XKB keycodes are evdev + 8 on X11/Wayland)."""
    return event.nativeScanCode() - 8


def _label(keys: Xkb, code: int) -> str:
    text = keys.text(code)
    if text and text.isprintable() and not text.isspace():
        up = text.upper()
        return up if len(text) == 1 and len(up) == 1 else text
    sym = keys.symbol(code)
    return _sym_label(sym) if sym else ""


def _evdev_name(code: int) -> str:
    name = E.KEY.get(code) or E.BTN.get(code)
    if isinstance(name, list):
        name = name[0]
    if not name:
        return _tr("Key %1").replace("%1", str(code))
    return name.split("_", 1)[-1].capitalize()


def key_label(code: int, layout: str | None = None) -> str:
    """Layout-correct keycap name for an evdev code (never empty)."""
    if code in _MODIFIER_NAMES:
        return _tr(_MODIFIER_NAMES[code])
    if code in _BUTTON_NAMES:
        return _tr(_BUTTON_NAMES[code])
    if code in _SPECIAL_NAMES:
        return _tr(_SPECIAL_NAMES[code])
    keys = xkb(layout or system_layout()) if 0 < code < 248 else None
    label = _label(keys, code) if keys else ""
    return label or _evdev_name(code)


def combo_label(codes: list[int], layout: str | None = None) -> str:
    return "+".join(key_label(c, layout) for c in codes)
