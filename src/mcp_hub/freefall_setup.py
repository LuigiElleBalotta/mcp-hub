"""Backend of the "Freefall" tab (freefall-tab spec). No Qt in here.

Freefall (github.com/walidboulanouar/freefall) is configured per process through
environment variables, so the hub never writes any Freefall config file:

- `FREEFALL_PROVIDER`, `FREEFALL_DECIDER`: planner and decider model strings.
- `FREEFALL_OPENAI_COMPATIBLE_BASE_URL`: the gateway (checked against the Freefall
  source: it wins over `[base_urls]` of `~/.config/freefall/config.toml`).
- `OPENAI_COMPATIBLE_API_KEY`: the gateway key. It is read from the credential
  store (`secrets.py`) and exists only in the environment of the child process.
  It is never put on a command line, in config.json or in a log line.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable

from mcp_hub.config import (
    FREEFALL_SECRET_KEY, FREEFALL_SECRET_SERVER, FreefallSettings, ServerConfig,
)
from mcp_hub import secrets

CLIENT_EXE = Path("bin") / "freefall-windows.exe"
BRAIN_PYTHON = Path("brain") / "python" / "python.exe"
RELEASES_URL = "https://github.com/walidboulanouar/freefall/releases"

# Models the standard presets rely on (OmniRoute `cc/` = Claude via subscription).
WANTED_MODELS = ("cc/claude-haiku-5-5", "cc/claude-sonnet-5-5", "cc/claude-opus-5-5")

# (planner, decider). Stored as plain settings, never as a separate "mode".
PRESETS: dict[str, tuple[str, str]] = {
    "Economico": ("cc/claude-haiku-5-5", "cc/claude-haiku-5-5"),
    "Standard": ("cc/claude-sonnet-5-5", "cc/claude-haiku-5-5"),
    "Potente": ("cc/claude-opus-5-5", "cc/claude-haiku-5-5"),
}

# Limits of the Windows preview, shown next to the mode selector (freefall-tab R6).
MODE_NOTES = {
    "dry-run": "Pianifica e mostra cosa farebbe: non clicca e non scrive nulla.",
    "background": "Agisce sull'app scelta tramite UI Automation. Su Windows le scorciatoie con "
                  "modificatori (Ctrl+N...) non funzionano: usa i menu.",
    "guide": "Spiega e indica, non agisce mai.",
}


# --------------------------------------------------------------------------
# detection
# --------------------------------------------------------------------------

@dataclass
class Detection:
    install_dir: Path
    client_exe: Path
    brain_python: Path
    client_present: bool
    brain_present: bool
    store_available: bool
    key_present: bool

    @property
    def installed(self) -> bool:
        return self.client_present


def detect(
    settings: FreefallSettings,
    store_available: Callable[[], bool] = secrets.available,
    get_secret: Callable[[str, str], str | None] = secrets.get_secret,
    exists: Callable[[Path], bool] = Path.exists,
) -> Detection:
    root = Path(settings.installDir)
    client, brain = root / CLIENT_EXE, root / BRAIN_PYTHON
    available = store_available()
    key = bool(available and get_secret(FREEFALL_SECRET_SERVER, FREEFALL_SECRET_KEY))
    return Detection(root, client, brain, exists(client), exists(brain), available, key)


# --------------------------------------------------------------------------
# gateway check (GET {base}/models)
# --------------------------------------------------------------------------

@dataclass
class GatewayResult:
    reachable: bool = False
    key_ok: bool = False
    models: list[str] = field(default_factory=list)
    error: str = ""

    @property
    def missing(self) -> list[str]:
        return [m for m in WANTED_MODELS if m not in self.models] if self.key_ok else []

    def summary(self) -> str:
        if not self.reachable:
            return f"KO: {self.error or 'gateway non raggiungibile'}"
        if not self.key_ok:
            return f"KO: {self.error or 'chiave rifiutata'}"
        text = f"OK, {len(self.models)} modelli"
        if self.missing:
            text += f" (mancano: {', '.join(self.missing)})"
        return text


def _default_get(url: str, headers: dict, timeout: float) -> tuple[int, str]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (https/loopback, validated)
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def check_gateway(
    base_url: str, key: str | None,
    get: Callable[[str, dict, float], tuple[int, str]] = _default_get,
    timeout: float = 15.0,
) -> GatewayResult:
    """The key is only sent as a Bearer header and is never echoed in the result."""
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        status, text = get(f"{base_url.rstrip('/')}/models", headers, timeout)
    except Exception as exc:  # DNS, TLS, timeout: report the type, not a body that could echo a key
        return GatewayResult(error=f"{type(exc).__name__}")
    if status in (401, 403):
        return GatewayResult(reachable=True, error="chiave mancante o non valida" if not key else "chiave rifiutata")
    if status != 200:
        return GatewayResult(reachable=True, error=f"HTTP {status}")
    try:
        models = [m["id"] for m in json.loads(text).get("data", []) if isinstance(m, dict) and "id" in m]
    except (ValueError, AttributeError, TypeError):
        return GatewayResult(reachable=True, error="risposta non valida (non e' un gateway OpenAI-compatibile?)")
    return GatewayResult(reachable=True, key_ok=True, models=models)


# --------------------------------------------------------------------------
# command and environment of one task
# --------------------------------------------------------------------------

def freefall_env(settings: FreefallSettings) -> dict[str, str]:
    """The Freefall variables WITHOUT the key (safe to show and to store)."""
    return {
        "FREEFALL_PROVIDER": f"openai-compatible:{settings.planner}",
        "FREEFALL_DECIDER": f"structured:openai-compatible:{settings.decider}",
        "FREEFALL_OPENAI_COMPATIBLE_BASE_URL": settings.baseUrl,
    }


def build_environment(settings: FreefallSettings, key: str, base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    for name in ("OPENAI_COMPATIBLE_API_KEY", "FREEFALL_OWNER_TOKEN", "FREEFALL_OWNER_BRAIN"):
        env.pop(name, None)  # a value left over from elsewhere must not win or break the handshake
    env.update(freefall_env(settings))
    env[FREEFALL_SECRET_KEY] = key
    env["PYTHONIOENCODING"] = "utf-8"
    return env


class TaskError(ValueError):
    pass


def build_command(
    settings: FreefallSettings, text: str, exe: Path | None = None, *,
    mode: str | None = None, app: str | None = None, seconds: int | None = None,
) -> list[str]:
    """argv for freefall-windows.exe. `--yes` only once the disclosure was accepted;
    `drive` does not exist here (the Windows client refuses it). mode/app/seconds override the settings."""
    text = (text or "").strip()
    if not text:
        raise TaskError("scrivi cosa deve fare Freefall")
    if not settings.disclosureAccepted:
        raise TaskError("accetta prima l'avviso su cosa viene inviato al gateway")
    app = settings.app if app is None else app
    argv = [str(exe or Path(settings.installDir) / CLIENT_EXE), "--mode", mode or settings.mode, "--text", text,
            "--seconds", str(seconds or settings.maxSeconds), "--yes"]
    if app:
        argv += ["--private", app]
    return argv


def redact_line(line: str, key: str | None) -> str:
    if key and key in line:
        line = line.replace(key, "***")
    return line


# --------------------------------------------------------------------------
# running a task (one at a time; the GUI owns it)
# --------------------------------------------------------------------------

def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _kill_tree(pid: int) -> None:
    import psutil
    try:
        parent = psutil.Process(pid)
        procs = parent.children(recursive=True) + [parent]
    except psutil.Error:
        return
    for p in procs:
        try:
            p.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(procs, timeout=5)


class TaskRunner:
    """Runs one freefall-windows process; every output line goes through `redact_line`."""

    def __init__(
        self, argv: list[str], env: dict[str, str], key: str,
        on_line: Callable[[str], None], on_exit: Callable[[int], None],
        popen: Callable[..., subprocess.Popen] = subprocess.Popen,
        kill_tree: Callable[[int], None] = _kill_tree,
    ) -> None:
        self._argv, self._env, self._key = argv, env, key
        self._on_line, self._on_exit = on_line, on_exit
        self._popen, self._kill_tree = popen, kill_tree
        self._proc: subprocess.Popen | None = None
        self._stopped = False
        self._lock = threading.Lock()

    @property
    def stopped(self) -> bool:
        return self._stopped

    def run(self) -> int:
        """Blocks until the process ends (call it from a worker thread)."""
        with self._lock:
            if self._stopped:
                self._on_exit(-1)
                return -1
            self._proc = self._popen(
                self._argv, env=self._env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                creationflags=_no_window(),
            )
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            line = line.rstrip()
            if line:
                self._on_line(redact_line(line, self._key))
        code = self._proc.wait()
        self._on_exit(code)
        return code

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            proc = self._proc
        if proc is not None and proc.poll() is None:
            self._kill_tree(proc.pid)


# --------------------------------------------------------------------------
# "Use from Claude Code": Freefall's own MCP server hosted by the hub (R8)
# --------------------------------------------------------------------------

def mcp_server_config(settings: FreefallSettings) -> ServerConfig:
    """The `freefall` MCP server for the hub: bundled python running `freefall mcp`.
    The key is a `${secret:...}` reference, resolved by the hub only at spawn time."""
    env = freefall_env(settings)
    env[FREEFALL_SECRET_KEY] = secrets.make_ref(FREEFALL_SECRET_SERVER, FREEFALL_SECRET_KEY)
    return ServerConfig(
        enabled=True, command=str(Path(settings.installDir) / BRAIN_PYTHON),
        args=["-I", "-m", "freefall", "mcp"], env=env, concurrency="exclusive",
    )


def run_server_config() -> ServerConfig:
    """The `freefall-run` server (freefall_mcp.py): this same executable, `freefall-mcp` subcommand.
    No secret in its env: it reads the credential store itself, at call time."""
    args = ["freefall-mcp"] if getattr(sys, "frozen", False) else ["-m", "mcp_hub", "freefall-mcp"]
    return ServerConfig(enabled=True, command=sys.executable, args=args, concurrency="exclusive")


def ensure_run_server(config) -> bool:
    """Migration: `freefall-run` arrived after `freefall`. A config that already has the Freefall MCP option on
    (mcpRegistered) but no `freefall-run` gets it at hub start, instead of waiting for a save of the tab.
    True when the config changed (the caller saves it)."""
    from mcp_hub.config import FREEFALL_RUN_MCP_NAME
    if not config.freefall.mcpRegistered or FREEFALL_RUN_MCP_NAME in config.servers:
        return False
    config.servers[FREEFALL_RUN_MCP_NAME] = run_server_config()
    return True


# --------------------------------------------------------------------------
# panel state
# --------------------------------------------------------------------------

class Phase(str, Enum):
    CHECKING = "checking"
    NOT_INSTALLED = "not_installed"
    NO_STORE = "no_store"
    NO_KEY = "no_key"
    GATEWAY_DOWN = "gateway_down"
    KEY_REJECTED = "key_rejected"
    READY = "ready"
    RUNNING = "running"
    ERROR = "error"


PHASE_TEXT = {
    Phase.CHECKING: "Verifica in corso...",
    Phase.NOT_INSTALLED: "Freefall non installato",
    Phase.NO_STORE: "Nessun credential store: impossibile salvare la chiave",
    Phase.NO_KEY: "Chiave API mancante",
    Phase.GATEWAY_DOWN: "Gateway non raggiungibile",
    Phase.KEY_REJECTED: "Chiave rifiutata dal gateway",
    Phase.READY: "Pronto",
    Phase.RUNNING: "Task in esecuzione",
    Phase.ERROR: "Errore",
}


def derive_phase(
    detection: Detection | None, gateway: GatewayResult | None, running: bool = False, failed: bool = False,
) -> Phase:
    if running:
        return Phase.RUNNING
    if detection is None:
        return Phase.CHECKING
    if not detection.installed:
        return Phase.NOT_INSTALLED
    if not detection.store_available:
        return Phase.NO_STORE
    if not detection.key_present:
        return Phase.NO_KEY
    if failed:
        return Phase.ERROR
    if gateway is None:
        return Phase.CHECKING
    if not gateway.reachable:
        return Phase.GATEWAY_DOWN
    if not gateway.key_ok:
        return Phase.KEY_REJECTED
    return Phase.READY


def tab_title(phase: Phase) -> str:
    return "Freefall" if phase in (Phase.CHECKING, Phase.READY) else f"Freefall - {PHASE_TEXT[phase]}"

