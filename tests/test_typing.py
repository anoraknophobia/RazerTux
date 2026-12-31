"""Text and command actions: keyboard layout, steps, mapper, starting programs."""
import json
import subprocess

import pytest
from evdev import ecodes as E
from fake_output import FakeSleep, RecordingOutput

from razertux.config.model import (
    CommandAction, DisabledAction, KeyAction, KeyStep, Profile, TextAction, action_from_dict,
    action_to_dict,
)
from razertux.daemon import commands
from razertux.engine.mapper import WHEEL_COMMAND_GAP, Mapper
from razertux.engine.typing_steps import MAX_TEXT, text_steps
from razertux.hw import keymap
from razertux.hw.buttons import ButtonId as B

SHIFT, ALTGR = E.KEY_LEFTSHIFT, E.KEY_RIGHTALT
needs_xkb = pytest.mark.skipif(keymap.xkb("de") is None, reason="libxkbcommon missing")


@needs_xkb
@pytest.mark.parametrize("layout, char, expected", [
    ("us", "a", [(E.KEY_A,)]),
    ("us", "A", [(SHIFT, E.KEY_A)]),
    ("us", "z", [(E.KEY_Z,)]),
    ("de", "z", [(E.KEY_Y,)]),
    ("de", "ß", [(E.KEY_MINUS,)]),
    ("de", "Ä", [(SHIFT, E.KEY_APOSTROPHE)]),
    ("de", "@", [(ALTGR, E.KEY_Q)]),
    ("de", "€", [(ALTGR, E.KEY_E)]),
    ("de", "\\", [(ALTGR, E.KEY_MINUS)]),
    ("de", "/", [(SHIFT, E.KEY_7)]),
    ("de", "é", [(E.KEY_EQUAL,), (E.KEY_E,)]),  # dead acute, e
    ("de", "^", [(E.KEY_GRAVE,), (E.KEY_SPACE,)]),  # dead circumflex, space
    ("fr", "a", [(E.KEY_Q,)]),
    ("fr", "1", [(SHIFT, E.KEY_1)]),
    ("de", "\n", [(E.KEY_ENTER,)]),
    ("de", " ", [(E.KEY_SPACE,)]),
    ("us", "ß", None),
    ("de", "Ж", None),
])
def test_strokes(layout, char, expected):
    assert keymap.strokes(char, layout) == expected


@needs_xkb
def test_variant_changes_the_keys():
    assert keymap.strokes("^", "de", "nodeadkeys") == [(E.KEY_GRAVE,)]
    assert keymap.strokes("e", "us", "dvorak") == [(E.KEY_D,)]


@needs_xkb
@pytest.mark.parametrize("layout", ["us", "de", "fr", "es", "gb"])
def test_number_pad_is_never_used(layout):
    for char in "0123456789+-*/.,":
        for stroke in keymap.strokes(char, layout):
            assert not any(E.KEY_KP7 <= c <= E.KEY_KPDOT or c == E.KEY_KPASTERISK for c in stroke)


@needs_xkb
def test_text_steps_press_and_release_in_order():
    steps, missing = text_steps("@Ж!Ж", ("de", ""))
    assert missing == "Ж"
    assert [s for s in steps if isinstance(s, KeyStep)] == [
        KeyStep(ALTGR, True), KeyStep(E.KEY_Q, True), KeyStep(E.KEY_Q, False), KeyStep(ALTGR, False),
        KeyStep(SHIFT, True), KeyStep(E.KEY_1, True), KeyStep(E.KEY_1, False), KeyStep(SHIFT, False)]
    assert len(text_steps("a" * (MAX_TEXT + 50), ("us", ""))[0]) == 3 * MAX_TEXT


@pytest.mark.parametrize("var, value, variant, expected", [
    ("XKB_DEFAULT_LAYOUT", "de,us", "nodeadkeys,", ("de", "nodeadkeys")),
    ("XKB_DEFAULT_LAYOUT", "us", "", ("us", ""))])
def test_keymap_from_environment(monkeypatch, var, value, variant, expected):
    monkeypatch.delenv("NAGA_XKB_LAYOUT", raising=False)
    monkeypatch.setenv(var, value)
    monkeypatch.setenv(var.replace("LAYOUT", "VARIANT"), variant)
    assert keymap.system_keymap() == expected


@pytest.mark.parametrize("session, desktop, answer, expected", [
    ("x11", "X-Cinnamon", "rules: evdev\nlayout:     de,us\nvariant:    nodeadkeys,\n", ("de", "nodeadkeys")),
    ("x11", "X-Cinnamon", "rules: evdev\nlayout:     us,de\nvariant:    ,nodeadkeys\n", ("us", "")),
    ("x11", "X-Cinnamon", "layout:     de\noptions: x\n", ("de", "")),
    ("wayland", "GNOME", "[('xkb', 'de+nodeadkeys'), ('xkb', 'us')]\n", ("de", "nodeadkeys")),
    ("wayland", "GNOME", "[('xkb', 'us'), ('xkb', 'de+neo')]\n", ("us", "")),
    ("wayland", "sway", "   X11 Layout: de\n  X11 Variant: neo\n", ("de", "neo")),
    ("wayland", "sway", "   X11 Layout: de\n", ("de", "")),
])
def test_keymap_from_the_desktop(monkeypatch, tmp_path, session, desktop, answer, expected):
    for var in ("NAGA_XKB_LAYOUT", "XKB_DEFAULT_LAYOUT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_SESSION_TYPE", session)
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", desktop)
    monkeypatch.setattr(keymap.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=answer, stderr=""))
    keymap._desktop_keymap.cache_clear()
    try:
        assert keymap.system_keymap() == expected
    finally:
        keymap._desktop_keymap.cache_clear()


def test_kde_layout_and_variant(monkeypatch, tmp_path):
    for var in ("NAGA_XKB_LAYOUT", "XKB_DEFAULT_LAYOUT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config" / "kxkbrc").write_text("[Layout]\nLayoutList=de,us\nVariantList=nodeadkeys,\n")
    assert keymap.system_keymap() == ("de", "nodeadkeys")


# -- model -------------------------------------------------------------------------

def test_actions_round_trip_and_reject_other_types():
    for a in (TextAction("Grüße\n"), CommandAction("firefox")):
        assert action_from_dict(json.loads(json.dumps(action_to_dict(a)))) == a
    for bad in ({"type": "command", "command": ["rm"]}, {"type": "text", "text": 5}):
        with pytest.raises(ValueError):
            action_from_dict(bad)


def test_profile_lists_and_drops_commands():
    p = Profile("p", "p", standard={B.SIDE_1: CommandAction("a"), B.SIDE_2: KeyAction(E.KEY_A)},
                hypershift={B.SIDE_1: CommandAction("a"), B.SIDE_3: CommandAction("b")})
    assert p.commands() == ["a", "b"]
    p.drop_commands()
    assert p.commands() == [] and p.standard == {B.SIDE_1: DisabledAction(), B.SIDE_2: KeyAction(E.KEY_A)}


# -- mapper ------------------------------------------------------------------------

def _mapper(monkeypatch, std, clock=lambda: 0.0):
    monkeypatch.setenv("NAGA_XKB_LAYOUT", "us")
    out, ran = RecordingOutput(), []
    return Mapper(Profile("p", "p", standard=std), {}, out, sleep=FakeSleep(),
                  on_command=ran.append, clock=clock), out, ran


@needs_xkb
async def test_button_types_the_text_once(monkeypatch):
    m, out, _ = _mapper(monkeypatch, {B.SIDE_1: TextAction("aB")})
    await m.handle(B.SIDE_1, 1)
    await m.handle(B.SIDE_1, 1)
    await m.handle(B.SIDE_1, 0)
    await m._player._runs[B.SIDE_1].task
    assert out.log == [(E.KEY_A, 1), (E.KEY_A, 0), (SHIFT, 1), (E.KEY_B, 1), (E.KEY_B, 0), (SHIFT, 0)]


async def test_button_runs_the_command_on_press_only(monkeypatch):
    m, out, ran = _mapper(monkeypatch, {B.SIDE_1: CommandAction("x")})
    for value in (1, 2, 2, 0):
        await m.handle(B.SIDE_1, value)
    assert ran == ["x"] and out.log == []


async def test_spinning_wheel_starts_few_commands(monkeypatch):
    now = [0.0]
    m, _, ran = _mapper(monkeypatch, {B.WHEEL_UP: CommandAction("x")}, clock=lambda: now[0])
    for _ in range(50):
        await m.handle(B.WHEEL_UP, 3)
    assert ran == ["x"]
    now[0] += WHEEL_COMMAND_GAP
    await m.handle(B.WHEEL_UP, 1)
    assert ran == ["x", "x"]


# -- starting programs ---------------------------------------------------------------

def test_command_runs_in_a_scope_of_its_own():
    argv = commands.command_line("echo hi", which=lambda name: "/usr/bin/" + name)
    assert argv[:3] == ["systemd-run", "--user", "--scope"] and argv[-3:] == ["/bin/sh", "-c", "echo hi"]
    assert commands.command_line("echo hi", which=lambda name: None) == ["/bin/sh", "-c", "echo hi"]


def test_command_really_runs_and_failures_are_logged_without_it(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(commands.shutil, "which", lambda name: None)
    monkeypatch.setattr(commands, "command_line", lambda c: ["/bin/sh", "-c", c])
    commands.run_command(f"echo ok > '{tmp_path}/out'").join(10)
    assert (tmp_path / "out").read_text() == "ok\n"
    commands.run_command("no-such-program-xyz secret").join(10)
    assert "127" in caplog.text and "secret" not in caplog.text
    assert commands.run_command("  ") is None


def test_command_that_cannot_start_is_harmless(caplog):
    def popen(*a, **kw):
        raise FileNotFoundError("secret")
    assert commands.run_command("secret", popen=popen) is None
    assert "not started" in caplog.text and "secret" not in caplog.text
