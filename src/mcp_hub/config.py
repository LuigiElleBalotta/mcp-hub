from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Literal

from mcp_hub.paths import data_dir

CONFIG_PATH = data_dir() / "config.json"

CONCURRENCY_MODES = ("exclusive", "parallel", "session-aware", "isolated")

_SECRET_KEY_RE = re.compile(r"TOKEN|SECRET|PASS|KEY|AUTH", re.IGNORECASE)


def redact(env: dict[str, str]) -> dict[str, str]:
    return {k: ("***" if _SECRET_KEY_RE.search(k) else v) for k, v in env.items()}


@dataclass
class ServerConfig:
    enabled: bool
    command: str
    args: list[str]
    env: dict[str, str] = field(default_factory=dict)
    # exclusive: one request at a time. parallel: shared upstream, no serialisation.
    # session-aware: parallel, plus the hub tells the server which client session each
    # request comes from (`_meta`, see session.SESSION_META_KEY). isolated: one upstream
    # process per client session, started on connect and stopped on disconnect.
    concurrency: Literal["exclusive", "parallel", "session-aware", "isolated"] = "exclusive"
    # `type == "service"`: a plain long-running process (e.g. an HTTP server
    # such as Rizzo Flow) that the hub only starts/stops/monitors. It is not
    # an MCP server: stdio is not proxied, no `/<name>/sse` route is mounted
    # and it is never written into Claude Code's config by `apply`. The
    # fields below apply to services only.
    type: Literal["mcp", "service"] = "mcp"
    cwd: str | None = None
    # URL polled after start; the service is "starting" until it answers 2xx.
    healthUrl: str | None = None
    # TCP port the service listens on (derived from healthUrl when unset);
    # used to refuse a start while the port is taken and to verify it is
    # released after stop.
    port: int | None = None
    healthTimeout: float = 120.0
    # With `enabled`, start the service when the hub starts (default: manual).
    autostart: bool = False
    # MCP servers only (hub-proxy-hardening R5): what to do when the process
    # exits without the hub asking it to. At most `restartMaxAttempts`
    # restarts inside `restartWindow` seconds, then it stays `crashed`.
    restart: Literal["never", "on-failure"] = "on-failure"
    restartMaxAttempts: int = 5
    restartWindow: float = 300.0
    # Seconds between hub pings of an MCP server (0 = off) and how many
    # unanswered pings in a row mark it unresponsive (hub-proxy-hardening R6).
    healthInterval: float = 30.0
    healthFailures: int = 3
    # hub-proxy-efficiency R2. "lazy": not spawned with the hub, spawned on the
    # first request the cache cannot answer. `idleTimeout` (seconds, 0 = never):
    # stop it after that long with no client request, respawn on demand, unless
    # `persistent` (a server that keeps state in memory must not be stopped).
    startMode: Literal["eager", "lazy"] = "eager"
    idleTimeout: float = 0.0
    persistent: bool = False
    # Tool filtering (hub-proxy-efficiency R6): glob patterns on the upstream's tool
    # names (deny wins; empty allow = all) and a prefix the client sees on every name.
    toolsAllow: list[str] = field(default_factory=list)
    toolsDeny: list[str] = field(default_factory=list)
    toolPrefix: str = ""

    @property
    def is_service(self) -> bool:
        return self.type == "service"

    @property
    def has_tool_filter(self) -> bool:
        return bool(self.toolsAllow or self.toolsDeny or self.toolPrefix)

    @property
    def starts_with_hub(self) -> bool:
        """Whether the hub starts this server at its own startup / on upsert.

        MCP servers: whenever `enabled`. Services: only `enabled` AND
        `autostart`, so a heavy local service (GPU model) is never started
        behind the user's back."""
        if self.is_service:
            return self.enabled and self.autostart
        # An isolated server has no shared process: its upstreams belong to sessions.
        return self.enabled and self.startMode == "eager" and self.concurrency != "isolated"

    @property
    def effective_port(self) -> int | None:
        if self.port is not None:
            return self.port
        if self.healthUrl:
            from urllib.parse import urlparse
            return urlparse(self.healthUrl).port
        return None


_SERVICE_ONLY_FIELDS = ("cwd", "healthUrl", "port", "healthTimeout", "autostart")
# MCP-only fields and their defaults: omitted from config.json while default,
# so an untouched entry keeps its original on-disk shape.
_MCP_ONLY_DEFAULTS = {
    "restart": "on-failure", "restartMaxAttempts": 5, "restartWindow": 300.0,
    "healthInterval": 30.0, "healthFailures": 3,
    "startMode": "eager", "idleTimeout": 0.0, "persistent": False,
    "toolsAllow": [], "toolsDeny": [], "toolPrefix": "",
}


def server_to_dict(sc: ServerConfig) -> dict:
    """`asdict`, but MCP servers omit the service-only fields so existing
    entries in config.json keep their original shape."""
    data = asdict(sc)
    if not sc.is_service:
        data.pop("type")
        for key in _SERVICE_ONLY_FIELDS:
            data.pop(key, None)
        for key, default in _MCP_ONLY_DEFAULTS.items():
            if data.get(key) == default:
                data.pop(key, None)
    else:
        for key in _MCP_ONLY_DEFAULTS:
            data.pop(key, None)
    return data


@dataclass
class HubConfig:
    host: str = "127.0.0.1"
    port: int = 37450
    authToken: str | None = None
    autostart: bool = False
    checkForUpdates: bool = True
    includeBetaUpdates: bool = False
    # Extra Host header values / Origin values accepted besides the hub's own
    # (see security.py). Empty = defaults only; omitted from config.json then.
    allowedHosts: list[str] = field(default_factory=list)
    allowedOrigins: list[str] = field(default_factory=list)
    # Which endpoint `apply` writes into client configs: "sse" (`/<name>/sse`, what it always
    # wrote) or "http" (Streamable HTTP, `/<name>/mcp`, the transport that replaces SSE).
    preferredTransport: Literal["sse", "http"] = "sse"
    # Seconds `/api/shutdown` (and so the GUI's quit / self-update) waits for requests
    # already in flight before the hub exits (hub-proxy-efficiency R5). 0 = don't wait.
    drainTimeout: float = 20.0
    # Collect per-server activity metrics for the dashboard (counters, latency, recent calls).
    metrics: bool = True
    # Offer "search the MCP Registry" in the Add-server dialog. Off by default: a search sends
    # its text to registry.modelcontextprotocol.io, so it is the user's explicit choice.
    registrySearch: bool = False


_HUB_OPTIONAL_LISTS = ("allowedHosts", "allowedOrigins")


def hub_to_dict(hub: HubConfig) -> dict:
    """`asdict`, but empty optional lists are dropped so a config.json that
    never used them keeps its original shape (an older hub rejects unknown
    keys)."""
    data = asdict(hub)
    for key in _HUB_OPTIONAL_LISTS:
        if not data[key]:
            del data[key]
    if data["preferredTransport"] == "sse":
        del data["preferredTransport"]  # the default: keep the file as it was
    if data["drainTimeout"] == 20.0:
        del data["drainTimeout"]
    if data["metrics"] is True:
        del data["metrics"]
    if data["registrySearch"] is False:
        del data["registrySearch"]
    return data


# Name reserved for the built-in Rizzo Flow service. It is generated by the hub
# from `RizzoSettings` (see the Rizzo Flow tab in the GUI): never stored in
# `servers`, never editable/removable through the generic server API.
BUILTIN_RIZZO = "rizzo-flow"
RIZZO_QUANTS = ("q4_k_m", "q8_0")
RIZZO_KV_TYPES = ("f16", "q8_0", "q4_0")
RIZZO_DEVICES = ("auto", "cuda", "metal", "cpu")


def default_rizzo_device() -> str:
    """CUDA on Windows/Linux (NVIDIA), Metal on Apple Silicon, CPU on Intel Macs."""
    import platform
    import sys

    if sys.platform == "darwin":
        return "metal" if platform.machine() == "arm64" else "cpu"
    return "cuda"


@dataclass
class RizzoSettings:
    """Settings of the built-in Rizzo Flow server. `installDir` is None until
    Rizzo is installed/adopted from the GUI; while None the hub runs nothing."""
    installDir: str | None = None
    port: int = 8017
    quant: str = "q4_k_m"
    ctx: int = 16384
    kvType: str = "q8_0"
    device: str = field(default_factory=default_rizzo_device)
    autostart: bool = False

    @property
    def rizzo_dir(self) -> Path | None:
        return Path(self.installDir) / "rizzo-flow" if self.installDir else None

    def to_service(self) -> ServerConfig | None:
        """The service the hub runs for these settings (None when not installed).

        `--ctx`/`--kv-type`/`--port` are always passed explicitly so it also
        works with an upstream Rizzo whose defaults are different."""
        if not self.installDir:
            return None
        return ServerConfig(
            enabled=True, command="uv",
            args=["run", "rizzo", "serve", "--size", "4b", "--quant", self.quant, "--device", self.device,
                  "--ctx", str(self.ctx), "--kv-type", self.kvType, "--port", str(self.port)],
            type="service", cwd=str(self.rizzo_dir),
            healthUrl=f"http://127.0.0.1:{self.port}/health", port=self.port,
            healthTimeout=180.0, autostart=self.autostart,
        )


def rizzo_settings_from_dict(data: dict) -> RizzoSettings:
    """Validates user/API input; raises ValueError with a readable message."""
    known = {f for f in RizzoSettings.__dataclass_fields__}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
    settings = RizzoSettings(**data)
    if settings.installDir is not None and not isinstance(settings.installDir, str):
        raise ValueError("installDir must be a string")
    if not isinstance(settings.port, int) or isinstance(settings.port, bool) or not 1024 <= settings.port <= 65535:
        raise ValueError("port must be an integer between 1024 and 65535")
    if not isinstance(settings.ctx, int) or isinstance(settings.ctx, bool) or not 2048 <= settings.ctx <= 262144:
        raise ValueError("ctx must be an integer between 2048 and 262144")
    if settings.quant not in RIZZO_QUANTS:
        raise ValueError(f"quant must be one of {', '.join(RIZZO_QUANTS)}")
    if settings.device not in RIZZO_DEVICES:
        raise ValueError(f"device must be one of {', '.join(RIZZO_DEVICES)}")
    if settings.kvType not in RIZZO_KV_TYPES:
        raise ValueError(f"kvType must be one of {', '.join(RIZZO_KV_TYPES)}")
    if not isinstance(settings.autostart, bool):
        raise ValueError("autostart must be a boolean")
    return settings


# Settings of the "Freefall" tab (the hub never runs Freefall itself: a task is a
# one-shot process owned by the GUI). The API key is NOT a field: it lives in
# the credential store (secrets.py, server FREEFALL_SECRET_SERVER).
FREEFALL_SECRET_SERVER = "freefall"
FREEFALL_SECRET_KEY = "OPENAI_COMPATIBLE_API_KEY"
FREEFALL_MODES = ("dry-run", "background", "guide")
FREEFALL_DEFAULT_BASE_URL = "https://ai.emptyspacesband.it/v1"
FREEFALL_MCP_NAME = "freefall"
FREEFALL_RUN_MCP_NAME = "freefall-run"


@dataclass
class FreefallSettings:
    baseUrl: str = FREEFALL_DEFAULT_BASE_URL
    planner: str = "cc/claude-sonnet-5-5"
    decider: str = "cc/claude-haiku-5-5"
    mode: str = "dry-run"
    app: str = ""
    maxSeconds: int = 120
    installDir: str = r"C:\Program Files\Freefall"
    disclosureAccepted: bool = False
    mcpRegistered: bool = False


def freefall_settings_from_dict(data: dict) -> FreefallSettings:
    """Validates user/API input; raises ValueError with a readable message."""
    known = set(FreefallSettings.__dataclass_fields__)
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
    s = FreefallSettings(**data)
    for name in ("baseUrl", "planner", "decider", "app", "installDir"):
        if not isinstance(getattr(s, name), str):
            raise ValueError(f"{name} must be a string")
    s.baseUrl = s.baseUrl.strip().rstrip("/")
    s.planner, s.decider, s.app = s.planner.strip(), s.decider.strip(), s.app.strip()
    from urllib.parse import urlparse
    url = urlparse(s.baseUrl)
    loopback = (url.hostname or "") in ("127.0.0.1", "localhost", "::1")
    if url.scheme not in ("http", "https") or not url.hostname or (url.scheme == "http" and not loopback):
        raise ValueError("baseUrl must be https:// (http:// only for localhost)")
    if not s.planner or not s.decider:
        raise ValueError("planner and decider must not be empty")
    if any(c.isspace() for m in (s.planner, s.decider) for c in m):
        raise ValueError("model ids cannot contain spaces")
    if s.mode not in FREEFALL_MODES:
        raise ValueError(f"mode must be one of {', '.join(FREEFALL_MODES)}")
    if not isinstance(s.maxSeconds, int) or isinstance(s.maxSeconds, bool) or not 10 <= s.maxSeconds <= 3600:
        raise ValueError("maxSeconds must be an integer between 10 and 3600")
    for name in ("disclosureAccepted", "mcpRegistered"):
        if not isinstance(getattr(s, name), bool):
            raise ValueError(f"{name} must be a boolean")
    return s


GROUP_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,39}")


def valid_group_name(name: object) -> bool:
    return isinstance(name, str) and GROUP_NAME_RE.fullmatch(name) is not None


@dataclass
class Config:
    hub: HubConfig
    servers: dict[str, ServerConfig]
    rizzo: RizzoSettings = field(default_factory=RizzoSettings)
    freefall: FreefallSettings = field(default_factory=FreefallSettings)
    # Named sets of servers ("Lavoro", "Progetto X"): filter and start/stop together in the
    # GUI, and `apply --group` writes only that set into a client. A group is not an endpoint:
    # there is no aggregated MCP server behind it. Omitted from config.json while empty.
    groups: dict[str, list[str]] = field(default_factory=dict)


def load_config(path: Path | None = None) -> Config:
    # Resolved per call, not bound at import, so a patched CONFIG_PATH is honoured.
    path = path if path is not None else CONFIG_PATH
    if not path.exists():
        return Config(hub=HubConfig(), servers={})
    raw = json.loads(path.read_text(encoding="utf-8"))
    hub_known = set(HubConfig.__dataclass_fields__)
    hub = HubConfig(**{k: v for k, v in raw.get("hub", {}).items() if k in hub_known})
    if hub.preferredTransport not in ("sse", "http"):
        hub.preferredTransport = "sse"  # a typo must not make `apply` write a dead URL
    servers = {name: ServerConfig(**sc) for name, sc in raw.get("servers", {}).items()}
    known = set(RizzoSettings.__dataclass_fields__)
    rizzo = RizzoSettings(**{k: v for k, v in raw.get("rizzo", {}).items() if k in known})
    ff_known = set(FreefallSettings.__dataclass_fields__)
    freefall = FreefallSettings(**{k: v for k, v in raw.get("freefall", {}).items() if k in ff_known})
    # 1.0.6 let you add Rizzo by hand as a generic service named "rizzo-flow":
    # adopt it into the built-in settings (its folder/port) instead of keeping
    # a second entry that would clash with the reserved name.
    legacy = servers.get(BUILTIN_RIZZO)
    if legacy is not None and legacy.is_service:
        if rizzo.installDir is None and legacy.cwd:
            rizzo.installDir = str(Path(legacy.cwd).parent)
            if legacy.effective_port:
                rizzo.port = legacy.effective_port
        del servers[BUILTIN_RIZZO]
    groups: dict[str, list[str]] = {}
    for name, members in (raw.get("groups") or {}).items():
        if valid_group_name(name) and isinstance(members, list):
            groups[name] = [m for m in members if isinstance(m, str)]
    return Config(hub=hub, servers=servers, rizzo=rizzo, freefall=freefall, groups=groups)


BACKUP_DIR_NAME = "backups"
BACKUP_KEEP = 30


def list_backups(path: Path | None = None) -> list[Path]:
    """Config backups next to `path`, newest first."""
    path = path if path is not None else CONFIG_PATH
    folder = path.parent / BACKUP_DIR_NAME
    if not folder.is_dir():
        return []
    return sorted(folder.glob(f"{path.stem}.*.json"),
                  key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)


def _backup_existing(path: Path, new_content: bytes) -> None:
    """Copies the current file to backups/ before it is overwritten, so a bad
    write (a bug, a test, a hand edit) never destroys the only copy of the
    server definitions. Skipped when identical to the newest backup; only the
    newest BACKUP_KEEP are kept. Never raises: a failed backup must not block
    saving the config."""
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return
        current = path.read_bytes()
        # write_text() stores CRLF on Windows: compare line-ending-insensitively.
        if current.replace(b"\r\n", b"\n") == new_content:
            return  # the save changes nothing: no need for a copy
        existing = list_backups(path)
        if existing and existing[0].read_bytes() == current:
            return
        folder = path.parent / BACKUP_DIR_NAME
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = folder / f"{path.stem}.{stamp}.json"
        counter = 1
        while target.exists():
            target = folder / f"{path.stem}.{stamp}-{counter}.json"
            counter += 1
        shutil.copy2(path, target)
        for old in list_backups(path)[BACKUP_KEEP:]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


def save_config(config: Config, path: Path | None = None) -> None:
    path = path if path is not None else CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "hub": hub_to_dict(config.hub),
        "servers": {name: server_to_dict(sc) for name, sc in config.servers.items()},
    }
    # Only written once configured; older hubs ignore unknown top-level keys.
    if config.rizzo != RizzoSettings():
        payload["rizzo"] = asdict(config.rizzo)
    if config.freefall != FreefallSettings():
        payload["freefall"] = asdict(config.freefall)
    if config.groups:
        payload["groups"] = {name: list(members) for name, members in config.groups.items()}
    tmp_path = path.with_suffix(".json.tmp")
    text = json.dumps(payload, indent=2)
    _backup_existing(path, text.encode("utf-8"))
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)
