# How Headroom works

This page explains what Headroom shows and where its numbers come from. It is for users
who want to understand their dashboard; the full specification is [design.md](design.md).

Claude Code, Codex and Antigravity each limit how much you can use them, usually in a
5-hour window and in a week, and each reports this in a different place. Headroom gathers those limits
on one page, with a countdown to each reset, so you can see which tool has room before you
start a task. It runs on your own computer and you open it in a browser. It has no
accounts, database, cloud service or telemetry.

## What each card shows

| Card | Limits shown | What the machine needs |
|---|---|---|
| Claude Code | 5-hour window, weekly limit | Claude Code with a Claude Pro, Max or Ultra subscription, and Headroom's [status-line command](install.md#claude-code-status-line) in its settings |
| Codex | 5-hour window (if the plan has one), weekly limit, banked resets | The `codex` CLI, signed in |
| Antigravity · Gemini | 5-hour window and weekly limit of the Gemini pool | Antigravity's `agy` CLI, version 1.5.22 or later, signed in |
| Antigravity · Claude / GPT | 5-hour window and weekly limit of the Claude / GPT pool | (the same `agy` check) |

The numbers belong to whichever account each tool is signed in to, exactly as that tool's
service reports them. For Claude Code they match its `/usage` command. Headroom doesn't
look at or name your plan.

**Banked resets** are the rate-limit reset credits Codex reports for the account, each
with an expiry date. The Codex card shows how many you have and when the next one expires.

Each card shows:

- the percentage **left**, or **used** (one toggle switches every card), with a bar and
  the time until the next reset;
- the number and bar turn amber at 40% left or less, and red under 15%;
- *Couldn't update · last data 2h ago* if a check fails: the card dims but keeps its last
  good numbers (hover for the reason);
- *awaiting update* when a reset time has passed but no new data has arrived yet;
- *No active window* for an Antigravity pool you haven't used recently;
- *No 5-hour limit* when the plan reports only a weekly limit, as some Codex plans do.

All four cards are always shown. A tool that isn't installed or signed in gets a dimmed
card that says *No data yet*; hover over it for the reason, such as `command not found`.
The other cards work normally.

**The Claude Code card follows your sessions.** It is up to date while an interactive
Claude Code session is running. When no session has reported for 20 minutes, the card
keeps the last numbers and shows their age (*Last session 2h ago*) until your next
session; it doesn't dim, because nothing failed. Headless `claude -p` runs don't update
it, and usage from other Claude apps that share your limits shows up at your next session.
A window whose reset time has passed shows as reset. Refresh doesn't affect this card.

The page has light and dark themes (it follows your system until you pick one) and a
**Refresh** button that checks Codex and Antigravity straight away. You can add it to a
phone's home screen, where it opens full-screen like an app.

![Animation: switching between percent left and percent used, switching to the light theme, and refreshing, during which the subtitle reads Updating all accounts… (invented demo data)](screenshots/demo.gif)

All images use invented demo data from `scripts/demo-state.py`.

## Architecture

Headroom is one `systemd --user` service, which starts when you log in, plus a command
that Claude Code runs:

- **The web service** (`headroom-web`, run by `headroom.service`) serves the page and the
  numbers, and keeps the schedule. It listens on `127.0.0.1` only, so only that machine
  can open it, unless you
  [publish it over Tailscale](install.md#remote-access-over-tailscale). The page re-reads
  the numbers every minute.
- **The collector** (`headroom-collect`) asks Codex and Antigravity for their current
  usage and writes one small JSON file per card. The web service starts it as a separate
  process at every 10-minute mark of the clock, at startup when its data is stale, and
  when you press Refresh (or Refresh waits for the run already in progress). One run
  happens at a time, and a run that takes over two minutes is stopped. Only the collector
  runs the provider CLIs; the web service never does, and never reads credentials.
- **The status-line command** (`headroom-statusline`) runs inside Claude Code whenever
  Claude Code updates its status line. It saves the 5-hour and weekly numbers, and nothing
  else, to one small file, and prints a short status for Claude Code's status bar. You add
  it to Claude Code's settings yourself.

```mermaid
flowchart TB
    anthropic["Claude service"]
    codexsvc["Codex service"]
    agysvc["Antigravity service"]

    subgraph machine["Your Linux machine, your user account"]
        claudecode["<b>Claude Code</b><br/>interactive session"]
        codexcli["codex app-server"]
        agycli["agy usage --json"]
        statusline["<b>Status-line command</b><br/>headroom-statusline"]
        collector["<b>Collector</b><br/>headroom-collect<br/><i>every 10 min<br/>and on Refresh</i>"]
        state[("<b>Usage files</b><br/>~/.local/state/headroom")]
        web["<b>Web service</b><br/>headroom-web<br/>127.0.0.1:8787"]
    end

    browser["Browser<br/>(this machine)"]
    phone["Phone or laptop<br/>(optional, via Tailscale)"]

    anthropic --> claudecode
    codexsvc --> codexcli
    agysvc --> agycli
    claudecode --> statusline
    codexcli --> collector
    agycli --> collector
    statusline --> state
    collector --> state
    state --> web
    web --> browser
    web -.-> phone
```

To keep the service running while you are logged out, and what that means for Antigravity
after a reboot, see
[Keep it running while logged out](install.md#keep-it-running-while-logged-out).

## How each tool is read

- **Claude Code** runs Headroom's status-line command with the account's 5-hour and weekly
  usage, through its documented [status line](https://code.claude.com/docs/en/statusline)
  feature (Claude Pro, Max and Ultra plans only). The web service reads the saved numbers
  on every request. Headroom reads no Claude credential and contacts no Claude service.
- **Codex:** the collector starts `codex app-server`, asks it for the account's rate
  limits and banked resets over its JSON-RPC interface, then stops it.
- **Antigravity:** the collector runs `agy usage --json` once (no prompt, no model call)
  and reads two pools from it: Gemini, and Claude / GPT.

Each check has its own time limit. When one fails, its card keeps the last good numbers
and shows *Couldn't update* (or *No data yet* if it never had data), with a fixed error
message as the tooltip. The error messages are explained in
[Troubleshooting](troubleshooting.md#card-errors-by-provider); time limits and field-level
details are in [design.md §4](design.md#4-collector). What Headroom reads, stores and
sends is in [Privacy and security](privacy.md).
