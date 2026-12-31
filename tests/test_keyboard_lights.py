"""Daemon keyboard lighting: OpenRazer when it manages the keyboard, else the mouse-interface hidraw node."""
import json

import pytest

from fake_openrazer import FakeOpenRazerBus, FakeOrDev
from razertux.daemon.keyboards import KeyboardLightError, KeyboardLights
from razertux.openrazer.client import OpenRazerClient
from razertux.razer.commands import VARSTORE
from razertux.razer.report import parse_report

HUNTSMAN = 0x0227
KBD_METHODS = {
    "razer.device.misc": {"getVidPid"},
    "razer.device.lighting.chroma": {"setNone", "setStatic", "setSpectrum"},
    "razer.device.lighting.brightness": {"getBrightness", "setBrightness"},
}


class FakeTransport:
    def __init__(self, log, level_raw=255):
        self.log, self.level_raw = log, level_raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.append("closed")

    def query(self, report):
        r = parse_report(report)
        self.log.append(r)
        return type("R", (), {"args": bytes([1, 5, self.level_raw]) + b"\x00" * 77})()


def _lights(tmp_path, node="/dev/hidraw9", access=True, openrazer=None, up=False, log=None):
    log = [] if log is None else log
    opened = []

    def open_transport(path):
        opened.append(path)
        return FakeTransport(log)

    lights = KeyboardLights(tmp_path, openrazer=openrazer, openrazer_available=lambda: up,
                            find_node=lambda pid: node, open_transport=open_transport,
                            can_open=lambda p: access)
    return lights, log, opened


async def test_direct_state_reads_brightness_from_the_mouse_interface(tmp_path):
    lights, log, opened = _lights(tmp_path)
    st = await lights.get(HUNTSMAN)
    assert st == {"access": "direct", "colour": True, "brightness": True, "level": 100,
                  "rgb": [], "reason": "", "effect": "",
                  "effects": ["none", "static", "spectrum", "wave", "breath", "reactive"]}
    assert opened == ["/dev/hidraw9"] and log[-1] == "closed"


async def test_direct_set_writes_varstore_and_remembers(tmp_path):
    lights, log, _ = _lights(tmp_path)
    await lights.set(HUNTSMAN, [255, 0, 10], 50)
    colour, level = [r for r in log if r != "closed"]
    assert (colour.cmd_class, colour.cmd_id) == (0x0F, 0x02) and colour.args[0] == VARSTORE
    assert bytes([255, 0, 10]) in colour.args
    assert (level.cmd_class, level.cmd_id) == (0x0F, 0x04) and level.args[:3] == bytes([VARSTORE, 5, 128])
    assert json.loads((tmp_path / "keyboard_lights.json").read_text()) == {
        "0227": {"rgb": [255, 0, 10], "effect": "static", "level": 50}}
    assert (await lights.get(HUNTSMAN))["rgb"] == [255, 0, 10]


async def test_set_only_brightness_keeps_colour(tmp_path):
    lights, log, _ = _lights(tmp_path)
    await lights.set(HUNTSMAN, [1, 2, 3], None)
    await lights.set(HUNTSMAN, None, 0)
    assert [r.cmd_id for r in log if r != "closed"] == [0x02, 0x04]
    assert json.loads((tmp_path / "keyboard_lights.json").read_text())["0227"] == {
        "rgb": [1, 2, 3], "effect": "static", "level": 0}


async def test_no_node_or_no_access_is_reported(tmp_path):
    lights, _, opened = _lights(tmp_path, node=None)
    assert (await lights.get(HUNTSMAN))["reason"] == "not_found"
    with pytest.raises(KeyboardLightError):
        await lights.set(HUNTSMAN, [1, 2, 3], None)
    lights, _, opened = _lights(tmp_path, access=False)
    st = await lights.get(HUNTSMAN)
    assert st["access"] == "none" and st["reason"] == "no_access" and opened == []


async def test_invalid_values_and_unknown_pids(tmp_path):
    lights, log, _ = _lights(tmp_path)
    for rgb, level in (([1, 2], None), ([1, 2, 256], None), (None, 101), (None, -1)):
        with pytest.raises(ValueError):
            await lights.set(HUNTSMAN, rgb, level)
    with pytest.raises(KeyboardLightError):
        await lights.get(0x00A7)  # a mouse, not a keyboard
    assert log == []


async def test_openrazer_is_used_when_it_manages_the_keyboard(tmp_path):
    bus = FakeOpenRazerBus({"KBD1": FakeOrDev(HUNTSMAN, KBD_METHODS, {"getBrightness": 40.0})})
    lights, log, opened = _lights(tmp_path, openrazer=OpenRazerClient(bus), up=True)
    st = await lights.get(HUNTSMAN)
    assert st["access"] == "openrazer" and st["level"] == 40 and st["colour"] and st["brightness"]
    await lights.set(HUNTSMAN, [9, 8, 7], 70)
    assert bus.writes() == [("razer.device.lighting.chroma", "setStatic", (9, 8, 7)),
                            ("razer.device.lighting.brightness", "setBrightness", (70.0,))]
    assert opened == [] and log == []


async def test_openrazer_without_the_keyboard_falls_back_to_direct(tmp_path):
    bus = FakeOpenRazerBus({})
    lights, _, opened = _lights(tmp_path, openrazer=OpenRazerClient(bus), up=True)
    assert (await lights.get(HUNTSMAN))["access"] == "direct"
    assert opened == ["/dev/hidraw9"]


async def test_dbus_methods_wrap_the_lighting(tmp_path):
    from dbus_fast import DBusError

    from razertux.config.store import ConfigStore
    from razertux.daemon.dbus_service import Daemon1Service
    lights, log, _ = _lights(tmp_path)
    svc = Daemon1Service(ConfigStore(tmp_path), lambda: {}, keyboard_lights=lights)
    st = await svc.keyboard_light(HUNTSMAN)
    assert st["access"].value == "direct" and st["level"].value == 100 and st["rgb"].signature == "ai"
    await svc.set_keyboard_light(HUNTSMAN, [], 20)  # empty colour: keep it
    assert [r.cmd_id for r in log if r != "closed"][-1] == 0x04
    with pytest.raises(DBusError):
        await svc.set_keyboard_light(HUNTSMAN, [], 300)
    with pytest.raises(DBusError):
        await svc.keyboard_light(0x00A7)


async def test_openrazer_mouse_is_not_a_keyboard(tmp_path):
    bus = FakeOpenRazerBus({"M1": FakeOrDev(0x00A7)})
    lights, _, _ = _lights(tmp_path, openrazer=OpenRazerClient(bus), up=True)
    with pytest.raises(KeyboardLightError):
        await lights.get(0x00A7)
    with pytest.raises(KeyboardLightError):
        await lights.set(0x00A7, [1, 2, 3], None)
    assert bus.writes() == []


async def test_direct_effect_is_sent_and_remembered(tmp_path):
    lights, log, _ = _lights(tmp_path)
    await lights.set(HUNTSMAN, [4, 5, 6], None, "breath")
    await lights.set(HUNTSMAN, None, None, "spectrum")
    breath, spectrum = [r for r in log if r != "closed"]
    assert (breath.cmd_class, breath.cmd_id, breath.args[0]) == (0x0F, 0x02, VARSTORE)
    assert bytes([4, 5, 6]) in breath.args and bytes([4, 5, 6]) not in spectrum.args
    st = await lights.get(HUNTSMAN)
    assert st["effect"] == "spectrum" and st["rgb"] == [4, 5, 6]  # colour kept for the next effect


async def test_bad_effects_send_nothing(tmp_path):
    lights, log, _ = _lights(tmp_path)
    for rgb, effect in ((None, "fire"), (None, "breath"), ([1, 2, 3], "")):
        with pytest.raises(ValueError):
            await lights.set(HUNTSMAN, rgb, None, effect)
    assert log == []


async def test_openrazer_effects(tmp_path):
    methods = {**KBD_METHODS, "razer.device.lighting.chroma": {
        "setNone", "setStatic", "setSpectrum", "setWave", "setReactive"}}
    bus = FakeOpenRazerBus({"KBD1": FakeOrDev(HUNTSMAN, methods, {"getBrightness": 40.0})})
    lights, log, _ = _lights(tmp_path, openrazer=OpenRazerClient(bus), up=True)
    assert (await lights.get(HUNTSMAN))["effects"] == ["none", "static", "spectrum", "wave", "reactive"]
    await lights.set(HUNTSMAN, None, None, "wave")
    await lights.set(HUNTSMAN, [1, 2, 3], None, "reactive")
    chroma = "razer.device.lighting.chroma"
    assert bus.writes() == [(chroma, "setWave", (1,)), (chroma, "setReactive", (1, 2, 3, 2))]
    with pytest.raises(KeyboardLightError):  # OpenRazer does not offer it: never past it
        await lights.set(HUNTSMAN, [1, 2, 3], None, "breath")
    assert log == []


async def test_dbus_effect(tmp_path):
    from dbus_fast import DBusError

    from razertux.config.store import ConfigStore
    from razertux.daemon.dbus_service import Daemon1Service
    lights, log, _ = _lights(tmp_path)
    svc = Daemon1Service(ConfigStore(tmp_path), lambda: {}, keyboard_lights=lights)
    await svc.set_keyboard_light(HUNTSMAN, [], -1, "wave")
    assert [r.cmd_id for r in log if r != "closed"] == [0x02]
    st = await svc.keyboard_light(HUNTSMAN)
    assert st["effect"].value == "wave" and st["effects"].signature == "as"
    with pytest.raises(DBusError):
        await svc.set_keyboard_light(HUNTSMAN, [], -1, "breath")  # needs a colour
