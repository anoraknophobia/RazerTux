"""Razer keyboard lighting over hidraw: one colour for the whole keyboard and its brightness.

Every packet is built from the device database exactly as OpenRazer's razerkbd_driver.c
builds it: the database records the builder, its transaction id and its constant arguments
(LED id, storage), with ``"*"`` where the value goes. Only the builders listed here are
accepted; anything else is unsupported, never guessed. Writes use VARSTORE, so the keyboard
keeps the setting on its own (as with OpenRazer).
"""
from __future__ import annotations

from ..devices.db import Command, DeviceInfo
from . import commands as C
from .commands import VARSTORE
from .mouse import UnsupportedFeature
from .report import build_report
from .transport import Transport

__all__ = ["RazerKeyboard", "make_keyboard"]

COLOUR_KEY, SET_BRIGHTNESS_KEY, GET_BRIGHTNESS_KEY = (
    "set_effect:matrix:static", "set_brightness:matrix", "get_brightness:matrix")
# accepted builders; the value ("*") is a colour for COLOUR, a byte for brightness
COLOUR_BUILDERS = frozenset({"razer_chroma_extended_matrix_effect_static",
                             "razer_chroma_standard_matrix_effect_static"})
SET_BRIGHTNESS_BUILDERS = frozenset({"razer_chroma_extended_matrix_brightness",
                                     "razer_chroma_standard_set_led_brightness"})
GET_BRIGHTNESS_BUILDERS = frozenset({"razer_chroma_extended_matrix_get_brightness",
                                     "razer_chroma_standard_get_led_brightness"})


def _usable(cmd: Command | None, builders: frozenset[str], values: int) -> bool:
    """A single-packet command of an accepted builder with ``values`` run-time values."""
    if cmd is None or cmd.steps != (cmd.fn,) or cmd.fn not in builders:
        return False
    holes = [i for i, a in enumerate(cmd.args) if a == "*" and i != cmd.storage_index]
    return len(holes) == values


def _args(cmd: Command, value: object = None) -> tuple:
    """The builder's arguments: VARSTORE in the storage slot, ``value`` in the "*" slot."""
    args = list(cmd.args)
    if cmd.storage_index is not None:
        args[cmd.storage_index] = VARSTORE
    return tuple(value if a == "*" else a for a in args)


class RazerKeyboard:
    def __init__(self, info: DeviceInfo, transport: Transport):
        self.info = info  # flattened per-PID view
        self._t = transport
        p = info.protocol
        self.can_colour = _usable(p.get(COLOUR_KEY), COLOUR_BUILDERS, 1)
        self.can_brightness = _usable(p.get(SET_BRIGHTNESS_KEY), SET_BRIGHTNESS_BUILDERS, 1)
        self.can_read_brightness = _usable(p.get(GET_BRIGHTNESS_KEY), GET_BRIGHTNESS_BUILDERS, 0)

    @property
    def lit(self) -> bool:
        """Anything of the lighting is supported."""
        return self.can_colour or self.can_brightness

    def _send(self, cmd: Command, args: tuple) -> bytes:
        cls, cid, data, size = C.BUILDERS[cmd.fn](*args)
        return self._t.query(build_report(cls, cid, data, size=size, txn=cmd.txn)).args

    def set_colour(self, rgb: tuple[int, int, int]) -> None:
        if not self.can_colour:
            raise UnsupportedFeature(f"{self.info.model}: {COLOUR_KEY}")
        rgb = tuple(rgb)
        if len(rgb) != 3 or not all(type(v) is int and 0 <= v <= 255 for v in rgb):
            raise ValueError(f"invalid colour {rgb!r}")
        cmd = self.info.protocol[COLOUR_KEY]
        self._send(cmd, _args(cmd, rgb))

    def set_brightness(self, value: int) -> None:
        """0-255, as OpenRazer's matrix_brightness."""
        if not self.can_brightness:
            raise UnsupportedFeature(f"{self.info.model}: {SET_BRIGHTNESS_KEY}")
        if type(value) is not int or not 0 <= value <= 255:
            raise ValueError(f"brightness {value!r} outside 0-255")
        cmd = self.info.protocol[SET_BRIGHTNESS_KEY]
        self._send(cmd, _args(cmd, value))

    def brightness(self) -> int:
        if not self.can_read_brightness:
            raise UnsupportedFeature(f"{self.info.model}: {GET_BRIGHTNESS_KEY}")
        cmd = self.info.protocol[GET_BRIGHTNESS_KEY]
        return C.PARSERS[cmd.fn](self._send(cmd, _args(cmd)))


def make_keyboard(info: DeviceInfo, transport: Transport, pid: int | None = None) -> RazerKeyboard:
    """Driver for ``info``; pass ``pid`` to flatten ``info`` for that PID first."""
    return RazerKeyboard(info.for_pid(pid) if pid is not None else info, transport)
