"""Main window: profile header, layer toggle and the tab area (Synapse style)."""
from __future__ import annotations

import copy

from PySide6.QtCore import QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QMainWindow, QMessageBox, QPushButton, QStackedWidget, QTabWidget, QVBoxLayout,
    QWidget,
)

from razertux import APP_NAME
from razertux.config.model import NAGA_MODEL, DefaultAction, Profile, default_profile, validate
from razertux.config.store import ConfigStore
from razertux.gui.about import AboutDialog
from razertux.gui.action_dialog import ActionDialog
from razertux.gui.buttons_tab import ButtonsTab
from razertux.gui.dbus_client import DaemonClient
from razertux.gui.device_actions import DeviceActions, device_info
from razertux.gui.device_access import DeviceAccessMenu, banner_text
from razertux.gui.device_bar import DeviceBar, make_banner
from razertux.gui.header import HeaderBar
from razertux.gui.keyboard_view import KeyboardPage
from razertux.gui.language import (
    add_language_menu, check_language, make_language_combo, select_language,
)
from razertux.gui.lighting_tab import LightingTab
from razertux.gui.macro_tab import MacroTab
from razertux.gui.performance_tab import PerformanceTab
from razertux.gui.power_tab import PowerTab
from razertux.gui.profile_actions import ProfileActions
from razertux.gui.recorder_wizard import open_recorder
from razertux.gui.scroll_tab import ScrollTab
from razertux.hw.buttons import ButtonId
from razertux.recorder.discover import list_razer_devices

POWER_FIELDS = ("battery_osd", "idle_time", "low_battery_threshold",  # GUI-owned settings
                "scroll_stage_names", "dpi_limit")


class MainWindow(QMainWindow, ProfileActions, DeviceActions):
    themeRequested = Signal(str)  # "synapse" | "system"
    languageRequested = Signal(str)  # Settings.language

    def __init__(self, store: ConfigStore, client: DaemonClient, parent: QWidget | None = None):
        super().__init__(parent)
        self.store, self.client = store, client
        self.hide_on_close = False  # set by the app when a tray icon is running
        self.layer = "standard"
        self.macros = store.load_macros()
        self.settings = store.load_settings()
        self._settings_baseline = self._power_dict()
        self.model = self._initial_model()  # the mouse shown (device bar)
        self.profiles, self.info = store.for_model(self.model), device_info(self.model)
        self._remap_enabled = False
        self.profile: Profile = default_profile()
        self._baseline: dict = {}
        self._macros_baseline: dict = self._macro_dicts()
        self._active_id = ""
        self._daemon_errors: list[str] = []
        self._current_errors: list[str] = []
        self._dismissed_errors: list[str] = []
        self._build()
        self.client.available.connect(self._on_available)
        self.client.statusChanged.connect(lambda m, st: m == self.model and self._on_status(st))
        self.client.profileChanged.connect(lambda m, pid: m == self.model and self._on_active_changed(pid))
        self.client.devicesChanged.connect(self._refresh_devices)
        self._enter_device()
        self._on_available(client.is_available)

    # -- construction --------------------------------------------------------
    def _build(self) -> None:
        self.header = HeaderBar({
            "new": self.new_profile, "rename": self.rename_profile, "duplicate": self.duplicate_profile,
            "delete": self.delete_profile, "export": self.export_profile, "import": self.import_profile,
            "read_mouse": self.read_from_mouse, "activate": self.activate_current,
            "record": lambda: open_recorder(self, self.client)})
        self.profile_combo, self.activate_btn = self.header.profile_combo, self.header.activate_btn
        self.dpi_label, self.battery_label = self.header.dpi_label, self.header.battery_label
        self.profile_combo.activated.connect(lambda _i: self.select_profile(self.profile_combo.currentData()))

        self._no_daemon_text = self.tr(
            "The service (razertuxd) is not running. Changes are saved but only applied once "
            "the service starts.")
        self.banner = make_banner(self._no_daemon_text)
        self.openrazer_banner = make_banner("")
        self.errors_banner = make_banner("", "#8a5a00")
        self.errors_dismiss = QPushButton(self.tr("Dismiss"), self.errors_banner)
        self.errors_dismiss.clicked.connect(lambda _=False: self._dismiss_errors())
        self.errors_banner.layout().addWidget(self.errors_dismiss)

        self.device_bar = DeviceBar(self.client)
        self.device_bar.deviceChanged.connect(self.choose_mouse)
        self.device_bar.keyboardChosen.connect(self.show_keyboard)
        self.device_bar.remapToggled.connect(self.set_remap_enabled)
        self.buttons_tab = ButtonsTab(self.profiles, self.client.reload)
        self.buttons_tab.bindingClicked.connect(self.edit_binding)
        self.buttons_tab.layerChanged.connect(self.set_layer)
        self.buttons_tab.learnRequested.connect(self.learn_button)
        self.mouse_view = self.buttons_tab.mouse_view
        self.performance_tab, self.lighting_tab, self.power_tab = PerformanceTab(), LightingTab(), PowerTab()
        self.scroll_tab = ScrollTab()
        self.scroll_tab.stageRequested.connect(lambda slot: self.client.set_scroll_stage(slot, self.model))
        self.scroll_tab.customRequested.connect(
            lambda tension, steps: self.client.set_custom_scroll(tension, steps, self.model))
        for tab in (self.performance_tab, self.lighting_tab, self.power_tab, self.scroll_tab):
            tab.changed.connect(self._update_dirty)
        self.macro_tab = MacroTab(self.macros, self._all_profiles)
        self.macro_tab.changed.connect(self._refresh)
        self.macro_tab.macroDeleted.connect(self._on_macro_deleted)
        self.tabs = QTabWidget()  # filled per mouse (_show_tabs)
        self.tab_pages = {"buttons": (self.buttons_tab, self.tr("CUSTOMIZE")),
                          "performance": (self.performance_tab, self.tr("PERFORMANCE")),
                          "scroll": (self.scroll_tab, self.tr("SCROLL WHEEL")),
                          "lighting": (self.lighting_tab, self.tr("LIGHTING")),
                          "power": (self.power_tab, self.tr("POWER")), "macros": (self.macro_tab, self.tr("MACROS"))}
        self.power_tab.load(self.settings)
        self.scroll_tab.load(self.settings)
        self.performance_tab.load_settings(self.settings)
        view = self.menuBar().addMenu(self.tr("View"))
        self.system_colors_action = view.addAction(self.tr("Use system colors"))
        self.system_colors_action.setCheckable(True)
        self.system_colors_action.triggered.connect(
            lambda on: self.themeRequested.emit("system" if on else "synapse"))
        self.language_menu = add_language_menu(view, self.settings.language, self.languageRequested.emit)
        self.device_access = DeviceAccessMenu(view, self.store, self.settings, self.client)
        self.access_actions = self.device_access.actions
        help_menu = self.menuBar().addMenu(self.tr("Help"))
        help_menu.addAction(self.tr("Record device…")).triggered.connect(
            lambda _=False: open_recorder(self, self.client))
        self.about_action = help_menu.addAction(self.tr("About RazerTux"))
        self.about_action.triggered.connect(lambda _=False: self.show_about())

        self.save_btn = QPushButton(self.tr("Save"))
        self.save_btn.clicked.connect(lambda _=False: self.save())
        self.revert_btn = QPushButton(self.tr("Discard"))
        self.revert_btn.clicked.connect(lambda _=False: self.revert())
        self.unsaved_label = QLabel(self.tr("Changes have not been saved yet"))
        self.unsaved_label.setObjectName("unsavedHint")
        self.unsaved_label.hide()
        self.language_combo = make_language_combo(self.settings.language, self.languageRequested.emit)
        footer = QHBoxLayout()
        footer.setContentsMargins(16, 8, 16, 12)
        footer.addWidget(self.language_combo)
        footer.addStretch(1)
        footer.addWidget(self.unsaved_label)
        footer.addSpacing(8)
        footer.addWidget(self.revert_btn)
        footer.addWidget(self.save_btn)

        central = QWidget()
        lay = QVBoxLayout(central)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.header)
        lay.addWidget(self.device_bar)
        for b in (self.banner, self.openrazer_banner, self.errors_banner):
            lay.addWidget(b)
        body = QVBoxLayout()
        body.setContentsMargins(16, 4, 16, 0)
        self.keyboard_page = KeyboardPage(get_light=self.client.keyboard_light, set_light=self.client.set_keyboard_light,
                                          set_effect=self.client.set_keyboard_effect)
        self.keyboard_page.recordRequested.connect(
            lambda dev: open_recorder(self, self.client, device=dev))
        self.stack = QStackedWidget()
        self.stack.addWidget(self.tabs)
        self.stack.addWidget(self.keyboard_page)
        body.addWidget(self.stack)
        lay.addLayout(body, 1)
        lay.addLayout(footer)
        self.setCentralWidget(central)
        self.resize(1100, 800)
        # connected Razer keyboards (sysfs only, untested): pills in the device bar
        self.list_razer_devices = list_razer_devices
        self.keyboard_timer = QTimer(self)
        self.keyboard_timer.setInterval(3000)
        self.keyboard_timer.timeout.connect(self.refresh_keyboards)
        self.keyboard_timer.start()
        self.refresh_keyboards()

    # -- hooks (replaced in tests) --------------------------------------------
    def _warn(self, title: str, text: str) -> None:
        QMessageBox.warning(self, title, text)

    def _confirm(self, title: str, text: str) -> bool:
        return QMessageBox.question(self, title, text) == QMessageBox.StandardButton.Yes

    # -- dirty tracking -------------------------------------------------------
    @property
    def is_dirty(self) -> bool:
        return (self.profile.to_dict() != self._baseline or self._macro_dicts() != self._macros_baseline
                or self._power_dict() != self._settings_baseline)

    def _power_dict(self) -> dict:
        return copy.deepcopy({f: getattr(self.settings, f) for f in POWER_FIELDS})

    def _reload_settings(self) -> None:
        self.settings = self.store.load_settings()
        self._settings_baseline = self._power_dict()
        self.power_tab.load(self.settings)
        self.scroll_tab.load(self.settings)
        self.performance_tab.load_settings(self.settings)

    def set_theme_checked(self, name: str) -> None:
        self.system_colors_action.setChecked(name == "system")

    def set_language_checked(self, name: str) -> None:
        check_language(self.language_menu, name)
        select_language(self.language_combo, name)

    def _macro_dicts(self) -> dict:
        return {k: m.to_dict() for k, m in self.macros.items()}

    def _reload_macros(self) -> None:
        """Replace the working copy (in place, the tab shares the dict) by the saved one."""
        saved = self.store.load_macros()
        self.macros.clear()
        self.macros.update(saved)
        self._macros_baseline = self._macro_dicts()
        if hasattr(self, "macro_tab"):
            self.macro_tab.refresh()

    def _all_profiles(self) -> list[Profile]:
        return [self.profile if p.id == self.profile.id else p for p in self.profiles.list_profiles()]

    def show_about(self) -> None:
        AboutDialog(self).exec()

    def _update_dirty(self) -> None:
        dirty = self.is_dirty
        self.setWindowTitle(f"{APP_NAME} – {self.profile.name}{' *' if dirty else ''}")
        self.save_btn.setEnabled(dirty)
        self.revert_btn.setEnabled(dirty)
        self.unsaved_label.setVisible(dirty and not self.save_btn.isHidden())
        self.save_btn.setObjectName("accentButton" if dirty else "")  # green only when dirty
        self.save_btn.style().unpolish(self.save_btn)
        self.save_btn.style().polish(self.save_btn)
        self.activate_btn.setEnabled(self.profile.id != self._active_id and self.client.is_available)

    def _resolve_unsaved(self) -> bool:
        """True if it is OK to leave the current state (saved or discarded)."""
        if not self.is_dirty:
            return True
        answer = self._ask_unsaved()
        if answer == "save":
            return self.save()
        if answer == "discard":
            self._reload_macros()
            self._reload_settings()
            return True
        return False

    # -- profile list / switching --------------------------------------------
    def reload_profile_list(self, select: str | None = None) -> None:
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        for p in self.profiles.list_profiles():
            self.profile_combo.addItem(p.name, p.id)
        self.profile_combo.blockSignals(False)
        if select is not None:
            self.profile_combo.setCurrentIndex(max(self.profile_combo.findData(select), 0))

    def select_profile(self, profile_id: str, force: bool = False) -> bool:
        if not force and profile_id != self.profile.id and not self._resolve_unsaved():
            self.profile_combo.setCurrentIndex(max(self.profile_combo.findData(self.profile.id), 0))
            return False
        self._show_profile(self.profiles.load_profile(profile_id))
        return True

    def _show_profile(self, profile: Profile) -> None:
        self.profile = profile
        self._baseline = copy.deepcopy(profile.to_dict())
        if self.profile_combo.findData(profile.id) < 0:
            self.reload_profile_list()
        self.profile_combo.setCurrentIndex(max(self.profile_combo.findData(profile.id), 0))
        self.performance_tab.load(profile)
        self.lighting_tab.load(profile)
        self.scroll_tab.load_profile(profile)
        self._refresh()

    def revert(self) -> None:
        self._reload_macros()
        self._reload_settings()
        self._show_profile(self.profiles.load_profile(self.profile.id))

    def _refresh(self) -> None:
        layer = self.profile.standard if self.layer == "standard" else self.profile.hypershift
        self.mouse_view.set_bindings(layer, self.macros)
        self._update_warnings()
        self._update_dirty()

    # -- editing --------------------------------------------------------------
    def set_layer(self, layer: str) -> None:
        self.layer = layer
        self.buttons_tab.set_layer(layer)
        self._refresh()

    def set_action(self, button: ButtonId, action) -> None:
        if self.layer == "standard":
            self.profile.standard[button] = action
        elif isinstance(action, DefaultAction):
            self.profile.hypershift.pop(button, None)  # missing == default
        else:
            self.profile.hypershift[button] = action
        self._refresh()

    def edit_binding(self, button: ButtonId) -> None:
        layer = self.profile.standard if self.layer == "standard" else self.profile.hypershift
        learn = {"on_learn": lambda: self.learn_button(button)} if self.learnable(button) else {}
        action = ActionDialog.pick(self, layer.get(button, DefaultAction()), self.macros,
                                   button=button, layer=self.layer,
                                   scroll_stages=self.model == NAGA_MODEL, **learn)
        if action is not None:
            self.set_action(button, action)

    # -- saving ---------------------------------------------------------------
    def save(self) -> bool:
        self.macro_tab.commit_recording()
        errors = validate(self.profile, self.macros)
        if errors:
            self._warn(self.tr("Cannot save"),
                       self.tr("The profile contains errors:") + "\n\n" + "\n".join(f"• {e}" for e in errors))
            return False
        try:
            if self._macro_dicts() != self._macros_baseline:
                self.store.save_macros(self.macros)
                self._macros_baseline = self._macro_dicts()
            if self._power_dict() != self._settings_baseline:
                on_disk = self.store.load_settings()  # keep active_profile/theme as they are now
                for f in POWER_FIELDS:
                    setattr(on_disk, f, getattr(self.settings, f))
                self.store.save_settings(on_disk)
                self._settings_baseline = self._power_dict()
            self.profiles.save_profile(self.profile)
        except OSError as e:
            self._warn(self.tr("Saving failed"),
                       self.tr("The profile could not be written:") + f"\n{e}")
            return False
        self._baseline = copy.deepcopy(self.profile.to_dict())
        self.client.reload()
        self.reload_profile_list(select=self.profile.id)
        self._update_dirty()
        return True

    # -- daemon state ---------------------------------------------------------
    def _on_available(self, up: bool) -> None:
        self.banner.label.setText(self.client.unavailable_text() if self.client.version_mismatch
                                  else self._no_daemon_text)  # old service: version hint
        self.banner.setVisible(not up)
        self._update_dirty()

    def _on_active_changed(self, profile_id: str) -> None:
        self._active_id = profile_id
        self._update_dirty()

    def _update_warnings(self) -> None:
        """Config errors from the daemon and from our own store (dismissible)."""
        lines = list(dict.fromkeys([*map(str, self._daemon_errors), *self.store.errors]))
        self.errors_banner.label.setText(self.tr("Configuration problems:") + "\n"
                                         + "\n".join(f"• {e}" for e in lines))
        self.errors_banner.setVisible(bool(lines) and lines != self._dismissed_errors)
        self._current_errors = lines

    def _dismiss_errors(self) -> None:
        self._dismissed_errors = list(self._current_errors)
        self.errors_banner.hide()

    def _on_status(self, status: dict) -> None:
        self._daemon_errors = list(status.get("config_errors", [])) if status else []
        self._show_openrazer(status or {})
        self._update_warnings()
        self.header.set_status(status)
        self.scroll_tab.set_status(status)
        self._show_device_status(status)

    def _show_openrazer(self, status: dict) -> None:
        text = banner_text(status)
        self.openrazer_banner.label.setText(text)
        self.openrazer_banner.setVisible(bool(text))
        self.device_access.set_status(status)

    # -- closing --------------------------------------------------------------
    def request_close(self) -> bool:
        """Ask about unsaved changes; True if closing/quitting may go on."""
        self.macro_tab.commit_recording()
        if not self._resolve_unsaved():
            return False
        if self.is_dirty:  # discarded
            self.revert()
        return True

    def closeEvent(self, e: QCloseEvent) -> None:
        if not self.request_close():
            e.ignore()
        elif self.hide_on_close:
            e.ignore()
            self.hide()
        else:
            e.accept()
