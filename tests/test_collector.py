import io
import json
import re
import subprocess
import sys
from datetime import UTC, datetime

import pytest
from fake_platform import FakeChild, FakePlatform

from headroom import collector, store
from headroom.models import (
    TIMED_OUT,
    BankedResets,
    Failure,
    Success,
    Window,
    success_record,
)

NOW = datetime(2026, 12, 3, 19, 0, 0, tzinfo=UTC)
EARLIER = datetime(2026, 12, 3, 18, 0, 0, tzinfo=UTC)
FAKE_SECRET = "sk-fake-SECRET-token-0123456789"
LOG_LINE = re.compile(
    r"^(?P<provider>[a-z0-9-]+) "
    r"(?:ok|(?:timed out|command not found|command failed"
    r"|unexpected response)(?: \([A-Za-z_][A-Za-z0-9_]*\))?)$"
)


def success() -> Success:
    return Success(
        five_hour=Window(10.0, datetime(2026, 12, 3, 22, 0, tzinfo=UTC)),
        weekly=Window(20.0, datetime(2026, 12, 9, 0, 0, tzinfo=UTC)),
    )


class FakeAdapter:
    def __init__(self, provider_ids, result=None, raises=None):
        self.provider_ids = tuple(provider_ids)
        self.result = result
        self.raises = raises
        self.calls = 0

    def collect(self):
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        return self.result


def read(state, provider):
    return json.loads((state / f"{provider}.json").read_text())


def run_collect(adapters, state, clock=lambda: NOW):
    log = io.StringIO()
    code = collector.run(adapters, state, clock=clock, log=log)
    return code, log.getvalue()


def test_runner_isolates_adapters_and_writes_each_record(tmp_path):
    state = tmp_path / "state"
    # Seed last good data for the raising adapter so the merge is exercised too.
    store.ensure_state_dir(state)
    store.write_record(
        state,
        success_record("raises", success(), EARLIER),
    )

    adapters = [
        FakeAdapter(["raises"], raises=RuntimeError(f"boom {FAKE_SECRET}")),
        FakeAdapter(["slow"], result={"slow": Failure(TIMED_OUT)}),
        FakeAdapter(["good"], result={"good": success()}),
        FakeAdapter(["pair-a", "pair-b"], raises=ValueError(f"bad body {FAKE_SECRET}")),
        FakeAdapter(["omit-a", "omit-b"], result={"omit-a": success()}),
    ]
    code, log = run_collect(adapters, state)

    assert code == 0
    assert all(a.calls == 1 for a in adapters)

    raised = read(state, "raises")
    assert raised["ok"] is False
    assert raised["error"] == "unexpected response"
    assert raised["attemptedAt"] == "2026-12-03T19:00:00Z"
    assert raised["fetchedAt"] == "2026-12-03T18:00:00Z"
    assert raised["fiveHour"] == {"usedPct": 10.0, "resetsAt": "2026-12-03T22:00:00Z"}

    slow = read(state, "slow")
    assert slow["ok"] is False
    assert slow["error"] == "timed out"
    assert slow["fetchedAt"] is None
    assert slow["fiveHour"] is None and slow["weekly"] is None

    good = read(state, "good")
    assert good["ok"] is True
    assert good["error"] is None
    assert good["fetchedAt"] == good["attemptedAt"] == "2026-12-03T19:00:00Z"
    assert good["weekly"] == {"usedPct": 20.0, "resetsAt": "2026-12-09T00:00:00Z"}

    for pid in ("pair-a", "pair-b"):
        rec = read(state, pid)
        assert rec["ok"] is False
        assert rec["error"] == "unexpected response"

    assert read(state, "omit-a")["ok"] is True
    omitted = read(state, "omit-b")
    assert omitted["ok"] is False
    assert omitted["error"] == "unexpected response"

    lines = log.splitlines()
    assert lines == [
        "raises unexpected response (RuntimeError)",
        "slow timed out",
        "good ok",
        "pair-a unexpected response (ValueError)",
        "pair-b unexpected response (ValueError)",
        "omit-a ok",
        "omit-b unexpected response",
    ]
    for line in lines:
        assert LOG_LINE.match(line), line

    # The exception messages (with the fake secret) never reach logs or files.
    assert FAKE_SECRET not in log
    assert "boom" not in log and "bad body" not in log
    for path in state.iterdir():
        text = path.read_text()
        assert FAKE_SECRET not in text
        assert "boom" not in text and "bad body" not in text
    assert sorted(p.name for p in state.iterdir()) == sorted(
        f"{p}.json" for p in ("raises", "slow", "good", "pair-a", "pair-b", "omit-a", "omit-b")
    )


def test_weekly_only_success_and_later_failure_keep_null_five_hour(tmp_path):
    """A plan with only a weekly limit (issue #6): ``fiveHour`` is ``null`` on success, and
    a later failure keeps that ``null`` like the other retained fields."""
    state = tmp_path / "state"
    weekly_only = Success(
        five_hour=None,
        weekly=Window(23.0, datetime(2026, 12, 10, 17, 30, tzinfo=UTC)),
        banked_resets=BankedResets(1, datetime(2026, 12, 20, tzinfo=UTC)),
    )
    code, log = run_collect(
        [FakeAdapter(["codex"], result={"codex": weekly_only})], state, clock=lambda: EARLIER
    )
    assert (code, log) == (0, "codex ok\n")
    first = read(state, "codex")
    assert first == {
        "provider": "codex",
        "ok": True,
        "fetchedAt": "2026-12-03T18:00:00Z",
        "attemptedAt": "2026-12-03T18:00:00Z",
        "fiveHour": None,
        "weekly": {"usedPct": 23.0, "resetsAt": "2026-12-10T17:30:00Z"},
        "bankedResets": {"count": 1, "nextExpiresAt": "2026-12-20T00:00:00Z"},
        "error": None,
    }

    code, log = run_collect([FakeAdapter(["codex"], result={"codex": Failure(TIMED_OUT)})], state)
    assert (code, log) == (0, "codex timed out\n")
    failed = read(state, "codex")
    assert failed["ok"] is False and failed["error"] == "timed out"
    assert failed["attemptedAt"] == "2026-12-03T19:00:00Z"
    for key in ("fetchedAt", "fiveHour", "weekly", "bankedResets"):
        assert failed[key] == first[key], key
    assert failed["fiveHour"] is None


@pytest.mark.parametrize(
    "result",
    [None, ["not", "a", "mapping"], {"x": "free text error"}, {"x": {"ok": True}}],
    ids=["none", "list", "string-outcome", "dict-outcome"],
)
def test_malformed_adapter_results_become_unexpected_response(tmp_path, result):
    state = tmp_path / "state"
    code, log = run_collect([FakeAdapter(["x"], result=result)], state)
    assert code == 0
    assert log == "x unexpected response\n"
    assert read(state, "x")["error"] == "unexpected response"


class MalformedSuccessAdapter:
    """Builds a Success with a bad value inside collect(), as a buggy parser would."""

    provider_ids = ("bad",)

    def __init__(self, build):
        self.build = build

    def collect(self):
        return {"bad": self.build()}


@pytest.mark.parametrize(
    ("build", "exc_type"),
    [
        (lambda: Success(Window(10, "2026-12-03T20:00:00Z"), Window(20, None)), "TypeError"),
        (lambda: Success(Window(10, None), None), "TypeError"),
        (lambda: Success({"usedPct": 10, "resetsAt": None}, Window(20, None)), "TypeError"),
        (lambda: Success(Window("10", None), Window(20, None)), "TypeError"),
        (lambda: Success(Window(10, datetime(2026, 12, 3, 20)), Window(20, None)), "ValueError"),
        (
            lambda: Success(
                Window(10, None),
                Window(20, None),
                BankedResets(0, datetime(2026, 12, 9, tzinfo=UTC)),
            ),
            "ValueError",
        ),
    ],
    ids=[
        "string-resets-at",
        "missing-weekly",
        "five-hour-not-window",
        "string-pct",
        "naive-datetime",
        "zero-banked",
    ],
)
def test_malformed_success_is_isolated(tmp_path, build, exc_type):
    state = tmp_path / "state"
    adapters = [MalformedSuccessAdapter(build), FakeAdapter(["good"], result={"good": success()})]
    code, log = run_collect(adapters, state)
    assert code == 0
    assert log.splitlines() == [f"bad unexpected response ({exc_type})", "good ok"]
    bad = read(state, "bad")
    assert bad["ok"] is False and bad["error"] == "unexpected response"
    assert read(state, "good")["ok"] is True


def test_success_that_fails_to_serialize_is_isolated(tmp_path):
    # Bypass construction-time validation to exercise the runner's own guard.
    broken = success()
    object.__setattr__(broken.five_hour, "resets_at", "2026-12-03T20:00:00Z")
    adapters = [
        FakeAdapter(["bad"], result={"bad": broken}),
        FakeAdapter(["good"], result={"good": success()}),
    ]
    code, log = run_collect(adapters, tmp_path / "state")
    assert code == 0
    assert log.splitlines() == ["bad unexpected response (AttributeError)", "good ok"]
    assert read(tmp_path / "state", "bad")["error"] == "unexpected response"
    assert read(tmp_path / "state", "good")["ok"] is True


def test_undeclared_outcomes_are_ignored(tmp_path):
    state = tmp_path / "state"
    code, log = run_collect(
        [FakeAdapter(["x"], result={"x": success(), "stray": success()})], state
    )
    assert code == 0
    assert log == "x ok\n"
    assert not (state / "stray.json").exists()


@pytest.mark.linux
def test_state_dir_created_with_mode_0700(tmp_path):
    state = tmp_path / "deep" / "state"
    code, _ = run_collect([], state)
    assert code == 0
    assert (state.stat().st_mode & 0o777) == 0o700


def test_uncreatable_state_dir_exits_non_zero_without_path_in_log(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    code, log = run_collect([FakeAdapter(["x"], result={"x": success()})], blocker / "state")
    assert code == 1
    assert str(tmp_path) not in log
    assert "cannot create state directory" in log


def test_write_error_exits_non_zero_and_continues(tmp_path, monkeypatch):
    state = tmp_path / "state"
    real_write = store.write_record

    def flaky(state_dir, record):
        if record.provider == "a":
            raise PermissionError(f"denied {state_dir}")
        return real_write(state_dir, record)

    monkeypatch.setattr(store, "write_record", flaky)
    code, log = run_collect(
        [FakeAdapter(["a"], result={"a": success()}), FakeAdapter(["b"], result={"b": success()})],
        state,
    )
    assert code == 1
    assert log.splitlines() == ["a ok", "a not saved (PermissionError)", "b ok"]
    assert str(tmp_path) not in log
    assert read(state, "b")["ok"] is True


def test_default_adapter_list_registers_codex_and_antigravity():
    # Claude Code is not collected: the web service reads its status-line feed (§4.3).
    assert [type(a).__name__ for a in collector.ADAPTERS] == ["CodexAdapter", "AntigravityAdapter"]
    assert [a.provider_ids for a in collector.ADAPTERS] == [
        ("codex",),
        ("antigravity-gemini", "antigravity-3p"),
    ]


@pytest.mark.linux
def test_console_script_without_provider_binaries_exits_zero(tmp_path):
    # An empty PATH (and an empty working directory) means no real provider CLI can run.
    env = {"HEADROOM_STATE_DIR": str(tmp_path / "state"), "PATH": "", "HOME": str(tmp_path)}
    proc = subprocess.run(
        [sys.executable, "-c", "from headroom.collector import main; main()"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stderr == (
        "codex command not found\n"
        "antigravity-gemini command not found\n"
        "antigravity-3p command not found\n"
    )
    for provider in ("codex", "antigravity-gemini", "antigravity-3p"):
        assert read(tmp_path / "state", provider)["error"] == "command not found"
    assert not (tmp_path / "state" / "claude.json").exists()


# --- Stop request (SIGTERM): the web service stops a run at its deadline ----------------


class StoppingAdapter:
    """Raises the stop request in the middle of its collection."""

    provider_ids = ("codex",)
    platform = None

    def collect(self):
        raise collector.Terminated


def test_stop_request_exits_143_without_writing_the_remaining_records(tmp_path):
    state = tmp_path / "state"
    log = io.StringIO()
    stopper = collector.StopOnRequest(FakePlatform())
    first = FakeAdapter(["antigravity-gemini"], {"antigravity-gemini": success()})
    later = FakeAdapter(["antigravity-3p"], {"antigravity-3p": success()})

    code = collector.run_until_stopped(
        [first, StoppingAdapter(), later], state, log=log, stopper=stopper
    )

    assert code == collector.TERMINATED_STATUS == 143
    assert read(state, "antigravity-gemini")["ok"] is True
    assert not (state / "codex.json").exists()
    assert not (state / "antigravity-3p.json").exists()
    assert log.getvalue().splitlines()[-1] == "headroom-collect stopped"


def test_children_are_terminated_before_close_once_stopping():
    child = FakeChild(b"")
    stopper = collector.StopOnRequest(FakePlatform(child=child), grace=0.25)

    started = stopper.spawn(["codex"], deadline=1.0, stdin=True)
    started.close()
    assert child.terminated == [] and child.closed == 1

    stopper.stopping = True
    stopper.spawn(["codex"], deadline=1.0, stdin=True).close()
    assert child.terminated == [0.25] and child.closed == 2


def test_stoppable_adapters_are_copies_using_the_stopper():
    stopper = collector.StopOnRequest(FakePlatform())
    own = FakePlatform()
    default = collector.CodexAdapter()
    explicit = collector.CodexAdapter(platform=own)
    plain = FakeAdapter(["codex"])

    result = collector.stoppable_adapters([default, explicit, plain], stopper)

    assert result[0] is not default and result[0].platform is stopper
    assert default.platform is None  # The registered adapters are not changed.
    assert result[1] is explicit and result[2] is plain


def test_stop_handler_raises_once_then_ignores_repeats():
    import signal

    stopper = collector.StopOnRequest(FakePlatform())
    previous = signal.getsignal(signal.SIGTERM)
    try:
        collector.install_stop_handler(stopper)
        with pytest.raises(collector.Terminated):
            signal.raise_signal(signal.SIGTERM)
        assert stopper.stopping is True
        signal.raise_signal(signal.SIGTERM)  # A repeat does not interrupt the cleanup.
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_stop_during_spawn_terminates_and_closes_the_new_child(tmp_path):
    import signal

    state = tmp_path / "state"
    log = io.StringIO()
    child = FakeChild(b"")
    fake = FakePlatform(child=child, on_spawn=lambda: signal.raise_signal(signal.SIGTERM))
    stopper = collector.StopOnRequest(fake, grace=0.25)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        collector.install_stop_handler(stopper)
        code = collector.run_until_stopped(
            [collector.CodexAdapter()], state, log=log, stopper=stopper
        )
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert code == collector.TERMINATED_STATUS == 143
    assert child.terminated == [0.25]
    assert child.closed == 1
    assert not (state / "codex.json").exists()
    assert log.getvalue().splitlines() == ["headroom-collect stopped"]


def test_stop_after_spawn_before_adapter_try_terminates_and_closes_child(tmp_path):
    class StopAfterSpawnAdapter:
        provider_ids = ("codex",)
        platform = None

        def collect(self):
            self.platform.spawn(["codex"], deadline=1.0, stdin=True)
            # Simulates SIGTERM landing between spawn returning and the adapter's try:.
            raise collector.Terminated

    state = tmp_path / "state"
    log = io.StringIO()
    child = FakeChild(b"")
    stopper = collector.StopOnRequest(FakePlatform(child=child), grace=0.25)

    code = collector.run_until_stopped([StopAfterSpawnAdapter()], state, log=log, stopper=stopper)

    assert code == collector.TERMINATED_STATUS == 143
    assert child.terminated == [0.25]
    assert child.closed == 1
    assert not (state / "codex.json").exists()
    assert log.getvalue().splitlines() == ["headroom-collect stopped"]


def test_stop_during_failing_spawn_still_stops_without_writing_records(tmp_path):
    class StopThenFailPlatform(FakePlatform):
        def spawn(self, command, *, deadline, stdin):
            stopper.request_stop()
            raise FileNotFoundError("missing")

    state = tmp_path / "state"
    log = io.StringIO()
    stopper = collector.StopOnRequest(StopThenFailPlatform())

    code = collector.run_until_stopped([collector.CodexAdapter()], state, log=log, stopper=stopper)

    assert code == collector.TERMINATED_STATUS == 143
    assert not (state / "codex.json").exists()
    assert log.getvalue().splitlines() == ["headroom-collect stopped"]


@pytest.mark.linux
def test_linux_stop_during_spawn_terminates_real_child_group(tmp_path):
    import signal
    import time

    from process_helpers import group_gone, pid_alive

    from headroom.platform import linux

    spawned_pids: list[int] = []

    class SignalAfterForkPlatform:
        name = "linux"

        def spawn(self, command, *, deadline, stdin):
            child = linux.PLATFORM.spawn(command, deadline=deadline, stdin=stdin)
            spawned_pids.append(child.pid)
            # Simulates SIGTERM landing after fork/Popen before spawn returns.
            signal.raise_signal(signal.SIGTERM)
            return child

        def __getattr__(self, name):
            return getattr(linux.PLATFORM, name)

    state = tmp_path / "state"
    log = io.StringIO()
    # A 2s grace proves the child did not inherit SIGTERM blocked: sleep exits at once.
    stopper = collector.StopOnRequest(SignalAfterForkPlatform(), grace=2.0)
    previous = signal.getsignal(signal.SIGTERM)
    start = time.monotonic()
    try:
        collector.install_stop_handler(stopper)
        code = collector.run_until_stopped(
            [collector.CodexAdapter(command=["sleep", "60"])], state, log=log, stopper=stopper
        )
    finally:
        signal.signal(signal.SIGTERM, previous)

    elapsed = time.monotonic() - start
    assert code == collector.TERMINATED_STATUS == 143
    assert len(spawned_pids) == 1
    pid = spawned_pids[0]
    assert elapsed < 1.5
    assert not pid_alive(pid)
    assert group_gone(pid)
    assert not (state / "codex.json").exists()
    assert log.getvalue().splitlines() == ["headroom-collect stopped"]
