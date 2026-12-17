from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from mcp_hub.updater import UpdateInfo, download_asset

HUB_EXE_NAME = "mcp-hub.exe"
GUI_EXE_NAME = "mcp-hub-gui.exe"

# CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS | CREATE_BREAKAWAY_FROM_JOB --
# launches the helper independent of this process's console AND its Job
# Object, so it survives this process (and the hub process) exiting.
#
# Found live (Important finding): CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
# alone detaches from the console and process group, but NOT from a Windows
# Job Object -- if this GUI process happens to be a descendant of a job with
# JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE set (common: many terminal/IDE hosts
# assign one to their child process tree for cleanup), the helper inherits
# that job membership regardless of these flags, and dies WITH the rest of
# the tree the moment it's torn down -- mid-script, before it ever reaches
# Replace-WithRetry or the relaunch. Reproduced live: "Installa e riavvia"
# showed "Download in corso...", both processes exited (the intended part),
# but neither exe got replaced and nothing came back -- the detached helper
# was gone too, with no trace, no error, nothing. CREATE_BREAKAWAY_FROM_JOB
# on process creation is what actually escapes an existing job (subject to
# the job allowing it, which is the default unless a job explicitly sets
# JOB_OBJECT_LIMIT_BREAKAWAY_OK to false).
_DETACHED_FLAGS = 0x00000200 | 0x00000008 | 0x01000000

# The update helper is a POWERSHELL script, and powershell.exe will not run one when it is
# created DETACHED_PROCESS (no console at all): the process starts, exits, and the script
# never executes its first line -- no log, no replace, no relaunch, no error. Found live on
# 1.3.1 -> 1.3.2 ("Installa e riavvia": downloaded, both programs closed, nothing came back,
# the install dir untouched, no apply_update.log), and reproduced by launching a probe script
# with each flag combination: every one containing DETACHED_PROCESS fails, every one without
# it runs. CREATE_NO_WINDOW gives PowerShell a console nobody sees, and together with
# CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB the helper still outlives its parent,
# also when the GUI was started by Task Scheduler (checked).
_HELPER_FLAGS = 0x00000200 | 0x08000000 | 0x01000000

_HELPER_SCRIPT = """\
param(
    [int]$HubPid,
    [int]$GuiPid,
    [string]$NewHubExe,
    [string]$NewGuiExe,
    [string]$TargetHubExe,
    [string]$TargetGuiExe,
    [string]$Version = "",
    [int]$HubPort = 37450,
    [string]$ResultPath = "",
    [int]$HubWaitSeconds = 20,
    [switch]$Headless
)

# Logged to a fixed path next to the downloaded exes so a failed update leaves a trace.
# The progress window (below) is only for the person watching; the log is the record.
$logPath = Join-Path (Split-Path -Parent $NewHubExe) "apply_update.log"
function Log($msg) {
    "$(Get-Date -Format o)  $msg" | Out-File -FilePath $logPath -Append -Encoding utf8
}

$script:ui = $null

# Sleeps while keeping the progress window alive (a plain Start-Sleep would freeze it).
function Pump([int]$ms) {
    $end = (Get-Date).AddMilliseconds($ms)
    do {
        if ($script:ui) { try { [System.Windows.Forms.Application]::DoEvents() } catch {} }
        Start-Sleep -Milliseconds 50
    } while ((Get-Date) -lt $end)
}

function Show-Step([int]$n, [string]$text) {
    Log "step ${n}/5: $text"
    if ($script:ui) {
        try {
            $script:ui.Step.Text = "Passo $n di 5"
            $script:ui.Action.Text = $text
            $script:ui.Form.Refresh()
        } catch {}
        Pump 50
    }
}

Log "start: HubPid=$HubPid GuiPid=$GuiPid Version=$Version HubPort=$HubPort"

if (-not $Headless) {
    try {
        Add-Type -AssemblyName System.Windows.Forms
        Add-Type -AssemblyName System.Drawing
        [System.Windows.Forms.Application]::EnableVisualStyles()
        $form = New-Object System.Windows.Forms.Form
        $form.Text = "mcp-hub - aggiornamento"
        $form.StartPosition = "CenterScreen"
        $form.ClientSize = New-Object System.Drawing.Size(520, 245)
        $form.FormBorderStyle = "FixedDialog"
        $form.ControlBox = $false
        $form.MaximizeBox = $false
        $form.MinimizeBox = $false
        $form.TopMost = $true

        function New-Label($x, $y, $w, $h, $text, $size, $bold) {
            $l = New-Object System.Windows.Forms.Label
            $l.Location = New-Object System.Drawing.Point($x, $y)
            $l.Size = New-Object System.Drawing.Size($w, $h)
            $l.Text = $text
            $style = if ($bold) { [System.Drawing.FontStyle]::Bold } else { [System.Drawing.FontStyle]::Regular }
            $l.Font = New-Object System.Drawing.Font("Segoe UI", $size, $style)
            return $l
        }
        $title = New-Label 16 14 488 26 "Aggiornamento di mcp-hub alla versione $Version" 11 $true
        $step = New-Label 16 46 488 20 "Preparazione..." 9 $false
        $action = New-Label 16 68 488 66 "" 10 $false
        $bar = New-Object System.Windows.Forms.ProgressBar
        $bar.Location = New-Object System.Drawing.Point(16, 138)
        $bar.Size = New-Object System.Drawing.Size(488, 18)
        $bar.Style = "Marquee"
        $note = New-Label 16 164 488 36 "Non chiudere questa finestra: hub e GUI si riaprono da soli tra qualche secondo. I client collegati (Claude Code...) perdono la connessione per un attimo e poi si riagganciano." 9 $false
        $form.Controls.AddRange(@($title, $step, $action, $bar, $note))
        $form.Show()
        $script:ui = [pscustomobject]@{ Form = $form; Step = $step; Action = $action; Bar = $bar; Note = $note }
        Pump 100
    } catch {
        Log "progress window not available: $_"
        $script:ui = $null
    }
}

# 1. both programs must exit first: their exe files are locked while they run
Show-Step 1 "Attendo che la GUI e l'hub si chiudano (fino a 30 secondi)..."
foreach ($p in @($HubPid, $GuiPid)) {
    if ($p -gt 0) {
        $deadline = (Get-Date).AddSeconds(30)
        while ((Get-Process -Id $p -ErrorAction SilentlyContinue) -and ((Get-Date) -lt $deadline)) { Pump 200 }
    }
}
Log "both processes exited (or timed out waiting)"

# 2. The old exes may stay locked for a moment after their process exits
# (antivirus scan, handle release lag) -- retry instead of failing outright.
function Replace-WithRetry($source, $target) {
    for ($i = 0; $i -lt 10; $i++) {
        try {
            Copy-Item -Path $source -Destination $target -Force
            return $true
        } catch {
            Pump 500
        }
    }
    return $false
}

Show-Step 2 "Sostituisco i file di mcp-hub con la nuova versione..."
$hubReplaced = Replace-WithRetry -source $NewHubExe -target $TargetHubExe
$guiReplaced = Replace-WithRetry -source $NewGuiExe -target $TargetGuiExe
$replaced = [bool]($hubReplaced -and $guiReplaced)
Log "replace: hub=$hubReplaced gui=$guiReplaced"

# 3. start the hub and check it really listens (a started process is not a working hub)
function Test-Port([int]$port) {
    $c = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $c.BeginConnect("127.0.0.1", $port, $null, $null)
        if ($iar.AsyncWaitHandle.WaitOne(400) -and $c.Connected) { return $true }
    } catch {
    } finally {
        $c.Close()
    }
    return $false
}

function Wait-Hub([int]$seconds) {
    $deadline = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-Port $HubPort) { return $true }
        Pump 500
    }
    return $false
}

# The old GUI is a PyInstaller one-file exe: what it leaves in the environment (_PYI_*) points to its
# own temp folder, which is gone once it exits. A one-file exe started with those variables looks for
# its files there and dies within milliseconds ("Failed to load Python DLL"). Start both from a
# clean environment.
Get-ChildItem Env: | Where-Object { $_.Name -like "_PYI*" -or $_.Name -like "_MEI*" } | ForEach-Object {
    Remove-Item -LiteralPath ("Env:" + $_.Name) -ErrorAction SilentlyContinue
}
$env:PYINSTALLER_RESET_ENVIRONMENT = "1"

Show-Step 3 "Riavvio l'hub e controllo che risponda (fino a $HubWaitSeconds secondi)..."
$hubUp = $false
$hubFailure = ""
for ($attempt = 1; ($attempt -le 2) -and (-not $hubUp); $attempt++) {
    $hubOut = Join-Path (Split-Path -Parent $logPath) ("hub_start_$attempt.out.log")
    $hubErr = Join-Path (Split-Path -Parent $logPath) ("hub_start_$attempt.err.log")
    try {
        Start-Process -FilePath $TargetHubExe -ArgumentList "serve" -WindowStyle Hidden `
            -RedirectStandardOutput $hubOut -RedirectStandardError $hubErr
        Log "started hub (attempt $attempt)"
    } catch {
        Log "FAILED to start hub: $_"
        $hubFailure = "$_"
    }
    $hubUp = Wait-Hub $HubWaitSeconds
    if (-not $hubUp) {
        Log "hub not listening on port $HubPort after attempt $attempt"
        foreach ($f in @($hubErr, $hubOut)) {
            if (Test-Path -LiteralPath $f) {
                $tail = ((Get-Content -LiteralPath $f -Tail 12 -ErrorAction SilentlyContinue) | Where-Object { $_ -and $_.Trim() }) -join " | "
                if ($tail) {
                    Log "hub output ($(Split-Path $f -Leaf)): $tail"
                    if (-not $hubFailure) { $hubFailure = $tail }
                }
            }
        }
    }
}
Log "hub listening: $hubUp"
$ok = [bool]($replaced -and $hubUp)

# The outcome goes to a file BEFORE the GUI starts: the GUI reads it at startup
# and tells the user what happened.
if ($ResultPath) {
    try {
        $json = @{ ok = $ok; version = $Version; replaced = $replaced; hubUp = $hubUp; log = $logPath } | ConvertTo-Json -Compress
        [System.IO.File]::WriteAllText($ResultPath, $json, (New-Object System.Text.UTF8Encoding($false)))
    } catch {
        Log "could not write result file: $_"
    }
}

# 4. reopen the window
Show-Step 4 "Riapro la finestra di mcp-hub..."
try {
    Start-Process -FilePath $TargetGuiExe
    Log "started gui"
} catch {
    Log "FAILED to start gui: $_"
}

# 5. tell the person how it went
if ($ok) {
    Show-Step 5 "Fatto: mcp-hub $Version e' in funzione. Questa finestra si chiude da sola."
    if ($script:ui) {
        try { $script:ui.Bar.Style = "Continuous"; $script:ui.Bar.Value = 100 } catch {}
        Pump 4000
        try { $script:ui.Form.Close() } catch {}
    }
} else {
    if (-not $replaced) {
        $problem = "Non sono riuscito a sostituire i file (un antivirus o un altro programma li tiene aperti). Ho riavviato la versione precedente. Chiudi tutto e riprova da 'Cerca aggiornamenti', oppure scarica gli exe dalla pagina Releases di mcp-hub."
    } else {
        $problem = "L'hub non risponde sulla porta $HubPort. Apri un terminale ed esegui: `"$TargetHubExe`" serve  e leggi l'errore."
        if ($hubFailure) {
            if ($hubFailure.Length -gt 240) { $hubFailure = $hubFailure.Substring(0, 240) + "..." }
            $problem = "$problem Errore dell'hub: $hubFailure"
        }
    }
    Show-Step 5 "Aggiornamento NON riuscito."
    Log "FAILED: $problem"
    if ($script:ui) {
        try {
            $script:ui.Bar.Style = "Continuous"
            $script:ui.Bar.Value = 0
            $script:ui.Action.Text = $problem
            $script:ui.Note.Text = "Dettagli nel log: $logPath"
            $script:ui.Form.ControlBox = $true
            $btn = New-Object System.Windows.Forms.Button
            $btn.Text = "Chiudi"
            $btn.Location = New-Object System.Drawing.Point(414, 206)
            $btn.Add_Click({ $script:ui.Form.Close() })
            $script:ui.Form.Controls.Add($btn)
            $btn.BringToFront()
        } catch {}
        while ($script:ui.Form.Visible) { Pump 200 }
    }
}
"""

UPDATE_RESULT_NAME = "last_update.json"


def explain_update(version: str) -> str:
    """What "Installa e riavvia" is about to do, in plain words (shown before the click)."""
    return (
        f"Cosa succede installando {version}:\n"
        "1. Scarico i nuovi file (pochi secondi).\n"
        "2. mcp-hub e l'hub si chiudono: i client collegati (Claude Code...) perdono la "
        "connessione per qualche secondo.\n"
        "3. Compare una finestra di avanzamento: sostituisce i file e riavvia l'hub, "
        "controllando che risponda. Non chiuderla.\n"
        "4. mcp-hub si riapre da solo e ti dice la versione installata; la finestra di "
        "avanzamento si chiude. Se qualcosa va storto resta aperta e spiega cosa fare.\n\n"
        "Non devi fare nulla."
    )


def update_result_path() -> Path:
    from mcp_hub.paths import data_dir

    return data_dir() / UPDATE_RESULT_NAME


def consume_update_result(path: Path | None = None) -> dict | None:
    """The outcome the update helper left for this start (read once, then deleted).
    None when there is none or it is unreadable."""
    import json

    path = path or update_result_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    finally:
        try:
            path.unlink()
        except OSError:
            pass
    return data if isinstance(data, dict) else None


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


STAGING_DIR_NAME = "update-staging"


def is_supported() -> bool:
    """In-place self-update swaps the exes with a PowerShell helper: Windows only.
    Elsewhere the GUI points to the Releases page instead."""
    return sys.platform == "win32"


def default_install_dir() -> Path:
    """Where the README, the autostart tasks and `install_task.ps1` put the exes."""
    from mcp_hub.paths import data_root

    return data_root() / "Programs" / "mcp-hub"


def _in_staging(path: Path) -> bool:
    return STAGING_DIR_NAME in (part.lower() for part in path.resolve().parts)


def gui_exe_path() -> Path:
    """The exe to replace on update. If this GUI is itself running from the
    update-staging folder (it was launched from a downloaded copy), that is
    NOT the install location: replacing it would overwrite the running exe
    ("Accesso negato") and leave the real install outdated -- so use the
    default install dir instead."""
    current = Path(sys.executable)
    if _in_staging(current):
        return default_install_dir() / GUI_EXE_NAME
    return current


def hub_exe_path() -> Path:
    """Assumes the CLI/hub exe is installed next to the GUI exe -- the
    layout the release workflow and README both document."""
    return gui_exe_path().parent / HUB_EXE_NAME


BREW_CASK = "mcp-hub"


def brew_cask_installed() -> bool:
    """macOS only: the app was installed with `brew install --cask mcp-hub`,
    so Homebrew can upgrade it (the in-app PowerShell updater is Windows-only)."""
    if sys.platform != "darwin":
        return False
    brew = shutil.which("brew")
    if not brew:
        return False
    try:
        done = subprocess.run([brew, "list", "--cask", BREW_CASK], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def brew_upgrade() -> None:
    """`brew upgrade --cask mcp-hub` (which refreshes the tap first). Raises
    RuntimeError with the tail of Homebrew's output when it fails."""
    brew = shutil.which("brew")
    if not brew:
        raise RuntimeError("Homebrew non trovato (brew non e' nel PATH)")
    try:
        done = subprocess.run([brew, "upgrade", "--cask", BREW_CASK], capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("brew upgrade: timeout") from exc
    if done.returncode != 0:
        tail = (done.stderr or done.stdout or "").strip().splitlines()[-3:]
        raise RuntimeError("brew upgrade non riuscito: " + " | ".join(tail))


def relaunch_app_later() -> None:
    """Reopens the GUI a moment after this process has exited (macOS)."""
    launch_detached(["sh", "-c", "sleep 3; open -a mcp-hub-gui"])


def hub_command() -> list[str]:
    """The command that starts the hub. Windows exes ship a separate
    `mcp-hub.exe`; the macOS app is one binary that serves when run with
    `serve`; from source it is `python -m mcp_hub serve`."""
    if is_frozen():
        if sys.platform == "win32":
            return [str(hub_exe_path()), "serve"]
        return [sys.executable, "serve"]
    return [sys.executable, "-m", "mcp_hub", "serve"]


def fresh_staging_dir(root: Path, version: str) -> Path:
    """A new, empty download folder per update attempt, under `root`: a
    leftover file from an earlier attempt (possibly still open, or running)
    can then never block the `.part` -> final rename. Older attempts are
    removed best-effort."""
    root.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in ".-_" else "_" for c in version) or "update"
    work = root / f"{safe}-{os.getpid()}-{int(time.time())}"
    work.mkdir(parents=True, exist_ok=True)
    for entry in root.iterdir():
        if entry == work:
            continue
        try:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink()
        except OSError:
            pass  # in use (e.g. a running exe): leave it, it no longer matters
    return work


HUB_LOG_NAME = "hub.log"
HUB_LOG_MAX_BYTES = 1_000_000


def hub_log_path() -> Path:
    from mcp_hub.paths import data_dir
    return data_dir() / HUB_LOG_NAME


def clean_child_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for a child that is itself a PyInstaller one-file exe. What a one-file parent leaves
    in the environment (`_PYI_*`) points to ITS temp folder; a one-file child that inherits it looks
    for its files there and dies at once when that folder is gone (after an update, or when the parent
    exits). PYINSTALLER_RESET_ENVIRONMENT tells the child to start from scratch."""
    env = dict(os.environ if base is None else base)
    for name in [n for n in env if n.upper().startswith(("_PYI", "_MEI"))]:
        env.pop(name, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def launch_detached(
    args: list[str], flags: int | None = None, env: dict[str, str] | None = None, log_path: Path | None = None,
) -> subprocess.Popen:
    """Starts `args` independent of this process's console/job, so it keeps
    running (or, for the update helper, keeps waiting) after this process
    exits. Shared by `apply_update`'s helper launch and the GUI's first-run
    wizard, which needs to start the hub the same detached way after
    writing a fresh config.json."""
    out = subprocess.DEVNULL
    if log_path is not None:
        # The child's output goes to a file: a hub that dies at start leaves its error here instead of
        # in a console that closes at once. The file is emptied when it grows, so it never grows without end.
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if log_path.exists() and log_path.stat().st_size > HUB_LOG_MAX_BYTES:
                log_path.write_bytes(b"")
        except OSError:
            pass
        out = open(log_path, "ab")
        out.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} start: {' '.join(args)}\n".encode("utf-8", "replace"))
        out.flush()
    err = subprocess.STDOUT if log_path is not None else subprocess.DEVNULL
    try:
        if sys.platform == "win32":
            return subprocess.Popen(args, creationflags=_DETACHED_FLAGS if flags is None else flags, close_fds=True,
                                    env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
        return subprocess.Popen(args, start_new_session=True, close_fds=True, env=env,
                                stdin=subprocess.DEVNULL, stdout=out, stderr=err)
    finally:
        if log_path is not None:
            out.close()  # the child keeps its own handle


def apply_update(
    info: UpdateInfo,
    hub_pid: int,
    work_dir: Path,
    hub_exe: Path | None = None,
    gui_exe: Path | None = None,
    hub_port: int = 37450,
    result_path: Path | None = None,
    hub_wait_seconds: int = 20,
    headless: bool = False,
) -> None:
    """Downloads the new exes, then hands off to a detached PowerShell
    helper that waits for this process and the hub process to exit, does
    the (locked-while-running) file replace, and relaunches both -- so the
    actual swap happens after nothing holds the old files open."""
    if not is_supported():
        raise RuntimeError("l'aggiornamento automatico e' disponibile solo su Windows: scarica la nuova versione dalla pagina Releases")
    hub_exe = hub_exe or hub_exe_path()
    gui_exe = gui_exe or gui_exe_path()

    if HUB_EXE_NAME not in info.assets or GUI_EXE_NAME not in info.assets:
        raise ValueError(f"release {info.version} is missing one of {HUB_EXE_NAME}/{GUI_EXE_NAME}")

    work_dir.mkdir(parents=True, exist_ok=True)
    new_hub = work_dir / HUB_EXE_NAME
    new_gui = work_dir / GUI_EXE_NAME
    download_asset(info.assets[HUB_EXE_NAME], new_hub)
    download_asset(info.assets[GUI_EXE_NAME], new_gui)

    script_path = work_dir / "apply_update.ps1"
    # With a BOM: Windows PowerShell 5.1 reads a BOM-less file as ANSI and garbles the accents.
    script_path.write_text(_HELPER_SCRIPT, encoding="utf-8-sig")

    extra = ["-Headless"] if headless else []  # tests: no progress window
    launch_detached([
        "powershell", "-NoProfile", "-STA", "-WindowStyle", "Hidden",
        "-File", str(script_path),
        "-HubPid", str(hub_pid),
        "-GuiPid", str(_current_pid()),
        "-NewHubExe", str(new_hub),
        "-NewGuiExe", str(new_gui),
        "-TargetHubExe", str(hub_exe),
        "-TargetGuiExe", str(gui_exe),
        "-Version", info.version,
        "-HubPort", str(hub_port),
        "-ResultPath", str(result_path or update_result_path()),
        "-HubWaitSeconds", str(hub_wait_seconds),
        *extra,
    ], flags=_HELPER_FLAGS)


def _current_pid() -> int:
    return os.getpid()
