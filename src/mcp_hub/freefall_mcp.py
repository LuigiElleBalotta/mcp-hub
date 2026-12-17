"""`mcp-hub freefall-mcp`: the `freefall-run` MCP server (freefall-run spec).

Freefall's own MCP server (`python -m freefall mcp`) has no app attached on Windows, so it only
offers dry-run. The Windows client does act, one task per process. This server wraps that client:
one tool, `freefall_run`, runs one `freefall-windows.exe --mode ... --private APP --text ...`
and returns its outcome. Settings come from the Freefall tab (read at every call), the gateway
key from the credential store; the key is only in the child's environment and is redacted from
everything returned.
"""
from __future__ import annotations

import asyncio
import threading
from collections import deque
from pathlib import Path
from typing import Callable

from mcp_hub import freefall_setup, secrets
from mcp_hub.config import FREEFALL_MODES, FREEFALL_SECRET_KEY, FREEFALL_SECRET_SERVER, FreefallSettings, load_config

GRACE_SECONDS = 30      # the client enforces --seconds itself; this is the safety net
MAX_OUTPUT_LINES = 40
_busy = threading.Lock()  # one task at a time (R5)


def _fail(message: str, **extra) -> dict:
    return {"ok": False, "error": message, **extra}


def run_task(
    app: str, text: str, seconds: int | None = None, mode: str = "background", *,
    settings: FreefallSettings | None = None, key: str | None = None,
    popen: Callable | None = None, kill_tree: Callable[[int], None] | None = None,
    grace: float = GRACE_SECONDS,
) -> dict:
    """Runs one task and blocks until it ends. Always returns a dict, never raises."""
    settings = settings or load_config().freefall
    if mode not in FREEFALL_MODES:
        return _fail(f"mode must be one of {', '.join(FREEFALL_MODES)}")
    app = (app or "").strip()
    if mode == "background" and not app:
        return _fail("background mode acts on one app: pass `app`, for example 'notepad'")
    seconds = settings.maxSeconds if seconds is None else seconds
    if not isinstance(seconds, int) or isinstance(seconds, bool) or not 10 <= seconds <= 3600:
        return _fail("seconds must be a number between 10 and 3600")
    if not settings.disclosureAccepted:
        return _fail("accept the notice about what is sent to the gateway in the Freefall tab of mcp-hub first")
    client = Path(settings.installDir) / freefall_setup.CLIENT_EXE
    if not client.exists():
        return _fail(f"Freefall is not installed at {settings.installDir} (install it by hand, see the README)")
    if key is None:
        key = secrets.get_secret(FREEFALL_SECRET_SERVER, FREEFALL_SECRET_KEY) if secrets.available() else None
    if not key:
        return _fail("no gateway key saved: set it in the Freefall tab of mcp-hub")
    try:
        argv = freefall_setup.build_command(settings, text, mode=mode, app=app, seconds=seconds)
    except freefall_setup.TaskError as exc:
        return _fail(str(exc))

    if not _busy.acquire(blocking=False):
        return _fail("another Freefall task is running: wait for it to end or stop it first", busy=True)
    try:
        lines: deque[str] = deque(maxlen=MAX_OUTPUT_LINES)
        exits: list[int] = []
        runner = freefall_setup.TaskRunner(
            argv, freefall_setup.build_environment(settings, key), key,
            on_line=lines.append, on_exit=exits.append,
            **({"popen": popen} if popen else {}), **({"kill_tree": kill_tree} if kill_tree else {}),
        )
        timed_out = threading.Event()

        def expire() -> None:
            timed_out.set()
            runner.stop()

        timer = threading.Timer(seconds + grace, expire)
        timer.daemon = True
        timer.start()
        try:
            code = runner.run()
        finally:
            timer.cancel()
        return {
            "ok": code == 0 and not timed_out.is_set(), "exit_code": code, "mode": mode, "app": app,
            "timed_out": timed_out.is_set(), "output": list(lines),
        }
    finally:
        _busy.release()


def build_server():
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(
        "freefall-run",
        instructions=(
            "Runs a Freefall task on one Windows app (voice+screen agent). The task text is sent with a "
            "screenshot of that app to the configured gateway. Background mode uses menus: modifier "
            "shortcuts such as Ctrl+N do not work. Read `output` for what Freefall did; a task can end "
            "with exit_code 0 and still be unverified."
        ),
    )

    @server.tool()
    async def freefall_run(app: str, text: str, seconds: int | None = None, mode: str = "background") -> dict:
        """Run one Freefall task on `app` (for example 'notepad') and wait for it to end.

        mode: background (acts on the app), guide (explains, never acts) or dry-run (plans only).
        seconds: time limit, default from the mcp-hub Freefall tab. One task at a time."""
        return await asyncio.to_thread(run_task, app, text, seconds, mode)

    return server


def main() -> None:
    build_server().run("stdio")
