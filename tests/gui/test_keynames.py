import subprocess

import pytest
from evdev import ecodes as E
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent

from razertux.gui.keynames import combo_label, key_label, keycode_from_qt
from razertux.hw import keymap
from razertux.hw.keymap import system_layout


def fake_key_event(native_scan_code):
    return QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Z, Qt.KeyboardModifier.NoModifier,
                     native_scan_code, 0, 0, "z")


def test_keycode_from_qt_qwertz_z():
    # evdev codes are physical: the key right of T is KEY_Y, labelled "Z" on QWERTZ
    assert keycode_from_qt(fake_key_event(E.KEY_Y + 8)) == E.KEY_Y


def test_key_label_uses_layout():
    assert key_label(E.KEY_Y, layout="de") in ("Z", "z")
    assert key_label(E.KEY_Y, layout="us") in ("Y", "y")


def test_key_label_special_keys_german():
    assert key_label(E.KEY_ENTER, layout="de") == "Enter"
    assert key_label(E.KEY_LEFTCTRL, layout="de") == "Ctrl"
    assert key_label(E.KEY_LEFTSHIFT, layout="de") == "Shift"
    assert key_label(E.KEY_F5, layout="de") == "F5"


def test_key_label_fallback_to_evdev_name():
    assert key_label(E.BTN_LEFT, layout="de") == "Left Click"
    assert key_label(E.KEY_MICMUTE, layout="de")  # whatever, never empty
    assert key_label(999, layout="de") == "Key 999"


def test_combo_label():
    assert combo_label([E.KEY_LEFTCTRL, E.KEY_LEFTSHIFT, E.KEY_M], layout="de") == "Ctrl+Shift+M"


def test_sharp_s_not_uppercased_and_dead_keys_readable():
    assert key_label(E.KEY_MINUS, layout="de") == "ß"
    assert key_label(E.KEY_GRAVE, layout="de") == "Circumflex"
    assert key_label(E.KEY_EQUAL, layout="de") == "Acute"


SETXKBMAP_GB = "rules:      evdev\nmodel:      pc105\nlayout:     gb,us\n"
LOCALECTL_FR = "System Locale: LANG=fr_FR.UTF-8\n    VC Keymap: fr\n   X11 Layout: fr,us\n"


@pytest.fixture
def desktop(monkeypatch):
    """A desktop without KDE's kxkbrc; returns a function that sets the session and
    what each layout command prints (a command that is not given is not installed)."""
    calls = []

    def setup(session="x11", name="X-Cinnamon", **outputs):
        monkeypatch.setenv("XDG_SESSION_TYPE", session)
        monkeypatch.setenv("XDG_CURRENT_DESKTOP", name)

        def run(cmd, **kwargs):
            calls.append(cmd[0])
            if cmd[0] not in outputs:
                raise FileNotFoundError(cmd[0])
            if isinstance(outputs[cmd[0]], Exception):
                raise outputs[cmd[0]]
            return subprocess.CompletedProcess(cmd, 0, stdout=outputs[cmd[0]], stderr="")

        monkeypatch.setattr(keymap.subprocess, "run", run)
        return calls

    for var in ("NAGA_XKB_LAYOUT", "XKB_DEFAULT_LAYOUT"):
        monkeypatch.delenv(var, raising=False)
    keymap._desktop_keymap.cache_clear()
    yield setup
    keymap._desktop_keymap.cache_clear()


def test_system_layout_x11_uses_active_layout(desktop):
    desktop(setxkbmap=SETXKBMAP_GB, localectl=LOCALECTL_FR)
    assert system_layout() == "gb"


def test_system_layout_wayland_ignores_xwayland_layout(desktop):
    """Xwayland always reports its own default (us), not the layout of the session."""
    desktop(session="wayland", name="sway", setxkbmap="layout:     us\n", localectl=LOCALECTL_FR)
    assert system_layout() == "fr"


def test_system_layout_gnome_wayland_uses_input_sources(desktop):
    desktop(session="wayland", name="ubuntu:GNOME", localectl=LOCALECTL_FR,
            gsettings="[('ibus', 'mozc-jp'), ('xkb', 'es+nodeadkeys'), ('xkb', 'us')]\n")
    assert system_layout() == "es"


def test_system_layout_gnome_without_input_sources(desktop):
    desktop(session="wayland", name="GNOME", gsettings="@a(ss) []\n", localectl=LOCALECTL_FR)
    assert system_layout() == "fr"


@pytest.mark.parametrize("answer", ["   X11 Layout: n/a\n", "   X11 Layout: (unset)\n", "",
                                    subprocess.TimeoutExpired("localectl", 2)])
def test_system_layout_unknown_is_us(desktop, answer):
    desktop(localectl=answer)
    assert system_layout() == "us"


def test_system_layout_kde_and_env_come_first(desktop, fake_home, monkeypatch):
    calls = desktop(setxkbmap=SETXKBMAP_GB)
    (fake_home / ".config").mkdir(exist_ok=True)
    (fake_home / ".config" / "kxkbrc").write_text("[Layout]\nLayoutList=it,us\n")
    assert system_layout() == "it"
    monkeypatch.setenv("NAGA_XKB_LAYOUT", "pl")
    assert system_layout() == "pl"
    assert calls == []


def test_system_layout_asks_the_desktop_only_once(desktop):
    """Every key label needs the layout: no new process for each of them."""
    calls = desktop(setxkbmap=SETXKBMAP_GB)
    assert [system_layout() for _ in range(5)] == ["gb"] * 5
    assert calls == ["setxkbmap"]
