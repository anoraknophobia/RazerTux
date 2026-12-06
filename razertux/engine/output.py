"""Output interface the engine writes to (implemented by the uinput device)."""
from __future__ import annotations

from typing import Protocol

from evdev import ecodes as E

# wheel direction -> (axis, hi-res axis, sign); one notch = 1 / 120 hi-res units
WHEEL_AXES: dict[str, tuple[int, int, int]] = {
    "up": (E.REL_WHEEL, E.REL_WHEEL_HI_RES, 1),
    "down": (E.REL_WHEEL, E.REL_WHEEL_HI_RES, -1),
    "left": (E.REL_HWHEEL, E.REL_HWHEEL_HI_RES, -1),
    "right": (E.REL_HWHEEL, E.REL_HWHEEL_HI_RES, 1),
}


class Output(Protocol):
    def key(self, code: int, value: int) -> None:
        """Emit a key/button event: value 1=down, 0=up, 2=autorepeat (bool works too)."""

    def rel(self, axis: int, value: int) -> None:
        """Emit a relative axis event."""

    def sync(self) -> None:
        """Terminate the current event batch."""


def scroll(out: Output, direction: str, notches: int = 1) -> None:
    """`notches` wheel notches in one frame (unknown directions are ignored)."""
    if direction not in WHEEL_AXES or notches <= 0:
        return
    axis, hi_axis, sign = WHEEL_AXES[direction]
    out.rel(axis, sign * notches)
    out.rel(hi_axis, sign * 120 * notches)
    out.sync()
