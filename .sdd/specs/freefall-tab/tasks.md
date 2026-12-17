# Freefall tab: configure and launch Freefall through OmniRoute from mcp-hub — Tasks

## Tasks

- [x] 1. Spike: how Freefall takes its base URL per process (env var vs `--config`), and whether `python -I -m freefall mcp` serves tools on Windows; record the result in design.md
- [x] 2. Config: `FreefallSettings`, validation, `freefall` key in config.json, tests
- [x] 3. Backend `freefall_setup.py`: detect, check_gateway, build_environment/build_command, TaskRunner with key redaction, derive_phase, presets, tests
- [x] 4. Management API: `GET/PUT /api/freefall` (+ api_client methods), tests
- [x] 5. GUI: `freefall_panel.py` (status, settings, key via secrets.py, presets, run/stop, log) and the tab in `main_window.py`, offscreen tests
- [x] 6. "Use from Claude Code": register/unregister the `freefall` MCP server in the hub (only if task 1 confirms it works), tests
- [x] 7. Docs: README / README.it, `config.example.json`
- [x] 8. Real verification on this machine: detect, gateway test (1368 models), key in Windows Credential Manager, dry-run through the backend runner OK. Background Notepad run not repeated from the tab (Freefall Windows limits, see design)
- [ ] 9. Release 1.4.0 (version bump, build, GitHub release) and smoke test of the installer from the release
- [ ] 10. Review and merge (`git flow feature finish freefall-tab`)
