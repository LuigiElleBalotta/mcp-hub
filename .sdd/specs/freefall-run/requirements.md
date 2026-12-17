# Freefall run (MCP wrapper) — Requirements

Freefall's own MCP server only offers `dry-run` on Windows: it has no app attached, so
`background`/`guide` are refused ("mode unavailable on this client"). The Windows client
(`freefall-windows.exe --mode background --private APP --text ...`) does act, one task per process.

## Requirements

- R1. The hub exposes a second MCP server, `freefall-run`, with one tool `freefall_run(app, text, seconds?, mode?)`
  that runs one client process and returns its outcome.
- R2. It uses the settings of the Freefall tab (planner, decider, gateway, install dir, max seconds), read at each
  call, and the key from the credential store. The key never appears in a command line, a result or a log line.
- R3. `background` needs an `app` (the client refuses whole-screen background); the tool says so up front.
- R4. Refuses to run without the accepted disclosure, with Freefall not installed, or without a saved key; each
  with a message that says what to do.
- R5. One task at a time: a second call while one runs returns "busy" instead of starting another.
- R6. A task that exceeds `seconds` + grace is killed (whole process tree) and reported as timed out.
- R7. The result has `ok`, `exit_code`, `mode`, `app`, `timed_out` and the last lines of output (redacted).
- R8. The Freefall tab's "expose to Claude Code" checkbox registers/removes BOTH `freefall` and `freefall-run`.
- R9. `mcp-hub freefall-mcp` runs it over stdio from the same executable (frozen or source).
- R10. README (EN/IT) explains the two servers, the one-app limit and `apply --only freefall,freefall-run`.

## Out of scope

- Attaching to a persistent Freefall app (the Windows preview has none), whole-screen control (`drive`).
