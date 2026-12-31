"""Keyboard lighting over hidraw: colour and brightness built from the device database."""
import pytest

from razertux.devices.db import load_all_devices
from razertux.razer.commands import VARSTORE
from razertux.razer.keyboard import RazerKeyboard, make_keyboard
from razertux.razer.mouse import UnsupportedFeature
from razertux.razer.report import parse_report


class FakeTransport:
    def __init__(self, answer: bytes = b"\x00" * 80):
        self.sent: list = []
        self.txns: list[int] = []
        self.answer = answer

    def query(self, report: bytes):
        self.txns.append(report[1])
        self.sent.append(parse_report(report))
        return type("R", (), {"args": self.answer})()


def _kbd(model: str, pid: int | None = None) -> tuple[RazerKeyboard, FakeTransport]:
    info = load_all_devices()[model]
    t = FakeTransport(bytes([1, 5, 128]) + b"\x00" * 77)
    return make_keyboard(info, t, pid=pid if pid is not None else next(iter(info.pids))), t


def test_huntsman_colour_is_extended_static_on_varstore():
    kbd, t = _kbd("huntsman", 0x0227)
    assert kbd.can_colour and kbd.can_brightness and kbd.can_read_brightness
    kbd.set_colour((10, 20, 30))
    r = t.sent[-1]
    assert (r.cmd_class, r.cmd_id, t.txns[-1]) == (0x0F, 0x02, 0x3F)
    assert r.args[:2] == bytes([VARSTORE, 5])  # storage, backlight LED
    assert bytes([10, 20, 30]) in r.args


def test_huntsman_brightness_set_and_read():
    kbd, t = _kbd("huntsman", 0x0227)
    kbd.set_brightness(200)
    r = t.sent[-1]
    assert (r.cmd_class, r.cmd_id) == (0x0F, 0x04)
    assert r.args[:3] == bytes([VARSTORE, 5, 200])
    assert kbd.brightness() == 128


def test_standard_static_has_no_led_or_storage():
    kbd, t = _kbd("black_widow_chroma")
    kbd.set_colour((1, 2, 3))
    r = t.sent[-1]
    assert (r.cmd_class, r.cmd_id) == (0x03, 0x0A)
    assert bytes([1, 2, 3]) in r.args


def test_monochrome_keyboard_has_brightness_but_no_colour():
    kbd, t = _kbd("black_widow_ultimate_2013")
    assert not kbd.can_colour and kbd.can_brightness
    with pytest.raises(UnsupportedFeature):
        kbd.set_colour((1, 2, 3))
    assert t.sent == []
    kbd.set_brightness(100)
    assert t.sent[-1].args[:3] == bytes([VARSTORE, 4, 100])  # the database's LED, not a guess


def test_values_are_checked_before_sending():
    kbd, t = _kbd("huntsman", 0x0227)
    for bad in (-1, 256, 1.5, True):
        with pytest.raises(ValueError):
            kbd.set_brightness(bad)
    with pytest.raises(ValueError):
        kbd.set_colour((1, 2, 300))
    assert t.sent == []


def test_lighting_counts():
    lit = [m for m, d in load_all_devices().items() if d.kind == "keyboard"
           and any(make_keyboard(d, FakeTransport(), pid=p).lit for p in d.pids)]
    assert "huntsman" in lit and len(lit) > 90


# effect -> (extended: id 0x02, effect byte; standard: id 0x0A, effect byte), as OpenRazer sends them
EFFECT_BYTES = {"none": (0, 0), "static": (1, 6), "breath": (2, 3), "spectrum": (3, 4), "wave": (4, 1),
                "reactive": (5, 2)}


def test_every_keyboard_effect_is_a_known_packet():
    seen = set()
    for model, info in load_all_devices().items():
        if info.kind != "keyboard":
            continue
        for pid in info.pids:
            kbd, t = _kbd(model, pid)
            assert set(kbd.effects) <= set(EFFECT_BYTES)
            assert ("static" in kbd.effects) == kbd.can_colour
            for effect in kbd.effects:
                kbd.set_effect(effect, (10, 20, 30))
                r = t.sent[-1]
                extended, standard = EFFECT_BYTES[effect]
                if r.cmd_class == 0x0F:
                    assert r.cmd_id == 0x02 and r.args[:3] == bytes([VARSTORE, 5, extended]), (model, effect)
                else:
                    assert (r.cmd_class, r.cmd_id, r.args[0]) == (0x03, 0x0A, standard), (model, effect)
                assert (bytes([10, 20, 30]) in r.args) == (effect in ("static", "breath", "reactive"))
                seen.add((r.cmd_class, effect))
    assert len(seen) == 12  # both families, every effect


def test_unknown_effect_sends_nothing():
    kbd, t = _kbd("huntsman", 0x0227)
    with pytest.raises(UnsupportedFeature):
        kbd.set_effect("fire")
    mono, t2 = _kbd("black_widow_ultimate_2013")
    assert mono.effects == ()
    assert t.sent == [] and t2.sent == []
