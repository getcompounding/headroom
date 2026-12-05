# Porting Headroom to another operating system

This guide is for contributors adding native macOS or Windows support. Headroom runs only
on Linux with `systemd --user` today. The contribution workflow is in
[CONTRIBUTING.md](../CONTRIBUTING.md); the specification of the platform layer is
[design.md §2.1](design.md#21-platform-seams).

Almost everything OS-specific sits in three places, which the design calls *seams*:
running child processes, storing state privately, and starting at login. The first two sit
behind one small Python interface in
[`src/headroom/platform/__init__.py`](../src/headroom/platform/__init__.py); the third is
outside Python. A port therefore adds one platform module, one branch in the selector,
start-at-login integration, tests and a CI job, usually without touching the collector,
adapters, scheduler or web service (the Windows notes below cover one possible change to
`collector.py`).

## How the platform layer is wired

- `headroom.platform.Platform` and `headroom.platform.Child` define the interface.
- `headroom.platform.for_os(name)` returns the implementation for a `sys.platform` value
  (today only `"linux"` → `headroom.platform.linux.PLATFORM`) and raises
  `UnsupportedPlatform` for anything else. `headroom.platform.current()` calls
  `for_os(sys.platform)`.
- `for_os` imports implementation modules **lazily**, so `import headroom`, the web app,
  the scheduler and every adapter import on any OS. Keep OS-specific imports and calls
  (such as `fcntl`, `msvcrt`, `os.killpg`, `ctypes.windll`) inside your OS module.
- `headroom-collect` and `headroom-web` call `headroom.platform.exit_if_unsupported()`
  first: on an unsupported OS they print `UNSUPPORTED_MESSAGE` to stderr and exit `1`.
  `headroom-statusline` never fails loudly
  ([design.md §4.3](design.md#43-claude-code-claude-status-line-feed)): it prints its
  fallback status and exits `0`.
- To add an OS (for example `src/headroom/platform/macos.py` for `"darwin"`, or
  `windows.py` for `"win32"`), expose a module-level `PLATFORM` object, add its lazy
  import to `for_os`, and update `UNSUPPORTED_MESSAGE`.

## Seam 1: process runner

**What it must do.** Run a child process: a provider CLI (`codex app-server` with
`stdin=True`, `agy usage --json` with `stdin=False`), or the collector that `headroom-web`
starts (`<python> -P -m headroom.collector --log-to-stdout`, `stdin=False`). Stdout is piped,
stderr discarded, and stdin piped only when `stdin=True` (otherwise empty). The runner
must:

- bound every wait and cleanup by one total monotonic `deadline`;
- never log the child's output;
- notice the child's exit even when a leftover grandchild still holds stdout open;
- support stopping early with a grace period;
- on close, kill the child together with every process it started.

**Interface** (`headroom.platform`):

- `Platform.spawn(command: Sequence[str], *, deadline: float, stdin: bool) -> Child`
  - `deadline` is a `time.monotonic()` value that bounds every later call on the child,
    including `close()`.
  - Raises `FileNotFoundError` when the command doesn't exist, and `OSError` when it can't
    be started.
- `Child.send(data: bytes) -> None`: writes `data` to stdin and flushes it, **keeping
  stdin open** (`codex app-server` exits early if stdin closes before it replies). Raises
  `OSError` if the write fails.
- `Child.read_line(max_bytes: int) -> bytes | None`
  - Returns the next stdout line without its trailing `\n`, or `None` at EOF or once the
    child has exited with no output pending (even if a grandchild holds stdout open).
  - Raises `DeadlineReached` at the deadline, or `OutputTooLarge` when more than
    `max_bytes` arrive without a newline.
- `Child.read_all(max_bytes: int, *, deadline: float | None = None) -> bytes`
  - Reads stdout until EOF, or until the child has exited and no output is pending.
  - The optional `deadline` replaces the child's own for this call.
    `headroom.scheduler.run_collector` uses it to drain the collector's last log lines
    after `terminate`.
  - Bytes read before `DeadlineReached` **must stay buffered**, so that a follow-up drain
    returns them along with anything written while stopping.
  - Raises `DeadlineReached` or `OutputTooLarge`.
- `Child.exit_status() -> int`: waits for the child to exit and returns its exit code
  (negative for a signal on POSIX). Raises `DeadlineReached`.
- `Child.terminate(grace: float) -> None`
  - Stops the child early: asks the child and its process group to stop (`SIGTERM` on
    Linux), waits up to `grace` seconds for the child to exit, then kills the group.
  - Used by `headroom.scheduler.run_collector` at the collector's 120-second deadline and
    at service shutdown (`RUN_GRACE_SEC = 5.0`), and by `headroom.collector.StopOnRequest`
    to stop the current provider CLI when the collector itself is asked to stop
    (`CLI_GRACE_SEC = 1.0`). The grace period is what lets the collector stop a provider
    CLI running in its own process group.
  - Doesn't release the child: `close()` is still called afterwards.
  - Must be safe to call from another thread while a read is in progress (as
    `headroom.scheduler.RunControl.stop` does at shutdown), and must do nothing once
    `close()` has released the child.
- `Child.close() -> None`
  - Closes stdin, waits for the child to exit until the deadline, then kills the child and
    everything in its group, and releases (reaps) it.
  - The kill and release **must** run in a `finally` block, so that an interrupted wait
    (such as a stop request in `headroom.collector`) still ends the child. Called exactly
    once.
- Exceptions `DeadlineReached` and `OutputTooLarge` are defined in `headroom.platform`.

**Linux reference** (`src/headroom/platform/linux.py`):

- `LinuxPlatform.spawn` starts `subprocess.Popen` with `stdin=PIPE` or `DEVNULL`,
  `stdout=PIPE`, `stderr=DEVNULL` and `start_new_session=True`, so the child gets its own
  session and process group (`pgid == pid`).
- `has_exited` checks `os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)`
  without reaping, so the PID and group id stay reserved until `close()` has killed the
  group.
- `read_line` and `read_all` poll stdout with `selectors.DefaultSelector`
  (`POLL_SEC = 0.05`) into a shared buffer, `self._buffer`. When `read_all` raises
  `DeadlineReached`, the buffer keeps what was read for the drain after `terminate`.
- A reentrant lock (`self._lock`) and `self._released` guard `os.killpg` against the reap
  in `close()`, so a reused PID is never signalled and a signal handler on the same thread
  can't deadlock.
- `terminate(grace)` sends `SIGTERM` to the group, waits up to `grace` for the child, then
  sends `SIGKILL` to the group. `close()` closes stdin, waits until the deadline, then in
  `finally` sends `SIGKILL` to the group, waits up to 2 seconds to reap the child, marks
  it released and closes stdout.

**macOS notes:**

- POSIX sessions, process groups (`start_new_session=True`, `os.killpg`) and `selectors`
  on pipes work much as on Linux, so a macOS module can closely mirror `linux.py`, or
  share a POSIX helper module if that stays clear.
- Verify `os.waitid` with `os.WNOWAIT`, and its `si_code`/`si_status` values, on a real
  Mac, including signal exits for `exit_status()`.
- The Linux process-group tests in
  [`tests/process_helpers.py`](../tests/process_helpers.py) read `/proc`, which macOS
  lacks. macOS tests need `ps` or `os.killpg(pgid, 0)` to check that no group members
  survive.

**Windows notes:**

- **No process groups or `killpg`.** Use Job Objects (`CreateJobObjectW`,
  `AssignProcessToJobObject`, `TerminateJobObject`, `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`)
  so that a hung CLI and all its children are killed together. Jobs will be nested
  (supported since Windows 8), because `headroom-web` starts the collector and the
  collector starts the provider CLIs. Avoid the race between starting a child and
  assigning it to the job, for example by creating it suspended, assigning it, then
  resuming it.
- **`selectors` works only on sockets, not pipes.** Read stdout on a dedicated thread that
  feeds a buffer with deadline-bounded waits (or use overlapped I/O). Keep buffered bytes
  across `DeadlineReached` for the drain after `terminate`, and make the child's exit end
  reads even when a grandchild inherited the pipe handle.
- **Graceful stop.** Windows has no cross-process `SIGTERM`: `TerminateProcess` and
  `TerminateJobObject` kill at once. If you use `CREATE_NEW_PROCESS_GROUP` and
  `CTRL_BREAK_EVENT` to ask the collector to stop cleanly, note that
  `headroom.collector.install_stop_handler` handles only `signal.SIGTERM` (Python maps
  `CTRL_BREAK_EVENT` to `signal.SIGBREAK`). Call out any small change to `collector.py` in
  your PR, or document how nested Job Objects stop the collector and its CLI.
- **`.cmd` and `.bat` shims.** Tools installed with npm often expose `.cmd` shims, which
  `subprocess.Popen` without `shell=True` may only find through `shutil.which`. Avoid
  `shell=True`, and make sure a missing command still raises `FileNotFoundError`.

## Seam 2: state location and file protection

**What it must do.** Provide the default per-user state directory for when
`HEADROOM_STATE_DIR` isn't set, create the state directory readable only by the current
user, and restrict each open state file to the current user before it is moved into place.
The `HEADROOM_STATE_DIR` override and the atomic writes (`tempfile.mkstemp`, `fsync`,
`os.replace`, best-effort directory `fsync`) are shared code in
[`src/headroom/store.py`](../src/headroom/store.py).

**Interface** (`headroom.platform.Platform`):

- `name: str`: a short platform name, such as `"linux"`, `"macos"` or `"windows"`.
- `default_state_dir(env: Mapping[str, str]) -> Path`: the state directory when
  `HEADROOM_STATE_DIR` isn't set. Read variables from `env`, not `os.environ`, so tests
  can pass their own environment.
- `make_private_dir(path: Path) -> None`: create `path` and any missing parents,
  restricted to the current user, tightening permissions if it already exists.
- `protect_file(fd: int) -> None`: restrict the open file `fd` to the current user.
  `store.write_json` calls it before writing and `os.replace`.

**Linux reference:**

- `default_state_dir`: `$XDG_STATE_HOME/headroom` when `XDG_STATE_HOME` is non-empty, else
  `~/.local/state/headroom`.
- `make_private_dir`: `path.mkdir(mode=0o700, parents=True, exist_ok=True)`, then
  `os.chmod(path, 0o700)`.
- `protect_file`: `os.fchmod(fd, 0o600)`.

**macOS notes:**

- The usual per-user location is `~/Library/Application Support/Headroom`, or
  `$XDG_STATE_HOME` if set. Document your choice in [design.md](design.md) and
  [install.md](install.md).
- POSIX permissions (`0700`/`0600` via `os.chmod` and `os.fchmod`) work as on Linux.

**Windows notes:**

- The usual per-user location is `%LOCALAPPDATA%\headroom` (from
  `env.get("LOCALAPPDATA")`, falling back to something like
  `Path.home() / "AppData" / "Local" / "headroom"`).
- `os.fchmod` doesn't exist on Windows, and `os.chmod` only toggles the read-only flag.
  Files under `%LOCALAPPDATA%` inherit the user profile's NTFS permissions (the user,
  SYSTEM and Administrators). Decide whether to set an explicit per-user ACL (especially
  when `HEADROOM_STATE_DIR` points outside `%LOCALAPPDATA%`) or to document the inherited
  permissions, and test it on Windows.
- Check `os.replace` while `headroom-web` is reading: a reader that opened the file
  without `FILE_SHARE_DELETE` can make the replace fail briefly with `PermissionError`.

**Claude Code needs no per-OS credential work.** Headroom reads no Claude credential on
any OS ([design.md §4.3](design.md#43-claude-code-claude-status-line-feed)). The Claude
Code card comes from `headroom-statusline`, which writes `claude-statusline.json` in the
state directory through `store.py`, so this seam covers it. In the install docs and
scripts, give the platform's executable path (`.venv/bin/headroom-statusline` on macOS,
`.venv\Scripts\headroom-statusline.exe` on Windows), and for Windows provide a native
wrapper example (PowerShell or batch) for combining status lines instead of `/bin/sh`.

## Seam 3: start at login

**What it must do.** Outside Python: start `headroom-web` when the user logs in, restart
it if it fails, pass the optional settings (`HEADROOM_ALLOWED_HOSTS`, `HEADROOM_PORT`,
`HEADROOM_STATE_DIR`), and set a `PATH` on which the collector can find `codex` and `agy`.
`headroom-web` runs the 10-minute schedule itself
([design.md §5](design.md#5-web-service)), so there is **no timer to port**.

**Linux reference** (`systemd/headroom.service`, `scripts/install-units.sh`):

- `systemd/headroom.service` runs `.venv/bin/headroom-web` with `Restart=on-failure`,
  `WantedBy=default.target`, `PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin`, an
  optional `EnvironmentFile=-%h/.config/headroom/env`, and the hardening
  `NoNewPrivileges=yes` and `UMask=0077`.
- `scripts/install-units.sh` fills in the checkout path (refusing characters that would
  need escaping), installs the unit, can run again safely, supports `--dry-run`, reloads,
  enables and restarts the service, and prints the Claude Code `statusLine` snippet
  without touching Claude Code's settings.

**macOS notes:**

- Use a launchd LaunchAgent plist in `~/Library/LaunchAgents/` with `RunAtLoad` and
  `KeepAlive` (for example `KeepAlive` → `SuccessfulExit: false`, to restart on failure
  like `Restart=on-failure`).
- launchd's default `PATH` is minimal (`/usr/bin:/bin:/usr/sbin:/sbin`) and lacks Homebrew
  (`/opt/homebrew/bin` on Apple Silicon, `/usr/local/bin` on Intel) and `~/.local/bin`.
  Set `EnvironmentVariables` → `PATH` in the plist so the collector finds `codex` and
  `agy`.
- Document where the user settings live, where logs go, and that LaunchAgents start at GUI
  login, not before.

**Windows notes:**

- Use a per-user Task Scheduler task triggered at logon, set to restart on failure, with
  the idle, battery and run-time limits turned off, running
  `.venv\Scripts\headroom-web.exe` without a console window. Alternatively, use a Windows
  service running as the user, so the collector can use the user's CLI sign-ins.
- Provide a PowerShell install script that is safe to run again, has a dry-run switch
  (`-DryRun` or `-WhatIf`), prints the Windows `statusLine` snippet, and never edits
  Claude Code's settings.
- Document how `PATH` and the `HEADROOM_*` variables reach the background process, and how
  to read its logs.

## Provider behaviour still to verify

Nobody has run Headroom's provider checks on macOS or Windows yet. Before finishing a
port, check these on a real machine and record what you find (method and shapes only) in
[design.md](design.md):

- **On both:**
  - **Codex:** whether `codex app-server` over stdio starts a background Codex daemon when
    none is running, and whether stopping the child leaves any processes behind.
  - **Antigravity:** where `agy` stores its sign-in (macOS Keychain? Windows Credential
    Manager or DPAPI?), whether a background process meets a permission prompt or a locked
    store after a reboot or before the desktop is unlocked, and whether `agy` starts
    helper processes that outlive it.
  - **Claude Code:** that Claude Code runs the `statusLine` command on that OS, that it
    writes `claude-statusline.json` to the platform's default state directory, and that
    the status line displays correctly (including UTF-8 on Windows).
- **On Windows:** where `codex` and `agy` keep their sign-ins, and whether a logon task or
  service can use them without a user present.

## Rules for investigating

When investigating how `codex`, `agy` or the OS behaves, follow the same privacy rules as
the Linux work ([AGENTS.md](../AGENTS.md)):

- **Never print, log, commit or paste** into issues or PRs: tokens, credentials,
  credential files, raw provider output (CLI stdout/stderr, HTTP bodies), account ids,
  emails, home-directory paths or full command lines.
- **Inspect shapes, not values.** To check a CLI's output structure, pipe it through a
  local script that prints only JSON keys and value types, or check only exit codes with
  stdout and stderr sent to `/dev/null` (or `$null`).
- **Show processes by name only:** PIDs, group ids and executable names (for example
  `ps -o pid,pgid,comm` on macOS and Linux, or PID and process name on Windows), never
  full command lines.
- **Record only the method and normalized shapes** in docs, issues, PRs and tests; test
  fixtures use invented values.

## Tests and CI

Headroom's tests are split so that shared logic runs on every OS
([design.md §2.1](design.md#21-platform-seams)):

- [`tests/fake_platform.py`](../tests/fake_platform.py) provides `FakePlatform` and
  `FakeChild`, which drive the store, adapters, collector and scheduler without real
  processes or OS-specific calls.
- [`tests/conftest.py`](../tests/conftest.py) skips tests marked `@pytest.mark.linux` on
  other operating systems and substitutes `FakePlatform` for `platform.current` there.

For a new OS:

1. Register a pytest marker (such as `macos` or `windows`, like `linux`) in
   [`pyproject.toml`](../pyproject.toml), and update
   [`tests/conftest.py`](../tests/conftest.py) so each OS runs its own platform tests
   against its real `Platform` and skips the other OSes' platform tests.
2. Add OS-marked tests, alongside [`tests/test_platform.py`](../tests/test_platform.py),
   for `for_os`, `default_state_dir`, `make_private_dir`, `protect_file`, `spawn`, `send`,
   `read_line`, `read_all` (including buffering across `DeadlineReached`, the drain after
   `terminate`, `OutputTooLarge`, and a grandchild holding stdout open), `exit_status`,
   `terminate(grace)` (a child that stops, one that doesn't, and a call after `close`),
   `close` killing descendants, and the install script's dry run and repeat runs (as in
   [`tests/test_install_units.py`](../tests/test_install_units.py)).
3. Add a job to [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) on that OS's
   runner (`macos-latest` or `windows-latest`) that runs `uv sync --locked`,
   `uv run ruff check`, `uv run ruff format --check` and `uv run pytest`.

## What a port PR must include

First open a [Platform port](../.github/ISSUE_TEMPLATE/platform-port.md) issue to agree on
the approach. Its checklist is the list of what the PR must include: the platform module,
start-at-login integration, tests, a CI job, documentation updates, and manual checks on a
real machine (all four cards, hang and kill behaviour, Refresh, start at login and
shutdown, and the reboot test).
