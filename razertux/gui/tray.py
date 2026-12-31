"""System tray icon: profile switch, battery, window toggle, restore."""
from __future__ import annotations

from PySide6.QtCore import QT_TRANSLATE_NOOP, QCoreApplication, QObject, Signal
from PySide6.QtGui import QAction, QActionGroup, QIcon
from PySide6.QtWidgets import QMenu, QMessageBox, QSystemTrayIcon, QWidget

from razertux.config.model import NAGA_MODEL
from razertux.gui.dbus_client import DaemonClient, DaemonError
from razertux.gui.labels import battery_text
from razertux.gui.language import add_language_menu
from razertux import APP_NAME
from razertux.gui.mouse_scene import ASSETS

# German names for the field names restore_backup() reports as failed
_FIELD_NAMES = {
    "poll_rate": QT_TRANSLATE_NOOP("TrayIcon", "Polling rate"),
    "dpi_stages": QT_TRANSLATE_NOOP("TrayIcon", "Sensitivity stages"),
    "dpi": QT_TRANSLATE_NOOP("TrayIcon", "DPI"),
    "brightness.logo": QT_TRANSLATE_NOOP("TrayIcon", "Logo brightness"),
    "brightness.scroll": QT_TRANSLATE_NOOP("TrayIcon", "Scroll wheel brightness"),
    "brightness.thumb": QT_TRANSLATE_NOOP("TrayIcon", "Thumb grid brightness"),
    "idle_time": QT_TRANSLATE_NOOP("TrayIcon", "Idle time"),
    "low_battery_threshold": QT_TRANSLATE_NOOP("TrayIcon", "Low power threshold"),
    "scroll_mode": QT_TRANSLATE_NOOP("TrayIcon", "Scroll wheel mode"),
    "scroll_acceleration": QT_TRANSLATE_NOOP("TrayIcon", "Scroll acceleration"),
    "scroll_smart_reel": QT_TRANSLATE_NOOP("TrayIcon", "Scroll wheel Smart Reel"),
}


def _tr(text: str) -> str:
    return QCoreApplication.translate("TrayIcon", text)


def app_icon() -> QIcon:
    """The RazerTux penguin (bundled SVG, the same file as the installed hicolor icon).
    Its white belly and green eyes keep it visible on dark and light panels alike."""
    return QIcon(str(ASSETS / "razertux.svg"))


class TrayIcon(QSystemTrayIcon):
    toggleWindowRequested = Signal()
    showWindowRequested = Signal()
    quitRequested = Signal()
    themeRequested = Signal(str)  # "synapse" | "system"
    languageRequested = Signal(str)  # Settings.language
    osdRequested = Signal(bool)  # Settings.osd
    batteryIconRequested = Signal(bool)  # Settings.battery_icon
    lightsOffRequested = Signal(bool)  # Settings.lights_off_locked
    updateCheckRequested = Signal(bool)  # Settings.update_check
    updateRequested = Signal()  # "Update available" clicked
    recordRequested = Signal()  # "Record device…" (the device recorder wizard)

    def __init__(self, client: DaemonClient, parent: QObject | None = None,
                 dialog_parent: QWidget | None = None):
        super().__init__(app_icon(), parent)
        self.client = client
        self._dialog_parent = dialog_parent
        self._theme = "synapse"
        self._language = "system"
        self._osd = True
        self._battery_icon = True
        self._lights_off = False
        self._update_check = True
        self._update: str | None = None  # newer version on GitHub
        self._language_menu: QMenu | None = None
        self.setToolTip(APP_NAME)
        self.menu = QMenu()
        self.menu.aboutToShow.connect(self.rebuild_menu)
        self.setContextMenu(self.menu)
        self.activated.connect(self._on_activated)
        self._restore_model = NAGA_MODEL  # whose backup the flat menu entry restores
        self._rebuilding = self._rebuild_again = False
        client.profileChanged.connect(lambda *_: self.rebuild_menu())
        client.statusChanged.connect(lambda *_: self.rebuild_menu())
        client.devicesChanged.connect(self.rebuild_menu)
        client.available.connect(lambda _u: self.rebuild_menu())
        self.rebuild_menu()

    def _on_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:  # left click
            self.toggleWindowRequested.emit()

    # -- hooks (replaced in tests) --------------------------------------------
    def _confirm(self, title: str, text: str) -> bool:
        return QMessageBox.question(self._dialog_parent, title, text) == QMessageBox.StandardButton.Yes

    def _info(self, title: str, text: str) -> None:
        QMessageBox.information(self._dialog_parent, title, text)

    def set_theme_checked(self, name: str) -> None:
        self._theme = name
        self.rebuild_menu()

    def set_osd_checked(self, on: bool) -> None:
        self._osd = on
        self.rebuild_menu()

    def set_battery_icon_checked(self, on: bool) -> None:
        self._battery_icon = on
        self.rebuild_menu()

    def set_lights_off_checked(self, on: bool) -> None:
        self._lights_off = on
        self.rebuild_menu()

    def set_update_check_checked(self, on: bool) -> None:
        self._update_check = on
        self.rebuild_menu()

    def set_update(self, version: str | None) -> None:
        self._update = version
        self.rebuild_menu()

    def set_language_checked(self, name: str) -> None:
        self._language = name
        self.rebuild_menu()

    # -- menu -----------------------------------------------------------------
    def rebuild_menu(self) -> None:
        # a daemon call inside the rebuild can emit available(False) and so call us
        # again synchronously: run that rebuild after this one instead of in between
        if self._rebuilding:
            self._rebuild_again = True
            return
        self._rebuilding = True
        try:
            for _ in range(3):  # bounded: a flapping daemon must not hang the GUI
                self._rebuild_again = False
                self._rebuild_menu()
                if not self._rebuild_again:
                    break
        finally:
            self._rebuilding = False

    def _rebuild_menu(self) -> None:
        m = self.menu
        if self._language_menu is not None:  # clear() keeps submenus alive
            try:
                self._language_menu.deleteLater()
            except RuntimeError:  # already gone
                pass
            self._language_menu = None
        m.clear()
        if self._update:
            m.addAction(self.tr("Update available: %1").replace("%1", self._update)).triggered.connect(
                lambda _=False: self.updateRequested.emit())
            m.addSeparator()
        flat = True
        try:
            flat = self._add_daemon_entries(m)
        except DaemonError:  # daemon going away mid-rebuild (e.g. restart)
            m.clear()
            m.addAction(self.tr("Service not running")).setEnabled(False)
        m.addSeparator()
        colours = m.addAction(self.tr("Use system colors"))
        colours.setCheckable(True)
        colours.setChecked(self._theme == "system")
        colours.triggered.connect(lambda on: self.themeRequested.emit("system" if on else "synapse"))
        osd = m.addAction(self.tr("On-screen display"))
        osd.setCheckable(True)
        osd.setChecked(self._osd)
        osd.triggered.connect(lambda on: self.osdRequested.emit(on))
        battery = m.addAction(self.tr("Battery icon"))
        battery.setCheckable(True)
        battery.setChecked(self._battery_icon)
        battery.triggered.connect(lambda on: self.batteryIconRequested.emit(on))
        lights = m.addAction(self.tr("Mouse lighting off while the screen is locked"))
        lights.setCheckable(True)
        lights.setChecked(self._lights_off)
        lights.triggered.connect(lambda on: self.lightsOffRequested.emit(on))
        updates = m.addAction(self.tr("Check for updates"))
        updates.setCheckable(True)
        updates.setChecked(self._update_check)
        updates.triggered.connect(lambda on: self.updateCheckRequested.emit(on))
        self._language_menu = add_language_menu(m, self._language, self.languageRequested.emit)
        m.addAction(self.tr("Record device…")).triggered.connect(lambda _=False: self.recordRequested.emit())
        m.addAction(self.tr("Open window")).triggered.connect(lambda _=False: self.showWindowRequested.emit())
        if flat:  # with several devices every submenu restores its own mouse
            m.addAction(self.tr("Restore original state")).triggered.connect(
                lambda _=False: self.restore_original())
        m.addSeparator()
        m.addAction(self.tr("Quit")).triggered.connect(lambda _=False: self.quitRequested.emit())

    def _add_daemon_entries(self, m: QMenu) -> bool:
        """Fill the daemon part of the menu; False if it is one submenu per device
        (several connected mice), True for the flat single-device menu."""
        if not self.client.is_available:
            m.addAction(self.client.unavailable_text()).setEnabled(False)
            return True
        devices = self.client.devices()
        connected = [d for d in devices if d[3]]
        if len(connected) >= 2:
            for model, name, _connection, _up in connected:
                self._add_profiles(m.addMenu(name), model, restore=True)
            return False
        # one connected mouse (or none: show the Naga's state, as before)
        model = connected[0][0] if connected else (devices[0][0] if devices else NAGA_MODEL)
        if not connected and any(d[0] == NAGA_MODEL for d in devices):
            model = NAGA_MODEL
        self._restore_model = model
        self._add_profiles(m, model)
        return True

    def _add_profiles(self, m: QMenu, model: str, restore: bool = False) -> None:
        active = self.client.active_profile(model)
        group = QActionGroup(m)
        group.setExclusive(True)
        profiles = self.client.list_profiles(model)
        names = dict(profiles)
        m.addAction(self.tr("Active profile: %1").replace("%1", names.get(active, active))).setEnabled(False)
        for pid, name in profiles:
            a = m.addAction(name)
            a.setCheckable(True)
            a.setChecked(pid == active)
            group.addAction(a)
            a.triggered.connect(lambda _=False, pid=pid: self.client.activate_profile(pid, model))
        m.addSeparator()
        m.addAction(battery_text(self.client.status(model))).setEnabled(False)
        if restore:
            m.addAction(self.tr("Restore original state")).triggered.connect(
                lambda _=False: self.restore_original(model))

    def menu_texts(self) -> list[str]:
        return [a.text() for a in self.menu.actions() if not a.isSeparator()]

    def restore_original(self, model: str | None = None) -> None:
        model = model or self._restore_model
        if not self._confirm(self.tr("Restore original state"),
                             self.tr("The backed-up original values are written back to the "
                                     "mouse: DPI, sensitivity stages, polling rate, brightness "
                                     "and power settings (idle time, low power threshold). "
                                     "Effects and colors are not included – they come back when "
                                     "you unplug and replug the mouse. Continue?")):
            return
        try:
            failed = self.client.restore_original(model)
        except DaemonError as e:
            self._info(self.tr("Restore failed"), str(e))
            return
        if failed is None:
            self._info(self.tr("Cannot restore"), self.tr("The service is not running."))
        elif failed:
            names = ", ".join(_tr(_FIELD_NAMES[f]) if f in _FIELD_NAMES else f for f in failed)
            self._info(self.tr("Partially restored"),
                       self.tr("The following settings could not be restored:") + f"\n{names}")
        else:
            self._info(self.tr("Restored"), self.tr("The original settings were written back."))
