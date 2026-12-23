# ShareBuds development rules

Read `SPEC.md` in full before starting work.

## Workflow

- Follow the phases and completion criteria in SPEC.md §12. Work on one
  phase at a time, report the result, then wait for the user's reply.
- Phase 0 is system inspection, planning and risks. Do not write app code.
- Use readable, beginner-friendly Python. Explain what each phase builds,
  why it matters, and how to test it in plain English.
- After each phase, give numbered hardware test steps, expected results,
  and the exact diagnostic commands to run if a test fails.
- Commit each phase with a clear Git commit message.

## System access and verification

- Run as a normal user. Never invoke `sudo` inside the app.
- Ask before installing packages or changing system files.
- Do not bypass sandbox restrictions. If a command is blocked by the sandbox,
  request approval or provide its exact command and wait for the user's output.
- Verify actual installed commands, module options, properties and D-Bus
  interfaces with `--help`, man pages and introspection. If the installed
  system differs from the spec, explain the difference and follow the system.
- Audio, sync and Bluetooth hardware results remain untested unless confirmed
  by the user or proved by appropriate command output. Never claim to hear audio.
- Tests must not change real audio settings. Anonymize MAC addresses and
  names before saving hardware snapshots as test fixtures.

## Code

- Use type hints, short docstrings and small, readable functions.
- Pass subprocess arguments as lists. Never use `shell=True`.
- Treat device names as untrusted text. Escape them in generated configs and UI.
- Keep GTK UI and audio logic separate. The CLI and UI share the same backend.
- Own audio module child processes, use runtime-only config, preserve the
  user's saved settings, and restore audio on failure and exit.
- Never restart PipeWire or edit global audio config. Prevent feedback loops.
