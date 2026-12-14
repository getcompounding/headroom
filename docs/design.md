# Headroom — design

Living description of what Headroom is and how it works. Implementation tasks link here.
If the code and this document disagree, fix whichever is wrong in the same PR and say so.

## 1. What Headroom is

A small self-hosted single-page web app showing how much AI coding usage limit remains
across three tools, rendered as four cards:

| Card title | Provider id | Header icon | State file |
|---|---|---|---|
| Claude Code | `claude` | Claude mark (`icons/claude.svg`) | `claude-statusline.json` (feed, §4.3) |
| Codex | `codex` | OpenAI mark (`icons/openai.svg`) | `codex.json` |
| Antigravity · Gemini | `antigravity-gemini` | Antigravity mark (`icons/antigravity.svg`) | `antigravity-gemini.json` |
| Antigravity · Claude / GPT | `antigravity-3p` | Antigravity mark (`icons/antigravity.svg`) | `antigravity-3p.json` |

Cards always appear in this order. It runs on the user's own Linux machine, is reached
from their phone over Tailscale, and stays small: one repo, one page, no database, no
accounts, no frontend build step.

Non-goals: multi-user support, history or charts, notifications, public exposure, reading
or using any provider credential itself, prompting an LLM agent to report its own limits.

## 2. Architecture

```
headroom.service (systemd --user, started at login; Restart=on-failure)
  └─ headroom-web (Uvicorn on 127.0.0.1:8787 only)
       ├─ schedule: every 10 min on the clock, catch-up at start, one run at a time
       │    └─ child process: python -P -m headroom.collector (120s deadline, then SIGTERM)
       │         └─ Codex, Antigravity (Gemini + 3P)
       │              → $STATE_DIR/{codex,antigravity-gemini,antigravity-3p}.json
       ├─ GET  /               static page, manifest, icons, fonts
       ├─ GET  /api/usage      reads the three files and the Claude Code feed, returns four
       │                       records in card order
       └─ POST /api/refresh    runs a collection (or joins the one running), then as /api/usage
             ↑
       tailscale serve (HTTPS on the tailnet; set up by the user)

Claude Code, interactive session (its statusLine setting, added by the user)
  └─ headroom-statusline, on every status-line update
       → $STATE_DIR/claude-statusline.json
```

- **Stack:** Python 3.12, FastAPI, Uvicorn, managed with `uv` (`uv.lock` committed).
  One static HTML/CSS/JS page with no build step. Keep runtime dependencies minimal:
  the collector runs with access to provider credentials.
- **Collector** never imports web dependencies; the **web service** never reads provider
  credentials or runs provider CLIs: it starts the collector as a separate child process
  for every collection (§5). (Both run as the same Linux user, so this is a hygiene and
  failure-isolation boundary, not a privilege boundary.)
- **No Claude credential.** No part of Headroom reads, stores or uses a Claude credential,
  calls an Anthropic endpoint or starts Claude Code. Claude Code hands its limits to
  `headroom-statusline` through its documented status-line feature (§4.3).
- **State directory** (`$STATE_DIR`): `$HEADROOM_STATE_DIR` if set, else the platform
  default (§2.1; on Linux `$XDG_STATE_HOME/headroom`, else `~/.local/state/headroom`).
  Created owner-only (mode `0700` on Linux).

### 2.1 Platform seams

Headroom supports **Linux only** for now. Every OS-specific operation sits behind one
interface, `headroom.platform.Platform` (`src/headroom/platform/__init__.py`), so a port
to another OS adds one implementation module and one entry in the selector without
changing the rest of the app. `headroom.platform.current()` picks the implementation by
`sys.platform`; the only one is `headroom.platform.linux`. Everything outside
`src/headroom/platform/` is portable: `import headroom`, the web app and every adapter
import on any OS, and implementation modules are imported lazily.

| Seam | Interface (`Platform` member) | Linux implementation |
|---|---|---|
| Process runner (§4, §5): the provider CLIs, and the collector child the web service runs | `spawn(command, *, deadline, stdin) -> Child`; `Child` has `send`, `read_line`, `read_all`, `exit_status`, `close`, all bounded by the one deadline (raising `DeadlineReached` / `OutputTooLarge`; `read_all` accepts an optional override `deadline` and keeps bytes read before `DeadlineReached` buffered for a post-terminate drain), and `terminate(grace)`: ask the child's group to stop, wait up to `grace` for the child, then kill the group (does nothing once `close` has released it; callable from another thread) | own session and process group (`start_new_session`), `selectors` on the stdout pipe, `os.waitid` without reaping, `os.killpg(SIGKILL)` on close (also when the wait is interrupted); `terminate`: `os.killpg(SIGTERM)`, wait, `os.killpg(SIGKILL)`, never after the reap |
| State location and file protection (§2, §3) | `default_state_dir(env)`, `make_private_dir(path)`, `protect_file(fd)`; `$HEADROOM_STATE_DIR` and the atomic replace stay shared | `$XDG_STATE_HOME/headroom` or `~/.local/state/headroom`; modes `0700` / `0600` |
| Start at login (§7) | not called from Python: start `headroom-web` at login and restart it on failure (the schedule is built in, §5) | `systemd/headroom.service` and `scripts/install-units.sh` |

- **Unsupported OS:** `headroom-collect` and `headroom-web` call
  `platform.exit_if_unsupported()` first; on an OS with no implementation they print one
  line, `Headroom supports Linux only for now; see docs/porting.md`, to stderr and exit `1`.
  `headroom-statusline` never fails loudly (§4.3): it prints its fallback status and exits
  `0`.
- **Tests:** tests that exercise the Linux implementation are marked `@pytest.mark.linux`
  and skipped elsewhere. Shared logic is tested on every OS; there `tests/conftest.py`
  substitutes `tests/fake_platform.py`, which also drives the adapters and the collector
  child of the web service through the seam. CI runs on Linux only; the portable tests are the starting point for a
  port's own CI job.

## 3. Normalized provider record

One record per provider id, returned by the API. The collector writes one file per collected
provider id; the `claude` record is built from Claude Code's feed file instead (§4.3):

```json
{
  "provider": "codex",
  "ok": true,
  "fetchedAt": "2026-12-03T18:45:02Z",
  "attemptedAt": "2026-12-03T18:45:02Z",
  "fiveHour": { "usedPct": 62.0, "resetsAt": "2026-12-03T20:02:00Z" },
  "weekly":   { "usedPct": 41.0, "resetsAt": "2026-12-08T21:24:02Z" },
  "bankedResets": { "count": 2, "nextExpiresAt": "2026-12-09T00:00:00Z" },
  "error": null
}
```

- Timestamps: ISO 8601 UTC with `Z`, whole seconds.
- `usedPct`: float, clamped to 0–100, rounded to one decimal.
- `resetsAt`: ISO string, or `null` when the provider reports no active window.
- `weekly` is always present on a success. `fiveHour` is `null` on a success when the
  provider reports no 5-hour window: a plan with only a weekly limit (Codex, §4.1). The
  page shows *No 5-hour limit* for it (§6).
- `bankedResets`: Codex only; `null` for every other provider and for Codex with none available.
- `fetchedAt`: time of the last **successful** fetch. `attemptedAt`: time of the latest attempt.
  For `claude`, `fetchedAt` is when Claude Code last reported the limits and `attemptedAt`
  is always `null` (no collection is attempted; §4.3).
- On failure: keep the previous file's `fetchedAt`, `fiveHour`, `weekly` and `bankedResets`
  (a `null` `fiveHour` stays `null`); set `ok: false`, `error` to a fixed message and
  `attemptedAt` to now. With no previous good data, the window fields are `null` and
  `fetchedAt` is `null`.
- `error` is one of a fixed set. The collector writes `"timed out"`, `"command not found"`,
  `"command failed"` or `"unexpected response"` (`models.ERRORS`). The web service adds
  `"no data yet"` for a provider whose state file does not exist or cannot be parsed (for
  Claude Code, see §4.3), and for Claude Code `"no recent session"` (§4.3); all six are `models.RECORD_ERRORS`. The
  synthetic `"no data yet"` record has every field present: `provider`, `ok: false`,
  `error: "no data yet"`, and `fetchedAt`, `attemptedAt`, `fiveHour`, `weekly`,
  `bankedResets` all `null`.
- **Never** write raw stderr, HTTP bodies, raw provider JSON, tokens, account ids, emails
  or HTTP request headers (`tailscale serve` adds the user's Tailscale login and name) to files,
  logs or exceptions that reach logs.

Files are written atomically: temporary file in `$STATE_DIR`, `fsync`, `os.replace`;
owner-only through the platform (mode `0600` on Linux, §2.1).
A previous file that is missing, unparsable or for a different `provider` counts as "no
previous good data" during the failure merge; it never crashes the run.

## 4. Collector

- Entry point `headroom-collect` (console script). Adapters are a plain module-level list
  in `collector.py`. Each adapter declares the provider ids it owns
  (`provider_ids: tuple[str, ...]`; Antigravity owns two) and returns one outcome per id:
  a normalized success or a fixed error message.
- The runner calls each adapter in turn inside its own `try`. If an adapter raises, or
  returns no outcome for one of its declared ids, the runner writes a failure-merge record
  with `"unexpected response"` for each id without an outcome. It logs only the exception
  **type**, never its message (which may include provider data).
- The runner does not enforce timeouts; each adapter owns its own total deadline.
- **Stop request.** On `SIGTERM` (how the web service ends a run at its deadline or at
  shutdown, §5) `headroom-collect` stops the provider CLI it is running at once (that
  child's `terminate` with a 1s grace, then its close), writes no further records, logs
  `headroom-collect stopped` and exits `143`. This matters because each CLI runs in its own
  process group (below), which a kill of the collector's group does not reach. A second
  `SIGTERM` during that cleanup is ignored.
- Exit code `0` when every record was written, even if providers failed; `1` if the state
  directory could not be created or any record could not be written (the remaining
  providers still run first).
- Logs one line per provider to stderr, or to stdout with `--log-to-stdout` (how the web
  service runs it, relaying the lines to its own log, the journal of `headroom.service`;
  §5): `<provider> ok` or
  `<provider> <fixed error>`, optionally followed by `(<ExceptionType>)`. When a record
  cannot be written, that line is followed by `<provider> not saved (<ExceptionType>)`. If
  the state directory cannot be created, the only line is
  `headroom-collect cannot create state directory (<ExceptionType>)`. No log line includes
  a path.
- A success always has a weekly window; its 5-hour window may be absent (`null`), for a
  plan with only a weekly limit. A window's `resetsAt` may be `null`. An outcome that is not a valid
  success or a failure with one of the fixed errors counts as missing
  (`"unexpected response"`, with the exception type when building it raised); outcomes for
  ids the adapter did not declare are ignored.
- **Adapters:** Codex (§4.1) and Antigravity (§4.2). Claude Code is not collected: its
  record comes from the status-line feed, read by the web service on each request (§4.3).
- **Time budget.** Each adapter has a total deadline covering its whole interaction,
  including process shutdown: Codex 20s, Antigravity 20s. Worst case for one run is
  therefore about 40s plus start-up. `POST /api/refresh` waits up to 90s. At 120s the web
  service asks the collector to stop (`SIGTERM`), which ends its current CLI, and kills
  the collector's process group 5s later (§5), so a hung run always ends.
- **Subprocess lifecycle** (Codex and Antigravity): adapters start the CLI only through
  the platform's process runner (§2.1), with stderr discarded and stdout piped; every read
  has the deadline enforced, never an unbounded `read()`; closing kills the child and
  everything in its process group, then reaps it. The Linux runner (`headroom.platform.linux`)
  starts with `start_new_session=True`, reads with `selectors`, and on close or deadline
  runs `os.killpg(child_pgid, SIGKILL)` and reaps. Verified on 2026-12-03 that both `codex app-server` (stdio) and
  `agy usage --json` run alone in their new process group (Codex's managed daemon is in a
  separate session), so killing the group affects nothing else.

### 4.1 Codex adapter (`codex`)

Spawn `codex app-server` through the process runner with stdin/stdout pipes and stderr
discarded (§4). Write, one JSON object per line:

1. `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"clientInfo":{"name":"headroom","version":"<package version>"}}}`
2. `{"jsonrpc":"2.0","method":"initialized"}`
3. `{"jsonrpc":"2.0","id":2,"method":"account/rateLimits/read"}`

Keep stdin open (closing it early makes the server exit before answering). Read stdout
line by line until a message with `"id": 2` arrives, ignoring messages with other ids or
no id; then close stdin and wait for exit, then kill the group — all within the 20s
deadline. Once the `id: 2` reply has been parsed the outcome is final; the deadline then
only bounds cleanup. Lifecycle as in §4. Not yet observed: whether the stdio client starts a daemon
when none is running (check after a reboot; §8).

Response (redacted): `result.rateLimits.primary` / `.secondary` each have `usedPercent`,
`windowDurationMins`, `resetsAt` (epoch seconds). `result.rateLimitResetCredits.credits[]`
has `status` and `expiresAt` (epoch seconds). A plan with only a weekly limit reports one
window: `primary` with `windowDurationMins: 10080` and `secondary: null` (seen with
codex-cli 0.177.4 in December 2026). Whether such a plan never has a 5-hour window, or only
reports none until it is first used, is not known; both read the same.

Mapping:
- Identify windows by `windowDurationMins`: `300` → `fiveHour`, `10080` → `weekly`
  (look at both `primary` and `secondary`). A slot that is missing or `null` holds no
  window.
- The weekly window is required; the 5-hour window is optional. A reply with only the
  weekly window is a success with `fiveHour: null` (shown as *No 5-hour limit*, §6).
- A missing weekly window (including a reply with only the 5-hour window), a slot that is
  not an object or reports any other duration, or both windows reporting the same
  duration → `"unexpected response"`. Rejecting unknown durations means a 5-hour window
  in a shape Headroom does not recognise is never shown as *No 5-hour limit*.
- `usedPct = usedPercent`; `resetsAt = epoch → ISO` (`null` stays `null`).
- `bankedResets`: credits with `status == "available"`; if any,
  `{"count": len(available), "nextExpiresAt": ISO(min(expiresAt))}`, else `null`.
  Count the filtered list; do not trust `availableCount`. A missing or `null`
  `rateLimitResetCredits` (or `credits`) means `null`; an available credit without a numeric
  `expiresAt` → `"unexpected response"`.
- Blank stdout lines and JSON values that are not objects are ignored like messages with
  no id.
- Errors:
  - binary missing → `"command not found"`;
  - deadline reached → `"timed out"`;
  - stdout EOF or child exit before the `id: 2` reply → `"command failed"` (child exit is
    detected even if a leftover grandchild still holds stdout open);
  - a stdout line that is not JSON, a JSON-RPC `error` reply to `id: 1` or `id: 2`, missing
    `rateLimits`, or a missing weekly window → `"unexpected response"`.
  No attempt is made to recognise a signed-out Codex from its output (stderr is discarded;
  it appears in the journal as `unexpected response`).

### 4.2 Antigravity adapter (`antigravity-gemini`, `antigravity-3p`)

Run `agy usage --json` (agy ≥ 1.5.22; no prompt mode, no LLM call; takes ~3s) once, with
the §4 lifecycle (stdin from `/dev/null`; stdout read until EOF, or until the child has
exited even if a leftover grandchild holds it open) and a 20s deadline, and emit **two**
records. Guard: accept only if `status == "SUCCESS"`, `num_turns == 0` and
`command.name == "usage"`; otherwise both records fail with `"unexpected response"` and
there is no retry in that run.

`command.data.groups[].buckets[]` each have `id`, `window`, `remaining_fraction` (0–1)
and, except for an unused pool in agy ≥ 1.5.30, `reset_time` (ISO). Select by `id` and
check `window`; never by list position:

| Record | `fiveHour` bucket | `weekly` bucket |
|---|---|---|
| `antigravity-gemini` | `gemini-5h` (`window: "5h"`) | `gemini-weekly` (`window: "weekly"`) |
| `antigravity-3p` | `3p-5h` (`window: "5h"`) | `3p-weekly` (`window: "weekly"`) |

- `usedPct = round((1 - remaining_fraction) * 100, 1)`.
- An unused pool → `resetsAt: null`. agy before 1.5.30 reports it with `reset_time` equal
  to the Unix epoch (e.g. `1970-01-01T00:00:00Z`); agy 1.5.30 leaves `reset_time` out
  (seen in December 2026). A missing `reset_time`, `reset_time: null` and the epoch value
  all map to `resetsAt: null`.
- `bankedResets: null`.
- A record whose buckets are missing, duplicated, report the wrong `window`, or have a
  non-numeric `remaining_fraction` (an integer such as `1` is valid) or a `reset_time` that
  is present but not an ISO timestamp with a zone (a number, an empty string, a string
  without a zone) fails alone with `"unexpected response"`. Buckets with other ids are
  ignored.
- Credentials live in the desktop keyring. After a reboot, before the user logs in to
  the desktop, this fails (accepted); the card going stale is the reminder.
- Errors (both records): binary missing → `"command not found"`; deadline → `"timed out"`;
  non-zero exit → `"command failed"` (auth failures are not distinguished; stderr is
  discarded); stdout not JSON, over 4 MiB, or guard failure → `"unexpected response"`.

### 4.3 Claude Code (`claude`): status-line feed

Headroom reads no Claude credential, calls no Anthropic endpoint and never starts Claude
Code, because of Claude Code's legal-and-compliance terms on credential use (<https://code.claude.com/docs/en/legal-and-compliance>) and the Consumer
Terms on automated access. Claude Code hands the limits over itself, through its documented
status-line feature (<https://code.claude.com/docs/en/statusline>).

- **Source.** In an interactive session Claude Code runs the user's `statusLine` command on
  every status-line update (after each assistant message, among other events) with a JSON
  description of the session on stdin. For Claude Pro, Max and Ultra subscribers that JSON
  holds `rate_limits.five_hour` and `rate_limits.seven_day`, each with `used_percentage`
  (0–100) and `resets_at` (Unix epoch seconds), from the session's first API response on.
  The values are account-wide (checked on 2026-12-04 against `/usage`, Claude Code
  2.1.336). Either window may be absent, and Claude Code drops a window once its
  `resets_at` passes. Headless runs (`claude -p`) do not run the status line.
- **`headroom-statusline`** (console script, `headroom.statusline`) is that command:
  - Reads stdin, at most 1 MiB (a terminal is not read). A window is valid when it is an
    object whose `used_percentage` and `resets_at` are finite numbers (not booleans).
  - Writes each valid window to the **feed file** `$STATE_DIR/claude-statusline.json`,
    atomically and owner-only as in §3. A window missing or malformed in the input keeps
    its stored value. Input with no valid window (empty, not JSON, no `rate_limits`)
    leaves the file untouched, so the file is only ever replaced with valid data:

    ```json
    {
      "fiveHour": { "usedPct": 22.4, "resetsAt": "2026-12-04T18:00:00Z" },
      "weekly":   { "usedPct": 61.0, "resetsAt": "2026-12-08T15:00:00Z" },
      "observedAt": "2026-12-04T15:00:00Z"
    }
    ```

    `usedPct` is clamped and rounded as in §3; a window never reported is `null`;
    `observedAt` is the time of this run. **Nothing else from stdin is ever written**:
    it holds session ids, paths and the transcript path.
  - Prints one plain line for Claude Code's status bar, from the stored values as they
    stand now and rounded as on the page (§6): `5h 78% · wk 12% left`, or with `--used`
    `5h 22% · wk 88% used`; `headroom: no data` when there is nothing to show. An unknown
    option prints a usage line to stderr and is otherwise ignored.
  - Never fails loudly: it always exits `0`; any error leaves the file as it was and
    prints the last known status or the fallback. It uses the standard library and the
    package's light modules only, never the network, and takes about 60 ms.
  - It finds `$STATE_DIR` as every entry point does (§2). Claude Code does not read
    Headroom's env file, so a custom `HEADROOM_STATE_DIR` has to be set in the command too
    ([install.md](install.md#claude-code-status-line)).
  - Combining it with an existing status-line command is not built in. A small wrapper
    script runs both on the same input
    ([install.md](install.md#claude-code-status-line)), which leaves process handling to
    Claude Code (it already cancels a slow status-line command) and the shell.
- **Record** (`headroom.adapters.claude.claude_record`, built by the web service on every
  `/api/usage` and `/api/refresh` response, §5):
  - feed missing → the `"no data yet"` record (§3);
  - feed unreadable, over 64 KiB or invalid → `ok: false`, `"unexpected response"`, no data;
  - otherwise `fetchedAt` = `observedAt`, `attemptedAt` = `null`, `bankedResets` = `null`;
  - a window whose `resetsAt` is now or earlier, or that was never reported, has reset:
    `usedPct` `0`, `resetsAt` `null` (the page shows *No active window*, §6), since Claude
    Code stops reporting a window once it resets;
  - `observedAt` more than 20 minutes ago → `ok: false` with `"no recent session"`, the
    windows kept. Nothing failed, so the card is not dimmed; it shows
    *Last session 2h ago* (§6).
- **Behaviour.** The card is up to date while an interactive Claude Code session runs;
  otherwise it shows the last known numbers with their age. Usage from `claude -p` runs and
  from other Claude apps that share the account's limits shows up at the next interactive
  update. The collection schedule and the Refresh button do not affect this card.

## 5. Web service

- Entry point `headroom-web`: runs Uvicorn on `127.0.0.1` only; port `$HEADROOM_PORT`
  (default `8787`). Never binds `0.0.0.0`. Uvicorn's `proxy_headers` is off, so a
  forwarded client address (`X-Forwarded-For`, a request header) never reaches the access
  log.
- **Allowed hosts:** `TrustedHostMiddleware` with `localhost`, `127.0.0.1` plus any names in
  `$HEADROOM_ALLOWED_HOSTS` (comma-separated; the user adds the machine's `*.ts.net` name).
- **`GET /api/usage`** → `200 {"providers": [record × 4 in card order], "collectIntervalSec": 600,
  "nextCollectAt": "<ISO UTC>"}`. `nextCollectAt` is the next scheduled run: the next
  10-minute boundary of the **server's local** wall clock strictly after now (the
  schedule below); a manual refresh does not move it.
  Reads the files on every request; no cache, no file watching. Missing or unparsable file
  → a record with `ok: false`, `error: "no data yet"`, null windows. The `claude` record
  is built from the Claude Code feed file at request time (§4.3), so the page sees a
  status-line update at its next 60s poll; a `claude.json` left by an older version is
  ignored. Header `Cache-Control: no-store` on every `/api/*` response.
- **`POST /api/refresh`** (a plain `def` endpoint, run in FastAPI's threadpool):
  1. Cross-site check, before anything else:
     - `Sec-Fetch-Site` present and not `same-origin` or `none` → `403`.
     - `Origin` present: parse it; `null` or unparsable → `403`. Otherwise compare its
       lower-cased host and port (default port filled in from its scheme: 443 for https,
       80 for http) with the lower-cased host and port of the request's `Host` header
       (default port taken from the Origin's scheme when `Host` has none). Mismatch → `403`.
     - Requests with neither header (curl) pass.
     - A rejection is `403 {"error": "forbidden"}`; the refresh runner is not called.
  2. Minimum interval, measured with `time.monotonic()`: under a lock, if the last accepted
     refresh started less than 30s ago return `429` with `Retry-After: max(1, ceil(remaining))`
     and `{"error": "cooldown", "retryAfterSec": n}`; otherwise record now as the last
     accepted refresh. A refresh that later fails still counts.
  3. Start a collection (below), or join the one already running, and wait for it up to
     90s. Then return the same body as `GET /api/usage` (a refresh does not apply to
     Claude Code, whose record always comes from its feed). If the run fails (the
     collector exits non-zero, cannot start, or hits its deadline), the wait times out,
     or collection is off, return `502` `{"error": "refresh failed"}`; never echo any
     output.
- **Collection schedule** (`headroom.scheduler`, run in a background thread while the app
  is up):
  - **Boundaries:** one run at every `collectIntervalSec` (600s) boundary of the server's
    local wall clock (`:00`, `:10`, …), the moment `nextCollectAt` names. The thread
    re-reads the wall clock at least every 30s, so a boundary that passed during suspend
    (or a clock change) runs once, within 30s of waking; manual refreshes are extra runs on
    top and do not shift the schedule.
  - **Catch-up on start:** at start, collect at once if no collected record exists or the
    newest collected `attemptedAt` is more than one interval old (the `claude` feed does
    not count).
  - **One run at a time:** a scheduled run that comes due while one is running is skipped
    (logged); a refresh during a run waits for that run and does not start another.
  - **A run** starts the collector as a child process,
    `<python> -P -m headroom.collector --log-to-stdout` (`sys.executable`, so the same
    environment; `-P` keeps the working directory off `sys.path`), through the platform's process runner (§2.1), with a total deadline of
    120s. At the deadline the web service sends the collector's process group `SIGTERM`
    (`Child.terminate`): the collector stops the provider CLI it is running, which is in
    its own group, and exits (§4). After a 5s grace the collector's group is killed and
    the child released. Only a collector that ignores the request past the grace could
    leave a CLI running; that CLI then ends at its own exit, or under systemd when the
    service stops (§7). The web service never runs a provider CLI or reads a credential
    itself. The child inherits
    the service's environment (`PATH`, `HEADROOM_STATE_DIR`). The collector's
    lines (§4) are relayed to the web service's stderr (including on a timed-out run,
    drained under a short deadline after `terminate`), with
    `collection started (<scheduled|catch-up|refresh>)` before them and
    `collection finished`, `collection failed (<ExceptionType>)`,
    `collection timed out; collector stopped` or
    `collection stopped: the service is stopping` after; a skipped run logs
    `scheduled collection skipped: one is already running`, and a schedule that stops on
    an unexpected error logs `collection schedule stopped (<ExceptionType>)`. Nothing else
    is logged.
  - **Shutdown:** when the app stops (Uvicorn's lifespan shutdown, for example on
    `SIGTERM` or Ctrl-C), the schedule stops, no new run starts, and a run in progress is
    ended as at its deadline (`SIGTERM`, grace, group kill); shutdown waits for it. So a
    manually started `headroom-web` leaves no collector or CLI running.
  - Runs go through one function (`scheduler.run_collector`, given the deadline), which
    `create_app(collection_runner=...)` replaces in tests, with the clock and the schedule's
    sleep (`schedule_wait`).
  - `HEADROOM_COLLECT=off` turns collection off, for previews with demo data
    ([development.md](development.md#preview-with-demo-data)): no schedule, and Refresh
    returns `502`. Default `on`.
- Static files: `/` serves `index.html`; manifest, icons, fonts, CSS and JS from the same
  static directory (`.webmanifest` served as `application/manifest+json`). Headers:
  `/api/*` `Cache-Control: no-store`; `index.html` `no-cache`; other static files
  `max-age=3600`. Every response, errors included, also carries `X-Frame-Options: DENY`,
  `Content-Security-Policy: frame-ancestors 'none'` and `X-Content-Type-Options: nosniff`.
- Never log request headers.
- The exact `Host` and `Origin` headers arriving through `tailscale serve` are verified
  during setup
  ([remote-access checklist](install.md#remote-access-over-tailscale));
  the rules above assume `tailscale serve`
  forwards the original `Host` (the `*.ts.net` name). If it arrived as `127.0.0.1:8787`,
  the Host allowlist would protect nothing and browser refreshes would get 403; the
  checklist detects this.

## 6. Page (UI)

Visual reference: the screenshot in the [README](../README.md) and the animation in
[How it works](how-it-works.md) (both in [`docs/screenshots/`](screenshots/)). This section is the specification; the page in
`src/headroom/static/` implements it.

- **Header:** gauge logo (the `icon.svg` glyph, accent colour) + "Headroom"; subtitle
  `Updated 6:45 PM · next refresh in 8 min`, where *Updated* = latest `fetchedAt` across
  providers and *next refresh* = minutes until `nextCollectAt` from the latest
  `/api/usage` response, shown as at least `1 min`. If now is later than latest
  `attemptedAt` + 2 × `collectIntervalSec` (the web service's schedule seems to have
  stalled), show
  `next refresh overdue` instead. If every `fetchedAt` is `null`: `No data yet`. While a
  refresh runs: `Updating all accounts…`. Before the first `/api/usage` response:
  `Loading…`; if that first request fails: `Couldn't load usage` (later failed polls keep
  the data and the normal subtitle). Times not from today carry the date
  (`Updated Mon, Dec 8, 6:45 PM`).
  Right side: **Left / Used** segmented toggle, **Light / Dark** toggle, **Refresh** button.
- **Toggles:** Left/Used switches every number and bar together. Theme follows
  `prefers-color-scheme` until the user toggles; both choices persist in `localStorage`.
- **Refresh:** `POST /api/refresh`; on `429` keep current data and disable the button until
  `retryAfterSec` passes; on other errors keep current data and restore the subtitle.
- **Polling:** fetch `/api/usage` on load, every 60s, and when the page becomes visible;
  re-render countdowns every 30s without fetching.
- **Layout:** no summary row; cards directly under the header; **2×2 grid** on desktop and
  tablet (≥ 720px wide), one column below; max content width 1160px.
- **Card, in order:**
  1. Header: the product's icon (§1 table), title, and on the right in small muted text
     Codex's banked resets as `2 resets · exp Dec 9` (`1 reset` singular; omitted when
     `null`). Each icon is the vendor's own mark in its brand colours, a 24px SVG served
     same-origin from `static/icons/`, centred on a 38px rounded tile with a light backing
     in both themes (so the black OpenAI mark stays legible in dark mode). Icons are
     decorative (`alt=""` inside an `aria-hidden` tile); the title names the product. Both
     Antigravity cards use the Antigravity mark. Sources, retrieval dates and the
     trademark note: `static/icons/SOURCES.md`.
  2. 5-hour window: label; large number (~44px Space Grotesk) + `left`/`used` in small
     muted text; countdown on the right (`in 1h 12m`, `in 2d 4h`, `in 12m`); 8px bar;
     `Resets Today, 8:02 PM` / `Tomorrow, …` / `Mon, Dec 8, …` in muted text. For a
     record without a 5-hour window, see *No 5-hour limit* under States.
  3. Weekly limit: inset shaded panel; label + ~20px number on one line; 4px bar; reset
     date and countdown on one line in muted text.
- **Numbers:** whole percentages. `left = Math.round(100 - usedPct)`, `used = 100 - left`,
  so Left and Used always sum to 100. The displayed value, the bar width and the colour all
  use these rounded numbers, so the colour always agrees with the number shown.
- **Attention colour** for the large numbers and bars only, by **% left** even in Used mode:
  over 40% left neutral (theme text), 15–40% amber, under 15% red. No status words or
  pills. Centred footer key: `Over 40% left · 15–40% left · Under 15% left`.
- **Durations** (countdowns and ages) use the format `2d 4h`, `1h 12m`, `12m`.
- **States:**
  - `ok: false` with data: keep numbers, dim the card slightly (e.g. opacity 0.6), and show
    `Couldn't update · last data 2h ago` (duration since `fetchedAt`) in small muted text on its own line directly under the card's title row.
    That line's `title` attribute (tooltip) is the record's fixed error message, e.g.
    `command failed`; nothing else from the record is shown as text.
  - `ok: false` with `"no recent session"` (Claude Code between sessions, §4.3): numbers
    kept, card **not** dimmed, and the same line reads `Last session 2h ago` (duration
    since `fetchedAt`; tooltip `no recent session`).
  - `ok: false` with no data (`fetchedAt: null`): dimmed card, the same line reading
    `No data yet` (tooltip: the fixed error), value slots show `—`, empty bars, no reset
    lines.
  - Window `resetsAt` in the past: value slot shows `—` (no `left`/`used` word), countdown
    hidden, empty muted bar, and the reset line reads `Reset 8:02 PM · awaiting update`
    (for the weekly panel, that text replaces its date/countdown line; a reset before today
    carries the date, `Reset Mon, Dec 8, 8:02 PM · awaiting update`).
  - Window `resetsAt: null`: show the percentage as reported (for the unused Antigravity
    pool that is `100% left` / `0% used`) with the label `No active window` in place of the
    countdown and no `Resets …` line.
  - Record with data (`fetchedAt` not `null`) and `fiveHour: null` (a plan with only a
    weekly limit, §3, §4.1): the 5-hour value slot reads `No 5-hour limit` in muted text
    (~15px Inter, at the number's line height so the card keeps its height), with no
    `left`/`used` word, an empty muted bar, no countdown and no `Resets …` line. The
    weekly panel, banked resets and attention colours render as usual. This applies to any
    provider, and also to an `ok: false` record whose kept data has no 5-hour window. A
    record with no data (`fetchedAt: null`) still shows `—`.
- **Palette** (dark / light): bg `#0D0E10`/`#F3F3F1`; card `#15171B`/`#FFFFFF`; inset
  `#1D2025`/`#F5F5F2`; border `#272A31`/`#E4E4DF`; text `#ECEDEF`/`#16171A`; muted
  `#9BA0A9`/`#5C616A`; amber `#F5B841`/`#C26A05`; red `#FF6A4D`/`#C42B2B`; accent (logo
  only) `#7DB0FF`/`#2459D6`; bar tracks (`#272A31`,`#33373F` /
  `#ECECE8`,`#E2E2DD`).
- **Type:** Inter (body) and Space Grotesk (numbers, title), self-hosted from
  `static/fonts/` (variable Latin subsets, OFL; keep `OFL.txt` beside them). No
  third-party requests. Tabular figures. Tap targets ≥ 44px.
- **PWA:** `manifest.webmanifest` (`name`/`short_name` Headroom, `start_url` `/`,
  `display: standalone`, `theme_color` and `background_color` `#0D0E10`). Icons: the
  gauge glyph of `icon.svg` in `#7DB0FF` on `#0D0E10`, committed as PNG — 192 and 512
  (`purpose: any`), 512 maskable with the glyph inside the central 60%, and a 180px
  `apple-touch-icon` — plus the source `icon.svg`. Produce the PNGs without adding a
  dependency (for example headless `google-chrome --screenshot` of the SVG). No service
  worker. `/api/usage` is never cached.
- Times are shown in the browser's local time zone and formatted with its locale.
- **Preview:** `scripts/demo-state.py <dir>` writes an invented Claude Code feed and three
  invented records covering the states above (stale with a reset window; healthy with
  no 5-hour limit, an amber weekly value and banked resets; no data; an unused window
  beside an expired one); serve them with `HEADROOM_STATE_DIR=<dir> headroom-web`.
  `--scenario snapshot` writes a healthy all-OK mix instead, used by
  `scripts/readme-media.mjs` for the README's screenshot and the GIF in
  [how-it-works.md](how-it-works.md).

## 7. Deployment

One `systemd --user` unit, installed from a checkout of `main`: the Linux implementation of
the start-at-login seam (§2.1). The collection schedule is built into the web service
(§5), so systemd only starts it at login and restarts it on failure. The template is
`systemd/headroom.service` with an `@CHECKOUT@` placeholder.

- `headroom.service`: runs the checkout's `.venv/bin/headroom-web` with
  `WorkingDirectory` set to the checkout; `Restart=on-failure` (`RestartSec=5`);
  `WantedBy=default.target`; `Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin`
  so the collector child finds `codex` and `agy`;
  `EnvironmentFile=-%h/.config/headroom/env` for `HEADROOM_ALLOWED_HOSTS`, `HEADROOM_PORT`
  and `HEADROOM_STATE_DIR`, which the collector child inherits. No secrets in the unit.
  Hardening: `NoNewPrivileges=yes` and `UMask=0077` (files the service and its children
  create are owner-only).
  Stopping or restarting the unit ends a collection in progress: the web service stops
  the run itself at shutdown (§5), and systemd's default `KillMode=control-group` (not
  overridden) also signals and then kills every process in the unit's control group,
  including the CLIs' separate process groups, as a backstop.
- `scripts/install-units.sh` fills in the checkout path (refusing paths with characters
  that would need escaping in a unit file). If the units of earlier versions
  (`headroom-collect.timer`, `headroom-collect.service`, `headroom-web.service`) are in
  `${XDG_CONFIG_HOME:-~/.config}/systemd/user/`, it first disables the timer and the old
  web service, stops all three and removes their unit files. Then it writes
  `headroom.service` there, runs `daemon-reload`, `enable` and `restart` (so a re-run
  after an update serves the new code). It is idempotent. `--dry-run` prints the rendered
  unit and the plan, including any migration steps, and changes nothing. At the end it
  prints the Claude Code `statusLine` snippet (§4.3); it never edits Claude Code's
  settings.
- `headroom-collect` stays a command for manual runs and troubleshooting.
- The unit survives reboot only with `loginctl enable-linger`. Tailscale: `tailscale serve --bg
  http://127.0.0.1:8787`, never `funnel`. Setup steps live in
  [install.md](install.md#remote-access-over-tailscale).

## 8. Verification expected of the finished system

- Automated: parser tests from redacted fixtures for each provider (both Antigravity pools,
  unused-pool buckets (epoch `reset_time` or none), Codex banked resets, a Codex plan with
  only a weekly limit), store atomicity/last-good behaviour, collector
  isolation and exit code, refresh cooldown, host check, cross-site `Origin`/`Sec-Fetch-Site`
  rejection.
- Live (on a real install): all four cards match each tool's own `/usage` or `/quota`
  (Claude Code during an interactive session); after a reboot, Codex succeeds before desktop
  login and Antigravity is stale;
  after a reboot, `ps` by name shows whether a collector run started a Codex daemon and that
  no `codex app-server` child is left orphaned; phone reaches the tailnet HTTPS URL, Refresh
  works from it, and it installs to the home screen.

## 9. Alternatives considered

- **Collecting inside the web process** — rejected: every collection runs the collector
  as a child process, so failures stay isolated, credentials never touch the web process,
  and runs are debuggable by hand (`headroom-collect`). The schedule itself moved from a
  systemd timer into the web service so that a port to another OS needs only a
  start-at-login mechanism.
- **Claude Code's own sign-in and usage endpoint** — the original Claude method, replaced
  by the status-line feed because of Claude Code's terms on
  credential use and automated access. Accepted cost: the card updates only while an
  interactive session runs, so usage elsewhere shows up at the next session.
- **Prompting the agents to report their limits** — rejected: spends the quota being
  measured, slow, nondeterministic, needs unattended permissions.
- **`agy -p /quota`** — replaced by `agy usage --json` (same data, no prompt mode).
- **Service worker / offline cache** — not needed; would risk serving stale usage.

## 10. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Codex app-server protocol changes after an auto-update | Required fields validated; failure is `unexpected response`, last good data kept; redacted fixture tests; troubleshooting in troubleshooting.md |
| No interactive Claude Code session for a while | The card shows its last numbers with `Last session 2h ago` (tooltip `no recent session`), undimmed; the next session updates it (accepted) |
| Claude Code changes the status-line JSON | Windows validated; invalid input leaves the feed unchanged, so the card ages into `no recent session`; status-line docs linked in §4.3 |
| Keyring locked after reboot breaks Antigravity | Accepted; stale card is the reminder |
| A provider CLI hangs | Per-adapter total deadline and process-group kill; at 120s the web service stops the collector run (`SIGTERM`, which ends the current CLI, then a group kill) |
| The web service's schedule stalls | The page shows `next refresh overdue` (§6); the service log names the failure; restart `headroom.service` |
| `*.ts.net` name appears in public certificate-transparency logs; shared tailnet | privacy.md and install.md note it; ACLs if the tailnet is shared; never `funnel` |
| `tailscale serve` rewrites `Host` | Detected by the remote-access checklist (install.md) before relying on phone Refresh |
