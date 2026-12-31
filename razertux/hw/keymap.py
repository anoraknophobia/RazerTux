"""Keyboard layout of the desktop and what its keys type (libxkbcommon through ctypes).

evdev key codes are physical positions; what they type depends on the layout. The layout is
read from the env var NAGA_XKB_LAYOUT / XKB_DEFAULT_LAYOUT, KDE's kxkbrc (first entry of
LayoutList), the running desktop or the system setting (see _desktop_keymap), else "us".
No Qt here: the service uses this module too.
"""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
import unicodedata
from functools import lru_cache
from pathlib import Path

from evdev import ecodes as E

_KDE_LAYOUT, _KDE_VARIANT = "LayoutList=", "VariantList="


def system_layout() -> str:
    return system_keymap()[0]


def system_keymap() -> tuple[str, str]:
    """(layout, variant) in use, e.g. ("de", "nodeadkeys"); no variant is ""."""
    for var, variant in (("NAGA_XKB_LAYOUT", "NAGA_XKB_VARIANT"),
                         ("XKB_DEFAULT_LAYOUT", "XKB_DEFAULT_VARIANT")):
        if os.environ.get(var):
            return _first(os.environ[var]), _first(os.environ.get(variant, ""))
    try:
        lines = (Path.home() / ".config" / "kxkbrc").read_text().splitlines()
    except OSError:
        lines = []
    values = {key: _first(line.removeprefix(key)) for key in (_KDE_LAYOUT, _KDE_VARIANT)
              for line in lines if line.startswith(key)}
    if values.get(_KDE_LAYOUT):
        layout, _, variant = values[_KDE_LAYOUT].partition("(")
        return layout, variant.rstrip(")") or values.get(_KDE_VARIANT, "")
    return _desktop_keymap()


def _first(value: str) -> str:
    return value.split(",")[0].strip()


def _output(cmd: list[str]) -> str:
    """What `cmd` prints, "" if it is missing or fails."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=2,
                              env={**os.environ, "LC_ALL": "C"}).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _keymap_from(cmd: list[str], layout: str, variant: str) -> tuple[str, str]:
    """(layout, variant) the two patterns find in the output of `cmd`; ("", "") without a layout."""
    out = _output(cmd)
    found = re.search(layout, out, re.MULTILINE)
    if not found:
        return "", ""
    also = re.search(variant, out, re.MULTILINE)
    return found.group(1), (also.group(1) or "") if also else ""


@lru_cache(maxsize=1)
def _desktop_keymap() -> tuple[str, str]:
    """Keymap outside KDE, asked once per start (every key label needs it)."""
    found = ("", "")
    if os.environ.get("XDG_SESSION_TYPE") == "x11":
        # X11 only: under Wayland this asks Xwayland, which answers "us" for any layout
        found = _keymap_from(["setxkbmap", "-query"], r"^layout:\s*(\w+)", r"^variant:[ \t]*([\w-]*)")
    elif "GNOME" in os.environ.get("XDG_CURRENT_DESKTOP", "").split(":"):
        # the first xkb source: ('xkb', 'de+nodeadkeys')
        found = _keymap_from(["gsettings", "get", "org.gnome.desktop.input-sources", "sources"],
                             r"\('xkb', '(\w+)", r"\A.*?\('xkb', '\w+(?:\+([\w-]+))?'")
    if not found[0]:  # "n/a" and "(unset)" are not layouts
        found = _keymap_from(["localectl", "status"], r"^\s*X11 Layout:\s*(\w+)(?=,|\s*$)",
                             r"^\s*X11 Variant:[ \t]*([\w-]*)")
    return found if found[0] else ("us", "")


class _RuleNames(ctypes.Structure):
    _fields_ = [(n, ctypes.c_char_p) for n in ("rules", "model", "layout", "variant", "options")]


class Xkb:
    """A keymap; `text` and `symbol` answer for the modifiers held (see `held`)."""

    def __init__(self, layout: str, variant: str = ""):
        lib = ctypes.CDLL("libxkbcommon.so.0")
        lib.xkb_context_new.restype = ctypes.c_void_p
        lib.xkb_context_new.argtypes = [ctypes.c_int]
        lib.xkb_keymap_new_from_names.restype = ctypes.c_void_p
        lib.xkb_keymap_new_from_names.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RuleNames), ctypes.c_int]
        lib.xkb_state_new.restype = ctypes.c_void_p
        lib.xkb_state_new.argtypes = [ctypes.c_void_p]
        lib.xkb_state_update_key.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int]
        lib.xkb_state_key_get_utf8.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t]
        lib.xkb_state_key_get_one_sym.restype = ctypes.c_uint32
        lib.xkb_state_key_get_one_sym.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        lib.xkb_keysym_get_name.argtypes = [ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t]
        ctx = lib.xkb_context_new(0)
        names = _RuleNames(None, None, layout.encode(), variant.encode() or None, None)
        keymap = lib.xkb_keymap_new_from_names(ctx, ctypes.byref(names), 0) if ctx else None
        if not keymap:
            raise OSError(f"xkb keymap for layout {layout!r} {variant!r} cannot be loaded")
        self._lib, self._state = lib, lib.xkb_state_new(keymap)

    def hold(self, code: int, down: bool) -> None:
        self._lib.xkb_state_update_key(self._state, code + 8, int(down))

    def text(self, code: int) -> str:
        """What the key types, "" for none (dead keys, modifiers)."""
        buf = ctypes.create_string_buffer(64)
        if self._lib.xkb_state_key_get_utf8(self._state, code + 8, buf, 64) > 0:
            return buf.value.decode("utf-8", "replace")
        return ""

    def symbol(self, code: int) -> str:
        """Keysym name ("dead_acute", "KP_Home" ...), "" for none."""
        buf = ctypes.create_string_buffer(64)
        sym = self._lib.xkb_state_key_get_one_sym(self._state, code + 8)
        if sym and self._lib.xkb_keysym_get_name(sym, buf, 64) > 0:
            return buf.value.decode("ascii", "replace")
        return ""


@lru_cache(maxsize=8)
def xkb(layout: str, variant: str = "") -> Xkb | None:
    try:
        return Xkb(layout, variant)
    except (OSError, AttributeError):
        return None


# -- characters -> keys ------------------------------------------------------------

Stroke = tuple[int, ...]  # keys pressed together, modifiers first

_MODIFIERS: tuple[Stroke, ...] = ((), (E.KEY_LEFTSHIFT,), (E.KEY_RIGHTALT,),
                                  (E.KEY_LEFTSHIFT, E.KEY_RIGHTALT))
_FIXED: dict[str, Stroke] = {"\n": (E.KEY_ENTER,), "\t": (E.KEY_TAB,), " ": (E.KEY_SPACE,)}
# number pad keys depend on Num Lock: never used for typing
_KEYS = [c for c in range(E.KEY_1, E.KEY_102ND + 1)
         if c not in (E.KEY_ENTER, E.KEY_TAB, E.KEY_SPACE, E.KEY_BACKSPACE, E.KEY_KPASTERISK)
         and not E.KEY_KP7 <= c <= E.KEY_KPDOT]
# dead key -> (combining character, what dead key + space types)
_DEAD = {"dead_grave": ("\u0300", "`"), "dead_acute": ("\u0301", "\u00b4"),
         "dead_circumflex": ("\u0302", "^"), "dead_tilde": ("\u0303", "~"),
         "dead_diaeresis": ("\u0308", "\u00a8"), "dead_abovering": ("\u030a", "\u00b0"),
         "dead_caron": ("\u030c", "\u02c7"), "dead_cedilla": ("\u0327", "\u00b8")}


@lru_cache(maxsize=8)
def _char_table(layout: str, variant: str) -> tuple[dict[str, Stroke], dict[str, Stroke]]:
    """(character -> stroke, combining character -> stroke of its dead key)."""
    chars, dead = dict(_FIXED), {}
    keys = xkb(layout, variant)
    if keys is None:
        return chars, dead
    for mods in _MODIFIERS:  # fewest modifiers win
        for m in mods:
            keys.hold(m, True)
        try:
            for code in _KEYS:
                text = keys.text(code)
                if len(text) == 1 and text.isprintable():
                    chars.setdefault(text, (*mods, code))
                elif (name := keys.symbol(code)) in _DEAD:
                    dead.setdefault(_DEAD[name][0], (*mods, code))
        finally:
            for m in reversed(mods):
                keys.hold(m, False)
    return chars, dead


def strokes(char: str, layout: str, variant: str = "") -> list[Stroke] | None:
    """The key strokes that type one character, None if the layout has no way to."""
    chars, dead = _char_table(layout, variant)
    if char in chars:
        return [chars[char]]
    for mark, alone in _DEAD.values():
        if char == alone and mark in dead:
            return [dead[mark], _FIXED[" "]]
    parts = unicodedata.normalize("NFD", char)
    if len(parts) == 2 and parts[1] in dead and parts[0] in chars:
        return [dead[parts[1]], chars[parts[0]]]
    return None
