"""``headroom-statusline``: a Claude Code status-line command that records usage limits.

Claude Code runs its configured status-line command on every status-line update of an
interactive session, with a JSON description of the session on stdin. When that JSON holds
``rate_limits.five_hour`` and/or ``rate_limits.seven_day`` (each ``used_percentage`` 0-100
and ``resets_at`` in Unix epoch seconds), this command stores those values, and only those,
in the Claude Code feed file (``headroom.adapters.claude``). Everything else on stdin
(session ids, paths, the transcript path) is ignored and never written.

It then prints a one-line status for Claude Code to show, such as ``5h 78% · wk 12% left``
(``--used`` shows percentages used instead). It never fails loudly: any problem leaves the
feed file unchanged, prints a minimal status and exits ``0``. Claude Code runs it often, so
it uses only the standard library and the package's light modules, and never the network.
"""

from __future__ import annotations

import contextlib
import json
import math
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from headroom import store
from headroom.adapters import claude
from headroom.models import Window

MAX_INPUT_BYTES = 1024 * 1024
FALLBACK_STATUS = "headroom: no data"
USAGE = "usage: headroom-statusline [--used]"


def parse_input(raw: bytes) -> tuple[Window | None, Window | None]:
    """The valid ``(five_hour, seven_day)`` windows in the status-line JSON.

    A window that is missing or malformed is ``None``; so are both when the input is not
    JSON or has no ``rate_limits`` object.
    """
    try:
        data = json.loads(raw)
    except ValueError:
        return None, None
    limits = data.get("rate_limits") if isinstance(data, dict) else None
    if not isinstance(limits, dict):
        return None, None
    return _window(limits.get("five_hour")), _window(limits.get("seven_day"))


def _window(raw: Any) -> Window | None:
    if not isinstance(raw, dict):
        return None
    used = raw.get("used_percentage")
    resets = raw.get("resets_at")
    if not (_is_finite_number(used) and _is_finite_number(resets)):
        return None
    try:
        return Window(used, datetime.fromtimestamp(resets, UTC))
    except (ValueError, OverflowError, OSError):
        return None


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def merge(
    previous: claude.Feed | None,
    five_hour: Window | None,
    weekly: Window | None,
    now: datetime,
) -> claude.Feed | None:
    """The feed after this observation, or ``None`` when the input had no valid window.

    A window missing from the input keeps its previously stored value.
    """
    if five_hour is None and weekly is None:
        return None
    if previous is not None:
        five_hour = five_hour if five_hour is not None else previous.five_hour
        weekly = weekly if weekly is not None else previous.weekly
    return claude.Feed(five_hour, weekly, now)


def status_text(feed: claude.Feed | None, now: datetime, *, used: bool = False) -> str:
    """One line such as ``5h 78% · wk 12% left``, rounded as on the page (design §6)."""
    if feed is None:
        return FALLBACK_STATUS
    parts = []
    for label, window in (("5h", feed.five_hour), ("wk", feed.weekly)):
        left = math.floor(100 - claude.current_window(window, now).used_pct + 0.5)
        parts.append(f"{label} {100 - left if used else left}%")
    return " · ".join(parts) + (" used" if used else " left")


def run(
    stdin: BinaryIO | None,
    stdout: TextIO,
    stderr: TextIO,
    args: list[str],
    state_dir: Path | None = None,
    now: datetime | None = None,
) -> int:
    """Record the input's windows and print the status. Always returns ``0``."""
    status = FALLBACK_STATUS
    try:
        used = "--used" in args
        if any(arg != "--used" for arg in args):
            stderr.write(USAGE + "\n")
        now = datetime.now(UTC) if now is None else now
        raw = _read_input(stdin)
        five_hour, weekly = parse_input(raw) if raw is not None else (None, None)
        state_dir = store.resolve_state_dir() if state_dir is None else state_dir
        try:
            previous = claude.read_feed(state_dir)
        except Exception:
            previous = None  # Unreadable or invalid: replaced by valid data only.
        feed = merge(previous, five_hour, weekly, now)
        if feed is not None:
            try:
                store.ensure_state_dir(state_dir)
                store.write_json(state_dir, claude.FEED_NAME, feed.to_dict())
            except Exception:
                pass  # Show the status anyway; the next update tries again.
        status = status_text(feed or previous, now, used=used)
    except Exception:
        status = FALLBACK_STATUS
    try:
        stdout.write(status + "\n")
        stdout.flush()
    except (OSError, ValueError):
        pass
    return 0


def _read_input(stdin: BinaryIO | None) -> bytes | None:
    """At most ``MAX_INPUT_BYTES`` of stdin, or ``None`` when there is no usable input.

    A terminal is never read, so running the command by hand does not wait for input.
    """
    if stdin is None or stdin.isatty():
        return None
    raw = stdin.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        return None
    return raw


def main() -> None:
    # The status holds a non-ASCII separator; never let the locale blank the status line.
    with contextlib.suppress(AttributeError, ValueError):
        sys.stdout.reconfigure(encoding="utf-8")
    stdin = getattr(sys.stdin, "buffer", None)
    sys.exit(run(stdin, sys.stdout, sys.stderr, sys.argv[1:]))
