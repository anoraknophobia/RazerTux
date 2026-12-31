"""Notices when the desktop locks and unlocks the screen (session bus)."""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from dbus_fast import Message, MessageType

logger = logging.getLogger(__name__)

# every one of them sends ActiveChanged(bool): KDE, GNOME, Cinnamon, MATE, Xfce
INTERFACES = ("org.freedesktop.ScreenSaver", "org.gnome.ScreenSaver", "org.cinnamon.ScreenSaver",
              "org.mate.ScreenSaver", "org.xfce.ScreenSaver")


def locked_state(msg: Message) -> bool | None:
    """True/False for a lock/unlock signal, None for any other message."""
    if (msg.message_type == MessageType.SIGNAL and msg.member == "ActiveChanged"
            and msg.interface in INTERFACES and msg.signature == "b"):
        return bool(msg.body[0])
    return None


async def watch(bus: Any, on_change: Callable[[bool], None]) -> None:
    """Call ``on_change(locked)`` on every change (KDE announces each one twice)."""
    last = False

    def on_message(msg: Message) -> bool:
        nonlocal last
        state = locked_state(msg)
        if state is not None and state != last:
            last = state
            on_change(state)
        return False

    bus.add_message_handler(on_message)
    for interface in INTERFACES:
        reply = await bus.call(Message(
            destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus", member="AddMatch", signature="s",
            body=[f"type='signal',interface='{interface}',member='ActiveChanged'"]))
        if reply is not None and reply.message_type == MessageType.ERROR:
            logger.warning("Screen lock (%s) not watched: %s", interface, reply.body)
