import json
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_platform import FakePlatform

from headroom import platform, store
from headroom.models import (
    TIMED_OUT,
    UNEXPECTED_RESPONSE,
    BankedResets,
    ProviderRecord,
    Success,
    Window,
    failure_record,
    success_record,
)

T0 = datetime(2026, 12, 3, 18, 45, 2, tzinfo=UTC)
T1 = datetime(2026, 12, 3, 18, 55, 7, 123456, tzinfo=UTC)


def good_record(provider: str = "codex") -> ProviderRecord:
    return success_record(
        provider,
        Success(
            five_hour=Window(62.04, datetime(2026, 12, 3, 20, 2, tzinfo=UTC)),
            weekly=Window(41.0, datetime(2026, 12, 8, 21, 24, 2, tzinfo=UTC)),
            banked_resets=BankedResets(2, datetime(2026, 12, 9, tzinfo=UTC)),
        ),
        T0,
    )


def load(path: Path) -> dict:
    return json.loads(path.read_text())


# --- state directory -------------------------------------------------------------------


def test_state_dir_default_comes_from_the_platform_seam(tmp_path, monkeypatch):
    fake = FakePlatform(state_dir=tmp_path / "default")
    monkeypatch.setattr(platform, "current", lambda: fake)
    assert store.resolve_state_dir({"XDG_STATE_HOME": str(tmp_path / "x")}) == tmp_path / "default"
    assert store.resolve_state_dir({"HEADROOM_STATE_DIR": str(tmp_path / "a")}) == tmp_path / "a"


def test_writes_protect_each_file_through_the_platform_seam(tmp_path, monkeypatch):
    fake = FakePlatform()
    monkeypatch.setattr(platform, "current", lambda: fake)
    state = store.ensure_state_dir(tmp_path / "deep" / "state")
    assert state.is_dir()
    store.write_record(state, good_record())
    store.write_failure(state, "codex", TIMED_OUT, T1)
    assert len(fake.protected) == 2


def test_state_dir_prefers_headroom_state_dir(tmp_path):
    env = {"HEADROOM_STATE_DIR": str(tmp_path / "a"), "XDG_STATE_HOME": str(tmp_path / "x")}
    assert store.resolve_state_dir(env) == tmp_path / "a"


@pytest.mark.linux
def test_state_dir_falls_back_to_xdg_state_home(tmp_path):
    assert store.resolve_state_dir({"XDG_STATE_HOME": str(tmp_path)}) == tmp_path / "headroom"


@pytest.mark.linux
def test_state_dir_defaults_to_local_state(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert store.resolve_state_dir({}) == tmp_path / ".local" / "state" / "headroom"


@pytest.mark.linux
def test_ensure_state_dir_creates_with_mode_0700(tmp_path):
    target = tmp_path / "nested" / "headroom"
    store.ensure_state_dir(target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o700


@pytest.mark.linux
def test_ensure_state_dir_tightens_existing_dir(tmp_path):
    target = tmp_path / "headroom"
    target.mkdir(mode=0o755)
    target.chmod(0o755)
    store.ensure_state_dir(target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o700


# --- atomic write ----------------------------------------------------------------------


def test_write_is_atomic_and_leaves_no_temp_files(tmp_path):
    state = store.ensure_state_dir(tmp_path / "state")
    path = store.write_record(state, good_record())
    assert path == state / "codex.json"
    assert sorted(p.name for p in state.iterdir()) == ["codex.json"]
    # Overwriting keeps the same guarantees.
    store.write_record(state, good_record())
    assert sorted(p.name for p in state.iterdir()) == ["codex.json"]
    assert store.read_record(state, "codex") == good_record()


@pytest.mark.linux
def test_written_file_has_mode_0600_after_each_write(tmp_path):
    state = store.ensure_state_dir(tmp_path / "state")
    path = store.write_record(state, good_record())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    store.write_record(state, good_record())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    store.write_failure(state, "codex", TIMED_OUT, T1)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_write_failure_midway_keeps_previous_file_and_removes_temp(tmp_path, monkeypatch):
    state = store.ensure_state_dir(tmp_path / "state")
    store.write_record(state, good_record())
    before = (state / "codex.json").read_text()

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(store.os, "replace", boom)
    with pytest.raises(OSError):
        store.write_record(state, failure_record("codex", TIMED_OUT, T1, None))
    assert sorted(p.name for p in state.iterdir()) == ["codex.json"]
    assert (state / "codex.json").read_text() == before


def test_written_record_matches_normalized_shape(tmp_path):
    state = store.ensure_state_dir(tmp_path / "state")
    store.write_record(state, good_record())
    assert load(state / "codex.json") == {
        "provider": "codex",
        "ok": True,
        "fetchedAt": "2026-12-03T18:45:02Z",
        "attemptedAt": "2026-12-03T18:45:02Z",
        "fiveHour": {"usedPct": 62.0, "resetsAt": "2026-12-03T20:02:00Z"},
        "weekly": {"usedPct": 41.0, "resetsAt": "2026-12-08T21:24:02Z"},
        "bankedResets": {"count": 2, "nextExpiresAt": "2026-12-09T00:00:00Z"},
        "error": None,
    }


def test_read_round_trips(tmp_path):
    state = store.ensure_state_dir(tmp_path / "state")
    store.write_record(state, good_record())
    assert store.read_record(state, "codex") == good_record()


def test_weekly_only_record_round_trips_and_failure_keeps_null_five_hour(tmp_path):
    state = store.ensure_state_dir(tmp_path / "state")
    weekly_only = success_record(
        "codex",
        Success(five_hour=None, weekly=Window(41.0, None), banked_resets=None),
        T0,
    )
    store.write_record(state, weekly_only)
    assert load(state / "codex.json")["fiveHour"] is None
    assert store.read_record(state, "codex") == weekly_only

    merged = store.write_failure(state, "codex", TIMED_OUT, T1)
    assert (merged.ok, merged.five_hour, merged.weekly) == (False, None, weekly_only.weekly)
    assert load(state / "codex.json")["fiveHour"] is None


# --- failure merge ---------------------------------------------------------------------


def test_failure_merge_keeps_last_good_data(tmp_path):
    state = store.ensure_state_dir(tmp_path / "state")
    store.write_record(state, good_record())
    previous = load(state / "codex.json")

    store.write_failure(state, "codex", TIMED_OUT, T1)
    merged = load(state / "codex.json")

    assert merged["ok"] is False
    assert merged["error"] == "timed out"
    assert merged["attemptedAt"] == "2026-12-03T18:55:07Z"
    for key in ("fetchedAt", "fiveHour", "weekly", "bankedResets"):
        assert merged[key] == previous[key]


def test_repeated_failures_keep_original_good_data(tmp_path):
    state = store.ensure_state_dir(tmp_path / "state")
    store.write_record(state, good_record())
    store.write_failure(state, "codex", TIMED_OUT, T1)
    store.write_failure(state, "codex", UNEXPECTED_RESPONSE, T1)
    merged = load(state / "codex.json")
    assert merged["fetchedAt"] == "2026-12-03T18:45:02Z"
    assert merged["fiveHour"] == {"usedPct": 62.0, "resetsAt": "2026-12-03T20:02:00Z"}
    assert merged["error"] == "unexpected response"


def test_failure_without_previous_file_writes_null_windows(tmp_path):
    state = store.ensure_state_dir(tmp_path / "state")
    store.write_failure(state, "claude", TIMED_OUT, T1)
    assert load(state / "claude.json") == {
        "provider": "claude",
        "ok": False,
        "fetchedAt": None,
        "attemptedAt": "2026-12-03T18:55:07Z",
        "fiveHour": None,
        "weekly": None,
        "bankedResets": None,
        "error": "timed out",
    }


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "",
        "[]",
        '{"provider": "codex"}',
        "\udcff",
    ],
    ids=["broken-json", "empty", "not-object", "missing-fields", "bad-bytes"],
)
def test_unparsable_previous_file_is_no_previous_data(tmp_path, content):
    state = store.ensure_state_dir(tmp_path / "state")
    (state / "codex.json").write_bytes(content.encode("utf-8", "surrogateescape"))
    assert store.read_record(state, "codex") is None
    store.write_failure(state, "codex", TIMED_OUT, T1)
    merged = load(state / "codex.json")
    assert merged["fetchedAt"] is None
    assert merged["fiveHour"] is None
    assert merged["weekly"] is None
    assert merged["bankedResets"] is None
    assert merged["ok"] is False


def test_other_provider_previous_file_is_no_previous_data(tmp_path):
    state = store.ensure_state_dir(tmp_path / "state")
    other = good_record("claude").to_dict()
    (state / "codex.json").write_text(json.dumps(other))
    assert store.read_record(state, "codex") is None
    store.write_failure(state, "codex", TIMED_OUT, T1)
    merged = load(state / "codex.json")
    assert merged["provider"] == "codex"
    assert merged["fetchedAt"] is None
    assert merged["fiveHour"] is None


def test_failure_record_rejects_free_text_errors():
    with pytest.raises(ValueError):
        failure_record("codex", "Traceback: secret", T1, None)


# --- normalization helpers -------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"), [(-5, 0.0), (0, 0.0), (41.26, 41.3), (100, 100.0), (130.5, 100.0)]
)
def test_used_pct_is_clamped_and_rounded(raw, expected):
    assert Window(raw, None).used_pct == expected
