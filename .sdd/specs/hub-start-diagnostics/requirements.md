# Hub start diagnostics — Requirements

After an update the hub does not come back: terminals open with an error and close within milliseconds,
repeatedly. Starting it by hand from a terminal works. Suspected cause: the one-file GUI exe leaves its
`_PYI_*` variables in the environment of what it launches; the new one-file hub looks for its files in the
GUI's (deleted) temp folder and dies. Not proven: the failure must now leave evidence.

- R1. The hub/GUI are launched with a clean PyInstaller environment (`_PYI*`/`_MEI*` removed,
  `PYINSTALLER_RESET_ENVIRONMENT=1`): by the update helper and by the GUI's own hub launch.
- R2. The hub started by the GUI writes its output to `hub.log` (trimmed when > 1 MB), so a hub that dies
  at start leaves its error.
- R3. The update helper starts the hub hidden with its output in files and, if the hub never listens,
  puts the tail of that output in `apply_update.log` and in the failure message.
- R4. While the hub is down the GUI banner says where the log is once 15 s passed since the first launch, and
  shows a launch error (OSError) instead of swallowing it.
- R5. `mcp-hub serve` waits up to 30 s for a port still held by a hub that is closing, instead of exiting.
