"""``headroom-statusline`` (design §4.3): records the status-line rate limits, prints a status.

Inputs are synthetic status-line JSON; nothing reads real Claude Code settings or
credentials, and nothing touches the network.
"""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from headroom import statusline, store
from headroom.adapters import claude

NOW = datetime(2026, 12, 4, 15, 0, 0, tzinfo=UTC)
FIVE_RESET = int((NOW + timedelta(hours=3)).timestamp())  # 2026-12-04T18:00:00Z
WEEK_RESET = int((NOW + timedelta(days=4)).timestamp())  # 2026-12-08T15:00:00Z
SECRET_BITS = ("session-abc-123", "/home/someone/project", "transcript.jsonl", "Opus")


def status_json(five=(22.4, FIVE_RESET), week=(88.0, WEEK_RESET), *, limits=True) -> bytes:
    """A status-line input shaped like Claude Code's, with session data that must not leak."""
    data: dict = {
        "session_id": SECRET_BITS[0],
        "transcript_path": f"{SECRET_BITS[1]}/{SECRET_BITS[2]}",
        "cwd": SECRET_BITS[1],
        "model": {"id": "claude-x", "display_name": SECRET_BITS[3]},
        "workspace": {"current_dir": SECRET_BITS[1]},
    }
    if limits:
        rate_limits = {}
        if five is not None:
            rate_limits["five_hour"] = {"used_percentage": five[0], "resets_at": five[1]}
        if week is not None:
            rate_limits["seven_day"] = {"used_percentage": week[0], "resets_at": week[1]}
        data["rate_limits"] = rate_limits
    return json.dumps(data).encode()


def run(state_dir: Path, raw: bytes | None, *args: str, now: datetime = NOW):
    stdin = None if raw is None else io.BytesIO(raw)
    out, err = io.StringIO(), io.StringIO()
    code = statusline.run(stdin, out, err, list(args), state_dir=state_dir, now=now)
    return code, out.getvalue(), err.getvalue()


def feed_file(state_dir: Path) -> Path:
    return state_dir / claude.FEED_NAME


def stored(state_dir: Path) -> dict:
    return json.loads(feed_file(state_dir).read_text(encoding="utf-8"))


# Valid input


def test_valid_input_writes_only_the_four_values_and_observed_at(tmp_path):
    code, out, _ = run(tmp_path, status_json())

    assert code == 0
    data = stored(tmp_path)
    assert data == {
        "fiveHour": {"usedPct": 22.4, "resetsAt": "2026-12-04T18:00:00Z"},
        "weekly": {"usedPct": 88.0, "resetsAt": "2026-12-08T15:00:00Z"},
        "observedAt": "2026-12-04T15:00:00Z",
    }
    assert set(data) == {"fiveHour", "weekly", "observedAt"}
    assert all(set(data[k]) == {"usedPct", "resetsAt"} for k in ("fiveHour", "weekly"))
    text = feed_file(tmp_path).read_text(encoding="utf-8")
    for secret in SECRET_BITS:
        assert secret not in text
    assert sorted(p.name for p in tmp_path.iterdir()) == [claude.FEED_NAME]  # no temp left
    assert out == "5h 78% · wk 12% left\n"


def test_percentages_are_clamped_like_every_record(tmp_path):
    run(tmp_path, status_json(five=(140, FIVE_RESET), week=(-3, WEEK_RESET)))
    data = stored(tmp_path)
    assert (data["fiveHour"]["usedPct"], data["weekly"]["usedPct"]) == (100.0, 0.0)


def test_creates_a_missing_state_directory(tmp_path):
    state_dir = tmp_path / "a" / "state"
    run(state_dir, status_json())
    assert stored(state_dir)["observedAt"] == "2026-12-04T15:00:00Z"


# Partial windows


def test_a_window_missing_from_the_input_keeps_its_stored_value(tmp_path):
    run(tmp_path, status_json())
    later = NOW + timedelta(minutes=5)

    _, out, _ = run(tmp_path, status_json(five=(30.0, FIVE_RESET), week=None), now=later)

    data = stored(tmp_path)
    assert data["fiveHour"]["usedPct"] == 30.0
    assert data["weekly"] == {"usedPct": 88.0, "resetsAt": "2026-12-08T15:00:00Z"}
    assert data["observedAt"] == "2026-12-04T15:05:00Z"
    assert out == "5h 70% · wk 12% left\n"


def test_first_input_with_one_window_stores_the_other_as_null(tmp_path):
    run(tmp_path, status_json(five=None))
    data = stored(tmp_path)
    assert data["fiveHour"] is None
    assert data["weekly"]["usedPct"] == 88.0


def test_a_malformed_window_is_treated_as_missing(tmp_path):
    run(tmp_path, status_json())
    bad = status_json(five=("22", FIVE_RESET), week=(50.0, WEEK_RESET))
    run(tmp_path, bad, now=NOW + timedelta(minutes=1))
    data = stored(tmp_path)
    assert data["fiveHour"]["usedPct"] == 22.4  # kept
    assert data["weekly"]["usedPct"] == 50.0  # updated


# Bad input: exit 0, no file change


BAD_INPUTS = [
    b"",
    b"not json",
    b"[1, 2]",
    b"null",
    status_json(limits=False),
    json.dumps({"rate_limits": None}).encode(),
    json.dumps({"rate_limits": {}}).encode(),
    json.dumps({"rate_limits": {"spend_limit": {"used_percentage": 5, "resets_at": 1}}}).encode(),
    status_json(five=(True, FIVE_RESET), week=(None, WEEK_RESET)),
    status_json(five=(10, "2026-12-04T18:00:00Z"), week=(10, None)),
    status_json(five=(float("nan"), FIVE_RESET), week=(10, 1e300)),
    b"\xff\xfe\x00",
    b" " * (statusline.MAX_INPUT_BYTES + 1),
]


@pytest.mark.parametrize("raw", BAD_INPUTS)
def test_bad_input_exits_zero_and_creates_no_file(tmp_path, raw):
    code, out, _ = run(tmp_path, raw)
    assert code == 0
    assert out == "headroom: no data\n"
    assert not feed_file(tmp_path).exists()


@pytest.mark.parametrize("raw", BAD_INPUTS)
def test_bad_input_leaves_the_stored_feed_unchanged(tmp_path, raw):
    run(tmp_path, status_json())
    before = feed_file(tmp_path).read_bytes()
    before_stat = feed_file(tmp_path).stat()

    code, out, _ = run(tmp_path, raw, now=NOW + timedelta(minutes=1))

    assert code == 0
    assert feed_file(tmp_path).read_bytes() == before
    assert feed_file(tmp_path).stat().st_ino == before_stat.st_ino  # not even rewritten
    assert out == "5h 78% · wk 12% left\n"  # the last known values


def test_no_stdin_or_a_terminal_is_not_read(tmp_path):
    class Terminal(io.BytesIO):
        def isatty(self) -> bool:
            return True

        def read(self, *args):  # pragma: no cover - must not be called
            raise AssertionError("read a terminal")

    out = io.StringIO()
    assert statusline.run(Terminal(), out, io.StringIO(), [], state_dir=tmp_path, now=NOW) == 0
    assert out.getvalue() == "headroom: no data\n"
    assert run(tmp_path, None)[:2] == (0, "headroom: no data\n")


def test_an_invalid_stored_feed_is_replaced_only_by_valid_data(tmp_path):
    feed_file(tmp_path).write_text("{broken", encoding="utf-8")
    assert run(tmp_path, b"garbage")[1] == "headroom: no data\n"
    assert feed_file(tmp_path).read_text(encoding="utf-8") == "{broken"

    run(tmp_path, status_json(week=None))
    assert stored(tmp_path)["weekly"] is None
    assert stored(tmp_path)["fiveHour"]["usedPct"] == 22.4


def test_write_failure_still_prints_a_status_and_exits_zero(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(store, "write_json", fail)
    code, out, _ = run(tmp_path, status_json())
    assert (code, out) == (0, "5h 78% · wk 12% left\n")


def test_unexpected_error_prints_the_fallback_and_exits_zero(tmp_path, monkeypatch):
    def boom(raw):
        raise RuntimeError("boom")

    monkeypatch.setattr(statusline, "parse_input", boom)
    assert run(tmp_path, status_json())[:2] == (0, "headroom: no data\n")


def test_unresolvable_state_directory_exits_zero(monkeypatch):
    def fail():
        raise OSError("no default state directory")

    monkeypatch.setattr(store, "resolve_state_dir", fail)
    out = io.StringIO()
    code = statusline.run(io.BytesIO(status_json()), out, io.StringIO(), [], now=NOW)
    assert (code, out.getvalue()) == (0, "headroom: no data\n")


# Atomic, owner-only write


def test_write_is_atomic_through_a_temp_file_and_replace(tmp_path, monkeypatch):
    run(tmp_path, status_json())
    before = feed_file(tmp_path).read_bytes()
    seen = []
    real_replace = os.replace

    def failing_replace(src, dst):
        seen.append((Path(src).parent, Path(src).name, Path(dst).name))
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", failing_replace)
    run(tmp_path, status_json(five=(1.0, FIVE_RESET)), now=NOW + timedelta(minutes=1))
    monkeypatch.setattr(os, "replace", real_replace)

    assert seen and seen[0][0] == tmp_path and seen[0][2] == claude.FEED_NAME
    assert seen[0][1].endswith(".tmp")
    assert feed_file(tmp_path).read_bytes() == before  # the old file is intact
    assert sorted(p.name for p in tmp_path.iterdir()) == [claude.FEED_NAME]  # temp removed


@pytest.mark.linux
def test_feed_file_is_mode_0600_and_directory_0700(tmp_path):
    state_dir = tmp_path / "state"
    run(state_dir, status_json())
    assert stat.S_IMODE(feed_file(state_dir).stat().st_mode) == 0o600
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    feed_file(state_dir).chmod(0o644)
    run(state_dir, status_json(), now=NOW + timedelta(minutes=1))
    assert stat.S_IMODE(feed_file(state_dir).stat().st_mode) == 0o600


# Status text


@pytest.mark.parametrize(
    ("five", "week", "args", "expected"),
    [
        ((22.4, FIVE_RESET), (88.0, WEEK_RESET), (), "5h 78% · wk 12% left"),
        ((22.4, FIVE_RESET), (88.0, WEEK_RESET), ("--used",), "5h 22% · wk 88% used"),
        ((22.5, FIVE_RESET), (0.0, WEEK_RESET), (), "5h 78% · wk 100% left"),  # rounds as the page
        ((99.6, FIVE_RESET), (100.0, WEEK_RESET), ("--used",), "5h 100% · wk 100% used"),
        # A window whose reset has passed, or never reported, has reset.
        ((50.0, int(NOW.timestamp()) - 60), None, (), "5h 100% · wk 100% left"),
    ],
)
def test_status_text(tmp_path, five, week, args, expected):
    _, out, _ = run(tmp_path, status_json(five=five, week=week), *args)
    assert out == expected + "\n"


def test_unknown_option_notes_usage_on_stderr_but_still_records(tmp_path):
    code, out, err = run(tmp_path, status_json(), "--colour")
    assert (code, out) == (0, "5h 78% · wk 12% left\n")
    assert "usage" in err
    assert feed_file(tmp_path).exists()


# The installed command


@pytest.mark.linux
def test_console_script_records_and_is_fast(tmp_path):
    script = Path(sys.executable).parent / "headroom-statusline"
    if not script.exists():
        pytest.skip("run `uv sync` first: the console script is not installed")
    env = {"HEADROOM_STATE_DIR": str(tmp_path / "state"), "PATH": "", "HOME": str(tmp_path)}
    durations = []
    for _ in range(5):
        start = time.perf_counter()
        proc = subprocess.run(
            [str(script)], input=status_json(), env=env, capture_output=True, timeout=10
        )
        durations.append(time.perf_counter() - start)
        assert proc.returncode == 0
        assert proc.stdout.decode().endswith(" left\n")
        assert proc.stderr == b""
    assert stored(tmp_path / "state")["fiveHour"]["usedPct"] == 22.4
    # Generous for slow CI machines; the PR reports the timing measured on the dev host.
    assert min(durations) < 1.0


@pytest.mark.linux
def test_console_script_with_bad_input_exits_zero(tmp_path):
    script = Path(sys.executable).parent / "headroom-statusline"
    if not script.exists():
        pytest.skip("run `uv sync` first: the console script is not installed")
    env = {"HEADROOM_STATE_DIR": str(tmp_path / "state"), "PATH": "", "HOME": str(tmp_path)}
    proc = subprocess.run([str(script)], input=b"{", env=env, capture_output=True, timeout=10)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"headroom: no data\n", b"")
    assert not (tmp_path / "state" / claude.FEED_NAME).exists()
