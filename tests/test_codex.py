"""Codex adapter (design §4.1). Process tests use tests/stubs/fake_codex.py, never real codex.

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

from headroom.adapters import codex
from headroom.adapters.codex import CodexAdapter, parse_reply
from headroom.models import (
    COMMAND_FAILED,
    COMMAND_NOT_FOUND,
    TIMED_OUT,
    UNEXPECTED_RESPONSE,
    BankedResets,
    Failure,
    Success,
    Window,
)
from headroom.platform import linux

HERE = Path(__file__).parent
FIXTURE = HERE / "fixtures" / "codex_rate_limits.json"
STUB = HERE / "stubs" / "fake_codex.py"


def utc(*args):
    return datetime(*args, tzinfo=UTC)


EXPECTED = Success(
    five_hour=Window(62.0, utc(2026, 12, 3, 20, 2, 0)),
    weekly=Window(41.0, utc(2026, 12, 8, 21, 24, 2)),
    banked_resets=BankedResets(2, utc(2026, 12, 9)),
)


def load_result():
    return json.loads(FIXTURE.read_text())["result"]


# --- Parser (AC1) -----------------------------------------------------------------------


def test_fixture_maps_to_normalized_success():
    assert parse_reply(load_result()) == EXPECTED


def test_windows_chosen_by_duration_when_swapped():
    result = load_result()
    limits = result["rateLimits"]
    limits["primary"], limits["secondary"] = limits["secondary"], limits["primary"]
    assert parse_reply(result) == EXPECTED


def test_epoch_seconds_become_iso_utc():
    outcome = parse_reply(load_result())
    assert outcome.five_hour.to_dict() == {"usedPct": 62.0, "resetsAt": "2026-12-03T20:02:00Z"}
    assert outcome.weekly.to_dict() == {"usedPct": 41.0, "resetsAt": "2026-12-08T21:24:02Z"}
    assert outcome.banked_resets.to_dict() == {"count": 2, "nextExpiresAt": "2026-12-09T00:00:00Z"}


@pytest.mark.parametrize(("raw", "expected"), [(-5, 0.0), (130, 100.0), (33.333, 33.3)])
def test_used_pct_clamped_and_rounded(raw, expected):
    result = load_result()
    result["rateLimits"]["primary"]["usedPercent"] = raw
    assert parse_reply(result).five_hour.used_pct == expected


def test_null_resets_at_means_no_active_window():
    result = load_result()
    result["rateLimits"]["secondary"]["resetsAt"] = None
    assert parse_reply(result).weekly.resets_at is None


def test_banked_resets_count_only_available_with_min_expiry():
    # The fixture has two available credits and one redeemed credit that expires earliest;
    # availableCount (9) is not trusted.
    banked = parse_reply(load_result()).banked_resets
    assert banked == BankedResets(2, utc(2026, 12, 9))


def test_no_available_credits_gives_null_banked_resets():
    result = load_result()
    for credit in result["rateLimitResetCredits"]["credits"]:
        credit["status"] = "redeemed"
    assert parse_reply(result).banked_resets is None


@pytest.mark.parametrize("credits", [None, {"credits": []}, {"credits": None}])
def test_missing_or_empty_credits_give_null_banked_resets(credits):
    result = load_result()
    if credits is None:
        del result["rateLimitResetCredits"]
    else:
        result["rateLimitResetCredits"] = credits
    assert parse_reply(result).banked_resets is None


def mutated(change):
    result = load_result()
    change(result)
    return result


@pytest.mark.parametrize(
    "result",
    [
        None,
        [],
        mutated(lambda r: r.pop("rateLimits")),
        mutated(lambda r: r.__setitem__("rateLimits", None)),
        mutated(lambda r: r["rateLimits"].pop("primary")),
        mutated(lambda r: r["rateLimits"].pop("secondary")),
        mutated(lambda r: r["rateLimits"]["primary"].__setitem__("windowDurationMins", 60)),
        mutated(lambda r: r["rateLimits"]["secondary"].__setitem__("windowDurationMins", 300)),
        mutated(lambda r: r["rateLimits"]["primary"].pop("usedPercent")),
        mutated(lambda r: r["rateLimits"]["primary"].__setitem__("usedPercent", "62")),
        mutated(lambda r: r["rateLimits"]["primary"].__setitem__("resetsAt", "soon")),
        mutated(lambda r: r["rateLimits"]["primary"].__setitem__("resetsAt", 10**20)),
        mutated(lambda r: r["rateLimitResetCredits"]["credits"][0].pop("expiresAt")),
        mutated(lambda r: r.__setitem__("rateLimitResetCredits", [])),
    ],
    ids=[
        "result-null",
        "result-list",
        "rateLimits-missing",
        "rateLimits-null",
        "primary-missing",
        "secondary-missing",
        "unknown-duration",
        "duplicate-duration",
        "usedPercent-missing",
        "usedPercent-string",
        "resetsAt-string",
        "resetsAt-out-of-range",
        "available-credit-without-expiry",
        "credits-container-wrong-type",
    ],
)
def test_malformed_result_is_unexpected_response(result):
    assert parse_reply(result) == Failure(UNEXPECTED_RESPONSE)


# --- Process interaction (AC2, AC3) -------------------------------------------------------


def stub_adapter(mode, *extra, deadline=5.0):
    return CodexAdapter(
        command=(sys.executable, str(STUB), mode, *map(str, extra)), deadline=deadline
    )


def write_reply(tmp_path, change=None):
    message = json.loads(FIXTURE.read_text())
    if change is not None:
        message = copy.deepcopy(message)
        change(message["result"])
    path = tmp_path / "reply.json"
    path.write_text(json.dumps(message))
    return path


@pytest.mark.linux
def test_stub_reply_is_success_and_ignores_other_messages(tmp_path):
    # The stub sends an id-1 reply, a notification, an unrelated id, a non-object and a
    # blank line before the id-2 reply.
    outcome = stub_adapter("reply", write_reply(tmp_path)).collect()
    assert outcome == {"codex": EXPECTED}


@pytest.mark.linux
def test_binary_missing_is_command_not_found(tmp_path):
    adapter = CodexAdapter(command=(str(tmp_path / "no-such-codex"), "app-server"))
    assert adapter.collect() == {"codex": Failure(COMMAND_NOT_FOUND)}


def test_default_command_and_deadline():
    adapter = CodexAdapter()
    assert adapter.command == ("codex", "app-server")
    assert adapter.deadline == 20.0
    assert adapter.provider_ids == ("codex",)


@pytest.mark.linux
@pytest.mark.parametrize(
    ("mode", "error"),
    [
        ("exit", COMMAND_FAILED),
        ("close-stdout", COMMAND_FAILED),
        ("garbage", UNEXPECTED_RESPONSE),
        ("error1", UNEXPECTED_RESPONSE),
        ("error2", UNEXPECTED_RESPONSE),
    ],
)
def test_process_error_cases(tmp_path, mode, error):
    start = time.monotonic()
    assert stub_adapter(mode, write_reply(tmp_path)).fetch() == Failure(error)
    assert time.monotonic() - start < 3.0  # Decided promptly, not by the deadline.


@pytest.mark.linux
@pytest.mark.parametrize(
    "change",
    [
        lambda r: r.pop("rateLimits"),
        lambda r: r["rateLimits"].pop("secondary"),
    ],
    ids=["missing-rateLimits", "missing-window"],
)
def test_process_malformed_reply_is_unexpected_response(tmp_path, change):
    assert stub_adapter("reply", write_reply(tmp_path, change)).fetch() == Failure(
        UNEXPECTED_RESPONSE
    )


@pytest.mark.linux
def test_deadline_kills_whole_group(tmp_path, monkeypatch):
    pid_file = tmp_path / "grandchild.pid"
    spawned = []
    real_popen = linux.subprocess.Popen

    def recording_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc.pid)
        return proc

    monkeypatch.setattr(linux.subprocess, "Popen", recording_popen)
    deadline = 1.0
    start = time.monotonic()
    outcome = stub_adapter("hang", "", pid_file, deadline=deadline).fetch()
    elapsed = time.monotonic() - start

    assert outcome == Failure(TIMED_OUT)
    assert elapsed < deadline + 0.5
    grandchild = int(pid_file.read_text())
    assert group_gone(spawned[0])
    assert not pid_alive(grandchild)


@pytest.mark.linux
def test_deadline_bounds_shutdown_after_reply(tmp_path, monkeypatch):
    # The stub answers, then ignores stdin closing and keeps a grandchild running. The
    # outcome stays final; the deadline only bounds cleanup, which kills the group.
    pid_file = tmp_path / "grandchild.pid"
    spawned = []
    real_popen = linux.subprocess.Popen

    def recording_popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        spawned.append(proc.pid)
        return proc

    monkeypatch.setattr(linux.subprocess, "Popen", recording_popen)
    deadline = 1.5
    start = time.monotonic()
    outcome = stub_adapter("linger", write_reply(tmp_path), pid_file, deadline=deadline).fetch()
    elapsed = time.monotonic() - start

    assert outcome == EXPECTED
    assert elapsed < deadline + 0.5
    assert group_gone(spawned[0])
    assert not pid_alive(int(pid_file.read_text()))


@pytest.mark.linux
def test_child_runs_in_its_own_session(tmp_path, monkeypatch):
    seen = {}
    real_popen = linux.subprocess.Popen

    def recording_popen(*args, **kwargs):
        seen.update(kwargs)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(linux.subprocess, "Popen", recording_popen)
    stub_adapter("reply", write_reply(tmp_path)).fetch()
    assert seen["start_new_session"] is True
    assert seen["stderr"] == subprocess.DEVNULL
    assert seen["stdin"] == subprocess.PIPE


# --- Through the platform seam, on any OS -------------------------------------------------


def scripted(*messages):
    return b"".join(
        (m if isinstance(m, bytes) else json.dumps(m).encode()) + b"\n" for m in messages
    )


REPLY_1 = {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_fake_platform_conversation_gives_success():
    reply = json.loads(FIXTURE.read_text())
    child = FakeChild(scripted(REPLY_1, {"jsonrpc": "2.0", "method": "x"}, b"", reply))
    fake = FakePlatform(child=child)
    assert CodexAdapter(platform=fake).collect() == {"codex": EXPECTED}

    (command, _, stdin) = fake.spawned[0]
    assert command == ("codex", "app-server")
    assert stdin is True
    sent = [json.loads(line) for line in child.sent.decode().splitlines()]
    assert sent == list(codex.REQUESTS)
    assert child.closed == 1


@pytest.mark.parametrize(
    ("platform", "error"),
    [
        (FakePlatform(spawn_error=FileNotFoundError()), COMMAND_NOT_FOUND),
        (FakePlatform(spawn_error=PermissionError()), COMMAND_FAILED),
        (FakePlatform(child=FakeChild(hang=True)), TIMED_OUT),
        (FakePlatform(child=FakeChild(scripted(REPLY_1))), COMMAND_FAILED),
        (FakePlatform(child=FakeChild(b"not json\n")), UNEXPECTED_RESPONSE),
        (FakePlatform(child=FakeChild(b"x" * (5 * 1024 * 1024))), UNEXPECTED_RESPONSE),
    ],
    ids=["not-found", "spawn-failed", "deadline", "exit-before-reply", "not-json", "line-too-long"],
)
def test_fake_platform_failures(platform, error):
    assert CodexAdapter(platform=platform).fetch() == Failure(error)
    if platform.child is not None:
        assert platform.child.closed == 1
