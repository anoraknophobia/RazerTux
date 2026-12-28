"""Side buttons as the mouse stores them itself (onboard memory).

Command 0x02/0x8C reads a button, 0x02/0x0C sets it: ``slot button layer`` followed by seven
bytes ``kind length data``. Slot 1 is the stored profile, slot 0 what is in effect until the
mouse loses power. The encoding is documented for the Basilisk V3 by razerqdhid
(github.com/geezmolycos/razerqdhid, docs/cmd_button-en.md); the button ids of the Naga X were
read from a real mouse by @EngHell (#18), who also proposed both features built on this.

A mouse with stored assignments no longer sends its factory keys: a side button set to P sends
P. ``layout`` therefore also tells which signal each button sends now, in the form of a taught
button. Only the standard layer is read, the mouse switches its Hypershift layer by itself.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from evdev import ecodes as E

from ..config.model import (
    Action, ComboAction, DefaultAction, DisabledAction, KeyAction, WheelAction,
)
from ..hw.button_maps import InputSignal
from ..hw.buttons import _SIDE_KEYS, ButtonId

# model -> firmware ids of the buttons that can be read; only mice checked on real hardware
BUTTON_IDS: dict[str, dict[ButtonId, int]] = {
    "naga_x": {ButtonId(f"side_{n}"): 0x3F + n for n in range(1, 13)},
}
IN_EFFECT, STORED = 0, 1  # slots
BINDING_LEN = 7
_OFF, _MOUSE, _KEYBOARD, _CONSUMER = 0x00, 0x01, 0x02, 0x0A

# USB HID keyboard page from usage 0x04 on, as evdev names (the kernel's own translation)
_USAGES = [
    *"ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890",
    "ENTER", "ESC", "BACKSPACE", "TAB", "SPACE", "MINUS", "EQUAL", "LEFTBRACE", "RIGHTBRACE",
    "BACKSLASH", "BACKSLASH", "SEMICOLON", "APOSTROPHE", "GRAVE", "COMMA", "DOT", "SLASH",
    "CAPSLOCK", *(f"F{n}" for n in range(1, 13)),
    "SYSRQ", "SCROLLLOCK", "PAUSE", "INSERT", "HOME", "PAGEUP", "DELETE", "END", "PAGEDOWN",
    "RIGHT", "LEFT", "DOWN", "UP",
    "NUMLOCK", "KPSLASH", "KPASTERISK", "KPMINUS", "KPPLUS", "KPENTER",
    *(f"KP{n}" for n in range(1, 10)), "KP0", "KPDOT",
    "102ND", "COMPOSE", "POWER", "KPEQUAL", *(f"F{n}" for n in range(13, 25)),
]
_KEY_OF_USAGE = {usage: E.ecodes[f"KEY_{name}"] for usage, name in enumerate(_USAGES, start=0x04)}
_USAGE_OF_KEY = {key: usage for usage, key in reversed(_KEY_OF_USAGE.items())}
_MODIFIERS = (E.KEY_LEFTCTRL, E.KEY_LEFTSHIFT, E.KEY_LEFTALT, E.KEY_LEFTMETA,
              E.KEY_RIGHTCTRL, E.KEY_RIGHTSHIFT, E.KEY_RIGHTALT, E.KEY_RIGHTMETA)  # bits 0-7
_CLICKS = {1: E.BTN_LEFT, 2: E.BTN_RIGHT, 3: E.BTN_MIDDLE, 4: E.BTN_SIDE, 5: E.BTN_EXTRA}
_WHEEL = {0x09: "up", 0x0A: "down", 0x68: "left", 0x69: "right"}
_MEDIA = {0xB5: E.KEY_NEXTSONG, 0xB6: E.KEY_PREVIOUSSONG, 0xB7: E.KEY_STOPCD,
          0xCD: E.KEY_PLAYPAUSE, 0xE2: E.KEY_MUTE, 0xE9: E.KEY_VOLUMEUP, 0xEA: E.KEY_VOLUMEDOWN}
_FACTORY_KEY = {button: key for key, button in _SIDE_KEYS.items()}
_SPARE_KEYS = range(E.KEY_F13, E.KEY_F24 + 1)


def key_signal(code: int) -> InputSignal:
    """What the computer sees when a side button sends this key."""
    return InputSignal("if02", E.EV_KEY, code)


def encode_key(code: int | None) -> bytes:
    """Binding that sends one key; None: the button is off."""
    data = b"" if code is None else bytes([_KEYBOARD, 2, 0, _USAGE_OF_KEY[code]])
    return data.ljust(BINDING_LEN, b"\0")


def is_off(raw: bytes) -> bool:
    return len(raw) >= 2 and raw[0] == _OFF


def decode(raw: bytes) -> tuple[Action | None, InputSignal | None]:
    """(action, signal). No action: something RazerTux cannot do (firmware macro, DPI, …).
    No signal: a press cannot be told from another button, or is not one single key."""
    if len(raw) < 2 or len(raw) < 2 + raw[1]:
        return None, None
    kind, data = raw[0], raw[2:2 + raw[1]]
    if kind == _OFF:
        return DisabledAction(), None
    if kind == _MOUSE and len(data) == 1:
        if data[0] in _WHEEL:
            return WheelAction(_WHEEL[data[0]]), None
        code = _CLICKS.get(data[0])
        if code in (E.BTN_SIDE, E.BTN_EXTRA):
            return KeyAction(code), InputSignal("mouse", E.EV_KEY, code)
        return (KeyAction(code) if code else None), None  # the main buttons send these too
    if kind == _KEYBOARD and len(data) == 2:
        codes = [m for bit, m in enumerate(_MODIFIERS) if data[0] & 1 << bit]
        if data[1]:
            if data[1] not in _KEY_OF_USAGE:
                return None, None
            codes.append(_KEY_OF_USAGE[data[1]])
        if len(codes) == 1:
            return KeyAction(codes[0]), key_signal(codes[0])
        return (ComboAction(codes) if codes else None), None
    if kind == _CONSUMER and len(data) == 2:
        code = _MEDIA.get(int.from_bytes(data, "big"))
        return (KeyAction(code) if code else None), None
    return None, None


@dataclass
class Layout:
    """All read buttons in RazerTux's terms."""
    actions: dict[ButtonId, Action] = field(default_factory=dict)
    signals: dict[ButtonId, InputSignal] = field(default_factory=dict)
    unknown: list[ButtonId] = field(default_factory=list)  # no such action: left to the mouse
    unrecognised: list[ButtonId] = field(default_factory=list)  # known, but not remappable


def layout(stored: Mapping[ButtonId, bytes]) -> Layout:
    out = Layout()
    decoded = {button: decode(raw) for button, raw in stored.items()}
    sent = [signal for _action, signal in decoded.values()]
    for button, (action, signal) in decoded.items():
        out.actions[button] = action or DefaultAction()
        if action is None:
            out.unknown.append(button)
        elif signal is not None and sent.count(signal) == 1:
            out.signals[button] = signal
        elif not is_off(stored[button]):
            out.unrecognised.append(button)
    return out


def free_keys(stored: Mapping[ButtonId, bytes],
              learned: Mapping[ButtonId, InputSignal]) -> dict[ButtonId, int]:
    """A key for each button that is off: its factory key, or F13-F24 if something else on the
    mouse already sends that one."""
    off = [button for button, raw in stored.items() if is_off(raw)]
    busy = {signal.code for button, signal in learned.items() if button not in off}
    for raw in stored.values():
        action, _signal = decode(raw)
        if isinstance(action, KeyAction):
            busy.add(action.code)
        elif isinstance(action, ComboAction):
            busy.update(action.codes)
    keys = {}
    for button in off:
        key = next((k for k in (_FACTORY_KEY[button], *_SPARE_KEYS) if k not in busy), None)
        if key is not None:
            keys[button] = key
            busy.add(key)
    return keys
