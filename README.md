# Headroom

**Your AI coding subscription limits. One dashboard.**

See how much usage you have left across Claude Code, Codex and Antigravity, and when your
limits reset.

![The Headroom dashboard in dark mode: four cards for Claude Code, Codex, Antigravity · Gemini and Antigravity · Claude / GPT, each with the percentage left in its 5-hour window and weekly limit and the time until each resets (invented demo data)](docs/screenshots/dashboard.png)

Headroom runs on your own machine, alongside your authenticated AI coding tools. Open it in
your browser, or access it from another device over a private network. It never reads your
credentials: Codex and Antigravity report through their own CLIs, and Claude Code through
its status line ([privacy](docs/privacy.md)).

## Supported tools

- ✓ Claude Code
- ✓ OpenAI Codex
- ✓ Google Antigravity

Each card shows the limits of the account that tool is signed in to. The Claude Code card
needs a Claude Pro, Max or Ultra subscription and updates while you use Claude Code
interactively. Linux with systemd (developed on Ubuntu). macOS and Windows are not
currently supported — contributions welcome: see the [porting guide](docs/porting.md).

## Quickstart

You need Linux with a `systemd --user` session, `git`, [`uv`](https://docs.astral.sh/uv/),
and the AI coding tools you want to see, installed and signed in as the same Linux user.

```sh
git clone https://github.com/getcompounding/headroom.git ~/src/headroom   # any plain path (no spaces); the service runs from it, so don't move it
cd ~/src/headroom
uv sync --locked                                  # install dependencies
scripts/install-units.sh                          # install and start the user service; it checks at once
```

Then open <http://127.0.0.1:8787>. The cards update every 10 minutes by themselves. For the
Claude Code card, add the `statusLine` snippet the install script prints to
`~/.claude/settings.json` (if you already have a status line, use the
[wrapper in the install guide](docs/install.md#claude-code-status-line) to keep it).

More detail, including configuration, updating and uninstalling: the
[installation guide](docs/install.md).

## Remote access (optional)

Tailscale is a tested way to check Headroom from your phone or another computer; it is not
required for local use. The setup steps are in
[Remote access over Tailscale](docs/install.md#remote-access-over-tailscale).

## Documentation

- [Installation and configuration](docs/install.md)
- [How it works](docs/how-it-works.md): what each card shows and how each tool is read
- [Privacy and security](docs/privacy.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Development](docs/development.md)
- [Contributing](CONTRIBUTING.md)
- [Porting to macOS or Windows](docs/porting.md)
- [Setting up Headroom as an AI agent](docs/agent-setup.md)

## License

[MIT](LICENSE). Independent project; not affiliated with Anthropic, OpenAI or Google.
