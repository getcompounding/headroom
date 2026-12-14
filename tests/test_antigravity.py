"""Antigravity adapter (design §4.2). Process tests use tests/stubs/fake_agy.py, never real agy.

Process tests run the stub through the Linux process runner and are marked ``linux``; the
fake-platform tests exercise the adapter through the platform seam on any OS.
"""

import copy
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_platform import FakeChild, FakePlatform
from process_helpers import group_gone, pid_alive

from headroom import collector
from headroom.adapters import antigravity
from headroom.adapters.antigravity import AntigravityAdapter, parse_output
from headroom.models import (
    COMMAND_FAILED,
    COMMAND_NOT_FOUND,
    TIMED_OUT,
    UNEXPECTED_RESPONSE,
    Failure,
    Success,
    Window,
)
from headroom.platform import linux

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures"
BOTH_ACTIVE = FIXTURES / "antigravity_usage.json"
THIRD_PARTY_UNUSED = FIXTURES / "antigravity_usage_3p_unused.json"
THIRD_PARTY_NO_RESET = FIXTURES / "antigravity_usage_3p_no_reset.json"
GUARD_FAILURE = FIXTURES / "antigravity_usage_guard_failure.json"
MISSING_BUCKET = FIXTURES / "antigravity_usage_missing_bucket.json"
STUB = HERE / "stubs" / "fake_agy.py"

GEMINI = "antigravity-gemini"
THIRD_PARTY = "antigravity-3p"
UNEXPECTED = Failure(UNEXPECTED_RESPONSE)


def utc(*args):
    return datetime(*args, tzinfo=UTC)


EXPECTED_GEMINI = Success(
    five_hour=Window(62.0, utc(2026, 12, 3, 20, 2, 0)),
    weekly=Window(41.0, utc(2026, 12, 8, 21, 24, 2)),
)
EXPECTED_3P = Success(
    five_hour=Window(12.5, utc(2026, 12, 3, 22, 30, 0)),
    weekly=Window(33.3, utc(2026, 12, 9, 8, 0, 0)),
)


def load(path=BOTH_ACTIVE):
    return json.loads(path.read_text())


def dumped(document):
    return json.dumps(document).encode()


def buckets(document):
    return [b for g in document["command"]["data"]["groups"] for b in g["buckets"]]


def bucket(document, bucket_id):
    return next(b for b in buckets(document) if b["id"] == bucket_id)


# --- Parser (AC1, AC2, AC3, AC4) --------------------------------------------------------


def test_both_pools_active_give_two_records():
    outcomes = parse_output(BOTH_ACTIVE.read_bytes())
    assert outcomes == {GEMINI: EXPECTED_GEMINI, THIRD_PARTY: EXPECTED_3P}
    assert outcomes[GEMINI].banked_resets is None
    assert outcomes[THIRD_PARTY].banked_resets is None


def test_normalized_windows_serialize_per_spec():
    outcomes = parse_output(BOTH_ACTIVE.read_bytes())
    assert outcomes[GEMINI].five_hour.to_dict() == {
        "usedPct": 62.0,
        "resetsAt": "2026-12-03T20:02:00Z",
    }
    assert outcomes[THIRD_PARTY].weekly.to_dict() == {
        "usedPct": 33.3,
        "resetsAt": "2026-12-09T08:00:00Z",
    }


@pytest.mark.parametrize(
    "rearrange",
    [
        lambda d: d["command"]["data"]["groups"].reverse(),
        lambda d: [g["buckets"].reverse() for g in d["command"]["data"]["groups"]],
        lambda d: d["command"]["data"].__setitem__(
            "groups", [{"name": "all", "buckets": list(reversed(buckets(d)))}]
        ),
        lambda d: d["command"]["data"].__setitem__(
            "groups", [{"name": "one", "buckets": [b]} for b in buckets(d)]
        ),
    ],
    ids=["groups-reversed", "buckets-reversed", "one-group", "group-per-bucket"],
)
def test_buckets_selected_by_id_independent_of_order(rearrange):
    document = load()
    rearrange(document)
    assert parse_output(dumped(document)) == {GEMINI: EXPECTED_GEMINI, THIRD_PARTY: EXPECTED_3P}


def test_unknown_groups_and_buckets_are_ignored():
    document = load()
    document["command"]["data"]["groups"].append(
        {"name": "other", "buckets": [{"id": "other-5h", "window": "5h"}, "not-an-object"]}
    )
    document["command"]["data"]["groups"].append("not-an-object")
    assert parse_output(dumped(document)) == {GEMINI: EXPECTED_GEMINI, THIRD_PARTY: EXPECTED_3P}


@pytest.mark.parametrize(
    ("remaining", "expected"),
    [
        (0.38, 62.0),
        (0.667, 33.3),
        (0.12345, 87.7),
        (0.9996, 0.0),
        (1, 0.0),
        (0, 100.0),
        (1.2, 0.0),
        (-0.5, 100.0),
    ],
)
def test_remaining_fraction_to_used_pct(remaining, expected):
    document = load()
    bucket(document, "gemini-5h")["remaining_fraction"] = remaining
    assert parse_output(dumped(document))[GEMINI].five_hour.used_pct == expected


def test_unused_pool_epoch_zero_gives_null_resets_at():
    outcomes = parse_output(THIRD_PARTY_UNUSED.read_bytes())
    assert outcomes[GEMINI] == EXPECTED_GEMINI
    assert outcomes[THIRD_PARTY] == Success(
        five_hour=Window(0.0, None),
        weekly=Window(0.0, None),
    )
    assert outcomes[THIRD_PARTY].weekly.to_dict() == {"usedPct": 0.0, "resetsAt": None}


def test_unused_pool_without_reset_time_gives_null_resets_at():
    # agy 1.5.30 leaves `reset_time` out of the buckets of an unused pool.
    document = load(THIRD_PARTY_NO_RESET)
    assert "reset_time" not in bucket(document, "3p-5h")
    assert "reset_time" not in bucket(document, "3p-weekly")
    outcomes = parse_output(THIRD_PARTY_NO_RESET.read_bytes())
    assert outcomes[GEMINI] == EXPECTED_GEMINI
    assert outcomes[THIRD_PARTY] == Success(
        five_hour=Window(0.0, None),
        weekly=Window(0.0, None),
    )
    assert outcomes[THIRD_PARTY].five_hour.to_dict() == {"usedPct": 0.0, "resetsAt": None}
    assert outcomes[THIRD_PARTY].weekly.to_dict() == {"usedPct": 0.0, "resetsAt": None}


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda b: b.pop("reset_time"), None),
        (lambda b: b.__setitem__("reset_time", None), None),
        (lambda b: b.__setitem__("reset_time", "1970-01-01T00:00:00Z"), None),
        (lambda b: b.__setitem__("reset_time", "1970-01-01T01:00:00+01:00"), None),
        (
            lambda b: b.__setitem__("reset_time", "2026-12-08T21:24:02Z"),
            utc(2026, 12, 8, 21, 24, 2),
        ),
        (
            lambda b: b.__setitem__("reset_time", "2026-12-08T22:24:02+01:00"),
            utc(2026, 12, 8, 21, 24, 2),
        ),
    ],
    ids=["missing", "null", "epoch", "epoch-offset", "timestamp", "timestamp-offset"],
)
def test_reset_time_to_resets_at(change, expected):
    document = load()
    change(bucket(document, "gemini-weekly"))
    outcomes = parse_output(dumped(document))
    assert outcomes[GEMINI] == Success(
        five_hour=EXPECTED_GEMINI.five_hour, weekly=Window(41.0, expected)
    )
    assert outcomes[THIRD_PARTY] == EXPECTED_3P


def test_guard_failure_fixture_fails_both_records():
    assert parse_output(GUARD_FAILURE.read_bytes()) == {GEMINI: UNEXPECTED, THIRD_PARTY: UNEXPECTED}


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.__setitem__("status", "ERROR"),
        lambda d: d.pop("status"),
        lambda d: d.__setitem__("num_turns", 1),
        lambda d: d.__setitem__("num_turns", "0"),
        lambda d: d.__setitem__("num_turns", False),
        lambda d: d.pop("num_turns"),
        lambda d: d["command"].__setitem__("name", "chat"),
        lambda d: d["command"].pop("name"),
        lambda d: d.__setitem__("command", None),
    ],
    ids=[
        "status-not-success",
        "status-missing",
        "num-turns-1",
        "num-turns-string",
        "num-turns-bool",
        "num-turns-missing",
        "command-name-other",
        "command-name-missing",
        "command-null",
    ],
)
def test_guard_fails_both_records(change):
    document = load()
    change(document)
    assert parse_output(dumped(document)) == {GEMINI: UNEXPECTED, THIRD_PARTY: UNEXPECTED}


@pytest.mark.parametrize(
    "stdout",
    [b"", b"not json", b"[]", b"null", b'{"status": "SUCCESS"}', b"\xff\xfe"],
    ids=["empty", "not-json", "list", "null", "no-command", "not-utf8"],
)
def test_unparsable_output_fails_both_records(stdout):
    assert parse_output(stdout) == {GEMINI: UNEXPECTED, THIRD_PARTY: UNEXPECTED}


def test_missing_bucket_fixture_fails_only_that_pool():
    assert parse_output(MISSING_BUCKET.read_bytes()) == {
        GEMINI: EXPECTED_GEMINI,
        THIRD_PARTY: UNEXPECTED,
    }


def drop_bucket(document, bucket_id):
    for group in document["command"]["data"]["groups"]:
        group["buckets"] = [b for b in group["buckets"] if b["id"] != bucket_id]


@pytest.mark.parametrize(
    ("change", "failed"),
    [
        (lambda d: drop_bucket(d, "gemini-5h"), GEMINI),
        (lambda d: drop_bucket(d, "gemini-weekly"), GEMINI),
        (lambda d: drop_bucket(d, "3p-5h"), THIRD_PARTY),
        (lambda d: bucket(d, "gemini-5h").__setitem__("window", "weekly"), GEMINI),
        (lambda d: bucket(d, "3p-weekly").pop("window"), THIRD_PARTY),
        (
            lambda d: d["command"]["data"]["groups"][0]["buckets"].append(
                copy.deepcopy(bucket(d, "gemini-5h"))
            ),
            GEMINI,
        ),
        (lambda d: bucket(d, "3p-5h").pop("remaining_fraction"), THIRD_PARTY),
        (lambda d: bucket(d, "3p-5h").__setitem__("remaining_fraction", "0.5"), THIRD_PARTY),
        (lambda d: bucket(d, "3p-5h").__setitem__("remaining_fraction", True), THIRD_PARTY),
        (lambda d: bucket(d, "gemini-weekly").__setitem__("reset_time", "soon"), GEMINI),
        (lambda d: bucket(d, "gemini-weekly").__setitem__("reset_time", ""), GEMINI),
        (lambda d: bucket(d, "gemini-weekly").__setitem__("reset_time", 0), GEMINI),
        (lambda d: bucket(d, "gemini-weekly").__setitem__("reset_time", 1765230242.0), GEMINI),
        (lambda d: bucket(d, "gemini-weekly").__setitem__("reset_time", False), GEMINI),
        (
            lambda d: bucket(d, "gemini-weekly").__setitem__("reset_time", "2026-12-08T21:24:02"),
            GEMINI,
        ),
    ],
    ids=[
        "gemini-5h-missing",
        "gemini-weekly-missing",
        "3p-5h-missing",
        "window-mismatch",
        "window-missing",
        "duplicate-bucket",
        "remaining-missing",
        "remaining-string",
        "remaining-bool",
        "reset-not-iso",
        "reset-empty-string",
        "reset-int",
        "reset-float",
        "reset-bool",
        "reset-without-zone",
    ],
)
def test_bad_bucket_fails_only_its_record(change, failed):
    document = load()
    change(document)
    outcomes = parse_output(dumped(document))
    other = THIRD_PARTY if failed == GEMINI else GEMINI
    assert outcomes[failed] == UNEXPECTED
    assert outcomes[other] == {GEMINI: EXPECTED_GEMINI, THIRD_PARTY: EXPECTED_3P}[other]


@pytest.mark.parametrize(
    "change",
    [
        lambda d: drop_bucket(d, "3p-5h"),
        lambda d: drop_bucket(d, "3p-weekly"),
        lambda d: d["command"]["data"]["groups"][1]["buckets"].append(
            copy.deepcopy(bucket(d, "3p-weekly"))
        ),
        lambda d: bucket(d, "3p-5h").__setitem__("window", "weekly"),
        lambda d: bucket(d, "3p-weekly").pop("window"),
        lambda d: bucket(d, "3p-5h").pop("remaining_fraction"),
        lambda d: bucket(d, "3p-5h").__setitem__("remaining_fraction", "1"),
        lambda d: bucket(d, "3p-weekly").__setitem__("remaining_fraction", None),
        lambda d: bucket(d, "3p-weekly").__setitem__("remaining_fraction", True),
    ],
    ids=[
        "5h-missing",
        "weekly-missing",
        "duplicate-bucket",
        "window-mismatch",
        "window-missing",
        "remaining-missing",
        "remaining-string",
        "remaining-null",
        "remaining-bool",
    ],
)
def test_bucket_checks_still_apply_without_reset_time(change):
    # A bucket with no `reset_time` is still checked for id, window and remaining_fraction.
    document = load(THIRD_PARTY_NO_RESET)
    change(document)
    assert parse_output(dumped(document)) == {GEMINI: EXPECTED_GEMINI, THIRD_PARTY: UNEXPECTED}


# --- Process interaction (AC1, AC3, AC5, AC6) ---------------------------------------------


def stub_adapter(mode, *extra, deadline=5.0):
    return AntigravityAdapter(
        command=(sys.executable, str(STUB), mode, *map(str, extra)), deadline=deadline
    )


def test_default_command_and_deadline():
    adapter = AntigravityAdapter()
    assert adapter.command == ("agy", "usage", "--json")
    assert adapter.deadline == 20.0
    assert adapter.provider_ids == (GEMINI, THIRD_PARTY)


@pytest.mark.linux
def test_one_run_produces_both_records(tmp_path):
    count = tmp_path / "count"
    outcomes = stub_adapter("output", BOTH_ACTIVE, "", count).collect()
    assert outcomes == {GEMINI: EXPECTED_GEMINI, THIRD_PARTY: EXPECTED_3P}
    assert count.read_text() == "run\n"


@pytest.mark.linux
def test_guard_failure_runs_once_without_retry(tmp_path):
    count = tmp_path / "count"
    outcomes = stub_adapter("output", GUARD_FAILURE, "", count).collect()
    assert outcomes == {GEMINI: UNEXPECTED, THIRD_PARTY: UNEXPECTED}
    assert count.read_text() == "run\n"


@pytest.mark.linux
def test_guard_failure_through_runner_writes_both_and_runs_once(tmp_path):
    count = tmp_path / "count"
    state = tmp_path / "state"
    log = _Log()
    code = collector.run([stub_adapter("output", GUARD_FAILURE, "", count)], state, log=log)
    assert code == 0
    assert count.read_text() == "run\n"
    assert log.text == (
        "antigravity-gemini unexpected response\nantigravity-3p unexpected response\n"
    )
    for provider in (GEMINI, THIRD_PARTY):
        record = json.loads((state / f"{provider}.json").read_text())
        assert record["ok"] is False
        assert record["error"] == UNEXPECTED_RESPONSE


class _Log:
    def __init__(self):
        self.text = ""

    def write(self, line):
        self.text += line

    def flush(self):
        pass


@pytest.mark.linux
def test_binary_missing_is_command_not_found_for_both(tmp_path):
    adapter = AntigravityAdapter(command=(str(tmp_path / "no-such-agy"), "usage", "--json"))
    assert adapter.collect() == {
        GEMINI: Failure(COMMAND_NOT_FOUND),
        THIRD_PARTY: Failure(COMMAND_NOT_FOUND),
    }


@pytest.mark.linux
@pytest.mark.parametrize(
    ("mode", "error"),
    [("exit", COMMAND_FAILED), ("garbage", UNEXPECTED_RESPONSE)],
    ids=["non-zero-exit", "non-json-stdout"],
)
def test_process_errors_fail_both_records(mode, error):
    start = time.monotonic()
    outcomes = stub_adapter(mode, BOTH_ACTIVE).collect()
    assert outcomes == {GEMINI: Failure(error), THIRD_PARTY: Failure(error)}
    assert time.monotonic() - start < 3.0  # Decided promptly, not by the deadline.


@pytest.mark.linux
def test_oversized_output_is_unexpected_response(tmp_path, monkeypatch):
    monkeypatch.setattr(antigravity, "MAX_OUTPUT_BYTES", 100)
    outcomes = stub_adapter("output", BOTH_ACTIVE).collect()
    assert outcomes == {GEMINI: UNEXPECTED, THIRD_PARTY: UNEXPECTED}


def recording_popen(monkeypatch, spawned, seen=None):
    real_popen = linux.subprocess.Popen

    def record(*args, **kwargs):
        if seen is not None:
            seen.update(kwargs)
        proc = real_popen(*args, **kwargs)
        spawned.append(proc.pid)
        return proc

    monkeypatch.setattr(linux.subprocess, "Popen", record)


@pytest.mark.linux
def test_deadline_kills_whole_group(tmp_path, monkeypatch):
    pid_file = tmp_path / "grandchild.pid"
    spawned = []
    recording_popen(monkeypatch, spawned)
    deadline = 1.0
    start = time.monotonic()
    outcomes = stub_adapter("hang", "", pid_file, deadline=deadline).collect()
    elapsed = time.monotonic() - start

    assert outcomes == {GEMINI: Failure(TIMED_OUT), THIRD_PARTY: Failure(TIMED_OUT)}
    assert elapsed < deadline + 0.5
    assert group_gone(spawned[0])
    assert not pid_alive(int(pid_file.read_text()))


@pytest.mark.linux
def test_exit_with_grandchild_holding_stdout_is_decided_and_cleaned_up(tmp_path, monkeypatch):
    # The stub answers and exits 0, but a grandchild keeps stdout open. The answer stands,
    # the read stops at the child's exit, and the group is killed.
    pid_file = tmp_path / "grandchild.pid"
    spawned = []
    recording_popen(monkeypatch, spawned)
    deadline = 3.0
    start = time.monotonic()
    outcomes = stub_adapter("linger", BOTH_ACTIVE, pid_file, deadline=deadline).collect()
    elapsed = time.monotonic() - start

    assert outcomes == {GEMINI: EXPECTED_GEMINI, THIRD_PARTY: EXPECTED_3P}
    assert elapsed < deadline + 0.5
    assert group_gone(spawned[0])
    assert not pid_alive(int(pid_file.read_text()))


@pytest.mark.linux
def test_child_runs_in_its_own_session(monkeypatch):
    seen = {}
    recording_popen(monkeypatch, [], seen)
    stub_adapter("output", BOTH_ACTIVE).collect()
    assert seen["start_new_session"] is True
    assert seen["stderr"] == subprocess.DEVNULL
    assert seen["stdin"] == subprocess.DEVNULL


@pytest.mark.linux
def test_read_all_keeps_output_written_just_before_exit(monkeypatch):
    # Delay the exit check so the child writes and exits after an empty select() but
    # before has_exited() returns: what it wrote must still be read.
    real_has_exited = linux.has_exited

    def slow_has_exited(pid):
        time.sleep(0.3)
        return real_has_exited(pid)

    monkeypatch.setattr(linux, "has_exited", slow_has_exited)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time; time.sleep(0.1); sys.stdout.write('{\"x\":1}'); sys.stdout.flush()",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    child = linux.LinuxChild(proc, time.monotonic() + 5.0)
    try:
        assert child.read_all(1024) == b'{"x":1}'
        assert child.exit_status() == 0
    finally:
        child.close()


# --- Through the platform seam, on any OS -------------------------------------------------


def fake_adapter(platform):
    return AntigravityAdapter(platform=platform)


def test_fake_platform_output_gives_both_records():
    fake = FakePlatform(child=FakeChild(BOTH_ACTIVE.read_bytes()))
    assert fake_adapter(fake).collect() == {GEMINI: EXPECTED_GEMINI, THIRD_PARTY: EXPECTED_3P}
    (command, _, stdin) = fake.spawned[0]
    assert command == ("agy", "usage", "--json")
    assert stdin is False
    assert fake.child.closed == 1


@pytest.mark.parametrize(
    ("platform", "error"),
    [
        (FakePlatform(spawn_error=FileNotFoundError()), COMMAND_NOT_FOUND),
        (FakePlatform(spawn_error=PermissionError()), COMMAND_FAILED),
        (FakePlatform(child=FakeChild(hang=True)), TIMED_OUT),
        (FakePlatform(child=FakeChild(BOTH_ACTIVE.read_bytes(), status=2)), COMMAND_FAILED),
        (FakePlatform(child=FakeChild(b"x" * (5 * 1024 * 1024))), UNEXPECTED_RESPONSE),
    ],
    ids=["not-found", "spawn-failed", "deadline", "non-zero-exit", "too-large"],
)
def test_fake_platform_failures_apply_to_both_records(platform, error):
    outcomes = fake_adapter(platform).collect()
    assert outcomes == {GEMINI: Failure(error), THIRD_PARTY: Failure(error)}
    if platform.child is not None:
        assert platform.child.closed == 1
