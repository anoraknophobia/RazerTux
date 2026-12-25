"""Razer Naga V2 Pro: read commands, write commands and device mode.

Byte layouts follow OpenRazer (driver/razerchromacommon.c, razermouse_driver.c)
for USB_DEVICE_ID_RAZER_NAGA_V2_PRO_WIRED/WIRELESS: transaction id 0x1F everywhere.
The generic parts (firmware, serial, dpi, battery, idle time, ...) come from
RazerMouse and the device database; this class keeps what was verified on the
hardware: onboard DPI stages via 0x04/0x83 with 1-based ids, repair_active_stage,
device mode, the NOSTORE storage byte for set_dpi and per-LED lighting (0x0F/0x02).
"""
import struct

from ..config.model import SCROLL_FEATURES, LightingZone
from ..devices.db import DeviceInfo, load_devices
from . import commands as C
from . import naga_scroll_curve as CURVE
from .mouse import RazerMouse
from .report import build_report
from .transport import NAGA_V3_PRO_PIDS, Transport

VARSTORE = 0x01
NOSTORE = 0x00
TXN = 0x1F

# LED ids (OpenRazer razercommon.h: SCROLL_WHEEL_LED, LOGO_LED, BACKLIGHT_LED)
SCROLL = 0x01
LOGO = 0x04
THUMB = 0x05
ZONE_LED = {"logo": LOGO, "scroll": SCROLL, "thumb": THUMB}

# Defaults OpenRazer does not expose per call (documented, see docs/hardware-notes.md)
WAVE_DIRECTION = 1  # 0x01 = right/left per firmware; OpenRazer accepts 0x00..0x02
REACTIVE_SPEED = 2  # OpenRazer: 0x01 (fast) .. 0x04 (slow)

# Set commands whose effect survives a replug: either they have NO varstore/storage
# argument in their layout, or the firmware ignores NOSTORE (set_dpi, see
# docs/hardware-notes.md). The daemon writes the backup's values back on a clean
# shutdown; restore_backup() writes them back on request.
PERSISTENT_COMMANDS = {
    "set_dpi": True,                   # NOSTORE not honoured on hardware
    "set_dpi_stages": True,            # untested, treated like set_dpi
    "set_poll_rate": True,             # class 0x00 id 0x05, 1 arg (rate byte)
    "set_idle_time": True,             # class 0x07 id 0x03, 2 args (seconds BE16)
    "set_low_battery_threshold": True,  # class 0x07 id 0x01, 1 arg (raw 0x0C..0x3F)
    "set_scroll_mode": True,           # Naga V3 Pro only, always VARSTORE
    "set_scroll_acceleration": True,   # Naga V3 Pro only, always VARSTORE
    "set_scroll_smart_reel": True,     # Naga V3 Pro only, always VARSTORE
}

# preset id of scroll wheel stage 1-6 (Ultra-fine, Standard, Distinct, Adaptive, Smooth, Custom)
SCROLL_PRESETS = bytes([0x83, 0x81, 0x82, 0x84, 0x85, 0x86])

_EFFECTS = ("off", "static", "breath", "spectrum", "wave", "reactive")


def _check_dpi(value: int) -> None:
    if not isinstance(value, int) or not 100 <= value <= 30000:
        raise ValueError(f"DPI {value!r} outside 100-30000")


def _led(zone: str | int) -> int:
    """Zone name ("logo", "scroll", "thumb") or raw LED id."""
    return ZONE_LED[zone] if isinstance(zone, str) else zone


class NagaV2Pro(RazerMouse):
    PERSISTENT_COMMANDS = PERSISTENT_COMMANDS

    def __init__(self, transport: Transport, info: DeviceInfo | None = None,
                 pid: int | None = None):
        """``NagaV2Pro(transport)`` uses the database entry ``naga_v2_pro``;
        ``make_mouse`` passes the (flattened) info explicitly."""
        super().__init__(info if info is not None else load_devices()["naga_v2_pro"], transport)
        # The Naga V3 Pro repeats x in the last two bytes of a DPI stage entry (read from
        # the mouse); the V2 Pro has 00 00 there, as Synapse writes it.
        self.is_v3_pro = self._stage_repeats_x = pid in NAGA_V3_PRO_PIDS

    def _raw(self, cmd_class: int, cmd_id: int, args: bytes, size: int) -> bytes:
        report = build_report(cmd_class, cmd_id, args, size=size, txn=TXN)
        return self._t.query(report).args

    def _run(self, built: tuple[int, int, bytes, int]) -> bytes:
        """Send a commands.py builder result and return the response args."""
        return self._raw(*built)

    def _read(self, name: str, *builder_args):
        """Send builder ``name`` and run its PARSER on the response."""
        return C.PARSERS[name](self._run(C.BUILDERS[name](*builder_args)))

    # -- capabilities: lighting zones are this model's own (logo, scroll, thumb) --

    def supports(self, feature: str) -> bool:
        parts = feature.split(":")
        if parts[0] in ("brightness", "set_brightness") and len(parts) == 2:
            return parts[1] in ZONE_LED
        if parts[0] == "set_effect" and len(parts) == 3:
            return parts[1] in ZONE_LED and parts[2] in _EFFECTS
        if feature in ("device_mode", "set_device_mode"):
            return True
        if feature.removeprefix("set_") in SCROLL_FEATURES:
            return self.is_v3_pro
        return super().supports(feature)

    def brightness_zones(self) -> list[str]:
        return list(ZONE_LED)

    def device_mode(self) -> int:
        """0x00 normal, 0x03 driver mode (top buttons as vendor reports)."""
        return self._read("razer_chroma_standard_get_device_mode")[0]

    def set_device_mode(self, mode: int) -> None:
        self._run(C.razer_chroma_standard_set_device_mode(mode))

    def dpi_stages(self) -> tuple[int, list[tuple[int, int]]]:
        """Onboard stage table (class 0x04 id 0x83, the one the back top button
        cycles; 0x86 from OpenRazer only shows one stage on this firmware).
        Entries carry 1-based ids; returns (1-based position of the active id, stages).
        An active id missing from the table is reported as position 1."""
        a = self._raw(0x04, 0x83, bytes([VARSTORE]), 0x26)
        active_id, count = a[1], a[2]
        ids, stages = [], []
        for i in range(count):
            o = 3 + 7 * i
            if o + 5 > len(a):
                break
            ids.append(a[o])
            stages.append(((a[o + 1] << 8) | a[o + 2], (a[o + 3] << 8) | a[o + 4]))
        active = ids.index(active_id) + 1 if active_id in ids else 1
        return active, stages

    def brightness(self, zone: str | int) -> int:
        """zone: "logo"/"scroll"/"thumb" or an LED id (LOGO, SCROLL, THUMB)."""
        return self._read("razer_chroma_extended_matrix_get_brightness", VARSTORE, _led(zone))

    # -- write commands ----------------------------------------------------
    # Every command with a storage argument takes store=NOSTORE by default (RAM
    # only); restore_backup passes VARSTORE to write back what was stored.

    def set_dpi(self, x: int, y: int, *, store: int = NOSTORE) -> None:
        """razer_chroma_misc_set_dpi_xy: class 0x04 id 0x05 size 7."""
        _check_dpi(x)
        _check_dpi(y)
        cls, cid, args, size = C.razer_chroma_misc_set_dpi_xy(store, x, y)
        # OpenRazer's builder always writes VARSTORE; this model's callers choose the
        # storage byte (NOSTORE by default), so only that first byte is replaced.
        self._raw(cls, cid, bytes([store]) + args[1:], size)

    def set_dpi_stages(self, active: int, stages: list[tuple[int, int]], *,
                       store: int = NOSTORE) -> None:
        """razer_chroma_misc_set_dpi_stages: class 0x04 id 0x06 size 0x26.
        active and stage ids are 1-based (as Synapse writes them; 0-based ids made the
        back top button land on an invalid stage); 1-5 stages, 100-30000 in steps of 50."""
        if not 1 <= len(stages) <= 5:
            raise ValueError(f"1-5 DPI stages allowed, not {len(stages)}")
        if not 1 <= active <= len(stages):
            raise ValueError(f"active stage {active} outside 1-{len(stages)}")
        for x, y in stages:
            for v in (x, y):
                _check_dpi(v)
                if v % 50:
                    raise ValueError(f"DPI {v} is not a multiple of 50")
        args = bytearray([store, active, len(stages)])
        for i, (x, y) in enumerate(stages):
            tail = (x >> 8, x & 0xFF) if self._stage_repeats_x else (0, 0)
            args += bytes([i + 1, x >> 8, x & 0xFF, y >> 8, y & 0xFF, *tail])  # 1-based ids
        self._raw(0x04, 0x06, bytes(args), 0x26)

    # -- Naga V3 Pro scroll wheel: three modes instead of the V2 Pro's stages ------------
    # From OpenRazer pull requests #2904/#2945, where owners checked it on the mouse (wired
    # and dongle). Always VARSTORE, like OpenRazer.

    def _v3_scroll(self, cmd_id: int, value: int = 0, size: int = 2) -> int:
        if not self.is_v3_pro:
            raise ValueError("only the Naga V3 Pro has scroll wheel modes")
        return self._raw(0x02, cmd_id, bytes([VARSTORE, value]), size)[1]

    def scroll_mode(self) -> int:
        """0 tactile, 1 free spinning, 2 precision tactile."""
        return self._v3_scroll(0xB0)

    def set_scroll_mode(self, mode: int) -> None:
        if type(mode) is not int or mode not in (0, 1, 2):
            raise ValueError(f"scroll wheel mode {mode!r} outside 0-2")
        self._v3_scroll(0x30, mode)

    def scroll_acceleration(self) -> bool:
        return bool(self._v3_scroll(0x96))

    def set_scroll_acceleration(self, enabled: bool) -> None:
        self._v3_scroll(0x16, int(bool(enabled)))

    def scroll_smart_reel(self) -> bool:
        return bool(self._v3_scroll(0x97))

    def set_scroll_smart_reel(self, enabled: bool) -> None:
        self._v3_scroll(0x17, int(bool(enabled)), 0x50)  # this model wants the full block

    # -- scroll wheel stages (class 0x15, from a Synapse capture, 2026-10-27) --

    def scroll_stage(self) -> int:
        """Active scroll wheel stage 1-6: class 0x15 id 0x80 [01 00] -> [01 slot]."""
        return self._raw(0x15, 0x80, bytes([VARSTORE, 0]), 2)[1]

    def set_scroll_stage(self, slot: int) -> None:
        """Make stage ``slot`` (1-6) active, as Synapse does: class 0x15 id 0x00
        [01 slot]. Like the front top button, the mouse keeps the stage; it confirms
        with the usual 05 3a notification."""
        if type(slot) is not int or not 1 <= slot <= 6:
            raise ValueError(f"scroll stage {slot!r} outside 1-6")
        self._raw(0x15, 0x00, bytes([VARSTORE, slot]), 2)

    def set_scroll_stage_list(self, slot: int) -> None:
        """Write the list of all six stages, as Synapse does for the wireless dongle, and make
        ``slot`` active: class 0x15 id 0x07 [01 slot 06, preset id of each stage]. A mouse
        whose list is shorter refuses the missing stages (#15)."""
        if type(slot) is not int or not 1 <= slot <= 6:
            raise ValueError(f"scroll stage {slot!r} outside 1-6")
        self._raw(0x15, 0x07, bytes([VARSTORE, slot, len(SCROLL_PRESETS)]) + SCROLL_PRESETS, 9)

    def set_custom_scroll(self, tension: int, steps: int) -> None:
        """Write the "Custom" scroll wheel stage (slot 6) the way Synapse does: header
        0x15/0x09 with steps and tension, settings 0x15/0x03 with 180/steps, then the haptic
        curve in ten 0x15/0x04 packets (naga_scroll_curve). Tension 0-100, steps 8-96 (the
        Synapse slider ranges). Stored in the mouse; the mouse switches to Custom.
        EXPERIMENTAL: reproduced from captures, see docs/hardware-notes.md."""
        if type(tension) is not int or not 0 <= tension <= 100:
            raise ValueError(f"tension {tension!r} outside 0-100")
        if type(steps) is not int or not 8 <= steps <= 96:
            raise ValueError(f"steps {steps!r} outside 8-96")
        self._raw(0x15, 0x09, bytes([VARSTORE, 0x28, 0x06, 0x01, 0x01, steps, tension, steps, tension])
                  + bytes.fromhex("00000a5632645b566400ffff0000095632645a566400ffff"), 0x50)
        angle = struct.pack("<f", 180 / steps)
        self._raw(0x15, 0x03, bytes([VARSTORE, 0x06, 0x01, 0x01, 0, 0, 0, 0]) + angle + bytes(4)
                  + angle + bytes.fromhex("002100200003"), 0x50)
        width, height = 360 / steps, tension / 100
        for seg, shape in ((1, CURVE.SEGMENT_1), (2, CURVE.SEGMENT_2), (3, CURVE.SEGMENT_3)):
            points = shape if seg == 3 else [(x * width, y * height) for x, y in shape]
            for off in range(0, len(points), 8):
                chunk = points[off:off + 8]
                data = b"".join(struct.pack("<ff", x, y) for x, y in chunk)
                self._raw(0x15, 0x04, bytes([VARSTORE, 0x06, seg, 0, off, 0, len(chunk)]) + data, 0x50)

    def repair_active_stage(self) -> tuple[int, int] | None:
        """Onboard stage table (class 0x04 id 0x83 VARSTORE, the one the back top
        button cycles; entries carry 1-based stage ids). If the active id is not in
        the table, make the first stage active again (VARSTORE, entries unchanged).
        Seen on hardware: active 0x0b with 5 stages, the mouse then ran at 52582 DPI.
        Returns the active stage's (x, y), or None if the table is unusable."""
        a = self._raw(0x04, 0x83, bytes([VARSTORE]), 0x26)
        if len(a) < 3:
            return None
        active, count = a[1], a[2]
        if not 1 <= count <= 5 or len(a) < 3 + 7 * count:
            return None
        entries = [a[3 + 7 * i: 10 + 7 * i] for i in range(count)]
        dpis = {e[0]: ((e[1] << 8) | e[2], (e[3] << 8) | e[4]) for e in entries}
        if not all(100 <= v <= 30000 for xy in dpis.values() for v in xy):
            return None
        if active in dpis:
            return dpis[active]
        first = entries[0][0]
        self._raw(0x04, 0x06, bytes([VARSTORE, first, count]) + b"".join(entries), 0x26)
        return dpis[first]

    def set_brightness(self, zone: str | int, value: int, *, store: int = NOSTORE) -> None:
        """razer_chroma_extended_matrix_brightness: class 0x0F id 0x04 size 3."""
        if not isinstance(value, int) or not 0 <= value <= 255:
            raise ValueError(f"brightness {value!r} outside 0-255")
        self._run(C.razer_chroma_extended_matrix_brightness(store, _led(zone), value))

    def set_effect(self, zone: str | int, lz: LightingZone, *, store: int = NOSTORE) -> None:
        """razer_chroma_extended_matrix_effect_*: class 0x0F id 0x02 (OpenRazer's per-LED
        path for this model). Wave and spectrum take no colour."""
        led = _led(zone)
        eff, rgb = lz.effect, tuple(lz.color)
        if eff == "off":
            built = C.razer_chroma_extended_matrix_effect_none(store, led)
        elif eff == "static":
            built = C.razer_chroma_extended_matrix_effect_static(store, led, rgb)
        elif eff == "breath":
            built = C.razer_chroma_extended_matrix_effect_breathing_single(store, led, rgb)
        elif eff == "spectrum":
            built = C.razer_chroma_extended_matrix_effect_spectrum(store, led)
        elif eff == "wave":
            built = C.razer_chroma_extended_matrix_effect_wave(store, led, WAVE_DIRECTION)
        elif eff == "reactive":
            built = C.razer_chroma_extended_matrix_effect_reactive(store, led, REACTIVE_SPEED, rgb)
        else:
            raise ValueError(f"unknown effect {eff!r}")
        self._run(built)
