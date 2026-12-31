"""Razer keyboards (untested): a laser-style picture, the lighting and the recorder.

RazerTux never reads keyboard input: the page shows what the device data tells (name, USB
ID, a picture of the probable form factor), sets one effect and the brightness through the
daemon (experimental) and opens the device recorder. The form factor is guessed from the
model name; the picture is a generic ANSI layout of that size, not the exact keyboard."""
from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QT_TRANSLATE_NOOP, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPalette
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QColorDialog, QComboBox, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QSlider, QVBoxLayout, QWidget,
)

from razertux.devices.db import by_pid_any
from razertux.gui.laser import laserize
from razertux.gui.widgets import Card, description
from razertux.razer.keyboard import COLOUR_EFFECTS
from razertux.recorder.discover import FoundDevice

FORM_FACTORS = ("full", "tkl", "75", "60")
Key = tuple[float, float, float, float]  # x, y, width, height in key units


def form_factor(name: str) -> str:
    """Probable size from the model name: "60" (Mini), "75" (75 %, laptops), "tkl"
    (Tenkeyless) or "full"."""
    n = f" {name.casefold()} "
    if " mini " in n or "60%" in n or " 60 " in n:
        return "60"
    if "75%" in n or " 75 " in n or " blade " in n or "laptop" in n:
        return "75"
    if "tenkeyless" in n or " tkl " in n or " te " in n:
        return "tkl"
    return "full"


def _row(x: float, y: float, widths: list[float]) -> list[Key]:
    keys = []
    for w in widths:
        if w > 0:
            keys.append((x, y, w, 1.0))
        x += abs(w)
    return keys


def _main(y: float) -> list[Key]:
    """The alphanumeric block (5 rows, 15 units wide); negative widths are gaps."""
    return (_row(0, y, [1] * 13 + [2])
            + _row(0, y + 1, [1.5] + [1] * 12 + [1.5])
            + _row(0, y + 2, [1.75] + [1] * 11 + [2.25])
            + _row(0, y + 3, [2.25] + [1] * 10 + [2.75])
            + _row(0, y + 4, [1.25] * 3 + [6.25] + [1.25] * 4))


def _f_row() -> list[Key]:
    return _row(0, 0, [1, -1, 1, 1, 1, 1, -0.5, 1, 1, 1, 1, -0.5, 1, 1, 1, 1])


def _nav(x: float) -> list[Key]:
    return (_row(x, 0, [1, 1, 1]) + _row(x, 1.5, [1, 1, 1]) + _row(x, 2.5, [1, 1, 1])
            + _row(x + 1, 4.5, [1]) + _row(x, 5.5, [1, 1, 1]))


def _numpad(x: float) -> list[Key]:
    return (_row(x, 1.5, [1, 1, 1, 1]) + _row(x, 2.5, [1, 1, 1]) + [(x + 3, 2.5, 1, 2)]
            + _row(x, 3.5, [1, 1, 1]) + _row(x, 4.5, [1, 1, 1]) + [(x + 3, 4.5, 1, 2)]
            + _row(x, 5.5, [2, 1]))


def keys_for(form: str) -> list[Key]:
    """Key rectangles of a generic ANSI keyboard of that size."""
    if form == "60":
        return _main(0)
    if form == "75":  # compact: F row, a right column, arrows tucked in (16 units wide)
        return (_row(0, 0, [1] * 16)
                + _row(0, 1, [1] * 13 + [2, 1])
                + _row(0, 2, [1.5] + [1] * 12 + [1.5, 1])
                + _row(0, 3, [1.75] + [1] * 11 + [2.25, 1])
                + _row(0, 4, [2.25] + [1] * 10 + [1.75, 1, 1])
                + _row(0, 5, [1.25] * 3 + [6.25] + [1] * 6))
    keys = _f_row() + _main(1.5)
    keys += _nav(15.25)
    if form == "full":
        keys += _numpad(18.5)
    return keys


def keyboard_svg(form: str) -> str:
    """Line art in the laser asset format (strokes only, ``@ACC@`` = line colour)."""
    keys = keys_for(form)
    w = max(x + kw for x, _y, kw, _h in keys)
    h = max(y + kh for _x, y, _w, kh in keys)
    u, pad = 20.0, 12.0
    rects = "".join(
        f'<rect x="{pad + x * u + 1.5:g}" y="{pad + y * u + 1.5:g}" width="{kw * u - 3:g}" '
        f'height="{kh * u - 3:g}" rx="3" stroke="@ACC@" stroke-width="1"/>'
        for x, y, kw, kh in keys)
    case = (f'<rect x="2" y="2" width="{w * u + 2 * pad - 4:g}" height="{h * u + 2 * pad - 4:g}" '
            f'rx="10" stroke="@ACC@" stroke-width="1.4"/>')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w * u + 2 * pad:g} '
            f'{h * u + 2 * pad:g}">{case}{rects}</svg>')


class KeyboardPicture(QWidget):
    """The generic keyboard of a form factor in the laser look, scaled to fit."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.form = "full"
        self._renderer: QSvgRenderer | None = None
        self.setMinimumHeight(180)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def set_form(self, form: str) -> None:
        self.form = form if form in FORM_FACTORS else "full"
        self._renderer = None
        self.update()

    def changeEvent(self, e) -> None:
        if e.type() == e.Type.PaletteChange:
            self._renderer = None
        super().changeEvent(e)

    def paintEvent(self, _e) -> None:
        if self._renderer is None:
            accent = self.palette().color(QPalette.ColorRole.Highlight).name()
            svg = laserize(keyboard_svg(self.form).replace("@ACC@", accent), accent, None)
            self._renderer = QSvgRenderer(svg.encode("utf-8"))
        size = self._renderer.defaultSize()
        area = QRectF(self.rect()).adjusted(8, 8, -8, -8)
        scale = min(area.width() / size.width(), area.height() / size.height())
        w, h = size.width() * scale, size.height() * scale
        target = QRectF(area.center().x() - w / 2, area.center().y() - h / 2, w, h)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._renderer.render(p, target)


def keyboard_name(dev: FoundDevice) -> str:
    info = by_pid_any(dev.pid)
    return info.name if info is not None else (dev.product or "Razer keyboard")


GetLight = Callable[[int], "dict | None"]
SetLight = Callable[[int, list, int], str]
SetEffect = Callable[[int, str, list], str]
EFFECT_NAMES = (
    ("static", QT_TRANSLATE_NOOP("KeyboardLighting", "Static")),
    ("breath", QT_TRANSLATE_NOOP("KeyboardLighting", "Breathing")),
    ("spectrum", QT_TRANSLATE_NOOP("KeyboardLighting", "Spectrum Cycling")),
    ("wave", QT_TRANSLATE_NOOP("KeyboardLighting", "Wave")),
    ("reactive", QT_TRANSLATE_NOOP("KeyboardLighting", "Reactive")),
    ("none", QT_TRANSLATE_NOOP("KeyboardLighting", "Off")),
)


class KeyboardLighting(QWidget):
    """Effect, colour and brightness of a keyboard, written at once through the daemon."""

    def __init__(self, get_light: GetLight, set_light: SetLight, parent: QWidget | None = None, *,
                 set_effect: SetEffect = lambda pid, effect, rgb: ""):
        super().__init__(parent)
        self._get, self._set, self._set_effect = get_light, set_light, set_effect
        self.pid: int | None = None
        self._has_colour = False
        self.rgb: tuple[int, int, int] = (0, 255, 0)
        self._quiet = False
        self.status = QLabel()
        self.status.setObjectName("mutedText")
        self.status.setWordWrap(True)
        self.effect_label = QLabel(self.tr("Effect"))
        self.effect_combo = QComboBox()
        self.effect_combo.setPlaceholderText("–")
        self.effect_combo.activated.connect(lambda _i: self._on_effect())
        self.colour_label = QLabel(self.tr("Color"))
        self.colour_btn = QPushButton()
        self.colour_btn.setToolTip(self.tr("Choose color"))
        self.colour_btn.setFixedSize(40, 24)
        self.colour_btn.clicked.connect(self._on_colour)
        self.brightness_label = QLabel(self.tr("Brightness"))
        self.brightness = QSlider(Qt.Orientation.Horizontal)
        self.brightness.setRange(0, 100)
        self.brightness_value = QLabel()
        self.brightness_value.setObjectName("sliderValue")
        self.brightness_value.setMinimumWidth(48)
        self.brightness.valueChanged.connect(self._on_brightness)
        self._send_timer = QTimer(self)  # one write per slider movement, not per step
        self._send_timer.setSingleShot(True)
        self._send_timer.setInterval(250)
        self._send_timer.timeout.connect(self._send_brightness)
        row = QHBoxLayout()
        row.addWidget(self.effect_label)
        row.addWidget(self.effect_combo)
        row.addSpacing(24)
        row.addWidget(self.colour_label)
        row.addWidget(self.colour_btn)
        row.addSpacing(24)
        row.addWidget(self.brightness_label)
        row.addWidget(self.brightness_value)
        row.addWidget(self.brightness, 1)
        self.controls = QWidget()
        self.controls.setLayout(row)
        row.setContentsMargins(0, 0, 0, 0)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.controls)
        lay.addWidget(self.status)

    # -- hooks (replaced in tests) ------------------------------------------------
    def _pick_color(self, current: QColor) -> QColor | None:
        c = QColorDialog.getColor(current, self, self.tr("Choose color"))
        return c if c.isValid() else None

    def _reason(self, st: dict | None) -> str:
        if st is None:
            return self.tr("The RazerTux service is not running.")
        if st.get("error"):
            return st["error"]
        return {
            "not_found": self.tr("The lighting interface of this keyboard was not found. "
                                 "Unplug the keyboard and plug it in again."),
            "no_access": self.tr("No access to the lighting interface of this keyboard. Update "
                                 "RazerTux (the update brings the access rule), then unplug the "
                                 "keyboard and plug it in again."),
            "unsupported": self.tr("RazerTux knows no lighting commands for this keyboard."),
        }.get(st.get("reason", ""), "")

    def load(self, pid: int) -> None:
        """Ask the daemon for the keyboard's lighting and show it."""
        self.pid = pid
        self._send_timer.stop()
        st = self._get(pid)
        usable = st is not None and st.get("access") in ("openrazer", "direct")
        colour = usable and bool(st.get("colour"))
        bright = usable and bool(st.get("brightness"))
        # a service from before the update names no effects: colour only
        effects = [str(e) for e in st.get("effects", [])] if usable else []
        self.effect_combo.clear()
        for effect, name in EFFECT_NAMES:
            if effect in effects:
                self.effect_combo.addItem(self.tr(name), effect)
        # -1 ("–"): never set here, and a keyboard cannot be asked for its effect
        self.effect_combo.setCurrentIndex(
            self.effect_combo.findData(st.get("effect", "")) if usable else -1)
        for w in (self.effect_label, self.effect_combo):
            w.setVisible(colour and self.effect_combo.count() > 1)
        self._has_colour = colour
        for w in (self.brightness_label, self.brightness, self.brightness_value):
            w.setVisible(bright)
        self.controls.setVisible(colour or bright)
        if usable:
            rgb = st.get("rgb") or []
            if len(rgb) == 3:
                self.rgb = tuple(int(v) for v in rgb)
            level = int(st.get("level", -1))
            self._quiet = True
            self.brightness.setValue(level if level >= 0 else 100)
            self._quiet = False
            self.status.setText(self.tr("Experimental. Via OpenRazer.") if st["access"] == "openrazer"
                                else self.tr("Experimental. The keyboard keeps the setting itself."))
        else:
            self.status.setText(self._reason(st))
        self._show()

    def _effect(self) -> str:
        return self.effect_combo.currentData() or "static"

    def _show(self) -> None:
        for w in (self.colour_label, self.colour_btn):
            w.setVisible(self._has_colour and self._effect() in COLOUR_EFFECTS)
        self.colour_btn.setStyleSheet(
            "QPushButton { background: rgb(%d, %d, %d); border: 1px solid #888; }" % self.rgb)
        self.brightness_value.setText(f"{self.brightness.value()} %")

    def _apply(self, rgb: list[int], level: int) -> None:
        if self.pid is not None:
            self._report(self._set(self.pid, rgb, level))

    def _apply_effect(self) -> None:
        if self.pid is not None:
            effect = self._effect()
            self._report(self._set_effect(self.pid, effect,
                                          list(self.rgb) if effect in COLOUR_EFFECTS else []))

    def _on_effect(self) -> None:
        self._show()
        self._apply_effect()

    def _report(self, err: str) -> None:
        if err:
            self.status.setText(self.tr("Could not set the lighting: %1").replace("%1", err))

    def _on_colour(self) -> None:
        c = self._pick_color(QColor(*self.rgb))
        if c is None:
            return
        self.rgb = (c.red(), c.green(), c.blue())
        self._show()
        if self._effect() == "static":  # also understood by a service from before the update
            self._apply(list(self.rgb), -1)
        else:
            self._apply_effect()

    def _on_brightness(self, _value: int) -> None:
        self._show()
        if not self._quiet:
            self._send_timer.start()

    def _send_brightness(self) -> None:
        self._apply([], self.brightness.value())


class KeyboardPage(QWidget):
    """What RazerTux knows about a connected Razer keyboard, its lighting and "Record this keyboard"."""

    recordRequested = Signal(object)  # FoundDevice

    def __init__(self, parent: QWidget | None = None, *,
                 get_light: GetLight = lambda pid: None,
                 set_light: SetLight = lambda pid, rgb, level: "",
                 set_effect: SetEffect = lambda pid, effect, rgb: ""):
        super().__init__(parent)
        self.device: FoundDevice | None = None
        card = Card(self.tr("Keyboard (untested)"))
        self.title = QLabel()
        self.title.setObjectName("activeName")
        font = self.title.font()
        font.setPointSize(max(font.pointSize(), 9) * 2)
        self.title.setFont(font)
        self.details = QLabel()
        self.details.setObjectName("mutedText")
        self.picture = KeyboardPicture()
        card.add(self.title)
        card.add(self.details)
        card.add(description(self.tr(
            "RazerTux can set a lighting effect and the brightness of this keyboard; most models "
            "have not been tested yet, and it never reads what you type. The picture shows a "
            "typical keyboard of this size, not the exact model. Recording the keyboard helps "
            "to support it better: the recorder collects its keys and device data and opens a "
            "prefilled report on GitHub.")))
        card.add(self.picture)
        light = Card(self.tr("Lighting"))
        self.lighting = KeyboardLighting(get_light, set_light, set_effect=set_effect)
        light.add(self.lighting)
        self.record_btn = QPushButton(self.tr("Record this keyboard …"))
        self.record_btn.clicked.connect(lambda _=False: self.device is not None
                                        and self.recordRequested.emit(self.device))
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.record_btn)
        card.add(row)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(16)
        lay.addWidget(light)
        lay.addWidget(card, 1)

    def set_device(self, dev: FoundDevice) -> None:
        self.device = dev
        name = keyboard_name(dev)
        form = form_factor(name)
        self.title.setText(name)
        sizes = {"full": self.tr("full size"), "tkl": self.tr("tenkeyless"),
                 "75": self.tr("75 %"), "60": self.tr("60 %")}
        self.details.setText(self.tr("USB ID %1 · probably %2").replace(
            "%1", f"{dev.vid:04x}:{dev.pid:04x}").replace("%2", sizes[form]))
        self.picture.set_form(form)
        self.lighting.load(dev.pid)


def connected_keyboards(list_devices: Callable[[], list[FoundDevice]]) -> list[FoundDevice]:
    """Connected Razer devices the database lists as keyboards (sysfs only, no access)."""
    out = []
    for dev in list_devices():
        info = by_pid_any(dev.pid)
        if info is not None and info.kind == "keyboard":
            out.append(dev)
    return out
