import os
import sys
from pathlib import Path
import pytest

from mcp_hub import self_update
from mcp_hub.updater import UpdateInfo


def _info(**assets: str) -> UpdateInfo:
    return UpdateInfo(version="1.3.0", url="u", prerelease=False, assets=assets)


def test_apply_update_rejects_release_missing_an_exe_asset(tmp_path):
    info = _info(**{"mcp-hub.exe": "https://dl/mcp-hub.exe"})  # gui exe missing
    with pytest.raises(ValueError):
        self_update.apply_update(info, hub_pid=123, work_dir=tmp_path)


def test_apply_update_downloads_writes_script_and_launches_helper(tmp_path, monkeypatch):
    info = _info(**{
        "mcp-hub.exe": "https://dl/mcp-hub.exe",
        "mcp-hub-gui.exe": "https://dl/mcp-hub-gui.exe",
    })
    downloaded = []

    def fake_download(url, dest):
        downloaded.append((url, dest))
        dest.write_bytes(b"fake-exe")

    launched = {}

    class _FakePopen:
        def __init__(self, args, **kwargs):
            launched["args"] = args
            launched["kwargs"] = kwargs

    monkeypatch.setattr(self_update, "download_asset", fake_download)
    monkeypatch.setattr(self_update.subprocess, "Popen", _FakePopen)

    hub_exe = tmp_path / "install" / "mcp-hub.exe"
    gui_exe = tmp_path / "install" / "mcp-hub-gui.exe"
    work_dir = tmp_path / "update-staging"

    self_update.apply_update(info, hub_pid=4242, work_dir=work_dir, hub_exe=hub_exe, gui_exe=gui_exe)

    assert {u for u, _ in downloaded} == {"https://dl/mcp-hub.exe", "https://dl/mcp-hub-gui.exe"}
    assert (work_dir / "apply_update.ps1").exists()

    args = launched["args"]
    assert "-HubPid" in args and "4242" in args
    assert str(hub_exe) in args
    assert str(gui_exe) in args


def test_gui_exe_path_outside_staging_is_the_running_exe(tmp_path, monkeypatch):
    exe = tmp_path / "Programs" / "mcp-hub" / "mcp-hub-gui.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"x")
    monkeypatch.setattr(self_update.sys, "executable", str(exe))
    assert self_update.gui_exe_path() == exe
    assert self_update.hub_exe_path() == exe.parent / "mcp-hub.exe"


def test_gui_exe_path_running_from_staging_targets_the_default_install_dir(tmp_path, monkeypatch):
    # Regression: GUI launched from %LOCALAPPDATA%\mcp-hub\update-staging used to treat the
    # staging copy as the install and fail with "Accesso negato" overwriting itself.
    staged = tmp_path / "mcp-hub" / "update-staging" / "mcp-hub-gui.exe"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"x")
    monkeypatch.setattr(self_update.sys, "executable", str(staged))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert self_update.gui_exe_path() == tmp_path / "Programs" / "mcp-hub" / "mcp-hub-gui.exe"
    assert self_update.hub_exe_path() == tmp_path / "Programs" / "mcp-hub" / "mcp-hub.exe"


def test_fresh_staging_dir_is_new_each_time_and_removes_old_attempts(tmp_path):
    root = tmp_path / "update-staging"
    root.mkdir()
    (root / "mcp-hub.exe.part").write_bytes(b"old")
    old = self_update.fresh_staging_dir(root, "1.0.7")
    (old / "mcp-hub.exe").write_bytes(b"old")
    new = self_update.fresh_staging_dir(root, "1.0.8")
    assert new != old and new.is_dir() and list(new.iterdir()) == []
    assert not old.exists()
    assert not (root / "mcp-hub.exe.part").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file locking")
def test_download_into_fresh_dir_succeeds_while_an_old_exe_is_locked(tmp_path):
    import ctypes

    from mcp_hub.updater import download_asset

    class Resp:
        content = b"new exe"

        def raise_for_status(self):
            pass

    root = tmp_path / "update-staging"
    root.mkdir()
    running = root / "mcp-hub-gui.exe"
    running.write_bytes(b"running")
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = ctypes.c_void_p
    handle = k32.CreateFileW(str(running), 0x80000000, 0, None, 3, 0, None)  # read, no sharing
    assert handle not in (None, ctypes.c_void_p(-1).value)
    try:
        with pytest.raises(PermissionError):  # the old behaviour: same dir
            download_asset("u", running, fetch=lambda url: Resp())
        work = self_update.fresh_staging_dir(root, "1.0.8")
        download_asset("u", work / "mcp-hub-gui.exe", fetch=lambda url: Resp())
        assert (work / "mcp-hub-gui.exe").read_bytes() == b"new exe"
        assert running.exists()  # the locked one is left alone
    finally:
        k32.CloseHandle(ctypes.c_void_p(handle))


# ------------------------------------------------- the REAL helper, a real PowerShell, on Windows

WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="the updater swaps exes with a PowerShell helper (Windows)")


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run_real_helper(tmp_path, monkeypatch, *, hub_listening=True, lock_hub_target=False, hub_source=None):
    """Runs the actual helper (real PowerShell, `-Headless`: no window) through `apply_update`
    against a throw-away install folder; "listening" is a socket opened by the test on a free port.
    Returns (log text, result dict | None, install dir, release dir)."""
    import contextlib
    import ctypes
    import json
    import shutil
    import socket
    import time

    from mcp_hub import self_update
    from mcp_hub.updater import UpdateInfo

    whoami = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"  # a harmless real exe
    new_dir = tmp_path / "release"
    new_dir.mkdir()
    install = tmp_path / "install"
    install.mkdir()
    for name in (self_update.HUB_EXE_NAME, self_update.GUI_EXE_NAME):
        shutil.copy2(hub_source if (hub_source and name == self_update.HUB_EXE_NAME) else whoami, new_dir / name)
        with open(new_dir / name, "ab") as f:
            f.write(b"NEWVERSION")  # trailing bytes: a different file that still runs
        (install / name).write_bytes(b"OLD")

    monkeypatch.setattr(self_update, "download_asset",
                        lambda url, dest, fetch=None: shutil.copy2(url, dest))  # `url` is a local path here
    monkeypatch.setattr(self_update, "_current_pid", lambda: 0)  # no GUI process to wait for
    info = UpdateInfo("9.9.9", "http://x", False, {
        self_update.HUB_EXE_NAME: str(new_dir / self_update.HUB_EXE_NAME),
        self_update.GUI_EXE_NAME: str(new_dir / self_update.GUI_EXE_NAME)})
    work = tmp_path / "work"
    result_file = tmp_path / "last_update.json"
    handle = None
    with contextlib.ExitStack() as stack:
        if hub_listening:
            server = stack.enter_context(socket.socket())
            server.bind(("127.0.0.1", 0))
            server.listen(5)
            port = server.getsockname()[1]
        else:
            port = _free_port()
        if lock_hub_target:  # the "antivirus holds the old exe" case: open without sharing
            k32 = ctypes.windll.kernel32
            k32.CreateFileW.restype = ctypes.c_void_p
            handle = k32.CreateFileW(str(install / self_update.HUB_EXE_NAME), 0x80000000, 0, None, 3, 0, None)
            assert handle not in (None, ctypes.c_void_p(-1).value)
        try:
            self_update.apply_update(
                info, hub_pid=0, work_dir=work, hub_exe=install / self_update.HUB_EXE_NAME,
                gui_exe=install / self_update.GUI_EXE_NAME, hub_port=port, result_path=result_file,
                hub_wait_seconds=1, headless=True)
            log = work / "apply_update.log"
            deadline = time.time() + 60
            while time.time() < deadline and not (log.exists() and "started gui" in log.read_text(encoding="utf-8")):
                time.sleep(0.2)
        finally:
            if handle is not None:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
    text = log.read_text(encoding="utf-8") if log.exists() else "(the helper never wrote its log)"
    result = json.loads(result_file.read_text(encoding="utf-8")) if result_file.exists() else None
    return text, result, install, new_dir


@WINDOWS_ONLY
def test_the_real_helper_replaces_both_exes_and_relaunches_them(tmp_path, monkeypatch):
    """Found live on 1.3.1 -> 1.3.2: the helper was launched DETACHED_PROCESS, PowerShell never ran
    the script, and the update silently did nothing. This runs the actual helper: no mocks between
    `apply_update` and the exes landing in the install folder."""
    from mcp_hub import self_update

    text, result, install, new_dir = _run_real_helper(tmp_path, monkeypatch)
    assert "replace: hub=True gui=True" in text and "started hub" in text and "started gui" in text, text
    assert "hub listening: True" in text, text
    for name in (self_update.HUB_EXE_NAME, self_update.GUI_EXE_NAME):
        assert (install / name).read_bytes() == (new_dir / name).read_bytes()
    assert result == {"ok": True, "version": "9.9.9", "replaced": True, "hubUp": True, "log": result["log"]}


@WINDOWS_ONLY
def test_the_real_helper_reports_a_hub_that_never_listens(tmp_path, monkeypatch):
    """A started process is not a working hub (1.3.3 -> 1.4.0: the hub was gone and nothing said so)."""
    text, result, install, new_dir = _run_real_helper(tmp_path, monkeypatch, hub_listening=False)
    assert text.count("started hub") == 2, text  # one retry
    assert "hub listening: False" in text and "FAILED" in text, text
    assert result["ok"] is False and result["replaced"] is True and result["hubUp"] is False


@WINDOWS_ONLY
def test_the_real_helper_reports_locked_exes_and_still_restarts_the_old_ones(tmp_path, monkeypatch):
    text, result, install, new_dir = _run_real_helper(tmp_path, monkeypatch, lock_hub_target=True)
    assert "replace: hub=False" in text, text
    # it still tries to bring the old hub and the GUI back (this test's exclusive lock even stops the
    # old exe from starting, a real antivirus scan usually does not)
    assert ("started hub" in text or "FAILED to start hub" in text) and "started gui" in text, text
    assert "NON riuscito" in text, text
    assert result["ok"] is False and result["replaced"] is False


def test_explain_update_names_every_step():
    from mcp_hub import self_update

    text = self_update.explain_update("1.4.1")
    for needle in ("1.4.1", "Scarico", "perdono la connessione", "finestra di avanzamento", "si riapre da solo",
                   "Non devi fare nulla"):
        assert needle in text


def test_consume_update_result_reads_once_and_deletes(tmp_path):
    from mcp_hub import self_update

    path = tmp_path / "last_update.json"
    path.write_text('{"ok": true, "version": "1.4.1"}', encoding="utf-8-sig")  # PowerShell may add a BOM
    assert self_update.consume_update_result(path) == {"ok": True, "version": "1.4.1"}
    assert not path.exists()
    assert self_update.consume_update_result(path) is None


@pytest.mark.parametrize("content", ["not json", "[1, 2]", ""])
def test_consume_update_result_ignores_garbage(tmp_path, content):
    from mcp_hub import self_update

    path = tmp_path / "last_update.json"
    path.write_text(content, encoding="utf-8")
    assert self_update.consume_update_result(path) is None
    assert not path.exists()  # a broken file must not be re-read at every start


def test_helper_script_has_the_new_parameters_and_five_steps():
    from mcp_hub import self_update

    script = self_update._HELPER_SCRIPT
    for needle in ("$Version", "$HubPort", "$ResultPath", "$HubWaitSeconds", "[switch]$Headless",
                   "Show-Step 1", "Show-Step 2", "Show-Step 3", "Show-Step 4", "Show-Step 5"):
        assert needle in script


# ------------------------------------------------------------ hub-start-diagnostics

def test_clean_child_env_drops_pyinstaller_variables_and_asks_for_a_reset():
    env = self_update.clean_child_env({"PATH": "x", "_PYI_APPLICATION_HOME_DIR": "C:/gone", "_MEIPASS2": "y", "_pyi_x": "z"})
    assert env == {"PATH": "x", "PYINSTALLER_RESET_ENVIRONMENT": "1"}


def test_launch_detached_sends_the_child_output_to_the_log(tmp_path):
    log = tmp_path / "hub.log"
    proc = self_update.launch_detached(
        [sys.executable, "-c", "import sys; print('out-line'); print('err-line', file=sys.stderr)"], log_path=log)
    proc.wait(20)
    text = log.read_text(encoding="utf-8", errors="replace")
    assert "out-line" in text and "err-line" in text and "start:" in text


def test_the_log_is_emptied_when_it_grows_too_big(tmp_path, monkeypatch):
    monkeypatch.setattr(self_update, "HUB_LOG_MAX_BYTES", 10)
    log = tmp_path / "hub.log"
    log.write_bytes(b"x" * 500)
    self_update.launch_detached([sys.executable, "-c", "print('new')"], log_path=log).wait(20)
    assert "xxxxx" not in log.read_text(encoding="utf-8", errors="replace")


def test_the_helper_starts_the_hub_clean_hidden_and_reports_its_output():
    script = self_update._HELPER_SCRIPT
    assert "PYINSTALLER_RESET_ENVIRONMENT" in script and '_PYI*' in script
    assert "-WindowStyle Hidden" in script and "-RedirectStandardError" in script
    assert "Errore dell'hub" in script


def test_helper_log_carries_what_the_hub_printed_when_it_never_listens(tmp_path, monkeypatch):
    """The stand-in hub (cmd.exe) prints one line and exits: that line must reach the log, because
    a real hub that dies at start prints its error exactly the same way."""
    cmd = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"  # `cmd.exe serve` prints its banner and exits (no stdin)
    log, result, install, release = _run_real_helper(tmp_path, monkeypatch, hub_listening=False, hub_source=cmd)
    assert result and not result["ok"]
    assert "hub output (hub_start_1.out.log)" in log and "Microsoft Corporation" in log
    assert "Errore dell'hub" in log
