# Self-update feedback — Design

- `self_update.py`: new `_HELPER_SCRIPT` (PowerShell 5.1, started with `-STA`) with
  parameters `-Version -HubPort -ResultPath -Headless`. A WinForms form (title, step,
  current action, note, marquee bar) is updated with `Show-Step`; waits use a `Pump`
  loop (DoEvents) so the window never freezes. UI creation is wrapped in try/catch
  (R7); `-Headless` skips it (tests).
- Hub check: `Test-Port` opens a `TcpClient` to 127.0.0.1:$HubPort every 500 ms up to 20 s;
  one retry of `Start-Process ... serve`.
- Result: `ConvertTo-Json -Compress` of `{ok, version, replaced, hubUp, log}` written
  without BOM to `$ResultPath` (`data_dir()/last_update.json`).
- `self_update.explain_update(version)` returns the R1 text; `consume_update_result(path)`
  returns the dict and deletes the file (bad JSON -> None).
- `apply_update(info, hub_pid, work_dir, hub_port=...)` passes the new parameters.
- `gui/main_window.py`: both dialogs use `explain_update`; download status text (R6);
  after construction `_report_last_update()` shows a tray message + status text, or a
  warning dialog on failure.
- `__main__.main()`: `sys.stdout/stderr.reconfigure(errors="replace")` when available (R8).
- Testing: helper run for real with `-Headless` and fake exes (log order, result file,
  failed replace, hub never up), `explain_update`, `consume_update_result`, GUI report
  with a fake result file. The WinForms window itself is not verifiable headless.
