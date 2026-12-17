# Freefall run — Design

- `src/mcp_hub/freefall_mcp.py` (no Qt): `run_task(...)` pure function using `freefall_setup.build_environment`,
  a command builder and `TaskRunner` (injected `popen`/`kill_tree` for tests); `build_server()` returns an
  `MCPServer("freefall-run")` with the tool; `main()` runs it over stdio.
- `freefall_setup.build_command` gains optional `mode/app/seconds` overrides (defaults = settings).
- `freefall_setup.run_server_config()` -> `ServerConfig(command=sys.executable, args=["freefall-mcp"] or
  ["-m","mcp_hub","freefall-mcp"] when not frozen)`. No secret in env: the wrapper reads the store itself.
- `__main__`: subcommand `freefall-mcp`.
- `management_api.put_freefall`: registers/removes both names (`FREEFALL_RUN_MCP_NAME`).
- A module lock serializes tasks; the blocking run goes through `asyncio.to_thread`; a timer kills on timeout.
- Output: ring buffer of the last 40 redacted lines.
