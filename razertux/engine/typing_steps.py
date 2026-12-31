"""Text -> macro steps that type it on the desktop's keyboard layout."""
from __future__ import annotations

from razertux.config.model import DelayStep, KeyStep, MacroStep
from razertux.hw.keymap import strokes, system_keymap

KEY_DELAY_MS = 5  # between characters: programs drop keys that arrive all at once
MAX_TEXT = 2000


def text_steps(text: str, keymap: tuple[str, str] | None = None) -> tuple[list[MacroStep], str]:
    """(steps, characters the layout cannot type: they are left out). ``keymap``: (layout,
    variant), default the desktop's."""
    layout, variant = keymap or system_keymap()
    steps: list[MacroStep] = []
    missing: list[str] = []
    for char in text.replace("\r\n", "\n")[:MAX_TEXT]:
        found = strokes(char, layout, variant)
        if found is None:
            if char not in missing:
                missing.append(char)
            continue
        for keys in found:
            steps += [KeyStep(code, True) for code in keys]
            steps += [KeyStep(code, False) for code in reversed(keys)]
            steps.append(DelayStep(KEY_DELAY_MS))
    return steps, "".join(missing)
