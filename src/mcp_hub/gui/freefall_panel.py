"""The "Freefall" tab: settings, API key (credential store), presets, run/stop of one
task and "use from Claude Code" (freefall-tab spec).

Nothing here asks for command lines or environment variables: the models, gateway
and key become the environment of one `freefall-windows.exe` process, see
`mcp_hub.freefall_setup`. The API key is written to the credential store and never
shown again, logged or sent through the hub API.
"""
from __future__ import annotations

from dataclasses import asdict, replace
from urllib.parse import urlparse

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
    QPushButton, QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)

from mcp_hub import freefall_setup as fs
from mcp_hub import secrets
from mcp_hub.config import (
    FREEFALL_MODES, FREEFALL_SECRET_KEY, FREEFALL_SECRET_SERVER, FreefallSettings,
    freefall_settings_from_dict, load_config, save_config,
)
from mcp_hub.gui.api_client import HubTooOldError

_PHASE_COLOR = {
    fs.Phase.CHECKING: "#757575", fs.Phase.NOT_INSTALLED: "#c62828", fs.Phase.NO_STORE: "#c62828",
    fs.Phase.NO_KEY: "#ef6c00", fs.Phase.GATEWAY_DOWN: "#c62828", fs.Phase.KEY_REJECTED: "#c62828",
    fs.Phase.READY: "#2e7d32", fs.Phase.RUNNING: "#1565c0", fs.Phase.ERROR: "#c62828",
}


class _CheckWorker(QThread):
    """Detection + gateway check off the GUI thread. The key is read here, used for the
    request and dropped; only the result crosses the signal."""
    done = Signal(object, object, object)  # Detection, GatewayResult | None, FreefallSettings | None

    def __init__(self, settings: FreefallSettings, client=None, parent=None):
        super().__init__(parent)
        self._settings = settings
        self._client = client

    def run(self) -> None:
        detection = fs.detect(self._settings)
        gateway = None
        if detection.key_present:
            key = secrets.get_secret(FREEFALL_SECRET_SERVER, FREEFALL_SECRET_KEY)
            gateway = fs.check_gateway(self._settings.baseUrl, key)
        stored = None
        if self._client is not None:
            try:
                stored = FreefallSettings(**self._client.freefall()["settings"])
            except Exception:
                stored = None  # hub unreachable or older: keep what the panel knows
        self.done.emit(detection, gateway, stored)


class _TaskWorker(QThread):
    line = Signal(str)
    exited = Signal(int)

    def __init__(self, argv, env, key, parent=None):
        super().__init__(parent)
        self.runner = fs.TaskRunner(argv, env, key, on_line=self.line.emit, on_exit=self.exited.emit)

    def run(self) -> None:
        try:
            self.runner.run()
        except Exception as exc:  # a missing exe must not leave the UI waiting
            self.line.emit(f"[errore] {type(exc).__name__}: {exc}")
            self.exited.emit(-1)


def _read_persisted(client) -> FreefallSettings:
    try:
        return FreefallSettings(**client.freefall()["settings"])
    except Exception:
        try:
            return load_config().freefall
        except Exception:
            return FreefallSettings()


def save_settings(client, settings: FreefallSettings) -> None:
    """Through the hub (it also registers/removes the MCP server); straight into
    config.json only when the hub cannot be reached. A validation error is raised."""
    import httpx
    try:
        client.set_freefall(asdict(settings))
    except (httpx.TransportError, httpx.TimeoutException):
        config = load_config()
        config.freefall = settings
        save_config(config)


class FreefallPanel(QWidget):
    state_changed = Signal(str)  # text for the tab title

    def __init__(self, client, parent=None, *, initial: FreefallSettings | None = None, auto_poll: bool = True):
        super().__init__(parent)
        self.client = client
        self._persisted = initial if initial is not None else _read_persisted(client)
        self._detection: fs.Detection | None = None
        self._gateway: fs.GatewayResult | None = None
        self._failed = False
        self._check_worker: _CheckWorker | None = None
        self._task_worker: _TaskWorker | None = None
        self._build_ui()
        self._load_form(self._persisted)
        self._render()
        self.timer = QTimer(self)
        # Polls only while the tab is on screen: each check is an HTTPS request.
        self.timer.timeout.connect(lambda: self.isVisible() and self.refresh())
        if auto_poll:
            self.timer.start(15000)
            QTimer.singleShot(500, self.refresh)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        inner = QWidget()
        layout = QVBoxLayout(inner)

        self.status_label = QLabel()
        self.status_label.setStyleSheet("font-size: 15px; font-weight: 600;")
        layout.addWidget(self.status_label)
        self.detail_label = QLabel()
        self.detail_label.setWordWrap(True)
        layout.addWidget(self.detail_label)
        self.error_label = QLabel()
        self.error_label.setStyleSheet("color: #c62828;")
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)

        box = QGroupBox("Gateway e modelli")
        form = QFormLayout(box)
        self.url_edit = QLineEdit()
        form.addRow("URL gateway", self.url_edit)
        key_row = QHBoxLayout()
        self.key_edit = QLineEdit()
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_save = QPushButton("Salva chiave")
        self.key_save.clicked.connect(self._save_key)
        key_row.addWidget(self.key_edit, 1)
        key_row.addWidget(self.key_save)
        form.addRow("Chiave API", key_row)
        self.key_state = QLabel()
        form.addRow("", self.key_state)
        self.planner_combo = QComboBox()
        self.planner_combo.setEditable(True)
        self.decider_combo = QComboBox()
        self.decider_combo.setEditable(True)
        form.addRow("Planner (agisce)", self.planner_combo)
        form.addRow("Decider (giudizi rapidi)", self.decider_combo)
        presets = QHBoxLayout()
        self.preset_buttons: dict[str, QPushButton] = {}
        for name in fs.PRESETS:
            button = QPushButton(name)
            button.clicked.connect(lambda _=False, n=name: self._apply_preset(n))
            self.preset_buttons[name] = button
            presets.addWidget(button)
        presets.addStretch(1)
        form.addRow("Preset", presets)
        self.test_button = QPushButton("Testa connessione")
        self.test_button.clicked.connect(self.refresh)
        form.addRow("", self.test_button)
        layout.addWidget(box)

        run_box = QGroupBox("Esecuzione")
        run_form = QFormLayout(run_box)
        self.mode_combo = QComboBox()
        self.mode_combo.addItems(FREEFALL_MODES)
        self.mode_combo.currentTextChanged.connect(self._mode_changed)
        run_form.addRow("Modalita'", self.mode_combo)
        self.mode_note = QLabel()
        self.mode_note.setWordWrap(True)
        run_form.addRow("", self.mode_note)
        self.app_edit = QLineEdit()
        self.app_edit.setPlaceholderText("opzionale, es. Notepad: lavora solo su quell'app")
        run_form.addRow("App (modalita' privata)", self.app_edit)
        self.seconds_spin = QSpinBox()
        self.seconds_spin.setRange(10, 3600)
        run_form.addRow("Durata massima (s)", self.seconds_spin)
        self.disclosure_label = QLabel()
        self.disclosure_label.setWordWrap(True)
        run_form.addRow("Cosa viene inviato", self.disclosure_label)
        self.disclosure = QCheckBox("Ho capito e accetto")
        run_form.addRow("", self.disclosure)
        self.save_button = QPushButton("Salva impostazioni")
        self.save_button.clicked.connect(self._save)
        run_form.addRow("", self.save_button)
        layout.addWidget(run_box)

        task_box = QGroupBox("Task")
        task_layout = QVBoxLayout(task_box)
        row = QHBoxLayout()
        self.task_edit = QLineEdit()
        self.task_edit.setPlaceholderText("Cosa deve fare Freefall?")
        self.task_edit.returnPressed.connect(self._run)
        self.run_button = QPushButton("Avvia")
        self.run_button.clicked.connect(self._run)
        self.stop_button = QPushButton("Ferma")
        self.stop_button.clicked.connect(self._stop)
        row.addWidget(self.task_edit, 1)
        row.addWidget(self.run_button)
        row.addWidget(self.stop_button)
        task_layout.addLayout(row)
        hint = QLabel("Mentre gira lo schermo e' condiviso (bordo giallo). Esc due volte ferma tutto.")
        hint.setWordWrap(True)
        task_layout.addWidget(hint)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        self.log_view.setMinimumHeight(160)
        task_layout.addWidget(self.log_view)
        layout.addWidget(task_box)

        mcp_box = QGroupBox("Usa da Claude Code")
        mcp_layout = QVBoxLayout(mcp_box)
        self.mcp_check = QCheckBox("Esponi Freefall a Claude Code tramite mcp-hub (server MCP \"freefall\")")
        self.mcp_check.clicked.connect(self._toggle_mcp)
        mcp_layout.addWidget(self.mcp_check)
        self.mcp_note = QLabel(
            "Registra il server MCP di Freefall nell'hub; poi premi \"Sync clients\" nel tab Server per "
            "scriverlo in Claude Code (.claude e .claude-work). Funzione sperimentale: l'elenco dei tool e' "
            "verificato su Windows, non ogni tool end to end.")
        self.mcp_note.setWordWrap(True)
        mcp_layout.addWidget(self.mcp_note)
        layout.addWidget(mcp_box)
        layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(inner)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

    # ----------------------------------------------------------- form <-> settings
    def _load_form(self, s: FreefallSettings) -> None:
        self.url_edit.setText(s.baseUrl)
        self._set_models(None, s.planner, s.decider)
        self.mode_combo.setCurrentText(s.mode)
        self.app_edit.setText(s.app)
        self.seconds_spin.setValue(s.maxSeconds)
        self.mcp_check.setChecked(s.mcpRegistered)
        self._update_disclosure_text(s.baseUrl)
        self.disclosure.setChecked(s.disclosureAccepted)
        self._mode_changed(s.mode)

    def _set_models(self, models: list[str] | None, planner: str, decider: str) -> None:
        names = list(models) if models else list(fs.WANTED_MODELS)
        for combo, current in ((self.planner_combo, planner), (self.decider_combo, decider)):
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(names if current in names else [current, *names])
            combo.setCurrentText(current)
            combo.blockSignals(False)

    def _update_disclosure_text(self, url: str) -> None:
        host = urlparse(url).hostname or "il gateway"
        self.disclosure_label.setText(
            f"Lo schermo (o solo l'app scelta), il testo e l'audio che servono vanno a {host} "
            "e ai provider che inoltra, finche' il task gira.")

    def _form_settings(self, mcp: bool | None = None) -> FreefallSettings:
        """Validated settings from the form; raises ValueError with a readable message.
        `mcpRegistered` comes from what the hub has (or from the checkbox click that asks
        for a change), never from the checkbox state alone: a stale checkbox must not
        unregister the server when some other setting is saved."""
        return freefall_settings_from_dict({
            "baseUrl": self.url_edit.text(),
            "planner": self.planner_combo.currentText(),
            "decider": self.decider_combo.currentText(),
            "mode": self.mode_combo.currentText(),
            "app": self.app_edit.text(),
            "maxSeconds": self.seconds_spin.value(),
            "installDir": self._persisted.installDir,
            "disclosureAccepted": self.disclosure.isChecked(),
            "mcpRegistered": self._persisted.mcpRegistered if mcp is None else mcp,
        })

    def _mode_changed(self, mode: str) -> None:
        self.mode_note.setText(fs.MODE_NOTES.get(mode, ""))

    def _apply_preset(self, name: str) -> None:
        planner, decider = fs.PRESETS[name]
        models = [self.planner_combo.itemText(i) for i in range(self.planner_combo.count())]
        self._set_models(models, planner, decider)

    # ----------------------------------------------------------------- actions
    def _toggle_mcp(self, checked: bool) -> None:
        if not self._save(mcp=checked):
            self.mcp_check.setChecked(self._persisted.mcpRegistered)

    def _save(self, mcp: bool | None = None) -> bool:
        try:
            settings = self._form_settings(mcp)
            save_settings(self.client, settings)
        except (ValueError, RuntimeError, HubTooOldError) as exc:
            self.error_label.setText(str(exc))
            self._load_form(self._persisted)  # do not leave the form showing what was refused
            return False
        self._persisted = settings
        self._update_disclosure_text(settings.baseUrl)
        self.error_label.setText("")
        self.refresh()
        return True

    def _save_key(self) -> None:
        value = self.key_edit.text().strip()
        if not value:
            self.error_label.setText("Incolla la chiave API del gateway.")
            return
        if not secrets.available():
            self.error_label.setText("Nessun credential store disponibile: la chiave non viene salvata in chiaro.")
            return
        try:
            secrets.set_secret(FREEFALL_SECRET_SERVER, FREEFALL_SECRET_KEY, value)
        except secrets.SecretError as exc:
            self.error_label.setText(f"Chiave non salvata: {exc}")
            return
        self.key_edit.clear()  # never keep it in the widget
        self.error_label.setText("")
        self.refresh()

    def refresh(self) -> None:
        if self._check_worker is not None and self._check_worker.isRunning():
            return
        try:
            settings = self._form_settings()
        except ValueError:
            settings = self._persisted
        self._check_worker = _CheckWorker(settings, self.client, self)
        self._check_worker.done.connect(self._on_checked)
        self._check_worker.start()

    def _on_checked(self, detection, gateway, stored=None) -> None:
        self._detection, self._gateway = detection, gateway
        if stored is not None and stored.mcpRegistered != self._persisted.mcpRegistered:
            # changed behind the panel's back (the API, another window): follow the hub
            self._persisted = replace(self._persisted, mcpRegistered=stored.mcpRegistered)
            self.mcp_check.setChecked(stored.mcpRegistered)
        if gateway is not None and gateway.key_ok:
            self._set_models(gateway.models, self.planner_combo.currentText(), self.decider_combo.currentText())
        self._render()

    def _run(self) -> None:
        if self.is_running():
            return
        try:
            settings = self._form_settings()
        except ValueError as exc:
            self.error_label.setText(str(exc))
            return
        text = self.task_edit.text()
        try:
            fs.build_command(settings, text)  # validates text and disclosure before anything is stored
        except fs.TaskError as exc:
            self.error_label.setText(str(exc))
            return
        if not self._save():
            return
        key = secrets.get_secret(FREEFALL_SECRET_SERVER, FREEFALL_SECRET_KEY) if secrets.available() else None
        if not key:
            self.error_label.setText("Salva prima la chiave API.")
            return
        argv = fs.build_command(settings, text)
        env = fs.build_environment(settings, key)
        self._failed = False
        self.log_view.clear()
        self.log_view.appendPlainText(f"planner={settings.planner} decider={settings.decider} mode={settings.mode}")
        self._task_worker = _TaskWorker(argv, env, key, self)
        self._task_worker.line.connect(self.log_view.appendPlainText)
        self._task_worker.exited.connect(self._on_exited)
        self._task_worker.start()
        self._render()

    def _stop(self) -> None:
        if self._task_worker is not None:
            self._task_worker.runner.stop()

    def _on_exited(self, code: int) -> None:
        stopped = self._task_worker is not None and self._task_worker.runner.stopped
        self._failed = code != 0 and not stopped
        self.log_view.appendPlainText("[fermato]" if stopped else f"[terminato, codice {code}]")
        self._task_worker = None
        self._render()

    def is_running(self) -> bool:
        return self._task_worker is not None

    def shutdown(self) -> None:
        """Called when the window closes: never leave Freefall sharing the screen behind."""
        self._stop()
        for worker in (self._task_worker, self._check_worker):
            if worker is not None:
                worker.wait(5000)

    # ------------------------------------------------------------------ render
    def phase(self) -> fs.Phase:
        return fs.derive_phase(self._detection, self._gateway, running=self.is_running(), failed=self._failed)

    def tab_title(self) -> str:
        return fs.tab_title(self.phase())

    def _render(self) -> None:
        phase = self.phase()
        self.status_label.setText(fs.PHASE_TEXT[phase])
        self.status_label.setStyleSheet(f"font-size: 15px; font-weight: 600; color: {_PHASE_COLOR[phase]};")
        d, g = self._detection, self._gateway
        lines = []
        if d is not None:
            if d.installed:
                lines.append(f"Freefall: {d.client_exe}")
            else:
                lines.append(f"Freefall non trovato in {d.install_dir}. Scaricalo da {fs.RELEASES_URL}")
            self.key_state.setText("Chiave salvata nel credential store." if d.key_present else "Nessuna chiave salvata.")
        if g is not None:
            lines.append(f"Gateway: {g.summary()}")
        self.detail_label.setText("\n".join(lines))
        running = self.is_running()
        ready = phase in (fs.Phase.READY, fs.Phase.ERROR)
        self.run_button.setEnabled(ready and not running)
        self.stop_button.setEnabled(running)
        for widget in (self.url_edit, self.planner_combo, self.decider_combo, self.mode_combo, self.app_edit,
                       self.seconds_spin, self.save_button, self.key_save, self.mcp_check):
            widget.setEnabled(not running)
        for button in self.preset_buttons.values():
            button.setEnabled(not running)
        self.state_changed.emit(self.tab_title())
