"""The built-in collection schedule (design §5): boundary scheduling, catch-up on start,
one run at a time, and the collector child with its deadline kill.

The schedule is driven by an injected wall clock and an injected ``wait`` that advances it;
runs use a fake runner, except the runner tests, which use ``FakePlatform`` or (on Linux)
small Python children. No test runs a real provider CLI.
"""

from __future__ import annotations

import io
import os
import sys
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fake_platform import FakeChild, FakePlatform
from process_helpers import group_gone, pid_alive

from headroom import platform, scheduler, store
from headroom.models import ProviderRecord

NEPAL = timezone(timedelta(hours=5, minutes=45))
FAKE_SECRET = "sk-fake-SECRET-token-0123456789"


def local(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 12, 3, hour, minute, second, tzinfo=NEPAL)


def record(provider: str, attempted: datetime) -> ProviderRecord:
    return ProviderRecord(
        provider=provider,
        ok=False,
        fetched_at=None,
        attempted_at=attempted.astimezone(UTC),
        five_hour=None,
        weekly=None,
        banked_resets=None,
        error="command failed",
    )


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Runner:
    """Records the wall-clock time of each run; optionally blocks or fails."""

    def __init__(self, clock: FakeClock, *, block: threading.Event | None = None, error=None):
        self.clock = clock
        self.block = block
        self.error = error
        self.started: list[datetime] = []
        self.deadlines: list[float] = []
        self.entered = threading.Event()

    def __call__(self, deadline_sec: float) -> None:
        self.started.append(self.clock())
        self.deadlines.append(deadline_sec)
        self.entered.set()
        if self.block is not None:
            assert self.block.wait(5)
        if self.error is not None:
            raise self.error


class Steps:
    """``wait`` for the schedule loop: lets a run finish, then advances the fake clock by the
    requested time; stops after ``limit`` waits."""

    def __init__(self, clock: FakeClock, sched_ref: list, limit: int, *, settle=True):
        self.clock = clock
        self.sched_ref = sched_ref
        self.limit = limit
        self.settle = settle
        self.waits: list[float] = []

    def __call__(self, seconds: float) -> bool:
        if self.settle:
            wait_idle(self.sched_ref[0])
        if len(self.waits) >= self.limit:
            return True
        self.waits.append(seconds)
        self.clock.now += timedelta(seconds=seconds)
        return False


def wait_idle(sched: scheduler.Scheduler, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while sched.running():
        assert time.monotonic() < end, "run did not finish"
        time.sleep(0.005)


def make(state_dir: Path, now: datetime, *, limit: int = 0, settle=True, **runner_kwargs):
    clock = FakeClock(now)
    runner = Runner(clock, **runner_kwargs)
    ref: list = [None]
    steps = Steps(clock, ref, limit, settle=settle)
    log = io.StringIO()
    sched = scheduler.Scheduler(state_dir, runner, clock=clock, local_tz=NEPAL, wait=steps, log=log)
    ref[0] = sched
    return sched, runner, clock, steps, log


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    store.ensure_state_dir(path)
    return path


def fresh(state_dir: Path, attempted: datetime) -> None:
    for provider in scheduler.COLLECTED_IDS:
        store.write_record(state_dir, record(provider, attempted))


# --- Boundary scheduling -------------------------------------------------------------------


def test_runs_on_every_local_ten_minute_boundary(state_dir):
    fresh(state_dir, local(18, 45))
    sched, runner, _, steps, _ = make(state_dir, local(18, 47, 30), limit=60)

    sched.loop()

    # Local 18:50 in UTC+05:45 is 13:05Z: not a UTC 10-minute boundary.
    assert runner.started[:3] == [local(18, 50), local(19, 0), local(19, 10)]
    assert all(t.astimezone(NEPAL).minute % 10 == 0 for t in runner.started)
    assert all(t.astimezone(NEPAL).second == 0 for t in runner.started)
    assert runner.deadlines[0] == 120.0
    # The loop never sleeps longer than MAX_WAIT_SEC, so a suspend is noticed promptly.
    assert max(steps.waits) == scheduler.MAX_WAIT_SEC


def test_boundary_missed_during_suspend_runs_once_on_wake(state_dir):
    fresh(state_dir, local(18, 45))
    sched, runner, clock, _, _ = make(state_dir, local(18, 47), limit=0)
    waits = iter([False, True])

    def suspend(seconds: float) -> bool:
        clock.now = local(19, 33)  # Woke up 46 minutes later.
        return next(waits)

    sched._wait = suspend
    sched.loop()
    wait_idle(sched)

    assert runner.started == [local(19, 33)]


def test_wall_clock_going_back_reaims_at_the_next_boundary(state_dir):
    fresh(state_dir, local(18, 45))
    sched, runner, clock, _, _ = make(state_dir, local(18, 47), limit=0)
    script = iter([local(17, 3), local(17, 10), None])

    def jump(seconds: float) -> bool:
        wait_idle(sched)
        nxt = next(script)
        if nxt is None:
            return True
        clock.now = nxt
        return False

    sched._wait = jump
    sched.loop()

    assert runner.started == [local(17, 10)]


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (local(18, 47), local(18, 50)),
        (local(18, 50), local(19, 0)),
        (local(23, 55), local(0, 0) + timedelta(days=1)),
    ],
)
def test_next_collect_at(now, expected):
    assert scheduler.next_collect_at(now, NEPAL) == expected
    assert scheduler.next_collect_at(now, NEPAL, 1800) == (
        local(19, 0) if now != local(23, 55) else local(0, 0) + timedelta(days=1)
    )


def test_next_collect_at_is_after_now_through_a_dst_change():
    # Sampled every 37s over the day London's clocks go back; with a ZoneInfo, wall-clock
    # arithmetic alone lands at or before now in the repeated hour.
    from zoneinfo import ZoneInfo

    london = ZoneInfo("Europe/London")
    now = datetime(2026, 10, 24, 23, 0, tzinfo=UTC)
    while now < datetime(2026, 10, 25, 3, 0, tzinfo=UTC):
        result = scheduler.next_collect_at(now, london)
        assert now < result <= now + timedelta(minutes=10), now
        assert result.astimezone(london).minute % 10 == 0
        assert result.astimezone(london).second == 0
        now += timedelta(seconds=37)


# --- Catch-up on start ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("newest", "catch_up"),
    [
        (None, True),  # no data
        (local(18, 36, 59), True),  # older than one interval
        (local(18, 37), False),  # exactly one interval: not older
        (local(18, 45), False),
    ],
)
def test_catch_up_on_start(state_dir, newest, catch_up):
    if newest is not None:
        # Only the newest attempt counts: one old record does not force a run.
        store.write_record(state_dir, record("codex", local(12, 0)))
        store.write_record(state_dir, record("antigravity-3p", newest))
    sched, runner, _, _, log = make(state_dir, local(18, 47), limit=0)

    sched.loop()
    wait_idle(sched)

    assert runner.started == ([local(18, 47)] if catch_up else [])
    assert ("collection started (catch-up)" in log.getvalue()) is catch_up


def test_claude_feed_does_not_count_as_collected_data(state_dir):
    (state_dir / "claude-statusline.json").write_text("{}", encoding="utf-8")
    sched, runner, _, _, _ = make(state_dir, local(18, 47), limit=0)
    sched.loop()
    wait_idle(sched)
    assert runner.started == [local(18, 47)]


# --- One run at a time ---------------------------------------------------------------------


def test_scheduled_run_is_skipped_while_one_is_running(state_dir):
    fresh(state_dir, local(18, 45))
    block = threading.Event()
    sched, runner, _, _, log = make(state_dir, local(18, 49), limit=0, block=block)
    run = sched.start_or_join("refresh")
    assert runner.entered.wait(5)

    assert sched.run_scheduled() is None

    block.set()
    assert run.done.wait(5) and run.ok
    assert len(runner.started) == 1
    assert "scheduled collection skipped: one is already running" in log.getvalue()
    # Once it has finished, the next scheduled run starts normally.
    assert sched.run_scheduled() is not None
    wait_idle(sched)
    assert len(runner.started) == 2


def test_loop_skips_a_boundary_that_comes_due_during_a_long_run(state_dir):
    block = threading.Event()
    sched, runner, _, _, log = make(state_dir, local(18, 47), limit=40, settle=False, block=block)
    sched.loop()  # Catch-up runs (no data) and blocks across the 18:50 and 19:00 boundaries.
    block.set()
    wait_idle(sched)
    assert runner.started == [local(18, 47)]
    assert log.getvalue().count("scheduled collection skipped") >= 2


def test_refresh_joins_the_run_in_progress(state_dir):
    block = threading.Event()
    sched, runner, _, _, _ = make(state_dir, local(18, 49), limit=0, block=block)
    scheduled = sched.run_scheduled()
    assert runner.entered.wait(5)
    results: list[bool] = []
    refresher = threading.Thread(target=lambda: results.append(sched.refresh(5)))
    refresher.start()
    time.sleep(0.05)
    assert results == []  # Refresh is waiting for the scheduled run.

    block.set()
    refresher.join(5)

    assert results == [True]
    assert scheduled is not None and scheduled.ok
    assert len(runner.started) == 1


def test_refresh_reports_the_joined_runs_failure(state_dir):
    sched, runner, _, _, _ = make(state_dir, local(18, 49), error=RuntimeError(FAKE_SECRET))
    assert sched.refresh(5) is False
    assert len(runner.started) == 1


def test_refresh_gives_up_after_its_timeout_without_a_second_run(state_dir):
    block = threading.Event()
    sched, runner, _, _, _ = make(state_dir, local(18, 49), block=block)
    assert sched.refresh(0.05) is False
    assert sched.running()
    assert sched.refresh(0.05) is False  # Joins the same run.
    block.set()
    wait_idle(sched)
    assert len(runner.started) == 1


def test_failure_log_names_only_the_exception_type(state_dir):
    sched, _, _, _, log = make(state_dir, local(18, 49), error=OSError(FAKE_SECRET))
    sched.refresh(5)
    assert "collection failed (OSError)" in log.getvalue()
    assert FAKE_SECRET not in log.getvalue()


def test_start_and_stop_run_the_loop_in_a_thread(state_dir):
    clock = FakeClock(local(18, 47))
    runner = Runner(clock)
    sched = scheduler.Scheduler(state_dir, runner, clock=clock, log=io.StringIO())
    sched.start()
    assert runner.entered.wait(5)  # Catch-up: no data.
    sched.stop()
    assert sched._thread is None


# --- The collector child and its deadline --------------------------------------------------


def test_runner_spawns_the_collector_and_relays_its_log_lines(monkeypatch):
    child = FakeChild(b"codex ok\nantigravity-3p timed out\x1b[2J\n\n", status=0)
    fake = FakePlatform(child=child)
    monkeypatch.setattr(platform, "current", lambda: fake)
    log = io.StringIO()

    scheduler.run_collector(120.0, log=log, monotonic=lambda: 1000.0)

    assert fake.spawned == [
        ((sys.executable, "-P", "-m", "headroom.collector", "--log-to-stdout"), 1120.0, False)
    ]
    assert log.getvalue() == "codex ok\nantigravity-3p timed out[2J\n"
    assert child.closed == 1


def test_runner_raises_on_non_zero_exit(monkeypatch):
    child = FakeChild(b"", status=1)
    monkeypatch.setattr(platform, "current", lambda: FakePlatform(child=child))
    with pytest.raises(scheduler.CollectionFailed):
        scheduler.run_collector(120.0, log=io.StringIO())
    assert child.closed == 1


def test_runner_terminates_then_closes_the_child_at_the_deadline(monkeypatch):
    child = FakeChild(hang=True)
    monkeypatch.setattr(platform, "current", lambda: FakePlatform(child=child))
    with pytest.raises(platform.DeadlineReached):
        scheduler.run_collector(120.0, log=io.StringIO())
    assert child.terminated == [scheduler.RUN_GRACE_SEC]
    assert child.closed == 1


def test_runner_relays_output_from_a_timed_out_collector(monkeypatch):
    child = FakeChild(b"codex ok\nheadroom-collect stopped\n", hang=True)
    monkeypatch.setattr(platform, "current", lambda: FakePlatform(child=child))
    log = io.StringIO()

    with pytest.raises(platform.DeadlineReached):
        scheduler.run_collector(120.0, log=log, monotonic=lambda: 1000.0)

    assert child.terminated == [scheduler.RUN_GRACE_SEC]
    assert child.read_deadlines == [None, 1000.0 + scheduler.DRAIN_DEADLINE_SEC]
    assert log.getvalue() == "codex ok\nheadroom-collect stopped\n"
    assert child.closed == 1


@pytest.mark.parametrize(
    "drain_error", [platform.DeadlineReached(), platform.OutputTooLarge()], ids=["timeout", "large"]
)
def test_runner_still_raises_deadline_if_post_terminate_drain_fails(monkeypatch, drain_error):
    class FailingDrainChild(FakeChild):
        def read_all(self, max_bytes: int, *, deadline: float | None = None) -> bytes:
            if deadline is not None:
                raise drain_error
            return super().read_all(max_bytes, deadline=deadline)

    child = FailingDrainChild(hang=True)
    monkeypatch.setattr(platform, "current", lambda: FakePlatform(child=child))

    with pytest.raises(platform.DeadlineReached):
        scheduler.run_collector(120.0, log=io.StringIO())

    assert child.terminated == [scheduler.RUN_GRACE_SEC]
    assert child.closed == 1


def test_runner_relays_output_when_deadline_hits_during_exit_status(monkeypatch):
    class SlowExitChild(FakeChild):
        def exit_status(self) -> int:
            raise platform.DeadlineReached

    child = SlowExitChild(b"codex ok\n")
    monkeypatch.setattr(platform, "current", lambda: FakePlatform(child=child))
    log = io.StringIO()

    with pytest.raises(platform.DeadlineReached):
        scheduler.run_collector(120.0, log=log)

    assert child.terminated == [scheduler.RUN_GRACE_SEC]
    assert log.getvalue() == "codex ok\n"
    assert child.closed == 1


def test_runner_stopped_before_it_starts_terminates_at_once(monkeypatch):
    child = FakeChild(b"codex ok\n")
    monkeypatch.setattr(platform, "current", lambda: FakePlatform(child=child))
    control = scheduler.RunControl()
    control.stop(5.0)
    with pytest.raises(scheduler.CollectionStopped):
        scheduler.run_collector(120.0, log=io.StringIO(), control=control)
    assert child.terminated == [scheduler.RUN_GRACE_SEC]
    assert child.closed == 1


def test_stopped_scheduler_starts_no_new_run(state_dir):
    sched, runner, _, _, _ = make(state_dir, local(18, 49))
    sched.stop()
    assert sched.refresh(1) is False
    assert sched.run_scheduled() is not None  # A finished, failed run: nothing started.
    assert runner.started == []


def test_deadline_is_logged_as_timed_out(state_dir, monkeypatch):
    monkeypatch.setattr(platform, "current", lambda: FakePlatform(child=FakeChild(hang=True)))
    log = io.StringIO()
    sched = scheduler.Scheduler(state_dir, clock=FakeClock(local(18, 49)), log=log)
    assert sched.refresh(5) is False
    assert "collection timed out; collector stopped" in log.getvalue()


# --- Real processes: stopping at the deadline and at shutdown reaches the CLI (Linux) ---


SLOW_CLI = {
    # A provider CLI stand-in that records its pid and its parent's (the collector's),
    # then hangs; started by the collector through LinuxPlatform.spawn, so it leads its
    # own process group exactly like a real CLI.
    "obeys": '#!/bin/sh\necho "$$ $PPID" > "{pids}"\nexec sleep 60\n',
    "ignores": '#!/bin/sh\ntrap "" TERM\necho "$$ $PPID" > "{pids}"\nexec sleep 60\n',
}


def slow_cli(tmp_path: Path, monkeypatch, mode: str = "obeys") -> Path:
    """Stand-ins first on PATH (no real CLI can run): codex hangs, agy fails at once."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pids = tmp_path / "codex.pids"
    (bin_dir / "codex").write_text(SLOW_CLI[mode].format(pids=pids))
    (bin_dir / "agy").write_text("#!/bin/sh\nexit 3\n")
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("HEADROOM_STATE_DIR", str(tmp_path / "state"))
    return pids


def read_pids(pids: Path, timeout: float = 10.0) -> tuple[int, int]:
    end = time.monotonic() + timeout
    while True:
        text = pids.read_text() if pids.exists() else ""
        if text.endswith("\n"):
            cli, collector = (int(x) for x in text.split())
            return cli, collector
        if time.monotonic() >= end:
            raise AssertionError("the CLI stand-in did not start")
        time.sleep(0.02)


def gone(pid: int, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not pid_alive(pid):
            return True
        time.sleep(0.02)
    return False


@pytest.mark.linux
@pytest.mark.parametrize("mode", ["obeys", "ignores"])
def test_deadline_stops_the_collector_and_the_cli_in_its_own_group(tmp_path, monkeypatch, mode):
    pids = slow_cli(tmp_path, monkeypatch, mode)
    start = time.monotonic()
    with pytest.raises(platform.DeadlineReached):
        scheduler.run_collector(3.0, log=io.StringIO())
    elapsed = time.monotonic() - start
    cli, collector = read_pids(pids, timeout=0)
    # The collector stops its CLI (1s grace for one that ignores SIGTERM) and exits,
    # well inside the 5s grace; nothing is left.
    assert elapsed < 3.0 + scheduler.RUN_GRACE_SEC
    assert gone(cli)
    assert gone(collector)
    assert group_gone(cli) and group_gone(collector)


@pytest.mark.linux
def test_deadline_kills_a_collector_that_ignores_the_stop_request(tmp_path):
    pid_file = tmp_path / "pids"
    script = (
        "import os, signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(f'{{os.getpid()}} {{g.pid}}')\n"
        "time.sleep(60)\n"
    )
    start = time.monotonic()
    with pytest.raises(platform.DeadlineReached):
        scheduler.run_collector(
            1.0, command=[sys.executable, "-c", script], log=io.StringIO(), grace=0.5
        )
    assert time.monotonic() - start < 4
    pid, grandchild = (int(x) for x in pid_file.read_text().split())
    assert group_gone(pid)  # The group kill after the grace (§2.1).
    assert not pid_alive(grandchild)


@pytest.mark.linux
def test_stopping_the_scheduler_ends_the_run_and_its_cli(tmp_path, monkeypatch):
    pids = slow_cli(tmp_path, monkeypatch)
    log = io.StringIO()
    sched = scheduler.Scheduler(tmp_path / "state", clock=FakeClock(local(18, 47)), log=log)
    sched.start()  # No data: the catch-up run starts the real collector.
    cli, collector = read_pids(pids)
    # Like a real CLI, the stand-in leads its own group, out of reach of a kill of the
    # collector's group.
    assert os.getpgid(cli) == cli != os.getpgid(collector) == collector

    start = time.monotonic()
    sched.stop()

    assert time.monotonic() - start < scheduler.RUN_GRACE_SEC
    assert not sched.running()
    assert gone(cli) and gone(collector)
    assert group_gone(cli) and group_gone(collector)
    assert "collection stopped: the service is stopping" in log.getvalue()


@pytest.mark.linux
def test_deadline_relays_earlier_provider_lines_and_stopped_line(tmp_path, monkeypatch):
    # codex fails fast (writing its log line); agy then hangs past the collector deadline.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pids = tmp_path / "agy.pids"
    (bin_dir / "codex").write_text("#!/bin/sh\nexit 3\n")
    (bin_dir / "agy").write_text(SLOW_CLI["obeys"].format(pids=pids))
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    state = tmp_path / "state"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("HEADROOM_STATE_DIR", str(state))
    log = io.StringIO()
    sched = scheduler.Scheduler(
        state, run_deadline_sec=3.0, clock=FakeClock(local(18, 49)), log=log
    )

    assert sched.refresh(10.0) is False

    cli, collector = read_pids(pids, timeout=0)
    assert gone(cli) and gone(collector)
    assert group_gone(cli) and group_gone(collector)
    assert log.getvalue().splitlines() == [
        "collection started (refresh)",
        "codex command failed",
        "headroom-collect stopped",
        "collection timed out; collector stopped",
    ]


@pytest.mark.linux
def test_real_collector_child_writes_records_without_provider_clis(tmp_path, monkeypatch):
    # Stand-ins named codex and agy come first on PATH and fail at once, so no real
    # provider CLI can run; the collector still writes one failure record per provider.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("codex", "agy"):
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\nexit 3\n")
        stub.chmod(0o755)
    state = tmp_path / "state"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("HEADROOM_STATE_DIR", str(state))
    log = io.StringIO()

    scheduler.run_collector(60.0, log=log)

    assert sorted(log.getvalue().splitlines()) == [
        "antigravity-3p command failed",
        "antigravity-gemini command failed",
        "codex command failed",
    ]
    for provider in scheduler.COLLECTED_IDS:
        written = store.read_record(state, provider)
        assert written is not None and written.error == "command failed"
