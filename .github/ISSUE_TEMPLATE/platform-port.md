---
name: Platform port
about: Add support for another operating system (macOS or Windows)
title: "Platform port: <OS>"
labels: draft
---

## Target OS

- Operating system and version:
- `sys.platform` value:

## Links

- Porting guide: `docs/porting.md`
- Platform seams spec: `docs/design.md` §2.1
- Contributor guide: `CONTRIBUTING.md` (AI agents: `AGENTS.md`)

## Discovery notes

Record only the method and normalized shapes. **Never** paste tokens, credentials, raw
provider output (CLI stdout/stderr, HTTP bodies), account IDs, emails, home-directory paths
or full command lines (for process evidence use PID, group ID and executable name only).

- `codex app-server` (daemon/orphan behaviour, credential availability):
- `agy usage --json` (credential store, lock/prompt behaviour, helper processes):
- Claude Code `statusLine` (`headroom-statusline` path, state dir, output rendering):
- `PATH` / tool locations in the background service:

## Porting checklist

### Implementation

- [ ] `src/headroom/platform/<os>.py` implements every member of `Platform` (`name`, `spawn`,
  `default_state_dir`, `make_private_dir`, `protect_file`) and `Child` (`send`, `read_line`,
  `read_all` with override `deadline` and buffering across `DeadlineReached`, `exit_status`,
  `terminate`, `close`)
- [ ] Lazy import added in `headroom.platform.for_os` and `UNSUPPORTED_MESSAGE` updated
- [ ] Start-at-login service definition/template and idempotent install script (with dry-run
  mode and `statusLine` snippet output; never edits Claude Code's settings)

### Tests and CI

- [ ] Pytest marker registered in `pyproject.toml` and wired in `tests/conftest.py`
- [ ] Portable tests pass using the `FakePlatform` pattern
- [ ] OS-marked tests cover every seam (process runner, deadline/hang kill, `terminate` and
  `read_all` drain, `close` killing descendants, state directory, file protection, install
  script)
- [ ] CI job added in `.github/workflows/ci.yml` and green on the target OS runner (including
  the new OS's own tests)

### Documentation

- [ ] `docs/design.md` updated (§2.1 platform table, §7 deployment, §8/§10 if applicable)
- [ ] User docs updated (`README.md`, `docs/install.md`, `docs/how-it-works.md`,
  `docs/troubleshooting.md`, `docs/privacy.md`, `docs/porting.md`)

### Manual verification on a real machine

Attach normalized records and process-name tables only — never secrets, raw CLI output or
paths.

- [ ] All four cards (`claude`, `codex`, `antigravity-gemini`, `antigravity-3p`) show `ok`
  and match each tool's own `/usage` or `/quota` (Claude Code during an interactive session)
- [ ] Timeout/hang kill verified: a hung child and its descendants are killed, leaving no
  orphan processes
- [ ] Manual Refresh updates Codex and Antigravity cards and respects the cooldown
- [ ] Start at login, restart on failure, and clean shutdown stopping any in-progress
  collector and CLI
- [ ] Reboot test completed (documented behaviour before/after login and Codex process check)

### Checks and always-on rules

- [ ] `uv sync --locked`, `uv run ruff check`, `uv run ruff format --check`, `uv run pytest`
- [ ] No tokens, credentials, raw provider output, account IDs, emails, home-directory paths
  or full command lines in commits, logs, issue or PR
