"""Write a demo state directory for previewing the page (design §6).

Usage: ``uv run python scripts/demo-state.py [--scenario snapshot] <dir>``, then serve it
with ``HEADROOM_STATE_DIR=<dir> HEADROOM_PORT=<free port> uv run headroom-web``.

Times are relative to now, so rerun it before taking screenshots. The default scenario
covers the page states and drives the state screenshots. It writes a Claude Code feed file
(design §4.3) and three collector records, which the page shows as:

- Claude Code: ``ok: false`` with last good data (``no recent session``, data 2h old); its
  5-hour window has already reset (shown as 100% left, no active window) and its weekly
  value is red (12% left).
- Codex: healthy (``ok: true``) on a plan with only a weekly limit (``fiveHour: null``,
  shown as ``No 5-hour limit``), an amber weekly value (38% left) and two banked resets.
- Antigravity · Gemini: ``ok: false`` with no data (``unexpected response``).
- Antigravity · Claude / GPT: an unused 5-hour window (0% used, ``resetsAt`` null) and a
  weekly window whose reset time has passed (``awaiting update``).

``--scenario snapshot`` is a realistic healthy moment for the README's screenshot and the GIF:
all four cards ``ok: true``, updated two minutes ago, every window counting down.
Claude Code is amber (32% left) for 5 hours and red (9%) for the week; Codex is red (8%)
for 5 hours with one banked reset; Antigravity · Gemini is amber (28%) for the week; and
Antigravity · Claude / GPT is wide open (90% and 90%).

All values are invented; nothing here comes from a real provider.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from headroom import store
from headroom.adapters import claude
from headroom.models import (
    UNEXPECTED_RESPONSE,
    BankedResets,
    ProviderRecord,
    Window,
)


def minutes(n: int) -> timedelta:
    return timedelta(minutes=n)


def demo_state(now: datetime) -> tuple[claude.Feed, list[ProviderRecord]]:
    now = now.replace(microsecond=0)
    feed = claude.Feed(
        five_hour=Window(71.0, now - minutes(47)),
        weekly=Window(88.4, now + timedelta(days=2, hours=4, minutes=20)),
        observed_at=now - minutes(125),
    )
    return feed, [
        ProviderRecord(
            provider="codex",
            ok=True,
            fetched_at=now - minutes(4),
            attempted_at=now - minutes(4),
            five_hour=None,
            weekly=Window(62.0, now + timedelta(days=3, hours=5, minutes=12)),
            banked_resets=BankedResets(2, now + timedelta(days=6)),
            error=None,
        ),
        ProviderRecord(
            provider="antigravity-gemini",
            ok=False,
            fetched_at=None,
            attempted_at=now - minutes(4),
            five_hour=None,
            weekly=None,
            banked_resets=None,
            error=UNEXPECTED_RESPONSE,
        ),
        ProviderRecord(
            provider="antigravity-3p",
            ok=True,
            fetched_at=now - minutes(4),
            attempted_at=now - minutes(4),
            five_hour=Window(0.0, None),
            weekly=Window(41.0, now - minutes(3)),
            banked_resets=None,
            error=None,
        ),
    ]


def snapshot_state(now: datetime) -> tuple[claude.Feed, list[ProviderRecord]]:
    now = now.replace(microsecond=0)
    fetched = now - minutes(2)
    feed = claude.Feed(
        five_hour=Window(67.6, now + minutes(131)),
        weekly=Window(91.3, now + timedelta(days=2, hours=1, minutes=38)),
        observed_at=fetched,
    )
    return feed, [
        ProviderRecord(
            provider="codex",
            ok=True,
            fetched_at=fetched,
            attempted_at=fetched,
            five_hour=Window(92.4, now + minutes(47)),
            weekly=Window(29.2, now + timedelta(days=4, hours=7, minutes=12)),
            banked_resets=BankedResets(1, now + timedelta(days=20, hours=5)),
            error=None,
        ),
        ProviderRecord(
            provider="antigravity-gemini",
            ok=True,
            fetched_at=fetched,
            attempted_at=fetched,
            five_hour=Window(16.3, now + minutes(204)),
            weekly=Window(72.1, now + timedelta(days=3, hours=14, minutes=5)),
            banked_resets=None,
            error=None,
        ),
        ProviderRecord(
            provider="antigravity-3p",
            ok=True,
            fetched_at=fetched,
            attempted_at=fetched,
            five_hour=Window(9.8, now + minutes(263)),
            weekly=Window(10.4, now + timedelta(days=5, hours=19, minutes=40)),
            banked_resets=None,
            error=None,
        ),
    ]


SCENARIOS = {"default": demo_state, "snapshot": snapshot_state}
USAGE = "usage: demo-state.py [--scenario default|snapshot] <dir>"


def main(argv: list[str]) -> int:
    args = argv[1:]
    scenario = "default"
    if len(args) == 3 and args[0] == "--scenario" and args[1] in SCENARIOS:
        scenario, args = args[1], args[2:]
    if len(args) != 1 or args[0].startswith("-"):
        print(USAGE, file=sys.stderr)
        return 2
    state_dir = store.ensure_state_dir(Path(args[0]))
    feed, records = SCENARIOS[scenario](datetime.now(UTC))
    store.write_json(state_dir, claude.FEED_NAME, feed.to_dict())
    for record in records:
        store.write_record(state_dir, record)
    print(f"wrote a Claude Code feed and {len(records)} demo records")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
