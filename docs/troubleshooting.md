# Troubleshooting

This page helps you fix a card that shows an error or a service that isn't updating.
Installation and configuration are in [install.md](install.md).

A card that can't be updated dims. If it has data from earlier, it keeps those numbers and
says *Couldn't update*; if not, it says *No data yet*. Either way, hover over it for the
reason: a fixed message such as `command failed`. The other cards are unaffected.

## Logs and running a check by hand

The service's log has one line per tool for every check, such as `codex ok` or
`antigravity-gemini command failed`. The lines sit between `collection started (…)` and
`collection finished`, `collection failed (…)` or
`collection timed out; collector stopped`. Claude Code isn't in the log, because its card
comes from the status line.

```sh
journalctl --user -u headroom.service -n 50 --no-pager -o cat   # checks and web service
systemctl --user status headroom.service --no-pager             # running, and since when
```

The log never contains tokens or raw provider output. When you report a problem, the log
line and the tool's version are enough; never paste provider CLI output or credential
files into an issue.

To run a check by hand, run the collector from the checkout. It prints the same lines and
updates the data files:

```sh
uv run headroom-collect
```

This uses your shell's environment, not the env file. If the env file sets
`HEADROOM_STATE_DIR`, run `(set -a; . ~/.config/headroom/env; uv run headroom-collect)`
instead, or press Refresh and read the log.

## Card errors by provider

### Claude Code

The Claude Code card comes from Claude Code's
[status line](install.md#claude-code-status-line), not from the checks.

- ***Last session 2h ago*** (tooltip `no recent session`): no interactive session has
  reported for 20 minutes, so the card shows the last numbers and their age. This is
  normal between sessions; your next interactive session updates it. Headless `claude -p`
  runs don't count.
- ***No data yet*** (`no data yet`), even while you use Claude Code:
  - The `statusLine` entry is missing from `~/.claude/settings.json`, or points to the
    wrong path. Check that `/path/to/headroom/.venv/bin/headroom-statusline` exists. If
    Claude Code's status bar shows `headroom: no data`, the command runs but hasn't
    received any usage limits yet.
  - Claude Code shares usage limits only on Claude Pro, Max and Ultra plans, and only
    after the session's first reply.
  - You set `HEADROOM_STATE_DIR` in the env file but not in the `statusLine` command.
  - You use a wrapper script that doesn't pass its input to `headroom-statusline`.

  `claude --debug` logs the status-line command's errors.
- `unexpected response`: the file `claude-statusline.json` in the state directory is
  damaged or unreadable. Delete it; the next status-line update writes a new one.

### Antigravity (both cards)

- `command failed` or `timed out` after a reboot: the desktop keyring stays locked until
  you log in to the desktop. Log in; the next check recovers. If it persists, sign in to
  Antigravity again.
- `command not found`: `agy` isn't in `~/.local/bin`, `/usr/local/bin`, `/usr/bin` or
  `/bin`. The simplest fix is a symlink, made from a shell where `agy` works:

  ```sh
  mkdir -p ~/.local/bin && ln -sf "$(command -v agy)" ~/.local/bin/agy
  ```

  Alternatively, set `PATH=` in the env file. It **replaces** the service's whole `PATH`,
  and systemd doesn't expand `$PATH`, `~` or `%h` there, so list every directory in full:
  your `~/.local/bin`, `/usr/local/bin:/usr/bin:/bin`, and the directories holding `codex`
  and `agy`.
- `command failed` or `unexpected response` that persists: `agy` may be older than 1.5.22,
  or its output format has changed. Open an issue with the `agy` version and the log line.

### Codex

- `unexpected response`, typically after Codex updated itself: its app-server protocol
  changed. Open an issue with the Codex version and the log line. A signed-out Codex can
  also show as `unexpected response`, so sign in to rule that out.
- `command not found`: `codex` isn't in one of the directories above; symlink it into
  `~/.local/bin` as for `agy`.
- `timed out`: the app-server didn't answer within 20 seconds. `command failed`: it
  couldn't start or exited before answering. Try again, then check the Codex version.

## Other problems

- **Every card says *No data yet*:** the first check hasn't finished, or the collector
  can't write its state directory. Hover over a card for the reason and check the log.
  (The Claude Code card also needs the status line; see above.)
- **Refresh doesn't update the cards:** check the log. Refresh never changes the Claude
  Code card, which follows Claude Code's status line.
- ***next refresh overdue*** in the page's subtitle: no check has been attempted for 20
  minutes, so the schedule has stalled. Check the log and restart the service:
  `systemctl --user restart headroom.service`.
- **The service stops when you log out**, or nothing updates after a reboot until you log
  in: enable lingering; see
  [Keep it running while logged out](install.md#keep-it-running-while-logged-out).
- **`400`, `403` or `refresh failed` through Tailscale:** see step 7 of
  [Remote access over Tailscale](install.md#remote-access-over-tailscale).
