"""The button assignments stored in the mouse (onboard memory) as a RazerTux profile.

The firmware answers command 0x02/0x8C with ``profile button hypershift category length
data[5]``. The encoding is the one documented for the Basilisk V3 by the razerqdhid project
(MIT, github.com/geezmolycos/razerqdhid, docs/cmd_button-en.md); the side button ids of the
Naga X were read from a real mouse (firmware v1.0, 2026-12-26).

A mouse with onboard assignments no longer sends its factory keys: a side button bound to P
sends P. ``convert`` therefore also returns the signal of each button, stored like a taught
one ("Learn button"), so that RazerTux knows which button was pressed.

A button that is off in the mouse sends nothing. ``wake_keys`` picks a key for it, which the
daemon sets temporarily (never in the stored profile) while a profile uses the button.

Only the side buttons are read. The Hypershift layer is not: the mouse switches it by itself.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from evdev import ecodes as E

from razertux.config.model import (
    DPI_MAX, DPI_MIN, MAX_STAGES, POLL_RATES, Action, ComboAction, DefaultAction, DisabledAction,
    KeyAction, Profile, WheelAction,
)
from razertux.hw.button_maps import InputSignal
from razertux.hw.buttons import _SIDE_KEYS, ButtonId

# input node that carries the keys the side buttons send
KEY_SOURCE = "if02"

DISABLED, MOUSE, KEYBOARD, CONSUMER = 0x00, 0x01, 0x02, 0x0A

_MOUSE_CODES = {0x01: E.BTN_LEFT, 0x02: E.BTN_RIGHT, 0x03: E.BTN_MIDDLE,
                0x04: E.BTN_SIDE, 0x05: E.BTN_EXTRA}
_WHEEL = {0x09: "up", 0x0A: "down", 0x68: "left", 0x69: "right"}
# HID modifier bits 0-7
_MODIFIERS = (E.KEY_LEFTCTRL, E.KEY_LEFTSHIFT, E.KEY_LEFTALT, E.KEY_LEFTMETA,
              E.KEY_RIGHTCTRL, E.KEY_RIGHTSHIFT, E.KEY_RIGHTALT, E.KEY_RIGHTMETA)
# HID keyboard page -> evdev, as the kernel's hid_keyboard[] (drivers/hid/hid-input.c)
_HID_KEYS = dict(enumerate((
    30, 48, 46, 32, 18, 33, 34, 35, 23, 36, 37, 38, 50, 49, 24, 25, 16, 19, 31, 20, 22, 47, 17,
    45, 21, 44,                                        # 0x04-0x1D a-z
    2, 3, 4, 5, 6, 7, 8, 9, 10, 11,                    # 0x1E-0x27 1-0
    28, 1, 14, 15, 57, 12, 13, 26, 27, 43, 43, 39, 40, 41, 51, 52, 53, 58,  # 0x28-0x39
    59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 87, 88,    # 0x3A-0x45 F1-F12
    99, 70, 119, 110, 102, 104, 111, 107, 109, 106, 105, 108, 103,          # 0x46-0x52
    69, 98, 55, 74, 78, 96, 79, 80, 81, 75, 76, 77, 71, 72, 73, 82, 83,     # 0x53-0x63 keypad
    86, 127, 116, 117,                                 # 0x64-0x67
    183, 184, 185, 186, 187, 188, 189, 190, 191, 192, 193, 194,             # 0x68-0x73 F13-F24
), start=0x04))
_TO_HID = {code: hid for hid, code in _HID_KEYS.items()}
_FACTORY_KEYS = {button: key for key, button in _SIDE_KEYS.items()}
_SPARE_KEYS = tuple(range(E.KEY_F13, E.KEY_F24 + 1))
_CONSUMER = {0xB5: E.KEY_NEXTSONG, 0xB6: E.KEY_PREVIOUSSONG, 0xB7: E.KEY_STOPCD,
             0xCD: E.KEY_PLAYPAUSE, 0xE2: E.KEY_MUTE, 0xE9: E.KEY_VOLUMEUP, 0xEA: E.KEY_VOLUMEDOWN}


@dataclass
class Imported:
    standard: dict[ButtonId, Action] = field(default_factory=dict)
    signals: dict[ButtonId, InputSignal] = field(default_factory=dict)
    # assignments RazerTux has no action for (macro, DPI, ...): left to the mouse
    unknown: list[ButtonId] = field(default_factory=list)
    # buttons RazerTux cannot recognise when pressed, so cannot give another action
    fixed: list[ButtonId] = field(default_factory=list)


def _decode(raw: bytes) -> tuple[Action | None, InputSignal | None]:
    """(action, signal) of ``category length data...``; action None = not known."""
    if len(raw) < 2 or len(raw) < 2 + raw[1]:
        return None, None
    category, data = raw[0], raw[2:2 + raw[1]]
    if category == DISABLED:
        return DisabledAction(), None
    if category == MOUSE and len(data) == 1:
        if data[0] in _WHEEL:
            return WheelAction(_WHEEL[data[0]]), None
        code = _MOUSE_CODES.get(data[0])
        if code is None:
            return None, None
        # the main buttons keep their own signal: a side click must not take it over
        own = code in (E.BTN_LEFT, E.BTN_RIGHT, E.BTN_MIDDLE)
        return KeyAction(code), None if own else InputSignal("mouse", E.EV_KEY, code)
    if category == KEYBOARD and len(data) == 2:
        mods = [m for bit, m in enumerate(_MODIFIERS) if data[0] >> bit & 1]
        key = _HID_KEYS.get(data[1])
        if key is None and (data[1] or not mods):
            return None, None
        codes = mods + ([key] if key is not None else [])
        if len(codes) > 1:  # several keys at once: no single signal
            return ComboAction(codes), None
        return KeyAction(codes[0]), InputSignal(KEY_SOURCE, E.EV_KEY, codes[0])
    if category == CONSUMER and len(data) == 2:
        code = _CONSUMER.get(data[0] << 8 | data[1])
        return (KeyAction(code) if code else None), None
    return None, None


def convert(buttons: dict[ButtonId, bytes]) -> Imported:
    """``buttons``: raw ``category length data...`` per button."""
    out = Imported()
    decoded = {b: _decode(raw) for b, raw in buttons.items()}
    signals = [s for _a, s in decoded.values() if s is not None]
    for button, (action, signal) in decoded.items():
        if action is None:
            out.unknown.append(button)
        out.standard[button] = action or DefaultAction()
        if signal is not None and signals.count(signal) == 1:
            out.signals[button] = signal
        elif not is_off(buttons[button]):  # several keys or the same key as another button
            out.fixed.append(button)
    return out


def is_off(raw: bytes) -> bool:
    return len(raw) >= 2 and raw[0] == DISABLED


def wake_keys(stored: dict[ButtonId, bytes],
              learned: dict[ButtonId, InputSignal]) -> dict[ButtonId, tuple[int, InputSignal]]:
    """(HID key, its signal) for each button that is off: the factory key, or a spare one
    (F13-F24) when another button already sends that key."""
    used = {s.code for b, s in learned.items() if not is_off(stored.get(b, b""))}
    for raw in stored.values():
        action = _decode(raw)[0]
        used |= {action.code} if isinstance(action, KeyAction) else \
            set(action.codes) if isinstance(action, ComboAction) else set()
    out = {}
    for button, raw in stored.items():
        if is_off(raw):
            key = next((k for k in (_FACTORY_KEYS.get(button), *_SPARE_KEYS) if k and k not in used), None)
            if key is not None:
                used.add(key)
                out[button] = (_TO_HID[key], InputSignal(KEY_SOURCE, E.EV_KEY, key))
    return out


def merge_learned(learned: dict[ButtonId, InputSignal], imported: Imported) -> dict[ButtonId, InputSignal]:
    """The learned table after an import: the imported buttons' old entries are replaced and
    a signal belongs to one button only."""
    new = set(imported.signals.values())
    kept = {b: s for b, s in learned.items() if b not in imported.standard and s not in new}
    return {**kept, **imported.signals}


def fill_profile(profile: Profile, imported: Imported, dpi_stages: list, active_stage: int,
                 poll_rate: int | None) -> None:
    """Put what the mouse stores into ``profile``; implausible values are left out."""
    profile.standard.update(imported.standard)
    stages = [(int(x), int(y)) for x, y in dpi_stages]
    if (1 <= len(stages) <= MAX_STAGES and 1 <= active_stage <= len(stages)
            and all(DPI_MIN <= v <= DPI_MAX for s in stages for v in s)):
        profile.dpi_stages, profile.active_stage = stages, active_stage
    if poll_rate in POLL_RATES:
        profile.poll_rate = poll_rate
