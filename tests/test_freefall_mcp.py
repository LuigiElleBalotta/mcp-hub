"""`freefall-run` MCP server (freefall-run spec): one task per client process."""
import asyncio
import io
import sys
import threading
import time
from pathlib import Path

import pytest

from mcp_hub import freefall_mcp as fm
from mcp_hub import freefall_setup
from mcp_hub.config import FreefallSettings

KEY = "sk-secret-key-123"


class FakeProc:
    def __init__(self, lines, code=0, block=None):
        self.stdout = iter(lines) if block is None else self._blocking(block, lines)
        self.pid, self._code, self._done = 4242, code, block is None

    @staticmethod
    def _blocking(event, lines):
        yield from lines
        event.wait(10)

    def wait(self):
        self._done = True
        return self._code

    def poll(self):
        return self._code if self._done else None


@pytest.fixture
def settings(tmp_path):
    exe = tmp_path / freefall_setup.CLIENT_EXE
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    return FreefallSettings(installDir=str(tmp_path), disclosureAccepted=True, maxSeconds=60)


def _run(settings, lines=("planning", "clicked File"), code=0, **kw):
    seen = {}

    def popen(argv, **kwargs):
        seen["argv"], seen["env"] = argv, kwargs["env"]
        return FakeProc(list(lines), code)

    kw.setdefault("key", KEY)
    result = fm.run_task(kw.pop("app", "notepad"), kw.pop("text", "open the File menu"), settings=settings,
                         popen=popen, **kw)
    return result, seen


def test_runs_the_client_with_the_tab_settings_and_the_app(settings):
    result, seen = _run(settings, seconds=90)
    assert result["ok"] and result["exit_code"] == 0 and result["output"] == ["planning", "clicked File"]
    argv = seen["argv"]
    assert argv[argv.index("--mode") + 1] == "background" and argv[argv.index("--private") + 1] == "notepad"
    assert argv[argv.index("--seconds") + 1] == "90" and "--yes" in argv
    assert seen["env"]["OPENAI_COMPATIBLE_API_KEY"] == KEY      # in the child's environment only
    assert KEY not in " ".join(argv)


def test_the_key_is_redacted_from_the_output(settings):
    result, _ = _run(settings, lines=[f"auth header Bearer {KEY}", "done"])
    assert KEY not in str(result) and "***" in result["output"][0]


def test_a_non_zero_exit_is_not_ok(settings):
    result, _ = _run(settings, code=3)
    assert not result["ok"] and result["exit_code"] == 3


@pytest.mark.parametrize("kwargs,fragment", [
    ({"app": ""}, "pass `app`"),
    ({"mode": "drive"}, "mode must be"),
    ({"seconds": 5}, "between 10 and 3600"),
    ({"text": "  "}, "scrivi cosa"),
])
def test_bad_input_is_refused_before_anything_starts(settings, kwargs, fragment):
    result, seen = _run(settings, **kwargs)
    assert not result["ok"] and fragment in result["error"] and "argv" not in seen


def test_dry_run_and_guide_do_not_need_an_app(settings):
    result, seen = _run(settings, app="", mode="dry-run")
    assert result["ok"] and "--private" not in seen["argv"]


def test_needs_disclosure_install_and_key(settings, tmp_path):
    no_disclosure = FreefallSettings(installDir=settings.installDir, disclosureAccepted=False)
    assert "accept the notice" in _run(no_disclosure)[0]["error"]
    missing = FreefallSettings(installDir=str(tmp_path / "nope"), disclosureAccepted=True)
    assert "not installed" in _run(missing)[0]["error"]
    result = fm.run_task("notepad", "x", settings=settings, key="")
    assert "no gateway key" in result["error"]


def test_a_second_task_while_one_runs_is_busy(settings):
    release = threading.Event()
    started = threading.Event()

    def slow(argv, **kwargs):
        started.set()
        return FakeProc(["working"], block=release)

    first = []
    worker = threading.Thread(target=lambda: first.append(
        fm.run_task("notepad", "a", settings=settings, key=KEY, popen=slow)))
    worker.start()
    assert started.wait(5)
    second = fm.run_task("notepad", "b", settings=settings, key=KEY, popen=slow)
    assert second["busy"] and "another Freefall task" in second["error"]
    release.set()
    worker.join(10)
    assert first[0]["ok"]
    assert _run(settings)[0]["ok"], "the lock is released afterwards"


def test_a_task_over_its_time_is_killed_and_reported(settings):
    release = threading.Event()
    killed = []

    def hang(argv, **kwargs):
        return FakeProc(["stuck"], block=release)

    result = fm.run_task("notepad", "x", seconds=10, settings=settings, key=KEY, popen=hang,
                         kill_tree=lambda pid: (killed.append(pid), release.set()), grace=-9.9)
    assert result["timed_out"] and not result["ok"] and killed == [4242]


def test_the_wrapper_serves_the_tool_over_stdio():
    """Real handshake with `mcp-hub freefall-mcp`: the tool exists and a refused call answers, no client starts."""
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_hub", "freefall-mcp"])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = [t.name for t in (await session.list_tools()).tools]
                result = await session.call_tool("freefall_run", {"app": "", "text": "x"})
                return tools, result

    tools, result = asyncio.run(asyncio.wait_for(go(), 60))
    assert tools == ["freefall_run"]
    assert "pass `app`" in str(result)
