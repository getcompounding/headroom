# Development

This page is for people changing Headroom's code: how to run the checks, preview the page
and regenerate the documentation images. The contribution workflow is in
[CONTRIBUTING.md](../CONTRIBUTING.md), and the full specification in
[design.md](design.md).

## Checks

Run these before every push; CI runs the same:

```sh
uv sync --locked
uv run ruff check
uv run ruff format --check
uv run pytest
```

## Preview with demo data

You can preview the page with invented data, without installing the service or any AI
tool:

```sh
uv run python scripts/demo-state.py /tmp/headroom-demo
HEADROOM_STATE_DIR=/tmp/headroom-demo HEADROOM_PORT=8790 HEADROOM_COLLECT=off uv run headroom-web
```

Then open <http://127.0.0.1:8790/>.

`HEADROOM_COLLECT=off` stops `headroom-web` from running the collector, which would
otherwise write real data over the demo files. As a result, Refresh fails with `502`.

## Regenerating the images

The README's screenshot (`docs/screenshots/dashboard.png`, desktop, dark theme) and the
animation in [How it works](how-it-works.md) (`docs/screenshots/demo.gif`) are made from
demo data only. Regenerate them with:

```sh
node scripts/readme-media.mjs
```

This needs Node 22 or later, `google-chrome` (or another Chrome named in `$CHROME`),
`ffmpeg`, and `uv` after `uv sync --locked`. The script writes healthy demo data
(`--scenario snapshot`), serves it on a free `127.0.0.1` port, drives headless Chrome, and
stops both when done.
