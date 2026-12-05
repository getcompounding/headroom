"""Claude Code card (design §4.3): the status-line feed file and the ``claude`` record.

The feed is written here by hand or through ``headroom.statusline``; nothing reads real
Claude Code settings or credentials, and nothing touches the network.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from headroom import collector, statusline, store, web
from headroom.adapters import claude
from headroom.models import RECORD_ERRORS, Window

NOW = datetime(2026, 12, 4, 15, 0, 0, tzinfo=UTC)
FIVE_RESET = NOW + timedelta(hours=2, minutes=10)
WEEK_RESET = NOW + timedelta(days=3, hours=4)


def write_feed(state_dir: Path, data) -> Path:
    store.ensure_state_dir(state_dir)
    path = state_dir / claude.FEED_NAME
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def feed_dict(observed=NOW, five=(22.0, FIVE_RESET), week=(61.5, WEEK_RESET)) -> dict:
    def window(value):
        return None if value is None else {"usedPct": value[0], "resetsAt": iso(value[1])}

    return {"fiveHour": window(five), "weekly": window(week), "observedAt": iso(observed)}


# Missing, invalid and fresh feeds


def test_missing_feed_is_no_data_yet(tmp_path):
    record = claude.claude_record(tmp_path / "state", NOW)
    assert record.to_dict() == {
        "provider": "claude",
        "ok": False,
        "fetchedAt": None,
        "attemptedAt": None,
        "fiveHour": None,
        "weekly": None,
        "bankedResets": None,
        "error": "no data yet",
    }


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        json.dumps({"fiveHour": None, "weekly": None, "observedAt": iso(NOW)}),
        json.dumps({"fiveHour": {"usedPct": "x", "resetsAt": None}, "weekly": None}),
        json.dumps({**feed_dict(), "observedAt": "yesterday"}),
        json.dumps({**feed_dict(), "observedAt": "2026-12-04T15:00:00"}),  # no zone
        " " * (claude.MAX_FEED_BYTES + 1),
    ],
)
def test_invalid_feed_is_unexpected_response_without_data(tmp_path, content):
    write_feed(tmp_path, content)
    record = claude.claude_record(tmp_path, NOW)
    assert (record.ok, record.error, record.fetched_at, record.five_hour) == (
        False,
        "unexpected response",
        None,
        None,
    )


def test_fresh_feed_is_ok_with_fetched_at_from_observed_at(tmp_path):
    write_feed(tmp_path, feed_dict(observed=NOW - timedelta(minutes=3)))

    record = claude.claude_record(tmp_path, NOW).to_dict()

    assert record == {
        "provider": "claude",
        "ok": True,
        "fetchedAt": "2026-12-04T14:57:00Z",
        "attemptedAt": None,
        "fiveHour": {"usedPct": 22.0, "resetsAt": "2026-12-04T17:10:00Z"},
        "weekly": {"usedPct": 61.5, "resetsAt": "2026-12-07T19:00:00Z"},
        "bankedResets": None,
        "error": None,
    }


# Age: an old feed keeps its numbers and shows how old they are


@pytest.mark.parametrize(
    ("age", "ok"),
    [
        (timedelta(0), True),
        (claude.STALE_AFTER, True),
        (claude.STALE_AFTER + timedelta(seconds=1), False),
        (timedelta(days=2), False),
    ],
)
def test_old_feed_is_no_recent_session_with_its_data_and_age(tmp_path, age, ok):
    observed = NOW - age
    write_feed(tmp_path, feed_dict(observed=observed, week=(61.5, NOW + timedelta(days=5))))

    record = claude.claude_record(tmp_path, NOW)

    assert record.ok is ok
    assert record.error == (None if ok else "no recent session")
    # The page shows "Couldn't update · last data <now - fetchedAt> ago" from this.
    assert record.fetched_at == observed
    assert record.attempted_at is None
    assert record.weekly == Window(61.5, NOW + timedelta(days=5))


# Expired and never-reported windows have reset


def test_window_whose_reset_has_passed_shows_as_reset(tmp_path):
    write_feed(tmp_path, feed_dict(five=(97.0, NOW - timedelta(minutes=1))))

    record = claude.claude_record(tmp_path, NOW)

    assert record.five_hour == Window(0.0, None)
    assert record.weekly == Window(61.5, WEEK_RESET)
    assert record.ok


def test_reset_exactly_now_counts_as_passed(tmp_path):
    write_feed(tmp_path, feed_dict(five=(50.0, NOW)))
    assert claude.claude_record(tmp_path, NOW).five_hour == Window(0.0, None)


def test_window_never_reported_shows_as_reset(tmp_path):
    write_feed(tmp_path, feed_dict(week=None))
    record = claude.claude_record(tmp_path, NOW)
    assert record.weekly == Window(0.0, None)
    assert record.five_hour == Window(22.0, FIVE_RESET)


def test_every_record_error_is_a_fixed_message(tmp_path):
    errors = {claude.claude_record(tmp_path / "none", NOW).error}
    write_feed(tmp_path / "bad", "{")
    errors.add(claude.claude_record(tmp_path / "bad", NOW).error)
    write_feed(tmp_path / "old", feed_dict(observed=NOW - timedelta(hours=3)))
    errors.add(claude.claude_record(tmp_path / "old", NOW).error)
    assert errors == {"no data yet", "unexpected response", "no recent session"}
    assert errors <= RECORD_ERRORS


# Serving: the web service builds the record from the feed on every request


def make_client(state_dir: Path, clock) -> TestClient:
    app = web.create_app(web.Settings(), state_dir, clock=clock, collection_runner=lambda t: None)
    return TestClient(app, base_url="http://127.0.0.1:8787")


def status_input(five_used: float, week_used: float) -> io.BytesIO:
    data = {
        "session_id": "s",
        "rate_limits": {
            "five_hour": {"used_percentage": five_used, "resets_at": int(FIVE_RESET.timestamp())},
            "seven_day": {"used_percentage": week_used, "resets_at": int(WEEK_RESET.timestamp())},
        },
    }
    return io.BytesIO(json.dumps(data).encode())


def test_usage_serves_the_feed_at_request_time(tmp_path):
    state_dir = tmp_path / "state"
    store.ensure_state_dir(state_dir)
    now = [NOW]
    client = make_client(state_dir, lambda: now[0])

    assert client.get("/api/usage").json()["providers"][0]["error"] == "no data yet"

    # A status-line update lands between two polls; no collection or refresh runs.
    out = io.StringIO()
    statusline.run(status_input(40, 10), out, io.StringIO(), [], state_dir=state_dir, now=NOW)
    assert out.getvalue() == "5h 60% · wk 90% left\n"

    first = client.get("/api/usage").json()["providers"][0]
    assert first["ok"] is True
    assert first["fetchedAt"] == "2026-12-04T15:00:00Z"
    assert first["fiveHour"] == {"usedPct": 40.0, "resetsAt": "2026-12-04T17:10:00Z"}

    # Later requests normalize against the request's own time.
    now[0] = FIVE_RESET + timedelta(minutes=1)
    later = client.get("/api/usage").json()["providers"][0]
    assert later["ok"] is False and later["error"] == "no recent session"
    assert later["fiveHour"] == {"usedPct": 0.0, "resetsAt": None}
    assert later["weekly"]["usedPct"] == 10.0
    assert later["fetchedAt"] == "2026-12-04T15:00:00Z"


def test_a_leftover_claude_json_is_ignored(tmp_path):
    state_dir = tmp_path / "state"
    store.ensure_state_dir(state_dir)
    legacy = {
        "provider": "claude",
        "ok": True,
        "fetchedAt": "2026-12-01T00:00:00Z",
        "attemptedAt": "2026-12-01T00:00:00Z",
        "fiveHour": {"usedPct": 5.0, "resetsAt": None},
        "weekly": {"usedPct": 5.0, "resetsAt": None},
        "bankedResets": None,
        "error": None,
    }
    (state_dir / "claude.json").write_text(json.dumps(legacy), encoding="utf-8")
    client = make_client(state_dir, lambda: NOW)
    assert client.get("/api/usage").json()["providers"][0]["error"] == "no data yet"


def test_refresh_serves_the_same_feed_record(tmp_path):
    state_dir = tmp_path / "state"
    write_feed(state_dir, feed_dict())
    client = make_client(state_dir, lambda: NOW)
    body = client.post("/api/refresh").json()
    assert body["providers"][0] == claude.claude_record(state_dir, NOW).to_dict()


# The collector no longer handles Claude Code


def test_collector_does_not_collect_claude():
    assert all("claude" not in adapter.provider_ids for adapter in collector.ADAPTERS)
