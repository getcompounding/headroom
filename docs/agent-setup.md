# Setting up Headroom as an AI agent

This is a step-by-step procedure for an AI coding agent asked to install Headroom on
someone's machine. People installing it themselves should follow [install.md](install.md).

Work in the user's own account, not as root, and follow the steps in order. If any check
fails, stop and report to the human.

**Hard rules**

- Never print, log or paste tokens, credential files or raw provider output (CLI
  stdout/stderr, HTTP bodies). The checks below print only yes/no lines; keep it that way.
  Don't `cat` credential files, and always redirect the output of provider commands.
- Never run `tailscale funnel`: it would put Headroom on the public internet.
- The web service binds `127.0.0.1` only. Don't change that, put another proxy in front of
  it, or open firewall ports. Phone access goes through `tailscale serve` only.
- Don't run `sudo` or change the Tailscale admin console; those steps belong to the human
  (step 7).
- Don't read Claude Code's credentials. Edit `~/.claude/settings.json` only with the
  human's explicit consent to that edit (step 6), and never to work around a problem.

**1. Check the platform and tools.** Expect `running` or `degraded`, then `yes` for each
tool:

```sh
systemctl --user is-system-running   # running or degraded is fine; anything else: stop
for t in git uv curl python3; do command -v "$t" >/dev/null && echo "$t: yes" || echo "$t: missing"; done
```

If `uv` is missing, ask the human before installing it (<https://docs.astral.sh/uv/>).

**2. Check the AI tools.** These lines say only whether each tool is found and signed in.
A missing or signed-out tool isn't fatal (its card is dimmed and says *No data yet*), but
tell the human which ones before you continue.

```sh
for bin in codex agy; do
  found=no
  for dir in "$HOME/.local/bin" /usr/local/bin /usr/bin /bin; do
    [ -x "$dir/$bin" ] && found=yes && break
  done
  echo "$bin: found by the collector: $found"
done

command -v claude >/dev/null && echo "claude: installed" || echo "claude: not found"
codex login status >/dev/null 2>&1 && echo "codex: signed in" || echo "codex: not signed in"
agy usage --json >/dev/null 2>&1 && echo "agy: signed in" || echo "agy: not signed in, keyring locked or too old (needs 1.5.22+)"
```

The Claude Code card needs a Claude Pro, Max or Ultra subscription. If unsure, ask the
human; don't check by reading Claude Code's files.

If `codex` or `agy` works in the shell but the collector can't find it, symlink it:
`mkdir -p ~/.local/bin && ln -sf "$(command -v agy)" ~/.local/bin/agy` (likewise for
`codex`).

**3. Install.** First confirm the checkout location with the human: the service runs from
it, so it shouldn't move later.

```sh
git clone https://github.com/getcompounding/headroom.git ~/src/headroom
cd ~/src/headroom
uv sync --locked
scripts/install-units.sh --dry-run >/dev/null && echo "unit renders"
start="$(date '+%Y-%m-%d %H:%M:%S')"   # for step 4: only log lines from now on
scripts/install-units.sh
```

**4. Verify the service.** If it has no data, or its data is over 10 minutes old, it runs
a check as soon as it starts, which takes up to about a minute. Use the same shell as step
3, so that `$start` is set.

```sh
systemctl --user is-active headroom.service                       # expect: active
timeout 150 sh -c 'until journalctl --user -u headroom.service --since "$1" -o cat | grep -q "^collection \(finished\|failed\|timed out\)"; do sleep 5; done' _ "$start" && echo "check done" || echo "no check since the install: fine if the cards already show data (step 5)"
journalctl --user -u headroom.service -n 20 --no-pager -o cat    # e.g. "codex ok", "antigravity-gemini command failed"
```

The log lines are safe to show: one per tool, never tokens or raw output.
[Troubleshooting](troubleshooting.md#card-errors-by-provider) explains the errors.

**5. Verify the API.** This prints one line per card and fails loudly if the response has
the wrong shape:

```sh
curl -sS http://127.0.0.1:8787/api/usage | python3 -c '
import json, sys
body = json.load(sys.stdin)
ids = [p["provider"] for p in body["providers"]]
assert ids == ["claude", "codex", "antigravity-gemini", "antigravity-3p"], ids
for p in body["providers"]:
    assert {"ok", "fetchedAt", "fiveHour", "weekly", "error"} <= p.keys(), p.keys()
    print(p["provider"], "ok" if p["ok"] else "error: %s" % p["error"])
print("collectIntervalSec", body["collectIntervalSec"])'
```

Expect four lines, for `claude`, `codex`, `antigravity-gemini` and `antigravity-3p`, each
`ok` or a fixed error such as `error: command failed`, then `collectIntervalSec 600`.
`claude` shows `error: no data yet` until step 6 is done and a session has run.

**6. Connect Claude Code.** Show the human the `statusLine` snippet that
`scripts/install-units.sh` printed, and explain it: Claude Code will run
`headroom-statusline` at each status-line update; the command saves only the 5-hour and
weekly usage and replaces the status bar's text with a short usage line. Point them to
[Claude Code status line](install.md#claude-code-status-line), which also covers combining
it with an existing status line and a custom `HEADROOM_STATE_DIR`.

- Let the human add it. Edit `~/.claude/settings.json` yourself only if they explicitly
  ask you to. If so, read only its `statusLine` key first; if one already exists, stop and
  ask how to combine them rather than replacing it.
- To check it without reading Claude Code's files: once the human has sent one message in
  a new interactive Claude Code session, step 5 shows `claude ok`.

**7. Hand back to the human.** Report which cards are `ok`, which aren't and why (from
step 5), whether the Claude Code status line is set up (step 6), and that the page is at
<http://127.0.0.1:8787>. Hand over `sudo loginctl enable-linger "$USER"`, which only the
human can run, so that the service keeps running without a desktop login and after a
reboot.

If the human wants phone access, also hand over the steps only they can do, from
[Remote access over Tailscale](install.md#remote-access-over-tailscale):

- installing Tailscale and joining the tailnet (`sudo` and a browser login);
- turning on MagicDNS and HTTPS certificates in the Tailscale admin console;
- `sudo tailscale serve --bg http://127.0.0.1:8787` (never `funnel`);
- adding the machine's `*.ts.net` name to `~/.config/headroom/env`, and the header checks
  (steps 6 and 7 there; you may run these once the human has done the `sudo` steps);
- adding the page to the phone's home screen, and the reboot test.
