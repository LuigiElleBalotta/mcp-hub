"""The Freefall tab (headless, offscreen Qt): settings, key handling, run/stop, tab wiring."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sys
from pathlib import Path

import httpx
import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication

from mcp_hub import freefall_setup as fs
from mcp_hub import secrets
from mcp_hub.config import FreefallSettings
from mcp_hub.gui.freefall_panel import FreefallPanel

KEY = "sk-test-0123456789abcdef"


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class FakeClient:
    def __init__(self, reachable=True):
        self.settings = FreefallSettings()
        self.calls = []
        self.reachable = reachable

    def freefall(self):
        return {"settings": self.settings.__dict__.copy()}

    def set_freefall(self, data):
        if not self.reachable:
            raise httpx.ConnectError("hub down")
        self.calls.append(data)
        self.settings = FreefallSettings(**data)


class FakeStore:
    def __init__(self, available=True, key=None):
        self.available_ = available
        self.key = key
        self.writes = []

    def install(self, monkeypatch):
        monkeypatch.setattr(secrets, "available", lambda: self.available_)
        monkeypatch.setattr(secrets, "get_secret", lambda s, k: self.key)
        monkeypatch.setattr(secrets, "set_secret", lambda s, k, v: self.writes.append((s, k, v)) or setattr(self, "key", v))


def ready_detection(key=True, installed=True):
    return fs.Detection(Path("C:/F"), Path("C:/F/bin/freefall-windows.exe"), Path("C:/F/brain/python/python.exe"),
                        installed, installed, True, key)


def make_panel(app, monkeypatch, client=None, store=None, detection=None, gateway=None):
    (store or FakeStore(key=KEY)).install(monkeypatch)
    panel = FreefallPanel(client or FakeClient(), initial=FreefallSettings(), auto_poll=False)
    panel._on_checked(detection or ready_detection(), gateway or fs.GatewayResult(
        reachable=True, key_ok=True, models=list(fs.WANTED_MODELS)))
    return panel


def test_ready_panel_shows_defaults_and_enables_run(app, monkeypatch):
    p = make_panel(app, monkeypatch)
    assert p.phase() is fs.Phase.READY and p.tab_title() == "Freefall"
    assert p.planner_combo.currentText() == "cc/claude-sonnet-5-5"
    assert p.decider_combo.currentText() == "cc/claude-haiku-5-5"
    assert p.run_button.isEnabled() and not p.stop_button.isEnabled()
    assert "drive" not in [p.mode_combo.itemText(i) for i in range(p.mode_combo.count())]


@pytest.mark.parametrize("kw,phase", [
    (dict(detection=ready_detection(installed=False)), fs.Phase.NOT_INSTALLED),
    (dict(detection=ready_detection(key=False)), fs.Phase.NO_KEY),
    (dict(gateway=fs.GatewayResult()), fs.Phase.GATEWAY_DOWN),
])
def test_blocked_states_disable_run_and_name_the_problem(app, monkeypatch, kw, phase):
    p = make_panel(app, monkeypatch, **kw)
    assert p.phase() is phase
    assert not p.run_button.isEnabled()
    assert fs.PHASE_TEXT[phase] in p.tab_title()


def test_presets_change_models_only(app, monkeypatch):
    p = make_panel(app, monkeypatch)
    p.preset_buttons["Potente"].click()
    assert p.planner_combo.currentText() == "cc/claude-opus-5-5"
    assert p.decider_combo.currentText() == "cc/claude-haiku-5-5"
    p.preset_buttons["Economico"].click()
    assert p.planner_combo.currentText() == "cc/claude-haiku-5-5"


def test_save_goes_through_the_hub_and_never_carries_a_key(app, monkeypatch):
    client = FakeClient()
    p = make_panel(app, monkeypatch, client=client)
    monkeypatch.setattr(p, "refresh", lambda: None)
    p.mode_combo.setCurrentText("background")
    p.app_edit.setText("Notepad")
    assert p._save()
    sent = client.calls[-1]
    assert sent["mode"] == "background" and sent["app"] == "Notepad"
    assert KEY not in repr(sent) and not any("key" in name.lower() for name in sent)


def test_invalid_settings_show_an_error_and_restore_the_form(app, monkeypatch):
    p = make_panel(app, monkeypatch)
    monkeypatch.setattr(p, "refresh", lambda: None)
    p.url_edit.setText("http://gateway.example/v1")
    assert not p._save()
    assert "https" in p.error_label.text()
    assert p.url_edit.text() == FreefallSettings().baseUrl


def test_save_key_goes_to_the_store_and_is_cleared_from_the_widget(app, monkeypatch):
    store = FakeStore(key=None)
    p = make_panel(app, monkeypatch, store=store)
    monkeypatch.setattr(p, "refresh", lambda: None)
    p.key_edit.setText("  sk-new  ")
    p._save_key()
    assert store.writes == [("freefall", "OPENAI_COMPATIBLE_API_KEY", "sk-new")]
    assert p.key_edit.text() == ""


def test_no_store_means_no_plaintext_fallback(app, monkeypatch):
    store = FakeStore(available=False)
    p = make_panel(app, monkeypatch, store=store, detection=ready_detection())
    p.key_edit.setText("sk-new")
    p._save_key()
    assert not store.writes and "credential store" in p.error_label.text()


def test_run_requires_disclosure_and_text(app, monkeypatch):
    p = make_panel(app, monkeypatch)
    p.task_edit.setText("scroll down")
    p.disclosure.setChecked(False)
    p._run()
    assert not p.is_running() and "avviso" in p.error_label.text()
    p.disclosure.setChecked(True)
    p.task_edit.setText("   ")
    p._run()
    assert not p.is_running()


def test_run_streams_redacted_output_and_ends(app, monkeypatch):
    client = FakeClient()
    p = make_panel(app, monkeypatch, client=client)
    monkeypatch.setattr(p, "refresh", lambda: None)
    monkeypatch.setattr(
        fs, "build_command", lambda settings, text, exe=None: [sys.executable, "-c", f"print('hi'); print('k {KEY}')"])
    p.disclosure.setChecked(True)
    p.task_edit.setText("scroll down")
    p._run()
    assert p.is_running() and p.stop_button.isEnabled() and not p.run_button.isEnabled()
    worker = p._task_worker
    worker.wait(10000)
    app.processEvents()
    text = p.log_view.toPlainText()
    assert "hi" in text and "k ***" in text and KEY not in text
    assert not p.is_running() and "codice 0" in text
    assert client.settings.disclosureAccepted is True  # accepted once, persisted


def test_failed_task_marks_error_and_stop_is_not_an_error(app, monkeypatch):
    p = make_panel(app, monkeypatch)
    p._task_worker = type("W", (), {"runner": type("R", (), {"stopped": False})()})()
    p._on_exited(2)
    assert p.phase() is fs.Phase.ERROR
    p._task_worker = type("W", (), {"runner": type("R", (), {"stopped": True})()})()
    p._on_exited(-1)
    assert p.phase() is fs.Phase.READY


def test_tab_is_in_the_main_window(app, monkeypatch):
    from mcp_hub.gui.main_window import MainWindow
    FakeStore(key=None).install(monkeypatch)
    monkeypatch.setattr(MainWindow, "_check_for_updates", lambda self: None)
    monkeypatch.setattr(FreefallPanel, "refresh", lambda self: None)

    class Client(FakeClient):
        def status(self):
            return {}

        def rizzo(self):
            return {"settings": {}, "status": None}

    win = MainWindow(client=Client())
    win.timer.stop()
    try:
        titles = [win.tabs.tabText(i).split(" - ")[0].split(" \u2014 ")[0] for i in range(win.tabs.count())]
        assert titles == ["Server", "Rizzo Flow / Jev", "Freefall"]
    finally:
        win.freefall_panel.shutdown()
        win.close()


# ------------------------------------------------ the MCP checkbox must not unregister by accident

def test_saving_other_settings_keeps_the_mcp_registration_the_hub_has(app, monkeypatch):
    """Found live: the hub had `freefall` registered (set through the API), the open panel still
    showed the checkbox off, and "Salva impostazioni" sent mcpRegistered=false: the server vanished."""
    client = FakeClient()
    p = make_panel(app, monkeypatch, client=client)
    monkeypatch.setattr(p, "refresh", lambda: None)
    p._on_checked(ready_detection(), fs.GatewayResult(reachable=True, key_ok=True, models=list(fs.WANTED_MODELS)),
                  FreefallSettings(mcpRegistered=True))          # the hub says: registered
    assert p.mcp_check.isChecked()                                # the panel follows
    p.mcp_check.setChecked(False)                                 # even a stale widget state...
    p.mode_combo.setCurrentText("guide")
    assert p._save()
    assert client.calls[-1]["mcpRegistered"] is True             # ...does not unregister
    assert client.calls[-1]["mode"] == "guide"


def test_only_the_checkbox_click_changes_the_registration(app, monkeypatch):
    client = FakeClient()
    p = make_panel(app, monkeypatch, client=client)
    monkeypatch.setattr(p, "refresh", lambda: None)
    p.mcp_check.click()
    assert client.calls[-1]["mcpRegistered"] is True
    p.mcp_check.click()
    assert client.calls[-1]["mcpRegistered"] is False


def test_a_refused_registration_unticks_the_box(app, monkeypatch):
    class Refusing(FakeClient):
        def set_freefall(self, data):
            raise RuntimeError("save the API key before exposing Freefall to Claude Code")

    p = make_panel(app, monkeypatch, client=Refusing())
    monkeypatch.setattr(p, "refresh", lambda: None)
    p.mcp_check.click()
    assert not p.mcp_check.isChecked() and "API key" in p.error_label.text()
