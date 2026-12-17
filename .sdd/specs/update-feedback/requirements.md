# Self-update: explain and show what is happening, verify the hub came back

## Background

"Installa e riavvia" downloads the new exes, quits the GUI and the hub, and a hidden
PowerShell helper swaps the files and relaunches both. Nothing is shown while this
happens, so the user sees windows vanish and cannot tell progress from failure. On the
1.3.3 -> 1.4.0 update the hub did not come back (cause unknown; the helper log said
"started hub") and there was nothing on screen to explain it.

## Requirements

- R1. Before installing, both the update offer and the manual "Installa e riavvia" dialog
  explain the steps in plain words: download, GUI and hub close (clients lose the
  connection for a few seconds), files are replaced, both reopen on their own, and that a
  progress window will appear and must not be closed.
- R2. While the helper works, a small always-on-top progress window shows the target
  version, "Passo N di 5", what is being done now, and a "do not close, it reopens by
  itself" note. Steps: wait for hub and GUI to exit; replace the files; restart the hub;
  reopen the GUI; done.
- R3. The helper verifies the hub is really listening (TCP connect to the hub port, up to
  20 s) after starting it, restarts it once if not, and reports the outcome.
- R4. On success the window says so and closes by itself after a few seconds. On failure it
  stays open, says in plain words what happened and what to do (files locked: close
  everything and retry or download from Releases; hub not answering: run
  `mcp-hub.exe serve`), and shows the log path. The old exes are still started when the
  replace failed, so the service comes back.
- R5. The helper records the outcome in `last_update.json` in the data folder. The next GUI
  start reads and deletes it and tells the user: "Aggiornato alla versione X" (success) or
  a warning with the log path (failure).
- R6. While downloading, the GUI status line says what is going on.
- R7. If the progress window cannot be created, the update still runs (log only).
- R8. `mcp-hub.exe` CLI commands never crash on a console that cannot encode their output
  (`apply --dry-run` diff raised UnicodeEncodeError on a cp1252 pipe).

## Out of scope

- Changing what the update replaces, or the macOS (Homebrew) path.
- The reformatting `apply` does to client config files.
