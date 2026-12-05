"""Claude Code (design §4.3): usage limits from Claude Code's status-line feed.

In an interactive session, Claude Code passes the account's rate limits to its configured
status-line command on every status-line update. ``headroom-statusline``
(``headroom.statusline``) records them in the feed file ``claude-statusline.json`` in the
state directory. This module defines that file, validates it, and turns it into the
``claude`` record; the web service calls ``claude_record`` on every request.

Nothing here reads credentials, starts Claude Code or contacts the network.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from headroom.models import (
    NO_DATA_YET,
    NO_RECENT_SESSION,
    UNEXPECTED_RESPONSE,
    ProviderRecord,
    Window,
    format_timestamp,
    parse_timestamp,
)

PROVIDER_ID = "claude"
FEED_NAME = "claude-statusline.json"

# A feed no interactive session has updated for this long is shown with its age (§4.3).
STALE_AFTER = timedelta(minutes=20)

# The feed is a few hundred bytes; anything far larger is not one we wrote.
MAX_FEED_BYTES = 64 * 1024


@dataclass(frozen=True)
class Feed:
    """The feed file's contents: the last reported windows and when they were observed.

    A window is ``None`` until Claude Code has reported it.
    """

    five_hour: Window | None
    weekly: Window | None
    observed_at: datetime

    def to_dict(self) -> dict[str, Any]:
        return {
            "fiveHour": None if self.five_hour is None else self.five_hour.to_dict(),
            "weekly": None if self.weekly is None else self.weekly.to_dict(),
            "observedAt": format_timestamp(self.observed_at),
        }


def feed_path(state_dir: Path) -> Path:
    return state_dir / FEED_NAME


def parse_feed(data: Any) -> Feed:
    """Validate a decoded feed; raises ``ValueError``/``KeyError``/``TypeError``."""
    if not isinstance(data, dict):
        raise ValueError("feed is not an object")
    observed = data["observedAt"]
    if not isinstance(observed, str):
        raise ValueError("observedAt is not a string")
    five_hour = None if data["fiveHour"] is None else Window.from_dict(data["fiveHour"])
    weekly = None if data["weekly"] is None else Window.from_dict(data["weekly"])
    if five_hour is None and weekly is None:
        raise ValueError("feed has no window")
    return Feed(five_hour, weekly, parse_timestamp(observed))


def read_feed(state_dir: Path) -> Feed | None:
    """The stored feed, or ``None`` when the file does not exist.

    Raises ``OSError`` when it cannot be read and ``ValueError``/``KeyError``/``TypeError``
    when it is not a valid feed.
    """
    try:
        with feed_path(state_dir).open("rb") as handle:
            raw = handle.read(MAX_FEED_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(raw) > MAX_FEED_BYTES:
        raise ValueError("feed too large")
    return parse_feed(json.loads(raw))


def current_window(window: Window | None, now: datetime) -> Window:
    """A window as it stands at ``now``.

    Claude Code stops reporting a window once its reset time passes, so a window that was
    never reported, or whose reset time has passed, has reset: 0% used, next reset unknown.
    """
    if window is None or (window.resets_at is not None and window.resets_at <= now):
        return Window(0.0, None)
    return window


def claude_record(state_dir: Path, now: datetime) -> ProviderRecord:
    """The ``claude`` record from the feed file at ``now`` (never raises for a bad file).

    ``fetchedAt`` is when Claude Code last reported the limits. ``attemptedAt`` is always
    ``null``: no collection attempt is involved.
    """
    try:
        feed = read_feed(state_dir)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return _empty_record(UNEXPECTED_RESPONSE)
    if feed is None:
        return _empty_record(NO_DATA_YET)
    fresh = now - feed.observed_at <= STALE_AFTER
    return ProviderRecord(
        provider=PROVIDER_ID,
        ok=fresh,
        fetched_at=feed.observed_at,
        attempted_at=None,
        five_hour=current_window(feed.five_hour, now),
        weekly=current_window(feed.weekly, now),
        banked_resets=None,
        error=None if fresh else NO_RECENT_SESSION,
    )


def _empty_record(error: str) -> ProviderRecord:
    return ProviderRecord(
        provider=PROVIDER_ID,
        ok=False,
        fetched_at=None,
        attempted_at=None,
        five_hour=None,
        weekly=None,
        banked_resets=None,
        error=error,
    )
