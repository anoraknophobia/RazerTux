"""Keyboard lighting (experimental): one effect for the whole keyboard and its brightness.

Two ways to the keyboard, chosen per call:

- OpenRazer, when its daemon runs and manages the keyboard (razer.device.lighting.*);
- directly over the hidraw node of the keyboard's mouse interface (bInterfaceProtocol 02).
  Only that node is opened, never a keyboard interface: those carry the typed keys. The udev
  rule grants the logged-in user access to exactly that node.

Writes go to the keyboard's own memory (VARSTORE, like OpenRazer), so the keyboard keeps
them without RazerTux. The last values set here are kept in ``keyboard_lights.json`` only to
show them again; the keyboard is never set from that file.
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from razertux.devices.db import by_pid_any
from razertux.openrazer.client import OpenRazerClient, OpenRazerError, OrDevice
from razertux.razer.keyboard import (
    COLOUR_EFFECTS, EFFECTS, REACTIVE_SPEED, WAVE_DIRECTION, RazerKeyboard, make_keyboard,
)
from razertux.razer.mouse import UnsupportedFeature
from razertux.razer.transport import RAZER_VID, HidrawTransport, RazerError

logger = logging.getLogger(__name__)

STATE_FILE = "keyboard_lights.json"
MOUSE_PROTOCOL = "02"  # USB HID interface protocol of a mouse interface
OR_CHROMA, OR_BRIGHTNESS = "razer.device.lighting.chroma", "razer.device.lighting.brightness"
# effect -> OpenRazer (method, D-Bus signature, arguments for a colour)
OR_EFFECTS: dict[str, tuple[str, str, Callable[[tuple[int, int, int]], tuple]]] = {
    "none": ("setNone", "", lambda rgb: ()),
    "static": ("setStatic", "yyy", lambda rgb: rgb),
    "spectrum": ("setSpectrum", "", lambda rgb: ()),
    "wave": ("setWave", "i", lambda rgb: (WAVE_DIRECTION,)),
    "breath": ("setBreathSingle", "yyy", lambda rgb: rgb),
    "reactive": ("setReactive", "yyyy", lambda rgb: (*rgb, REACTIVE_SPEED)),
}


class KeyboardLightError(Exception):
    """The keyboard is unknown, unreachable, or refused the command."""


def find_keyboard_hidraw(pid: int) -> str | None:
    """hidraw node of the mouse interface of a connected Razer keyboard with this PID."""
    import pyudev
    for dev in pyudev.Context().list_devices(subsystem="hidraw"):
        usb_if = dev.find_parent("usb", "usb_interface")
        usb_dev = dev.find_parent("usb", "usb_device")
        if usb_if is None or usb_dev is None:
            continue
        try:
            if (usb_dev.attributes.asstring("idVendor").lower() == RAZER_VID
                    and int(usb_dev.attributes.asstring("idProduct"), 16) == pid
                    and usb_if.attributes.asstring("bInterfaceProtocol") == MOUSE_PROTOCOL):
                return dev.device_node
        except (KeyError, ValueError):
            continue
    return None


def _pct(raw: int) -> int:
    return round(raw * 100 / 255)


def _raw(pct: int) -> int:
    return round(pct * 255 / 100)


class KeyboardLights:
    def __init__(self, state_dir: Path, *, openrazer: OpenRazerClient | None = None,
                 openrazer_available: Callable[[], bool] = lambda: False,
                 find_node: Callable[[int], str | None] = find_keyboard_hidraw,
                 open_transport: Callable[[str], Any] = HidrawTransport,
                 can_open: Callable[[str], bool] = lambda p: os.access(p, os.R_OK | os.W_OK)):
        self._path = Path(state_dir) / STATE_FILE
        self._openrazer = openrazer
        self._openrazer_available = openrazer_available
        self._find_node = find_node
        self._open = open_transport
        self._can_open = can_open

    # -- remembered values -----------------------------------------------------

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _remember(self, pid: int, rgb: list[int] | None, level: int | None, effect: str) -> None:
        data = self._load()
        entry = data.get(f"{pid:04x}") if isinstance(data.get(f"{pid:04x}"), dict) else {}
        if rgb is not None:
            entry["rgb"] = list(rgb)
        if effect:
            entry["effect"] = effect
        if level is not None:
            entry["level"] = level
        data[f"{pid:04x}"] = entry
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as e:
            logger.warning("keyboard lighting: cannot save %s: %s", self._path, e)

    def _remembered(self, pid: int) -> dict[str, Any]:
        entry = self._load().get(f"{pid:04x}")
        if not isinstance(entry, dict):
            return {}
        out: dict[str, Any] = {}
        rgb = entry.get("rgb")
        if isinstance(rgb, list) and len(rgb) == 3 and all(type(v) is int and 0 <= v <= 255 for v in rgb):
            out["rgb"] = rgb
        if type(entry.get("level")) is int and 0 <= entry["level"] <= 100:
            out["level"] = entry["level"]
        if entry.get("effect") in EFFECTS:
            out["effect"] = entry["effect"]
        return out

    # -- backends ----------------------------------------------------------------

    async def _remote(self, pid: int) -> OrDevice | None:
        if self._openrazer is None or not self._openrazer_available():
            return None
        try:
            devices = await self._openrazer.devices()
        except OpenRazerError as e:
            logger.info("keyboard lighting: OpenRazer not usable: %s", e)
            return None
        return next((d for d in devices if d.pid == pid), None)

    def _keyboard(self, pid: int, transport: Any) -> RazerKeyboard:
        info = by_pid_any(pid)
        if info is None or info.kind != "keyboard":
            raise KeyboardLightError(f"not a known keyboard: {pid:04x}")
        return make_keyboard(info, transport, pid=pid)

    async def get(self, pid: int) -> dict[str, Any]:
        """{"access": "openrazer" | "direct" | "none", "colour": bool, "brightness": bool,
        "level": 0-100 or -1, "rgb": [r, g, b] or [], "reason": "" | "not_found" |
        "no_access" | "unsupported", "effects": names that can be set, "effect": the last one
        set here or ""}."""
        self._keyboard(pid, None)  # only keyboards, whoever manages them
        mem = self._remembered(pid)
        out: dict[str, Any] = {"access": "none", "colour": False, "brightness": False,
                               "level": mem.get("level", -1), "rgb": mem.get("rgb", []),
                               "reason": "", "effects": [], "effect": mem.get("effect", "")}
        remote = await self._remote(pid)
        if remote is not None:
            out.update(access="openrazer", colour=remote.has(OR_CHROMA, "setStatic"),
                       effects=[e for e, (member, _sig, _args) in OR_EFFECTS.items()
                                if remote.has(OR_CHROMA, member)],
                       brightness=remote.has(OR_BRIGHTNESS, "setBrightness"))
            if remote.has(OR_BRIGHTNESS, "getBrightness"):
                try:
                    level, = await self._openrazer.bus.call(remote.path, OR_BRIGHTNESS, "getBrightness")
                    out["level"] = int(round(float(level)))
                except (OpenRazerError, TypeError, ValueError) as e:
                    logger.info("keyboard lighting: OpenRazer brightness unreadable: %s", e)
        else:
            kbd = self._keyboard(pid, None)
            out.update(colour=kbd.can_colour, brightness=kbd.can_brightness, effects=list(kbd.effects))
            node = self._find_node(pid)
            if node is None:
                out["reason"] = "not_found"
            elif not self._can_open(node):
                out["reason"] = "no_access"
            else:
                out["access"] = "direct"
                if kbd.can_read_brightness:
                    try:
                        with self._open(node) as t:
                            out["level"] = _pct(self._keyboard(pid, t).brightness())
                    except (OSError, RazerError) as e:
                        logger.info("keyboard lighting: brightness unreadable on %s: %s", node, e)
        if not (out["colour"] or out["brightness"]):
            out["reason"] = out["reason"] or "unsupported"
        return out

    async def set(self, pid: int, rgb: list[int] | None, level: int | None,
                  effect: str | None = None) -> None:
        """Effect with its colour and brightness 0-100, each None: keep. A colour alone is the
        static effect."""
        if effect is None and rgb is not None:
            effect = "static"
        if effect is not None and effect not in EFFECTS:
            raise ValueError(f"unknown effect {effect!r}")
        if effect in COLOUR_EFFECTS and rgb is None:
            raise ValueError(f"effect {effect!r} needs a colour")
        if rgb is not None and (len(rgb) != 3 or not all(type(v) is int and 0 <= v <= 255 for v in rgb)):
            raise ValueError(f"invalid colour {rgb!r}")
        if level is not None and (type(level) is not int or not 0 <= level <= 100):
            raise ValueError(f"brightness {level!r} outside 0-100")
        self._keyboard(pid, None)
        remote = await self._remote(pid)
        try:
            if remote is not None:
                bus = self._openrazer.bus
                if effect is not None:
                    member, signature, args = OR_EFFECTS[effect]
                    if not remote.has(OR_CHROMA, member):
                        raise UnsupportedFeature(f"OpenRazer: {member}")
                    await bus.call(remote.path, OR_CHROMA, member, signature, tuple(args(tuple(rgb or ()))))
                if level is not None:
                    await bus.call(remote.path, OR_BRIGHTNESS, "setBrightness", "d", (float(level),))
            else:
                node = self._find_node(pid)
                if node is None:
                    raise KeyboardLightError(f"keyboard {pid:04x} not connected")
                with self._open(node) as t:
                    kbd = self._keyboard(pid, t)
                    if effect is not None:
                        kbd.set_effect(effect, tuple(rgb or (0, 0, 0)))
                    if level is not None:
                        kbd.set_brightness(_raw(level))
        except (OSError, RazerError, OpenRazerError, UnsupportedFeature) as e:
            raise KeyboardLightError(str(e)) from e
        self._remember(pid, rgb, level, effect or "")
