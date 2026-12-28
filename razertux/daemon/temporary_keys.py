"""Keys for side buttons that are switched off in the mouse.

Such a button sends nothing, so a profile could not use it. While the profile needs it, the
mouse gets a key for it in the slot that is lost without power; the stored profile is never
written. The session decides when (input nodes grabbed, button used) and maps the signals.
"""
from __future__ import annotations

import logging
from collections.abc import Collection, Mapping

from razertux.hw.button_maps import InputSignal
from razertux.hw.buttons import ButtonId
from razertux.razer.mouse import RazerMouse
from razertux.razer.stored_buttons import BUTTON_IDS, free_keys, is_off, key_signal
from razertux.razer.transport import RazerError

logger = logging.getLogger(__name__)
_ERRORS = (RazerError, OSError, ValueError, IndexError)


class TemporaryKeys:
    def __init__(self) -> None:
        self._mouse: RazerMouse | None = None
        self._stored: dict[ButtonId, bytes] = {}
        self._on: dict[ButtonId, int | None] = {}  # button -> key; None: left over from a crash

    @property
    def signals(self) -> dict[ButtonId, InputSignal]:
        """What the switched-on buttons send now."""
        return {b: key_signal(key) for b, key in self._on.items() if key is not None}

    def attach(self, mouse: RazerMouse) -> None:
        """A mouse was connected: read what is off. Other mice are never asked."""
        self.detach()
        if mouse.info.model not in BUTTON_IDS:
            return
        try:
            stored = mouse.stored_buttons()
            for button, raw in stored.items():
                if is_off(raw) and not is_off(mouse.button_in_effect(button)):
                    self._on[button] = None
        except _ERRORS as e:
            logger.warning("Stored side buttons not read: %s", e)
            self._on = {}
            return
        self._mouse, self._stored = mouse, stored

    def detach(self) -> None:
        """The mouse is gone (and forgets the keys by itself)."""
        self._mouse, self._stored, self._on = None, {}, {}

    def want(self, buttons: Collection[ButtonId], learned: Mapping[ButtonId, InputSignal]) -> bool:
        """Switch on exactly these buttons, as far as they are off in the mouse. True if
        ``signals`` changed."""
        if self._mouse is None:
            return False
        before = self.signals
        wanted = {b: k for b, k in free_keys(self._stored, learned).items() if b in buttons}
        for button in [b for b in self._on if b not in wanted]:
            if self._set(button, None):
                del self._on[button]
        for button, key in wanted.items():
            if self._on.get(button) != key and self._set(button, key):
                self._on[button] = key
        if self.signals == before:
            return False
        logger.info("Side buttons that are off in the mouse, switched on for the profile: %s",
                    ", ".join(self.signals) or "none")
        return True

    def renew(self) -> None:
        """Set keys again that the mouse has lost (standby can cut its power unnoticed)."""
        for button, key in self._on.items():
            try:
                lost = key is not None and is_off(self._mouse.button_in_effect(button))
            except _ERRORS as e:
                logger.debug("%s not checked: %s", button, e)
                continue
            if lost and self._set(button, key):
                logger.info("%s had lost its temporary key - set again", button)

    def _set(self, button: ButtonId, key: int | None) -> bool:
        try:
            self._mouse.set_temporary_key(button, key)
        except _ERRORS as e:
            logger.warning("%s could not be switched %s: %s", button, "on" if key else "off", e)
            return False
        return True
