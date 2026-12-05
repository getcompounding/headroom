# Installing Headroom

This guide is for anyone installing Headroom on their own Linux machine. It covers the
full install, connecting Claude Code, configuration, updates and removal, and optional
phone access over Tailscale. For the short version, see the
[Quickstart](../README.md#quickstart). If you are an AI agent installing Headroom for
someone, follow [agent-setup.md](agent-setup.md) instead.

Headroom runs under your own user account on the machine where your AI tools are installed
and signed in. It needs no account, database, build step or cloud service.

## Prerequisites

- Linux with a `systemd --user` session (developed on Ubuntu).
- `git` and [`uv`](https://docs.astral.sh/uv/) (uv installs Python 3.12 if you need it).
  Some checks in this guide also use `curl` and `python3`.
- The AI tools you want to see, installed and signed in as the same Linux user:
  - **Claude Code**, with a Claude Pro, Max or Ultra subscription. Claude Code shares its
    usage limits only on those plans; its
    [status-line documentation](https://code.claude.com/docs/en/statusline) does not list
    Team or Enterprise. Headroom reads none of Claude Code's files; you connect it through
    the [status line](#claude-code-status-line).
  - **Codex**: the `codex` CLI.
  - **Antigravity**: its `agy` CLI, version 1.5.22 or later. It keeps its sign-in in the
    desktop keyring.

  A tool that is missing or signed out only affects its own card.

The service looks for `codex` and `agy` in `~/.local/bin`, `/usr/local/bin`, `/usr/bin`
and `/bin`. If yours live elsewhere, see the symlink fix under
[`command not found`](troubleshooting.md#card-errors-by-provider).

## Install

1. **Clone** to a permanent place. The service runs from this checkout, so leave it where
   it is (if you must move it, see [Moving the checkout](#moving-the-checkout)). The path
   may contain only letters, digits and `._/+,@-`. `~/src/headroom` is just an example:

   ```sh
   git clone https://github.com/getcompounding/headroom.git ~/src/headroom
   cd ~/src/headroom
   ```

2. **Install the dependencies** into the checkout's `.venv`:

   ```sh
   uv sync --locked
   ```

3. **Install and start the service:**

   ```sh
   scripts/install-units.sh --dry-run   # optional: show what it would do, change nothing
   scripts/install-units.sh
   ```

   The script needs no `sudo` and is safe to run again. It writes `headroom.service`, with
   your checkout's path filled in, to `${XDG_CONFIG_HOME:-~/.config}/systemd/user/`, then
   enables and restarts it. If it finds the three units of an earlier version
   (`headroom-collect.timer`, `headroom-collect.service`, `headroom-web.service`), it
   disables, stops and removes them first. At the end it prints a `statusLine` snippet for
   step 5.

4. **Open <http://127.0.0.1:8787>.** When the service starts without recent data, it
   checks Codex and Antigravity straight away, which takes up to a minute; until then
   their cards say *No data yet*. After that it checks at every 10-minute mark of the
   clock (`:00`, `:10`, …). To check from a shell:

   ```sh
   systemctl --user status headroom.service --no-pager
   journalctl --user -u headroom.service -n 20 --no-pager -o cat   # e.g. "codex ok"
   curl -sS http://127.0.0.1:8787/api/usage | python3 -m json.tool
   ```

5. **Connect Claude Code** by adding the printed snippet to its settings, as described in
   [Claude Code status line](#claude-code-status-line).

6. **Optional:** [keep it running](#keep-it-running-while-logged-out) while you are logged
   out, and set up [phone access over Tailscale](#remote-access-over-tailscale).

If a card is dimmed or says *Couldn't update*, hover over it for the reason and see
[Troubleshooting](troubleshooting.md). To try the page with invented data first, see
[Preview with demo data](development.md#preview-with-demo-data). How the parts fit
together is in [How it works](how-it-works.md#architecture).

## Claude Code status line

Claude Code can run a command of your choice to draw its status bar, and it passes that
command your account's 5-hour and weekly usage
([Claude Code docs](https://code.claude.com/docs/en/statusline)). Headroom's
`headroom-statusline` is such a command. It saves the two percentages and their reset
times for the Claude Code card, ignores everything else in its input, and prints a short
status such as `5h 78% · wk 12% left`. Add `--used` after the command to show percentages
used instead.

**Headroom never edits Claude Code's settings; you add the entry yourself.** In
`~/.claude/settings.json`, add this to the top-level object, using your checkout's
absolute path (the install script prints it filled in):

```json
"statusLine": {
  "type": "command",
  "command": "/path/to/headroom/.venv/bin/headroom-statusline"
}
```

To check it, start a new interactive Claude Code session and send one message. The status
bar shows the usage line, and within a minute the Claude Code card shows the same numbers
as Claude Code's `/usage`. Until that first reply, the card says *No data yet*.

**If you already have a status line**, use a small wrapper script that passes the same
input to both commands and shows your existing status. Save it as, for example,
`~/.claude/statusline-combined.sh`, make it executable (`chmod +x`), and use its path as
the `command`:

```sh
#!/bin/sh
input=$(cat)
printf '%s' "$input" | /path/to/headroom/.venv/bin/headroom-statusline >/dev/null
printf '%s' "$input" | /path/to/your/existing-statusline-command
```

**If you set `HEADROOM_STATE_DIR`** in the env file ([Configuration](#configuration)), set
it in the command (or the wrapper) too, because Claude Code doesn't read Headroom's env
file:

```json
"command": "HEADROOM_STATE_DIR=/your/state/dir /path/to/headroom/.venv/bin/headroom-statusline"
```

The card changes only while you use Claude Code interactively; the Refresh button and the
10-minute checks don't touch it. [How it works](how-it-works.md#what-each-card-shows)
explains what it shows between sessions.

## Configuration

The service reads optional settings from `~/.config/headroom/env`: one `NAME=value` per
line, without `export`. Nothing in it is secret.

| Variable | Default | Meaning |
|---|---|---|
| `HEADROOM_ALLOWED_HOSTS` | (none) | Extra host names the web service answers to, comma-separated, such as the machine's `*.ts.net` name. `localhost` and `127.0.0.1` are always allowed. |
| `HEADROOM_PORT` | `8787` | Web service port. It always listens on `127.0.0.1`. If you change it, change the `tailscale serve` target too. |
| `HEADROOM_STATE_DIR` | `$XDG_STATE_HOME/headroom`, else `~/.local/state/headroom` | Where Headroom keeps its four data files. Also set it in the [`statusLine` command](#claude-code-status-line). |

After editing the file, run `systemctl --user restart headroom.service`.

## Update

```sh
git pull --ff-only
uv sync --locked
scripts/install-units.sh
```

The script also replaces the three units of an earlier version with `headroom.service`.

If your previous version read Claude Code's sign-in directly, add the
[status line](#claude-code-status-line); until you do, the Claude Code card says *No data
yet*. You can delete the old `claude.json` from the state directory.

## Uninstall

```sh
systemctl --user disable --now headroom.service
rm -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/headroom.service"
systemctl --user daemon-reload
```

Then remove the `statusLine` entry (or the Headroom line of your wrapper) from
`~/.claude/settings.json`; otherwise Claude Code's status bar goes blank once the checkout
is gone. If you like, also remove the data (your state directory, by default
`~/.local/state/headroom`), the settings (`rm -rf ~/.config/headroom`), the Tailscale
route (`sudo tailscale serve --https=443 off`) and the checkout.

## Moving the checkout

The service and the `.venv` both record the checkout's path. After moving it, rebuild the
environment and reinstall from the new place:

```sh
cd /path/to/new/checkout
rm -rf .venv
uv sync --locked
scripts/install-units.sh
```

Then update the path in Claude Code's `statusLine` command (or your wrapper) to the one
the script prints.

## Keep it running while logged out

`systemd --user` services stop when your last session ends. To keep Headroom running while
you are logged out, and to start it after a reboot before anyone logs in, enable
lingering:

```sh
sudo loginctl enable-linger "$USER"
```

After a reboot, both Antigravity cards still say *Couldn't update* until you log in to the
desktop: `agy` keeps its sign-in in the desktop keyring, which stays locked until then.
The first check after you log in recovers.

## Remote access over Tailscale

Headroom is reachable only from its own machine unless you set this up. The tested way to
reach it from a phone is [Tailscale](https://tailscale.com/): `tailscale serve` publishes
it over HTTPS on your private tailnet, and you add it to the phone's home screen. Steps
that need `sudo` or the Tailscale admin console are for the machine's owner, not an agent.

**Never use `tailscale funnel`**: it would put Headroom on the public internet, and
Headroom has no login of its own. Read the
[security notes](privacy.md#shared-machines-and-networks) before you start.

1. **Install Tailscale** from its apt repository (Ubuntu):

   ```sh
   codename="$(. /etc/os-release && echo "$VERSION_CODENAME")"
   curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/$codename.noarmor.gpg" \
     | sudo tee /usr/share/keyrings/tailscale-archive-keyring.gpg >/dev/null
   curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/$codename.tailscale-keyring.list" \
     | sudo tee /etc/apt/sources.list.d/tailscale.list
   sudo apt-get update && sudo apt-get install -y tailscale
   ```

2. **Join the tailnet:** run `sudo tailscale up` and follow the login link. Install the
   Tailscale app on the phone and sign in to the same tailnet.

3. **Turn on MagicDNS and HTTPS certificates** on the DNS page of the Tailscale admin
   console.

4. **Enable lingering** so the service runs without a desktop login
   ([details](#keep-it-running-while-logged-out)):

   ```sh
   sudo loginctl enable-linger "$USER"
   ```

5. **Publish the web service on the tailnet.** It is served over HTTPS on the machine's
   `*.ts.net` name, and the setting survives reboots:

   ```sh
   sudo tailscale serve --bg http://127.0.0.1:8787
   ```

   You can drop the `sudo` once you have made yourself the Tailscale operator with
   `sudo tailscale set --operator="$USER"`.

6. **Allow the `*.ts.net` name.** Look it up and add it to the env file. `HEADROOM_HOST`
   is just a shell variable for this step and the next; set it again in a new shell.

   ```sh
   HEADROOM_HOST="$(tailscale status --json | python3 -c 'import json, sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
   echo "$HEADROOM_HOST"   # <name>.ts.net
   mkdir -p ~/.config/headroom
   echo "HEADROOM_ALLOWED_HOSTS=$HEADROOM_HOST" >> ~/.config/headroom/env
   systemctl --user restart headroom.service
   ```

   If the env file already sets `HEADROOM_ALLOWED_HOSTS`, add the name to that line
   (comma-separated) instead of adding a second line.

7. **Check the forwarded headers.** Headroom relies on `tailscale serve` passing on the
   original `Host` header (`<name>.ts.net`). First:

   ```sh
   curl -sS -o /dev/null -w '%{http_code}\n' "https://$HEADROOM_HOST/api/usage"
   ```

   This must print `200`. A `400` means the name is missing from `HEADROOM_ALLOWED_HOSTS`
   (step 6). A rewritten `Host` header doesn't show up here, so also run:

   ```sh
   curl -sS -X POST -H "Origin: https://$HEADROOM_HOST" "https://$HEADROOM_HOST/api/refresh"
   ```

   Within about a minute this must print the same JSON as `/api/usage`. Other replies:
   - `{"error":"cooldown",…}`: a refresh ran less than 30 seconds ago; wait and try again.
   - `{"error":"forbidden"}` (`403`): the `Host` header arrives rewritten. Open an issue,
     and **do not loosen the check**.
   - `{"error":"refresh failed"}`: not a header problem; the check itself failed or timed
     out. See `journalctl --user -u headroom.service`.

8. **Refresh from the phone:** open `https://<name>.ts.net/` and tap **Refresh**. The
   subtitle reads *Updating all accounts…*, then shows a new *Updated* time.

9. **Add it to the home screen:** in Safari, Share → *Add to Home Screen* (iOS); in
   Chrome, ⋮ → *Add to Home screen* or *Install app* (Android). It opens full-screen with
   the gauge icon.

10. **Reboot test.** Reboot and **don't log in to the desktop**. After the next 10-minute
    mark, open Headroom on the phone:
    - the Codex card is fresh (no *Couldn't update*);
    - both Antigravity cards say *Couldn't update*, because the keyring is still locked.
      This clears after you log in and the next check runs.

    The Claude Code card changes only during interactive Claude Code sessions, so it isn't
    part of this test.

    Then check that Headroom left no Codex processes behind. Run this between checks (not
    at a 10-minute mark, nor in the service's first minute) and before you start Codex
    yourself, for example over SSH:

    ```sh
    ps -C codex -o pid,ppid,pgid,lstart,comm
    ```

    Only the header line is the good result. If processes are listed with a start time
    matching a check, Headroom started them: report it in an issue, pasting only this `ps`
    output and never the processes' full command lines.
