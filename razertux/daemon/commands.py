"""Start a program or shell command for a mouse button."""
from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def command_line(command: str, which: Callable[[str], str | None] = shutil.which) -> list[str]:
    """The shell command in a systemd scope of its own: inside the service's control group it
    would be killed whenever razertuxd restarts or updates."""
    shell = ["/bin/sh", "-c", command]
    if which("systemd-run") is None:
        return shell
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--slice=app.slice", "--", *shell]


def run_command(command: str, *, popen: Callable[..., Any] = subprocess.Popen) -> threading.Thread | None:
    """Start ``command`` and return at once. The command itself is never logged (users paste
    the log into bug reports), only that it failed."""
    if not command.strip():
        return None
    try:
        proc = popen(command_line(command), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, cwd=Path.home())
    except (OSError, ValueError) as e:
        logger.warning("Command of a button not started: %s", type(e).__name__)
        return None

    def reap() -> None:
        code = proc.wait()
        if code:
            logger.warning("Command of a button ended with code %d%s", code,
                           " (program not found)" if code == 127 else "")

    # not an asyncio subprocess: those are killed when the service's event loop closes
    thread = threading.Thread(target=reap, name="razertux-command", daemon=True)
    thread.start()
    return thread
