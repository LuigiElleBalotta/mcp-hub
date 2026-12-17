"""freefall_setup backend (freefall-tab R2, R4, R5, R7, R8)."""
import json
import sys
from pathlib import Path

import pytest

from mcp_hub import freefall_setup as fs
from mcp_hub.config import FreefallSettings

KEY = "sk-test-0123456789abcdef"


def settings(**kw) -> FreefallSettings:
    base = dict(disclosureAccepted=True)
    base.update(kw)
    return FreefallSettings(**base)


# ---- command and environment ------------------------------------------------

def test_environment_carries_models_url_and_key_but_only_in_env():
    s = settings()
    env = fs.build_environment(s, KEY, base={"PATH": "x", "OPENAI_COMPATIBLE_API_KEY": "stale",
                                            "FREEFALL_OWNER_TOKEN": "stale"})
    assert env["FREEFALL_PROVIDER"] == "openai-compatible:cc/claude-sonnet-5-5"
    assert env["FREEFALL_DECIDER"] == "structured:openai-compatible:cc/claude-haiku-5-5"
    assert env["FREEFALL_OPENAI_COMPATIBLE_BASE_URL"] == s.baseUrl
    assert env["OPENAI_COMPATIBLE_API_KEY"] == KEY
    assert "FREEFALL_OWNER_TOKEN" not in env
    assert KEY not in "".join(fs.freefall_env(s).values())  # the key-less view is safe to store


def test_command_never_contains_the_key_and_has_no_drive_mode():
    argv = fs.build_command(settings(mode="background", app="Notepad"), "open File menu")
    assert KEY not in " ".join(argv)
    assert argv[argv.index("--mode") + 1] == "background"
    assert argv[argv.index("--private") + 1] == "Notepad"
    assert "--yes" in argv and "drive" not in argv


def test_command_requires_text_and_disclosure():
    with pytest.raises(fs.TaskError):
        fs.build_command(settings(), "   ")
    with pytest.raises(fs.TaskError):
        fs.build_command(FreefallSettings(), "scroll down")  # disclosure not accepted -> no --yes ever


def test_no_private_flag_without_app():
    assert "--private" not in fs.build_command(settings(), "scroll down")


def test_redact_line():
    assert fs.redact_line(f"auth {KEY} failed", KEY) == "auth *** failed"
    assert fs.redact_line("plain", KEY) == "plain"
    assert fs.redact_line("plain", None) == "plain"


# ---- presets ---------------------------------------------------------------

def test_standard_preset_is_the_default_settings():
    planner, decider = fs.PRESETS["Standard"]
    s = FreefallSettings()
    assert (s.planner, s.decider) == (planner, decider)
    assert fs.PRESETS["Potente"][0].endswith("opus-5-5")
    assert fs.PRESETS["Economico"] == ("cc/claude-haiku-5-5",) * 2


# ---- gateway check ---------------------------------------------------------

def _get(status, body=""):
    seen = {}

    def get(url, headers, timeout):
        seen.update(url=url, headers=headers)
        return status, body
    return get, seen


def test_gateway_ok_lists_models_and_reports_missing():
    body = json.dumps({"data": [{"id": "cc/claude-haiku-5-5"}, {"id": "cc/claude-sonnet-5-5"}]})
    get, seen = _get(200, body)
    r = fs.check_gateway("https://gw.example/v1/", KEY, get=get)
    assert r.reachable and r.key_ok
    assert seen["url"] == "https://gw.example/v1/models"
    assert seen["headers"]["Authorization"] == f"Bearer {KEY}"
    assert r.missing == ["cc/claude-opus-5-5"]
    assert KEY not in r.summary()


def test_gateway_401_means_reachable_but_bad_key():
    r = fs.check_gateway("https://gw.example/v1", KEY, get=_get(401)[0])
    assert r.reachable and not r.key_ok and r.missing == []


def test_gateway_down_reports_exception_type_only():
    def boom(url, headers, timeout):
        raise OSError(f"connection to {url} with {KEY} failed")
    r = fs.check_gateway("https://gw.example/v1", KEY, get=boom)
    assert not r.reachable
    assert KEY not in r.error and KEY not in r.summary()


def test_gateway_garbage_body():
    r = fs.check_gateway("https://gw.example/v1", KEY, get=_get(200, "<html>")[0])
    assert r.reachable and not r.key_ok


# ---- detection and phase ---------------------------------------------------

def _detect(tmp_path, client=True, store=True, key=True):
    s = settings(installDir=str(tmp_path))
    return fs.detect(
        s, store_available=lambda: store,
        get_secret=lambda server, name: KEY if key else None,
        exists=lambda p: client if p.name == "freefall-windows.exe" else True,
    )


def test_detect_installed_with_key(tmp_path):
    d = _detect(tmp_path)
    assert d.installed and d.brain_present and d.key_present


def test_detect_never_reads_the_key_without_a_store(tmp_path):
    called = []
    s = settings(installDir=str(tmp_path))
    d = fs.detect(s, store_available=lambda: False, get_secret=lambda *a: called.append(a) or KEY,
                  exists=lambda p: True)
    assert not d.key_present and not called


@pytest.mark.parametrize("kw,gateway,running,expected", [
    (dict(client=False), None, False, fs.Phase.NOT_INSTALLED),
    (dict(store=False), None, False, fs.Phase.NO_STORE),
    (dict(key=False), None, False, fs.Phase.NO_KEY),
    ({}, None, False, fs.Phase.CHECKING),
    ({}, fs.GatewayResult(), False, fs.Phase.GATEWAY_DOWN),
    ({}, fs.GatewayResult(reachable=True), False, fs.Phase.KEY_REJECTED),
    ({}, fs.GatewayResult(reachable=True, key_ok=True), False, fs.Phase.READY),
    ({}, fs.GatewayResult(reachable=True, key_ok=True), True, fs.Phase.RUNNING),
])
def test_derive_phase(tmp_path, kw, gateway, running, expected):
    assert fs.derive_phase(_detect(tmp_path, **kw), gateway, running=running) is expected


def test_phase_checking_before_detection():
    assert fs.derive_phase(None, None) is fs.Phase.CHECKING


# ---- task runner -----------------------------------------------------------

def test_runner_redacts_output_and_reports_exit_code():
    lines, exits = [], []
    code = fs.TaskRunner(
        [sys.executable, "-c", f"print('hello'); print('leak {KEY}')"], {}, KEY,
        on_line=lines.append, on_exit=exits.append,
    ).run()
    assert code == 0 and exits == [0]
    assert lines == ["hello", "leak ***"]


def test_runner_stop_kills_the_process():
    import threading
    import time
    exits = []
    runner = fs.TaskRunner(
        [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"], {}, KEY,
        on_line=lambda line: None, on_exit=exits.append,
    )
    t = threading.Thread(target=runner.run)
    t.start()
    for _ in range(100):
        if runner._proc is not None:
            break
        time.sleep(0.05)
    time.sleep(0.5)
    runner.stop()
    t.join(timeout=10)
    assert not t.is_alive() and exits and runner.stopped


# ---- MCP registration ------------------------------------------------------

def test_mcp_server_config_uses_a_secret_reference_not_the_key():
    from mcp_hub import secrets
    cfg = fs.mcp_server_config(settings(installDir=r"C:\Freefall"))
    assert cfg.type == "mcp" and cfg.args == ["-I", "-m", "freefall", "mcp"]
    assert Path(cfg.command).parts[-3:] == ("brain", "python", "python.exe")
    ref = cfg.env["OPENAI_COMPATIBLE_API_KEY"]
    assert secrets.parse_ref(ref) == ("freefall", "OPENAI_COMPATIBLE_API_KEY")
    assert cfg.env["FREEFALL_PROVIDER"].startswith("openai-compatible:")


# ------------------------------------------------ freefall-run migration (hub start)

def test_a_config_with_the_option_on_but_no_wrapper_gets_it_at_start():
    from mcp_hub.config import Config, HubConfig
    config = Config(hub=HubConfig(), servers={})
    config.freefall.mcpRegistered = True
    assert fs.ensure_run_server(config) is True
    assert config.servers["freefall-run"].args[-1] == "freefall-mcp"
    assert fs.ensure_run_server(config) is False, "second time: nothing to do"


def test_no_wrapper_is_added_when_the_option_is_off_or_a_user_already_has_one():
    from mcp_hub.config import Config, HubConfig, ServerConfig
    off = Config(hub=HubConfig(), servers={})
    assert fs.ensure_run_server(off) is False and "freefall-run" not in off.servers
    custom = Config(hub=HubConfig(), servers={"freefall-run": ServerConfig(enabled=True, command="mine", args=[])})
    custom.freefall.mcpRegistered = True
    assert fs.ensure_run_server(custom) is False and custom.servers["freefall-run"].command == "mine"
