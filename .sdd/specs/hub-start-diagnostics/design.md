# Hub start diagnostics — Design

- `self_update.clean_child_env()`, `hub_log_path()`, `launch_detached(args, flags, env, log_path)`.
- Helper script: removes `_PYI*` and sets the reset variable before starting hub and GUI; hub started with
  `-WindowStyle Hidden -RedirectStandardOutput/-Error` per attempt; failure message carries the hub output.
- `gui/app._launch_hub()` returns the error text; `MainWindow._hub_banner_text()` builds the banner.
- `__main__.wait_for_port()` (injectable sleep/clock) called by `cmd_serve` before building uvicorn.
