# Privacy and security

This page says what Headroom reads, stores, sends and exposes, for anyone deciding whether
to run it. Headroom runs on your own machine. It has no accounts, database or cloud
service, and no telemetry.

## What Headroom reads

Headroom reads no credentials. For Codex and Antigravity, the collector runs their own
CLIs, which use their own sign-in. Only the collector runs them; the web service never
does.

For Claude Code, you add Headroom's status-line command to Claude Code's settings
yourself; Headroom never edits them. Claude Code then runs the command with a description
of the session on its input, including session ids, file paths and the transcript path.
The command keeps only the 5-hour and weekly percentages and their reset times, and writes
nothing else.

## What it stores

Four small JSON files in the state directory (by default `~/.local/state/headroom`; the
directory is mode `0700`, the files `0600`). They hold:

- percentages used and reset times;
- when each tool was last checked, and last checked successfully (for Claude Code, when it
  last reported);
- Codex's banked-reset count and next expiry;
- a fixed error message such as `command failed`.

Tokens, account ids, emails and raw provider output are never stored or logged. The
service's journal gets one line per tool per check (such as `codex ok`), a line when each
check starts and ends, and Uvicorn's startup and shutdown lines and an access line (client
address, method, path and status) for each request.

## What it sends

Headroom itself contacts no AI service. The Codex and Antigravity CLIs talk to their own
services as they normally do, and Claude Code passes on numbers it already has, so it
makes no extra request for Headroom. The page loads nothing from third parties: fonts and
icons are served locally.

## What listens

Only the web service, on `127.0.0.1:8787`. It answers requests addressed to `localhost` or
`127.0.0.1`, plus any host names you add (such as a Tailscale name). Headroom has **no
login of its own**: anyone who can reach the page can see the cards and press Refresh.

Refresh runs the same Codex and Antigravity check as the 10-minute schedule, under your
account. It is limited to one every 30 seconds, and requests from other websites are
refused.

## Shared machines and networks

- On a machine shared with other people, other local users can also reach
  `127.0.0.1:8787`.
- Keep Headroom on the machine or on a private network you control. **Never use
  `tailscale funnel`**, which would put it on the public internet.
- If you share your tailnet with other people, restrict access to this machine with
  Tailscale ACLs.
- The machine's `*.ts.net` name gets a public HTTPS certificate, so it appears in public
  certificate-transparency logs. Pick a machine name you don't mind being public.

Setup steps are in
[Remote access over Tailscale](install.md#remote-access-over-tailscale).

## Notices

- **Data sources.** The Claude Code card uses Claude Code's documented
  [status line](https://code.claude.com/docs/en/statusline) feature. The Codex and
  Antigravity cards use their CLIs (`codex app-server`, `agy usage --json`), whose output
  may change without notice; the card then shows *Couldn't update*.
- **Trademarks.** The provider logos are trademarks of their owners, used only to identify
  each product on its card. Sources and changes:
  [src/headroom/static/icons/SOURCES.md](../src/headroom/static/icons/SOURCES.md).
- **No affiliation.** Headroom is an independent project, not affiliated with or endorsed
  by Anthropic, OpenAI or Google.
