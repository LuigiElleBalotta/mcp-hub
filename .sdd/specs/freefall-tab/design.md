# Freefall tab: configure and launch Freefall through OmniRoute from mcp-hub — Design

## Overview

Same shape as the Rizzo Flow tab (see `rizzo-setup-wizard`): a no-Qt backend, a
settings dataclass in `config.py`, a Qt panel, a tab in `main_window.py`. The
difference is that a Freefall task is a one-shot process, not a long-running
service, so the GUI owns the process; the hub only stores settings.

## Components

- `config.py`: `FreefallSettings` (base_url, planner, decider, mode, app,
  max_seconds, install_dir, disclosure_accepted, mcp_registered) with validation
  (`freefall_settings_from_dict`: https or loopback base URL, mode in
  dry-run/background/guide, models non-empty); `Config.freefall`, saved only when
  non-default. The API key is not a field.
- `freefall_setup.py` (no Qt, injectable env like `rizzo_setup.SetupEnv`):
  - `detect()`: install dir, exe, bundled python; `check_gateway(base_url, key)`
    -> reachable / key ok / models list / missing models.
  - `build_environment(settings, key)`: `FREEFALL_PROVIDER=openai-compatible:<planner>`,
    `FREEFALL_DECIDER=structured:openai-compatible:<decider>`,
    `OPENAI_COMPATIBLE_API_KEY`, base URL (mechanism chosen by spike T1).
  - `build_command(settings, text)`: argv for `freefall-windows.exe`.
  - `TaskRunner`: starts the process, streams lines, `stop()` kills the tree,
    redacts the key from every emitted line.
  - `derive_phase(...)`: NOT_INSTALLED / GATEWAY_DOWN / NO_KEY / READY / RUNNING / ERROR.
  - `presets`: Economico, Standard, Potente.
- `secrets.py`: reused as is (`set_secret("freefall", "OPENAI_COMPATIBLE_API_KEY", v)`,
  `get_secret`, `available()`). No new storage.
- `management_api.py`: `GET/PUT /api/freefall` for settings (validation -> 400),
  mirroring `/api/rizzo`; the key never crosses the API (GUI and hub run as the
  same user and both reach the credential store).
- `gui/freefall_panel.py`: `FreefallPanel` (scrollable): status header, settings
  form with Test connection, presets, task box with Run/Stop, log view,
  "Use from Claude Code" button. Workers for detect, gateway test and task run,
  off the GUI thread. Detection polls only while the tab is visible.
- `main_window.py`: third tab `Freefall`; tab title carries the phase like Rizzo.

## Base URL mechanism (spike T1, verified 2026-12-17)

`Config.base_url_unchecked` reads `FREEFALL_<VENDOR>_BASE_URL` with the vendor
upper-cased and `-` replaced by `_`, and it wins over `[base_urls]`. For us:
`FREEFALL_OPENAI_COMPATIBLE_BASE_URL`. Checked with the bundled python:
the variable overrides the value from `~/.config/freefall/config.toml`.
Decision: the hub passes provider, decider, base URL and key by environment
only; it never writes any Freefall config file. `https://` is required
(`check_base_url` refuses cleartext non-loopback).

## MCP registration (R8)

Spike T1 result: `python -I -m freefall mcp` (bundled python) starts on Windows,
answers MCP `initialize` and `tools/list` over stdio (9 tools: observe, run_task,
task_status, tasks, act, point, decide, stop, set_mode; serverInfo freefall 1.30.0).
Not verified: that each tool works end to end on Windows (screen capture, acting);
the tab labels the feature accordingly. The button upserts `ServerConfig(type="mcp", command=<bundled python>, args=["-I",
"-m","freefall","mcp"], env=<R5 env with the key as ${secret:freefall/OPENAI_COMPATIBLE_API_KEY}>)`
named `freefall`. The existing `${secret:...}` reference mechanism already keeps
the key out of config.json. If the spike fails, R8 is dropped and documented.

## Security

- Key only in the credential store; injected into the child env; redacted from
  logs; never on argv.
- Disclosure: the screen goes to OmniRoute and whatever it forwards to. The tab
  shows this once and stores the acceptance before ever passing `--yes`.
- Private mode (`--private APP`) is the recommended default for background runs.

## Testing

- Backend: fake `SetupEnv` / fake HTTP (`/models` 200, 401, down), command and
  environment builders (key present only in env), key redaction, phase table.
- Panel: offscreen Qt like `test_gui_rizzo_panel.py`.
- Real verification: detect on this machine, gateway test against OmniRoute,
  one dry-run and one background run on Notepad, then install the 1.4.0
  release build on a clean user profile.

## Risks

- Freefall Windows is a preview: background mode only, behaviour may change
  between its releases. The tab must not assume features beyond `--help`.
- OmniRoute model ids (`cc/...`) can change; hence dropdown from `/models`.
