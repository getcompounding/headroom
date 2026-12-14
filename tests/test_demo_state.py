"""``scripts/demo-state.py`` writes the screenshot fixture state (issue: Page and PWA)."""

from __future__ import annotations

import runpy
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from headroom import store, web
from headroom.adapters import claude as claude_feed
from headroom.models import PROVIDER_IDS, RECORD_ERRORS, Window

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "demo-state.py"


def load(state_dir: Path) -> dict:
    """Each card's record as served: collector records, and Claude Code from its feed."""
    records = {p: store.read_record(state_dir, p) for p in PROVIDER_IDS if p != "claude"}
    records["claude"] = claude_feed.claude_record(state_dir, datetime.now(UTC))
    return records


def test_demo_state_covers_every_page_state(tmp_path):
    module = runpy.run_path(str(SCRIPT))
    assert module["main"](["demo-state.py", str(tmp_path / "demo")]) == 0

    records = load(tmp_path / "demo")
    assert all(records.values())
    now = datetime.now(UTC)

    claude = records["claude"]
    assert not claude.ok and claude.error in RECORD_ERRORS and claude.fetched_at is not None
    assert claude.five_hour == Window(0.0, None)  # its reset has passed
    assert round(100 - claude.weekly.used_pct) < 15  # red

    codex = records["codex"]
    assert codex.ok and codex.banked_resets.count == 2
    assert codex.fetched_at is not None and codex.five_hour is None  # No 5-hour limit
    assert 15 <= round(100 - codex.weekly.used_pct) <= 40  # amber
    assert codex.weekly.resets_at > now  # counting down

    gemini = records["antigravity-gemini"]
    assert not gemini.ok and gemini.fetched_at is None and gemini.five_hour is None

    third = records["antigravity-3p"]
    assert third.ok and third.five_hour == Window(0.0, None)  # No active window
    assert third.weekly.resets_at < now  # awaiting update

    client = TestClient(
        web.create_app(web.Settings(), tmp_path / "demo"), base_url="http://127.0.0.1:8787"
    )
    body = client.get("/api/usage").json()
    assert [p["provider"] for p in body["providers"]] == list(PROVIDER_IDS)


def test_demo_state_usage_message(tmp_path, capsys):
    module = runpy.run_path(str(SCRIPT))
    assert module["main"](["demo-state.py"]) == 2
    assert "usage" in capsys.readouterr().err


def band(left: int) -> str:
    """Design §6 attention colour by rounded % left."""
    return "red" if left < 15 else "amber" if left <= 40 else "neutral"


def test_snapshot_scenario_is_all_ok_with_the_planned_levels(tmp_path):
    module = runpy.run_path(str(SCRIPT))
    state = tmp_path / "snapshot"
    assert module["main"](["demo-state.py", "--scenario", "snapshot", str(state)]) == 0

    records = load(state)
    now = datetime.now(UTC)
    expected = {
        "claude": ((32, "amber"), (9, "red")),
        "codex": ((8, "red"), (71, "neutral")),
        "antigravity-gemini": ((84, "neutral"), (28, "amber")),
        "antigravity-3p": ((90, "neutral"), (90, "neutral")),
    }
    for provider, (five_hour, weekly) in expected.items():
        record = records[provider]
        assert record.ok and record.error is None
        assert now - timedelta(minutes=5) < record.fetched_at <= now
        for window, (left, colour) in ((record.five_hour, five_hour), (record.weekly, weekly)):
            shown = round(100 - window.used_pct)
            assert (shown, band(shown)) == (left, colour)
            assert window.resets_at > now  # a live countdown, not "No active window"

    claude, codex = records["claude"], records["codex"]
    assert timedelta(hours=2) < claude.five_hour.resets_at - now < timedelta(hours=2, minutes=20)
    assert timedelta(days=2) <= claude.weekly.resets_at - now < timedelta(days=2, hours=12)
    assert codex.five_hour.resets_at - now < timedelta(hours=1)
    assert codex.banked_resets.count == 1
    assert timedelta(days=18) < codex.banked_resets.next_expires_at - now < timedelta(days=24)
    assert all(r.banked_resets is None for p, r in records.items() if p != "codex")


def test_default_scenario_matches_no_flag(tmp_path):
    module = runpy.run_path(str(SCRIPT))
    assert module["main"](["demo-state.py", "--scenario", "default", str(tmp_path / "a")]) == 0
    assert module["main"](["demo-state.py", str(tmp_path / "b")]) == 0
    for provider in PROVIDER_IDS:
        a = load(tmp_path / "a")[provider]
        b = load(tmp_path / "b")[provider]
        pct = [w and w.used_pct for w in (a.five_hour, a.weekly)]
        assert pct == [w and w.used_pct for w in (b.five_hour, b.weekly)]
        assert (a.ok, a.error, a.banked_resets is None) == (b.ok, b.error, b.banked_resets is None)


def test_demo_state_rejects_unknown_scenario(tmp_path, capsys):
    module = runpy.run_path(str(SCRIPT))
    assert module["main"](["demo-state.py", "--scenario", "nope", str(tmp_path / "x")]) == 2
    assert "usage" in capsys.readouterr().err
    assert not (tmp_path / "x").exists()
