# Freefall tab: configure and launch Freefall through OmniRoute from mcp-hub

## Background

Freefall (github.com/walidboulanouar/freefall, Windows preview) is a voice and
screen agent. Its brain talks to models over HTTP; `openai-compatible:<model>`
points it at any OpenAI-style gateway. On this machine the gateway is OmniRoute
(`https://ai.emptyspacesband.it/v1`), which serves Claude models
(`cc/claude-haiku-5-5`, `cc/claude-sonnet-5-5`, `cc/claude-opus-5-5`, all with
image input, verified). Today it is wired by hand: `~/.config/freefall/config.toml`,
a `setx` key, and `C:\Tools\freefall.ps1`. Goal: mcp-hub owns this, like it owns
Rizzo Flow, so nobody edits files or environment variables.

Verified facts that shape the requirements:
- `freefall-windows.exe` accepts only `--mode dry-run|background|guide`; `drive`
  is refused (no consent UI yet). Modifier shortcuts (ctrl+n) fail in background.
- Provider and decider can be set per process with `FREEFALL_PROVIDER` and
  `FREEFALL_DECIDER`; the key is read from `OPENAI_COMPATIBLE_API_KEY`.
- Freefall has only two model slots (planner, decider), no multi-tier router.
- `python -I -m freefall mcp` (bundled in `C:\Program Files\Freefall\brain\python`)
  serves Freefall as an MCP server (`freefall_run_task`, ...).

## Requirements

- R1. A "Freefall" tab next to "Server" and "Rizzo Flow / Jev", visible by
  default. It shows at a glance: Freefall not installed / OmniRoute unreachable /
  key missing / ready / task running / error, the resolved planner and decider.
- R2. Detection without side effects: Freefall install dir (default
  `C:\Program Files\Freefall`, `freefall-windows.exe`, bundled brain python),
  OmniRoute reachability and key validity (`GET {base_url}/models`, 401 =
  bad/missing key), and whether the three Claude models are listed.
- R3. Settings, simple fields only: OmniRoute base URL (default
  `https://ai.emptyspacesband.it/v1`), API key, planner model, decider model
  (dropdowns filled from `/models`, defaults sonnet and haiku, free text allowed),
  default mode (dry-run, background, guide), default target app (optional),
  max seconds. Persisted under a `freefall` key of `config.json` (older hubs
  ignore it), except the key.
- R4. The API key lives only in the OS credential store through `secrets.py`
  (server `freefall`, key `OPENAI_COMPATIBLE_API_KEY`). It never appears in
  `config.json`, the management API, logs or the process command line; it is
  injected into the Freefall process environment at launch. If no store is
  available, the tab says so and refuses to save the key (no plaintext fallback).
- R5. Launch: a task box plus Run/Stop. Run starts `freefall-windows.exe` with
  the settings (planner/decider/base URL/key via environment, `--mode`,
  `--private APP`, `--seconds`, `--yes` only after the user accepted the
  disclosure once in the tab), off the GUI thread, streaming its output into a
  log view; Stop kills the process tree. One task at a time. The tab explains
  that Esc twice stops Freefall and that the screen is shared while it runs.
- R6. Mode honesty: `drive` is not offered. The tab shows the known Windows
  limits (no modifier shortcuts in background) next to the mode selector.
- R7. Model presets: "Economico" (haiku/haiku), "Standard" (sonnet planner,
  haiku decider, default), "Potente" (opus planner, haiku decider), one click
  each; the choice is stored as plain planner/decider values, not a mode.
- R8. "Use from Claude Code": one button registers Freefall's MCP server
  (`python -I -m freefall mcp`, with the same environment as R5) as a normal
  mcp-hub server named `freefall`, so Claude Code reaches it through the hub
  (`http://127.0.0.1:37450/freefall/sse`) with no per-session setup. Off by
  default; removing it is one click. Only offered after a spike confirms
  `freefall mcp` works on Windows (see tasks).
- R9. No regressions: the generic Server table, Rizzo tab and existing configs
  behave as before. The `freefall` MCP server is a regular hub server (no reserved
  name): the tab creates/removes it through `PUT /api/freefall` and the hub
  then reaches Claude Code through the existing client sync (`.claude` and
  `.claude-work` configs), not by editing those files from the tab.
- R10. Tests for the no-Qt backend and the panel, in the repo's existing style;
  README / README.it document the tab; a release (1.4.0) is built and the
  installer is smoke-tested from the GitHub release.

## Out of scope

- Drive mode, voice/STT, Live mode, notes per app (Freefall's own features).
- Installing or updating Freefall itself (the tab only points at its releases).
- A multi-model router inside Freefall (use an OmniRoute combo if wanted).
