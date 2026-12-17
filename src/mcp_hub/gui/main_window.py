from __future__ import annotations

import sys

from PySide6.QtCore import QEvent, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QTableWidget, QTableWidgetItem,
    QPushButton, QHBoxLayout, QLabel, QHeaderView, QMenu, QStyle,
    QSystemTrayIcon, QTabWidget, QComboBox,
)

from mcp_hub.gui.api_client import HubApiClient
from mcp_hub.updater import UpdateInfo, check_for_update, check_for_update_ex

COLUMNS = ["Server", "Type", "Status", "Details", "Chiamate/min", "p95", "Sessioni", "Actions"]
COL_CALLS, COL_P95, COL_SESSIONS, ACTIONS_COL = 4, 5, 6, 7


def dashboard_cells(info: dict, is_service: bool) -> tuple[str, str, str]:
    """(calls/min, p95, sessions) as shown in the table. A service has none of
    these; an older hub does not send them (shown as "-")."""
    if is_service:
        return "", "", ""
    calls = info.get("callsPerMin")
    p95 = info.get("p95")
    sessions = info.get("sessions")
    return (
        "-" if calls is None else str(calls),
        "-" if p95 is None else (f"{p95:.0f} ms" if p95 >= 10 else f"{p95:.1f} ms"),
        "-" if sessions is None else str(sessions),
    )


UPDATE_RECHECK_MS = 6 * 60 * 60 * 1000
_SKIPPED_UPDATE_FILE = "skipped-update.txt"


def skipped_update_version() -> str | None:
    """The version the user chose to skip ("Salta questa versione"), if any."""
    from mcp_hub.paths import data_dir
    try:
        return (data_dir() / _SKIPPED_UPDATE_FILE).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def skip_update_version(version: str) -> None:
    from mcp_hub.paths import data_dir
    try:
        target = data_dir() / _SKIPPED_UPDATE_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(version, encoding="utf-8")
    except OSError:
        pass  # worst case the dialog is shown again


_STATUS_COLOR = {
    "running": "#2e7d32", "stopped": "#757575", "crashed": "#c62828",
    "starting": "#f9a825", "restarting": "#ef6c00", "idle": "#546e7a",
}


class _UpdateCheckWorker(QThread):
    found = Signal(object)  # UpdateInfo | None

    def __init__(self, include_beta: bool, parent=None):
        super().__init__(parent)
        self._include_beta = include_beta

    def run(self) -> None:
        import mcp_hub
        self.found.emit(check_for_update(mcp_hub.__version__, include_beta=self._include_beta))


class _ManualUpdateCheckWorker(QThread):
    """The button's check: unlike the automatic one it reports a failure instead of staying silent."""
    done = Signal(object, str)  # (UpdateInfo | None, error text or "")

    def __init__(self, include_beta: bool, parent=None):
        super().__init__(parent)
        self._include_beta = include_beta

    def run(self) -> None:
        import mcp_hub
        info, error = check_for_update_ex(mcp_hub.__version__, include_beta=self._include_beta)
        self.done.emit(info, error or "")


class _QuitWorker(QThread):
    """Stops the hub process tree for the tray's "Esci"."""

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self._client = client

    def run(self) -> None:
        from mcp_hub.gui.hub_control import shutdown_hub
        shutdown_hub(self._client)


class _StatusWorker(QThread):
    """Runs `client.status()` off the Qt main thread.

    `HubApiClient.status()` is a synchronous httpx call; calling it directly
    from `MainWindow.refresh()` (a 2s `QTimer` callback running ON the main
    thread) blocks the entire GUI -- repaints, clicks, drags, everything --
    for the call's full duration every single tick. That's mostly invisible
    when the hub answers in a few ms, but when the hub is unreachable
    (nothing listening on the port), Windows can take several seconds per
    connection attempt to give up (no immediate RST), so the window sits
    frozen for most of every 2s cycle -- exactly the "GUI molto lenta"
    symptom, confirmed live: a GUI launched with no hub running spent most
    of its time blocked in this call. httpx.Client is documented safe for
    concurrent use across threads, so sharing `client` with the main
    thread's own direct calls (start/stop/upsert/remove, all short-lived
    and user-initiated) is fine.
    """
    # (ok, statuses dict | None, (name, log lines) | None, (name, metrics dict | None) | None)
    done = Signal(bool, object, object, object)

    def __init__(self, client: HubApiClient, log_name: str | None = None, parent=None):
        super().__init__(parent)
        self._client = client
        self._log_name = log_name

    def run(self) -> None:
        try:
            statuses = self._client.status()
        except Exception:
            self.done.emit(False, None, None, None)
            return
        # The selected server's log is refreshed on every tick too (a
        # service's startup output is the whole point of looking at it),
        # off the main thread like the status call itself.
        logs = None
        if self._log_name is not None and self._log_name in statuses:
            try:
                logs = (self._log_name, self._client.logs(self._log_name))
            except Exception:
                logs = None
        metrics = None
        if self._log_name is not None and self._log_name in statuses:
            try:
                metrics = (self._log_name, self._client.metrics(self._log_name))
            except Exception:
                metrics = (self._log_name, None)  # old hub / hiccup: the pane says "not available"
        self.done.emit(True, statuses, logs, metrics)


class _ActionWorker(QThread):
    """Runs one start/stop call off the GUI thread: stopping a service kills
    its process tree and waits for the port to be released, which can take
    several seconds and must not freeze the window."""
    finished_ok = Signal(str, bool, str)  # (name, success, error message)

    def __init__(self, action, name: str, parent=None):
        super().__init__(parent)
        self._action = action
        self._name = name

    def run(self) -> None:
        try:
            self._action(self._name)
        except Exception as exc:
            self.finished_ok.emit(self._name, False, str(exc))
        else:
            self.finished_ok.emit(self._name, True, "")


class _InstallUpdateWorker(QThread):
    finished_ok = Signal(bool, str)  # (success, error message)

    def __init__(self, info: UpdateInfo, hub_pid: int, parent=None, hub_port: int = 37450):
        super().__init__(parent)
        self._info = info
        self._hub_pid = hub_pid
        self._hub_port = hub_port

    def run(self) -> None:
        import os
        from pathlib import Path

        from mcp_hub import self_update

        try:
            from mcp_hub.paths import data_dir

            staging = data_dir() / self_update.STAGING_DIR_NAME
            if sys.platform == "darwin":
                self_update.brew_upgrade()
                self.finished_ok.emit(True, "")
                return
            work_dir = self_update.fresh_staging_dir(staging, self._info.version)
            self_update.apply_update(self._info, self._hub_pid, work_dir, hub_port=self._hub_port)
            self.finished_ok.emit(True, "")
        except Exception as exc:
            self.finished_ok.emit(False, str(exc))


class MainWindow(QMainWindow):
    def __init__(self, client: HubApiClient | None = None):
        super().__init__()
        import mcp_hub
        self.setWindowTitle(f"mcp-hub v{mcp_hub.__version__}")
        self.client = client or HubApiClient.from_config()

        self.setMinimumSize(480, 320)

        self._ever_connected = False
        self._last_hub_launch_attempt = 0.0
        self._first_hub_launch: float | None = None
        self._hub_launch_error: str | None = None
        self._status_worker: _StatusWorker | None = None

        self._action_workers: list[_ActionWorker] = []
        self._busy: set[str] = set()  # servers with a start/stop call in flight

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        # Interactive, width set by `_fit_actions_column`: neither
        # ResizeToContents (ignores cell widgets) nor Fixed (uses the default
        # section size) honour the button row, which then overflowed
        # leftwards and covered the Status/Details text.
        for col in (COL_CALLS, COL_P95, COL_SESSIONS):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(ACTIONS_COL, QHeaderView.ResizeMode.Interactive)
        self._actions_width = 0

        self.connection_banner = QLabel("Hub non raggiungibile — nuovo tentativo tra 2s...")
        self.connection_banner.setVisible(False)
        self.connection_banner.setStyleSheet("background-color: #f8d7da; padding: 6px;")

        self.update_banner = QLabel()
        self.update_banner.setOpenExternalLinks(True)
        self.update_banner.setVisible(False)
        self.update_banner.setStyleSheet("background-color: #fff3cd; padding: 6px;")

        self.install_update_btn = QPushButton("Installa e riavvia")
        self.install_update_btn.setVisible(False)
        self.install_update_btn.clicked.connect(self._install_update)

        update_row = QHBoxLayout()
        update_row.addWidget(self.update_banner)
        update_row.addWidget(self.install_update_btn)

        central = QWidget()
        outer = QVBoxLayout(central)
        outer.addLayout(update_row)
        outer.addWidget(self.connection_banner)
        # Two first-class tabs: the generic MCP/service table, and the built-in
        # Rizzo Flow / Jev panel (which owns the `rizzo-flow` service: it is
        # not a row of the generic table).
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)
        servers_page = QWidget()
        layout = QVBoxLayout(servers_page)
        # Groups: filter the list, start/stop a whole set, manage them (R5).
        self.group_combo = QComboBox()
        self.group_combo.addItem("Tutti i server", None)
        self.group_start_btn = QPushButton("Avvia gruppo")
        self.group_stop_btn = QPushButton("Ferma gruppo")
        self.manage_groups_btn = QPushButton("Gestisci gruppi...")
        self.group_combo.currentIndexChanged.connect(self._group_changed)
        self.group_start_btn.clicked.connect(lambda: self._group_action("start"))
        self.group_stop_btn.clicked.connect(lambda: self._group_action("stop"))
        self.manage_groups_btn.clicked.connect(self._manage_groups)
        group_row = QHBoxLayout()
        group_row.addWidget(QLabel("Gruppo:"))
        group_row.addWidget(self.group_combo, 1)
        group_row.addWidget(self.group_start_btn)
        group_row.addWidget(self.group_stop_btn)
        group_row.addWidget(self.manage_groups_btn)
        layout.addLayout(group_row)
        self._groups: dict[str, list[str]] = {}
        layout.addWidget(self.table, 2)

        add_btn = QPushButton("Add server")
        add_btn.clicked.connect(self._add_server)
        import_btn = QPushButton("Import from Claude Code")
        apply_btn = QPushButton("Sync clients")
        apply_btn.setToolTip("Scrive gli endpoint dell'hub in Claude Code, Cursor e VS Code (con anteprima e backup)")
        reload_btn = QPushButton("Reload config.json")
        settings_btn = QPushButton("Settings")
        import_btn.clicked.connect(self._import_from_claude)
        apply_btn.clicked.connect(self._sync_clients)
        reload_btn.clicked.connect(self._reload_config)
        settings_btn.clicked.connect(self._open_settings)
        # One row, not five full-width buttons stacked: those took ~150 px and squeezed the
        # server table (the thing people look at) down to a row or two.
        buttons_row = QHBoxLayout()
        for button in (add_btn, import_btn, apply_btn, reload_btn, settings_btn):
            buttons_row.addWidget(button)
        layout.addLayout(buttons_row)

        self.setCentralWidget(central)

        from mcp_hub.gui.detail_pane import DetailPane
        from mcp_hub.gui.log_panel import LogPanel
        self.detail_pane = DetailPane()
        self.log_panel = LogPanel()
        self.table.itemSelectionChanged.connect(self._on_row_selected)
        # Under the table: the selected server's dashboard detail and its log, as tabs so
        # neither squeezes the table (it is the thing people look at).
        self.bottom_tabs = QTabWidget()
        self.bottom_tabs.addTab(self.detail_pane, "Dettaglio")
        self.bottom_tabs.addTab(self.log_panel, "Log")
        from mcp_hub.gui.tools_panel import ToolsPanel
        self.tools_panel = ToolsPanel(self.client)
        self.bottom_tabs.addTab(self.tools_panel, "Tool")
        self.bottom_tabs.currentChanged.connect(lambda _i: self._sync_tools_panel())
        layout.addWidget(self.bottom_tabs, 1)

        version_label = QLabel(f"mcp-hub v{mcp_hub.__version__}")
        version_label.setStyleSheet("color: #888; padding: 2px 4px;")
        self.check_update_btn = QPushButton("Cerca aggiornamenti")
        self.check_update_btn.setFlat(True)
        self.check_update_btn.setToolTip("Controlla subito se c'e' una versione piu' recente su GitHub")
        self.check_update_btn.clicked.connect(self._check_updates_now)
        self.update_status = QLabel("")
        self.update_status.setStyleSheet("color: #888;")
        version_row = QHBoxLayout()
        version_row.addWidget(version_label)
        version_row.addWidget(self.check_update_btn)
        version_row.addWidget(self.update_status, 1)
        layout.addLayout(version_row)

        self.tabs.addTab(servers_page, "Server")
        from mcp_hub.gui.rizzo_panel import RizzoPanel
        self.rizzo_panel = RizzoPanel(self.client)
        self.tabs.addTab(self.rizzo_panel, self.rizzo_panel.tab_title())
        self.rizzo_panel.state_changed.connect(lambda text: self.tabs.setTabText(1, text))
        self.tabs.currentChanged.connect(
            lambda i: self.rizzo_panel.refresh_detection() if i == 1 else None)

        from mcp_hub.gui.freefall_panel import FreefallPanel
        self.freefall_panel = FreefallPanel(self.client)
        self.tabs.addTab(self.freefall_panel, self.freefall_panel.tab_title())
        self.freefall_panel.state_changed.connect(lambda text: self.tabs.setTabText(2, text))
        self.tabs.currentChanged.connect(lambda i: self.freefall_panel.refresh() if i == 2 else None)
        # A real quit must never leave a Freefall task sharing the screen behind.
        from PySide6.QtWidgets import QApplication
        if QApplication.instance() is not None:
            QApplication.instance().aboutToQuit.connect(self.freefall_panel.shutdown)

        self._init_tray()
        self._reload_groups()
        QTimer.singleShot(1500, self._report_last_update)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(2000)
        self.refresh()

        self._update_thread: _UpdateCheckWorker | None = None
        self._install_thread: _InstallUpdateWorker | None = None
        self._pending_update: UpdateInfo | None = None
        self._offered_version: str | None = None  # asked about in THIS run: never twice
        self._check_for_updates()
        # The GUI lives in the tray for days: look again every few hours, not only at start.
        self._update_timer = QTimer(self)
        self._update_timer.timeout.connect(self._check_for_updates)
        self._update_timer.start(UPDATE_RECHECK_MS)

    def _init_tray(self) -> None:
        icon = self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
        self.setWindowIcon(icon)
        self.tray_icon = QSystemTrayIcon(icon, self)
        self.tray_icon.setToolTip(self.windowTitle())

        menu = QMenu()
        open_action = menu.addAction("Apri")
        open_action.triggered.connect(self._restore_from_tray)
        quit_action = menu.addAction("Esci")
        quit_action.triggered.connect(self._quit_from_tray)
        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._restore_from_tray()

    def _restore_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _quit_from_tray(self) -> None:
        # "Esci" must end the background hub too (and every server it
        # manages), not just this window: stop it off the UI thread -- a
        # graceful stop can take several seconds -- then quit.
        if getattr(self, "_quit_thread", None) is not None:
            return
        self.tray_icon.showMessage(
            self.windowTitle(), "Chiusura dell'hub in corso...",
            QSystemTrayIcon.MessageIcon.Information, 2000,
        )
        self._quit_thread = _QuitWorker(self.client, self)
        self._quit_thread.finished.connect(self._finish_quit)
        self._quit_thread.start()

    def _finish_quit(self) -> None:
        from PySide6.QtWidgets import QApplication
        self.tray_icon.hide()
        QApplication.quit()

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.WindowStateChange and self.isMinimized():
            event.ignore()
            self.hide()
            self.tray_icon.showMessage(
                self.windowTitle(), "mcp-hub è ancora attivo nel system tray.",
                QSystemTrayIcon.MessageIcon.Information, 2000,
            )
            return
        super().changeEvent(event)

    def closeEvent(self, event) -> None:
        if self.tray_icon.isVisible():
            event.ignore()
            self.hide()
        else:
            super().closeEvent(event)

    def _report_last_update(self) -> None:
        """Right after an update the helper leaves its outcome in last_update.json: say whether
        it worked (R5). Nothing is shown when there was no update."""
        from PySide6.QtWidgets import QMessageBox

        from mcp_hub import self_update
        result = self_update.consume_update_result()
        if not result:
            return
        version = result.get("version") or "?"
        if result.get("ok"):
            text = f"Aggiornato alla versione {version}."
            self.update_status.setText(text)
            if self.tray_icon.isVisible():
                self.tray_icon.showMessage("mcp-hub", text, QSystemTrayIcon.MessageIcon.Information, 8000)
            return
        problem = ("non sono riuscito a sostituire i file" if not result.get("replaced")
                   else "l'hub non risponde dopo il riavvio")
        QMessageBox.warning(
            self, "Aggiornamento non riuscito",
            f"L'aggiornamento a {version} non e' andato a buon fine: {problem}.\n\n"
            f"Dettagli nel log: {result.get('log', '(non disponibile)')}\n\n"
            "Se l'hub non e' attivo, aprilo con:  mcp-hub.exe serve  e controlla l'errore. "
            "Puoi riprovare da \"Cerca aggiornamenti\".")

    def _check_for_updates(self) -> None:
        # Reads config.json directly rather than through the hub API: this
        # must still work when the hub is unreachable (arguably the most
        # important time to tell the user a newer build exists, if that's
        # why the hub isn't answering) -- `checkForUpdates`/
        # `includeBetaUpdates` don't need the running hub's in-memory state,
        # just what's on disk, same as `SettingsDialog` already reads.
        from mcp_hub.config import load_config
        hub_config = load_config().hub
        if not hub_config.checkForUpdates:
            return
        self._update_thread = _UpdateCheckWorker(hub_config.includeBetaUpdates, self)
        self._update_thread.found.connect(self._on_update_check_result)
        self._update_thread.start()

    def _check_updates_now(self) -> None:
        """The "Cerca aggiornamenti" button: checks right away, whatever `checkForUpdates` says
        (that switch is about the automatic check), and always answers on screen."""
        from mcp_hub.config import load_config
        try:
            include_beta = load_config().hub.includeBetaUpdates
        except (OSError, ValueError, TypeError):
            include_beta = False
        self.check_update_btn.setEnabled(False)
        self.update_status.setText("Controllo in corso...")
        self._manual_thread = _ManualUpdateCheckWorker(include_beta, self)
        self._manual_thread.done.connect(self._on_manual_update_result)
        self._manual_thread.start()

    def _on_manual_update_result(self, info: UpdateInfo | None, error: str) -> None:
        import mcp_hub
        self.check_update_btn.setEnabled(True)
        if error:
            self.update_status.setText(f"Controllo non riuscito: {error}")
        elif info is None:
            self.update_status.setText(f"Sei aggiornato (v{mcp_hub.__version__}).")
        else:
            self.update_status.setText(f"Disponibile: {info.version}")
            # Asked for explicitly: ask again even if this version was declined or skipped before.
            self._on_update_check_result(info, force=True)

    def _on_update_check_result(self, info: UpdateInfo | None, force: bool = False) -> None:
        if info is None:
            return
        self._pending_update = info
        kind = "beta" if info.prerelease else "release"
        self.update_banner.setText(
            f'Nuova versione {kind} disponibile: <b>{info.version}</b> — '
            f'<a href="{info.url}">scarica</a>'
        )
        self.update_banner.setVisible(True)

        from mcp_hub import self_update
        can_auto_install = (
            self_update.is_supported()
            and self_update.is_frozen()
            and self_update.HUB_EXE_NAME in info.assets
            and self_update.GUI_EXE_NAME in info.assets
        ) or self_update.brew_cask_installed()
        self.install_update_btn.setVisible(can_auto_install)

        # Ask, once per version: the user answers "now", "later" or "skip this version".
        # Never installs by itself. A hidden (tray) window still shows the dialog.
        if can_auto_install and (force or (
                info.version != self._offered_version and info.version != skipped_update_version())):
            self._offered_version = info.version
            QTimer.singleShot(0, self._offer_update)

    def _offer_update(self) -> None:
        from PySide6.QtWidgets import QMessageBox
        info = self._pending_update
        if info is None:
            return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Aggiornamento disponibile")
        box.setText(f"E' disponibile mcp-hub {info.version}. Vuoi installarlo adesso?")
        from mcp_hub import self_update
        box.setInformativeText(self_update.explain_update(info.version))
        install = box.addButton("Installa e riavvia", QMessageBox.ButtonRole.AcceptRole)
        later = box.addButton("Più tardi", QMessageBox.ButtonRole.RejectRole)
        skip = box.addButton("Salta questa versione", QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(later)
        box.exec()
        clicked = box.clickedButton()
        if clicked is install:
            self._start_install_update()
        elif clicked is skip:
            skip_update_version(info.version)
        # "later" (or closing the box): the banner stays; the next GUI start asks again

    def _install_update(self) -> None:
        from PySide6.QtWidgets import QMessageBox
        if self._pending_update is None:
            return
        from mcp_hub import self_update
        confirm = QMessageBox.question(
            self, "Installa aggiornamento",
            f"{self_update.explain_update(self._pending_update.version)}\n\nContinuare?",
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        self._start_install_update()

    def _start_install_update(self) -> None:
        from PySide6.QtWidgets import QMessageBox
        if self._pending_update is None:
            return
        try:
            hub_pid = self.client.pid()
        except Exception as exc:
            QMessageBox.warning(self, "Installa aggiornamento", f"Impossibile contattare l'hub: {exc}")
            return

        self.install_update_btn.setEnabled(False)
        self.install_update_btn.setText("Download in corso...")
        self.update_status.setText(
            f"Scarico mcp-hub {self._pending_update.version}... poi la GUI si chiude e compare una finestra "
            "di avanzamento: non chiuderla, mcp-hub si riapre da solo.")
        self._install_thread = _InstallUpdateWorker(
            self._pending_update, hub_pid, self, hub_port=self._hub_port_for_update())
        self._install_thread.finished_ok.connect(self._on_install_result)
        self._install_thread.start()

    def _hub_port_for_update(self) -> int:
        try:
            from mcp_hub.config import load_config
            return int(load_config().hub.port)
        except Exception:
            return 37450

    def _on_install_result(self, success: bool, error: str) -> None:
        from PySide6.QtWidgets import QMessageBox
        if success:
            self.update_status.setText(
                "Download completato: ora mi chiudo. Segui la finestra di avanzamento, mcp-hub si riapre da solo.")
        if not success:
            self.update_status.setText("")
            QMessageBox.warning(self, "Installa aggiornamento", f"Aggiornamento fallito: {error}")
            self.install_update_btn.setEnabled(True)
            self.install_update_btn.setText("Installa e riavvia")
            return
        # The detached helper is now waiting for the hub's process and this
        # GUI's own process to exit before it replaces the exes and
        # relaunches both -- shut the hub down gracefully, then quit
        # ourselves so its file lock is released too. Must be a REAL quit
        # (QApplication.quit()), not self.close(): closeEvent() now hides to
        # tray instead of exiting (R3), so a plain self.close() here would
        # leave this process alive-but-hidden, the helper's `Wait-Process
        # -Id $GuiPid` would sit out its full 30s timeout, and the file
        # replace would then either fail (exe still locked) or race a still
        # -running old GUI against the freshly relaunched new one.
        from PySide6.QtWidgets import QApplication
        if sys.platform == "darwin":
            # Homebrew already replaced the app; reopen it once we have exited
            # (it starts the new hub by itself).
            from mcp_hub import self_update
            self_update.relaunch_app_later()
        try:
            self.client.shutdown()
        except Exception:
            pass
        self.tray_icon.hide()
        QApplication.quit()

    def refresh(self) -> None:
        # Runs the actual HTTP call in `_StatusWorker` (see its docstring)
        # instead of blocking this 2s QTimer callback -- and thus the whole
        # GUI thread -- on `client.status()` directly. Skips spawning a new
        # worker if one from a previous tick is still in flight (a slow/
        # hung hub must not pile up overlapping requests).
        if self._status_worker is not None and self._status_worker.isRunning():
            return
        self._status_worker = _StatusWorker(self.client, self._selected_name(), self)
        self._status_worker.done.connect(self._on_status_result)
        self._status_worker.start()

    def _fit_actions_column(self) -> None:
        if self._actions_width:
            self.table.setColumnWidth(ACTIONS_COL, self._actions_width)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_actions_column()

    def _selected_name(self) -> str | None:
        row = self.table.currentRow()
        item = self.table.item(row, 0) if row >= 0 else None
        return item.text() if item is not None else None

    def _on_status_result(self, ok: bool, statuses: dict | None, logs: object = None, metrics: object = None) -> None:
        if not ok:
            # Hub unreachable -- could be the first-run wizard's freshly
            # spawned hub still starting up, or a transient blip on an
            # already-running hub. Only wipe the table if we've never had a
            # successful status yet; otherwise keep showing the last known
            # state instead of flashing it empty every failed 2s tick, and
            # surface a banner so the user knows why nothing is updating.
            self.connection_banner.setText(self._hub_banner_text())
            self.connection_banner.setVisible(True)
            self.rizzo_panel.on_hub_status(None, reachable=False)
            if not self._ever_connected:
                self.table.setRowCount(0)
                self._maybe_launch_hub()
            return
        self._ever_connected = True
        self.connection_banner.setVisible(False)
        # The built-in Rizzo Flow service belongs to its own tab, not to this table.
        builtin = {n: i for n, i in statuses.items() if i.get("builtin")}
        self.rizzo_panel.on_hub_status(next(iter(builtin.values()), None), reachable=True)
        statuses = {n: i for n, i in statuses.items() if n not in builtin}
        group = self.group_combo.currentData()
        if group is not None:  # a group narrows the list to its members
            statuses = {n: i for n, i in statuses.items() if n in self._groups.get(group, [])}
        selected = self._selected_name()
        self.table.setRowCount(len(statuses))
        for row, (name, info) in enumerate(sorted(statuses.items())):
            status = info["status"]
            is_service = info.get("type", "mcp") == "service"
            self.table.setItem(row, 0, QTableWidgetItem(name))
            self.table.setItem(row, 1, QTableWidgetItem("Service" if is_service else "MCP"))
            disabled = info.get("enabled", True) is False and not is_service
            # A disabled MCP server serves no endpoints (404) and does not start with the hub.
            status_item = QTableWidgetItem(f"{status} · disabilitato" if disabled else status)
            status_item.setForeground(QColor(_STATUS_COLOR.get(status, "#000000")))
            if disabled:
                status_item.setToolTip("Disabilitato: non parte con l'hub e i suoi endpoint non rispondono. "
                                       "Usa Abilita (o Edit) per riattivarlo.")
            if info.get("restarts"):
                status_item.setToolTip(f"Riavviato automaticamente {info['restarts']} volte dall'avvio dell'hub")
            self.table.setItem(row, 2, status_item)
            # A service has no concurrency mode and no SSE endpoint: show its
            # port instead. MCP servers keep showing their concurrency.
            if is_service:
                port = info.get("port")
                details = f"HTTP :{port}" if port is not None else "process"
            else:
                details = info["concurrency"]
                if details == "isolated" and info.get("sessions") is not None:  # one process per session
                    details = f"{details} ({info['sessions']})"
            self.table.setItem(row, 3, QTableWidgetItem(details))
            for col, text in zip((COL_CALLS, COL_P95, COL_SESSIONS), dashboard_cells(info, is_service)):
                cell = QTableWidgetItem(text)
                cell.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(row, col, cell)

            actions = QWidget()
            actions_layout = QHBoxLayout(actions)
            actions_layout.setContentsMargins(0, 0, 0, 0)
            start_btn = QPushButton("Start")
            stop_btn = QPushButton("Stop")
            busy = name in self._busy
            # "idle" (lazy / idle-stopped) starts by itself when asked, but Start brings it
            # up now. An isolated server has no shared process to start.
            isolated = info.get("concurrency") == "isolated" and not is_service
            start_btn.setEnabled(not busy and not isolated and status in ("stopped", "crashed", "idle"))
            if disabled:  # starting it would run a process nobody can reach: enable it instead
                start_btn.setText("Abilita")
                start_btn.setToolTip("Abilita il server e lo avvia.")
                start_btn.setEnabled(not busy)
            # "restarting": Stop cancels the pending automatic restart.
            stop_btn.setEnabled(not busy and status in ("starting", "running", "restarting"))
            edit_btn = QPushButton("Edit")
            remove_btn = QPushButton("Remove")
            start_btn.clicked.connect(
                (lambda _, n=name: self._enable(n)) if disabled else (lambda _, n=name: self._start(n)))
            stop_btn.clicked.connect(lambda _, n=name: self._stop(n))
            edit_btn.clicked.connect(lambda _, n=name: self._edit(n))
            remove_btn.clicked.connect(lambda _, n=name: self._remove(n))
            actions_layout.addWidget(start_btn)
            actions_layout.addWidget(stop_btn)
            actions_layout.addWidget(edit_btn)
            actions_layout.addWidget(remove_btn)
            self.table.setCellWidget(row, ACTIONS_COL, actions)
            buttons = (start_btn, stop_btn, edit_btn, remove_btn)
            self._actions_width = max(
                self._actions_width,
                sum(b.sizeHint().width() for b in buttons) + actions_layout.spacing() * (len(buttons) - 1) + 8,
            )
        self._fit_actions_column()
        # The header relayouts itself once more after the first populate and
        # resets this column, so apply the width again shortly after.
        QTimer.singleShot(100, self._fit_actions_column)
        # The table was repopulated: restore the selection (setRowCount +
        # sorted rows can shift it) and refresh the selected server's log.
        if selected is not None:
            self.table.blockSignals(True)  # no sync logs fetch from _on_row_selected
            try:
                for row in range(self.table.rowCount()):
                    if self.table.item(row, 0).text() == selected:
                        self.table.setCurrentCell(row, 0)
                        break
            finally:
                self.table.blockSignals(False)
        if logs is not None:
            name, lines = logs
            if name == self._selected_name():
                self.log_panel.show_logs(name, lines)
        if metrics is not None:
            name, data = metrics
            if name == self._selected_name():
                self.detail_pane.show_metrics(name, data)
        elif selected is None:
            self.detail_pane.clear()

    def _hub_banner_text(self) -> str:
        """What the banner says while the hub is down. After a launch that did not bring it up within
        15 s it says where to look, instead of staying mute."""
        import time

        from mcp_hub import self_update
        text = "Hub non raggiungibile — nuovo tentativo automatico in corso..."
        if self._hub_launch_error:
            return f"{text} L'avvio automatico dell'hub e' fallito: {self._hub_launch_error}"
        if self._first_hub_launch is not None and time.monotonic() - self._first_hub_launch > 15:
            return (f"{text} L'hub non parte: guarda l'errore in {self_update.hub_log_path()} "
                    f"oppure avvialo a mano con  mcp-hub.exe serve")
        return text

    def _maybe_launch_hub(self) -> None:
        """Best-effort attempt to start the hub ourselves when it's never
        answered at all in this GUI session -- covers every case past the
        first run that `app.py`'s setup-wizard-only `_launch_hub()` call
        doesn't: autostart disabled/failed, the hub crashed before this GUI
        connected even once, or the user just launched the GUI without ever
        starting the hub. Throttled to once per 10s (`time.monotonic()`) so
        the 2s poll timer can't spawn a new hub process on every tick; never
        fires again once `_ever_connected` is True (a hub that goes down
        AFTER we've talked to it once -- e.g. mid self-update restart -- is
        expected to come back on its own, not have us race it with a
        second hub trying to bind the same port)."""
        import time
        now = time.monotonic()
        if now - self._last_hub_launch_attempt < 10:
            return
        self._last_hub_launch_attempt = now
        if self._first_hub_launch is None:
            self._first_hub_launch = now
        from mcp_hub.gui.app import _launch_hub
        self._hub_launch_error = _launch_hub()

    def _start(self, name: str) -> None:
        self._run_action(self.client.start, name)

    def _stop(self, name: str) -> None:
        self._run_action(self.client.stop, name)

    def _enable(self, name: str) -> None:
        """Turns a disabled server on (the hub mounts its endpoints and starts it). The whole
        stored config is sent back with only `enabled` changed, so nothing else is lost."""
        from dataclasses import asdict
        from mcp_hub.config import load_config
        from PySide6.QtWidgets import QMessageBox
        try:
            stored = load_config().servers.get(name)
        except (OSError, ValueError, TypeError) as exc:
            QMessageBox.warning(self, name, f"Non riesco a leggere la configurazione: {exc}")
            return
        if stored is None:
            QMessageBox.warning(self, name, "Server non trovato nella configurazione.")
            return
        config = {**asdict(stored), "enabled": True}
        self._run_action(lambda n: self.client.upsert(n, config), name)

    def _run_action(self, action, name: str) -> None:
        if name in self._busy:
            return
        self._busy.add(name)
        worker = _ActionWorker(action, name, self)
        worker.finished_ok.connect(self._on_action_result)
        self._action_workers.append(worker)
        worker.start()
        self.refresh()

    def _on_action_result(self, name: str, success: bool, error: str) -> None:
        from PySide6.QtWidgets import QMessageBox
        self._busy.discard(name)
        self._action_workers = [w for w in self._action_workers if w.isRunning()]
        if not success:
            QMessageBox.warning(self, name, f"Operazione fallita: {error}")
        self.refresh()

    def _add_server(self) -> None:
        from mcp_hub.gui.server_dialog import ServerDialog
        from PySide6.QtWidgets import QMessageBox
        from mcp_hub.config import load_config
        try:
            registry_enabled = load_config().hub.registrySearch
        except (OSError, ValueError, TypeError):
            registry_enabled = False
        dialog = ServerDialog(parent=self, registry_enabled=registry_enabled)
        if dialog.exec():
            name = dialog.result_name()
            if not name:
                QMessageBox.warning(self, "Add server", "Name cannot be empty.")
                return
            self.client.upsert(name, dialog.result_config())
            self.refresh()

    def _edit(self, name: str) -> None:
        from dataclasses import asdict
        from mcp_hub.config import load_config
        from mcp_hub.gui.server_dialog import ServerDialog
        from PySide6.QtWidgets import QMessageBox

        config = load_config()
        existing_sc = config.servers.get(name)
        dialog = ServerDialog(name, existing=asdict(existing_sc) if existing_sc else None, parent=self)
        if dialog.exec():
            new_name = dialog.result_name()
            if not new_name:
                QMessageBox.warning(self, "Edit server", "Name cannot be empty.")
                return
            self.client.upsert(new_name, dialog.result_config())
            self.refresh()

    def _remove(self, name: str) -> None:
        from PySide6.QtWidgets import QMessageBox
        confirm = QMessageBox.question(
            self, "Remove server",
            f"Rimuovere '{name}'? Il processo verrà fermato.",
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        self.client.remove(name)
        self.refresh()

    def _open_settings(self) -> None:
        from mcp_hub.gui.settings_dialog import SettingsDialog
        dialog = SettingsDialog(client=self.client, parent=self)
        if dialog.exec():
            dialog.apply()

    def _reload_groups(self, groups: dict[str, list[str]] | None = None) -> None:
        """Re-reads the groups (config.json, which the hub keeps up to date) into the
        selector, keeping the current choice if it still exists."""
        if groups is None:
            from mcp_hub.config import load_config
            try:
                groups = load_config().groups
            except (OSError, ValueError, TypeError):
                groups = self._groups
        self._groups = groups
        current = self.group_combo.currentData()
        self.group_combo.blockSignals(True)
        self.group_combo.clear()
        self.group_combo.addItem("Tutti i server", None)
        for name in groups:
            self.group_combo.addItem(name, name)
        index = self.group_combo.findData(current)
        self.group_combo.setCurrentIndex(index if index >= 0 else 0)
        self.group_combo.blockSignals(False)
        self._update_group_buttons()

    def _update_group_buttons(self) -> None:
        has_group = self.group_combo.currentData() is not None
        self.group_start_btn.setEnabled(has_group)
        self.group_stop_btn.setEnabled(has_group)

    def _group_changed(self, _index: int) -> None:
        self._update_group_buttons()
        self.refresh()

    def _group_action(self, action: str) -> None:
        group = self.group_combo.currentData()
        if group is not None:
            self._run_action(lambda g, a=action: self.client.group_action(g, a), group)

    def _manage_groups(self) -> None:
        from mcp_hub.config import BUILTIN_RIZZO, load_config
        from mcp_hub.gui.groups_dialog import GroupsDialog
        servers = [n for n in load_config().servers if n != BUILTIN_RIZZO]
        dialog = GroupsDialog(self.client, servers, self._groups, parent=self)
        dialog.exec()
        if dialog.changed:
            self._reload_groups()
            self.refresh()

    def _sync_tools_panel(self) -> None:
        """Points the Tool tab at the selected row. Its list is only FETCHED while the
        tab is showing: reading it starts a lazy or idle server."""
        name = self._selected_name()
        row = self.table.currentRow()
        is_service = row >= 0 and self.table.item(row, 1) is not None and self.table.item(row, 1).text() == "Service"
        self.tools_panel.set_server(
            name, load=self.bottom_tabs.currentWidget() is self.tools_panel, supported=not is_service)

    def _on_row_selected(self) -> None:
        self._sync_tools_panel()
        row = self.table.currentRow()
        if row < 0:
            return
        name = self.table.item(row, 0).text()
        self.log_panel.show_logs(name, self.client.logs(name))

    def _import_from_claude(self) -> None:
        from dataclasses import asdict
        from pathlib import Path
        from PySide6.QtWidgets import QFileDialog, QMessageBox
        path, _ = QFileDialog.getOpenFileName(self, "Select .claude.json", filter="*.json")
        if not path:
            return
        from mcp_hub.config import load_config, save_config
        from mcp_hub.claude_config import import_servers
        config = load_config()
        imported = import_servers(Path(path), config)
        # Writing config.json alone isn't enough for the table to show
        # these: it reflects the ALREADY-RUNNING hub's in-memory
        # HubManager, which never re-reads config.json on its own -- an
        # import that only touched disk stayed invisible until the next hub
        # restart. Push each new (disabled) entry through the same upsert
        # path Add/Edit use, so the live hub picks it up immediately;
        # upsert's own handler already persists to config.json server-side,
        # so only fall back to writing it here ourselves if the hub can't be
        # reached at all (still get it on disk for the next hub start).
        hub_unreachable = False
        for name in imported:
            try:
                self.client.upsert(name, asdict(config.servers[name]))
            except Exception:
                hub_unreachable = True
        if hub_unreachable:
            save_config(config)
        QMessageBox.information(self, "Import", f"Imported (disabled): {', '.join(imported) or '(none)'}")
        self.refresh()

    def _sync_clients(self) -> None:
        """Writes the hub's endpoints into the clients' config files, with a diff
        preview, a backup and a restore (see client_sync_dialog)."""
        from mcp_hub.gui.client_sync_dialog import ClientSyncDialog
        ClientSyncDialog(parent=self).exec()

    def _reload_config(self) -> None:
        """Picks up config.json changes the running hub never saw happen --
        a hand edit, or a script writing the file directly -- without a hub
        restart. See `HubManager.reload_from_disk`/`POST /api/reload`."""
        from PySide6.QtWidgets import QMessageBox
        try:
            result = self.client.reload()
        except Exception as exc:
            QMessageBox.warning(self, "Reload config.json", f"Impossibile contattare l'hub: {exc}")
            return
        added, updated, removed = result["added"], result["updated"], result["removed"]
        if not (added or updated or removed):
            QMessageBox.information(self, "Reload config.json", "Nessuna modifica trovata.")
        else:
            QMessageBox.information(
                self, "Reload config.json",
                f"Aggiunti: {', '.join(added) or '(nessuno)'}\n"
                f"Aggiornati: {', '.join(updated) or '(nessuno)'}\n"
                f"Rimossi: {', '.join(removed) or '(nessuno)'}",
            )
        self.refresh()
