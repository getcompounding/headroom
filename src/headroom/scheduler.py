"""Built-in collection schedule (design §5, §7).

The web service runs one collection every ``collectIntervalSec`` on the local wall clock's
boundaries (``:00``, ``:10``, … for 600s), catches up at start when the newest collected
``attemptedAt`` is older than one interval, and runs a collection when Refresh asks. Every
run starts the collector as a child process through the platform's process runner
(§2.1), so the web process never reads credentials or runs a provider CLI. The run has one
total deadline. At the deadline, and when the scheduler stops, the collector is sent
``SIGTERM`` (``Child.terminate``): it stops the provider CLI it is running (which runs in
its own process group) and exits; after a grace of ``RUN_GRACE_SEC`` the collector's
process group is killed. A collector that does not stop within the grace is killed with
its group, and a CLI it had started then ends only at its own exit (or, under systemd,
when the service stops: §7).

One run at a time: a scheduled run that comes due while one is running is skipped, and a
Refresh during a run waits for that run instead of starting another.
"""

from __future__ import annotations

import contextlib
import functools
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import TextIO

from headroom import platform, store
from headroom.models import PROVIDER_IDS
from headroom.platform import Child

COLLECT_INTERVAL_SEC = 600
# Total deadline of one collector run, including process shutdown. The adapters' own
# deadlines add up to about 40s plus start-up (§4).
RUN_DEADLINE_SEC = 120.0
# After a stop request (deadline or shutdown): how long the collector gets to stop its
# current CLI and exit before its group is killed. It allows the CLI 1s (collector §4).
RUN_GRACE_SEC = 5.0
# Short bound for draining whatever log lines the collector wrote before and while stopping
# on a deadline, so the journal gets the per-provider lines (§5) without risking a hang.
DRAIN_DEADLINE_SEC = 1.0
# The longest single wait of the schedule loop. Waits are measured on the monotonic clock,
# which stops during suspend; re-reading the wall clock this often means a boundary that
# passed during suspend is run within this long of waking.
MAX_WAIT_SEC = 30.0
# Upper bound on the collector's log output relayed to the web service's log.
MAX_LOG_BYTES = 64 * 1024
MAX_LOG_LINE = 200

# Provider ids the collector writes (Claude Code's record comes from its feed, §4.3).
COLLECTED_IDS: tuple[str, ...] = tuple(p for p in PROVIDER_IDS if p != "claude")

Runner = Callable[[float], None]


class CollectionFailed(Exception):
    """The collector exited with a non-zero status."""


class CollectionStopped(Exception):
    """The run was stopped because the scheduler is stopping."""


class RunControl:
    """Holds the running collector child, so another thread can stop it (shutdown)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._child: Child | None = None
        self._stopping = False

    def attach(self, child: Child) -> bool:
        """Record ``child`` as running; ``False`` if a stop was already requested."""
        with self._lock:
            self._child = child
            return not self._stopping

    def detach(self) -> None:
        with self._lock:
            self._child = None

    def stopping(self) -> bool:
        with self._lock:
            return self._stopping

    def stop(self, grace: float) -> None:
        """Terminate the running child, if any; later runs are terminated at once."""
        with self._lock:
            self._stopping = True
            child = self._child
        if child is not None:
            child.terminate(grace)

    def reset(self) -> None:
        with self._lock:
            self._stopping = False


def utc_now() -> datetime:
    return datetime.now(UTC)


def next_collect_at(
    now: datetime, local_tz: tzinfo | None = None, interval_sec: int = COLLECT_INTERVAL_SEC
) -> datetime:
    """The next boundary of the local wall clock strictly after ``now`` (§5).

    Boundaries are multiples of ``interval_sec`` from local midnight: for 600s, every
    10-minute mark. ``local_tz`` ``None`` means the server's local time zone.
    """
    local = now.astimezone(local_tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = local.hour * 3600 + local.minute * 60 + local.second
    floored = elapsed - elapsed % interval_sec
    result = midnight + timedelta(seconds=floored + interval_sec)
    # Wall-clock arithmetic in a zone with DST rules (a ``ZoneInfo``) can be an hour off
    # around a change of offset. Correct it in absolute time: the result is the first
    # boundary after ``now`` (offset changes are whole multiples of 10 minutes, so a
    # boundary stays a boundary when stepped). A fixed offset, as from ``astimezone()``
    # with no zone, never needs this.
    step = timedelta(seconds=interval_sec)
    absolute = result.astimezone(UTC)
    while absolute - step > now:
        absolute -= step
    while absolute <= now:
        absolute += step
    return absolute if absolute != result else result


def newest_attempt(state_dir: Path, provider_ids: Iterable[str] = COLLECTED_IDS) -> datetime | None:
    """The newest ``attemptedAt`` among the collected records, or ``None`` with no data."""
    newest = None
    for provider in provider_ids:
        record = store.read_record(state_dir, provider)
        if record is None or record.attempted_at is None:
            continue
        if newest is None or record.attempted_at > newest:
            newest = record.attempted_at
    return newest


def collector_command() -> list[str]:
    """The collector as a child process: this interpreter, the collector module (§4).

    ``-P`` keeps the working directory off ``sys.path``, so a stray ``headroom`` package
    there cannot shadow the installed one.
    """
    return [sys.executable, "-P", "-m", "headroom.collector", "--log-to-stdout"]


def run_collector(
    deadline_sec: float,
    *,
    command: list[str] | None = None,
    log: TextIO | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    control: RunControl | None = None,
    grace: float = RUN_GRACE_SEC,
) -> None:
    """Run one collector pass as a child process and wait for it (§5).

    The child runs through the platform's process runner with one total deadline. At the
    deadline it is terminated (``Child.terminate(grace)``: ``SIGTERM``, so the collector
    stops its current CLI and exits, then its group is killed) and released. ``control``
    lets another thread terminate it the same way. The collector's own per-provider log
    lines (normalized, §4) are relayed to ``log``. Raises ``DeadlineReached`` on the
    deadline, ``CollectionStopped`` when stopped through ``control``,
    ``CollectionFailed`` on a non-zero exit, and ``OSError`` (or ``UnsupportedPlatform``)
    when the child cannot be started.
    """
    log = sys.stderr if log is None else log
    command = collector_command() if command is None else command
    child = platform.current().spawn(command, deadline=monotonic() + deadline_sec, stdin=False)
    output = b""
    try:
        if control is not None and not control.attach(child):
            child.terminate(grace)
            raise CollectionStopped
        try:
            output = child.read_all(MAX_LOG_BYTES)
            status = child.exit_status()
        except platform.DeadlineReached:
            child.terminate(grace)
            remaining = MAX_LOG_BYTES - len(output)
            if remaining > 0:
                with contextlib.suppress(
                    platform.DeadlineReached, platform.OutputTooLarge, OSError
                ):
                    output += child.read_all(remaining, deadline=monotonic() + DRAIN_DEADLINE_SEC)
            _relay(output, log)
            raise
    finally:
        if control is not None:
            control.detach()
        child.close()
    _relay(output, log)
    if control is not None and control.stopping():
        raise CollectionStopped
    if status != 0:
        raise CollectionFailed(f"collector exited with status {status}")


def _relay(output: bytes, log: TextIO) -> None:
    for raw in output.splitlines():
        line = "".join(c for c in raw.decode("ascii", "replace") if c.isprintable())
        if line:
            _write(log, line[:MAX_LOG_LINE])


def _write(log: TextIO, line: str) -> None:
    try:
        log.write(line + "\n")
        log.flush()
    except (OSError, ValueError):
        pass


@dataclass
class Run:
    """One collector run; ``done`` is set when it has finished, ``ok`` says how."""

    reason: str
    done: threading.Event = field(default_factory=threading.Event)
    ok: bool = False


class Scheduler:
    """Runs collections on the schedule, at start when data is stale, and on request.

    ``clock`` is the wall clock (aware UTC), ``wait(seconds)`` blocks up to ``seconds`` and
    returns ``True`` when the scheduler should stop; tests inject both.
    """

    def __init__(
        self,
        state_dir: Path,
        runner: Runner | None = None,
        *,
        interval_sec: int = COLLECT_INTERVAL_SEC,
        run_deadline_sec: float = RUN_DEADLINE_SEC,
        clock: Callable[[], datetime] = utc_now,
        local_tz: tzinfo | None = None,
        wait: Callable[[float], bool] | None = None,
        log: TextIO | None = None,
    ) -> None:
        self.state_dir = state_dir
        self.control = RunControl()
        # The default runner is stopped through ``control`` when the scheduler stops.
        self.runner = (
            functools.partial(run_collector, control=self.control, log=log)
            if runner is None
            else runner
        )
        self.interval_sec = interval_sec
        self.run_deadline_sec = run_deadline_sec
        self.clock = clock
        self.local_tz = local_tz
        self.log = log
        self._stop = threading.Event()
        self._wait = self._stop.wait if wait is None else wait
        self._lock = threading.Lock()
        self._current: Run | None = None
        self._thread: threading.Thread | None = None
        self._closed = False

    # --- Runs -----------------------------------------------------------------------------

    def start_or_join(self, reason: str) -> Run:
        """The run in progress, or a new run started now in its own thread."""
        with self._lock:
            if self._current is not None:
                return self._current
            if self._closed:
                run = Run(reason)  # Stopping: no new runs.
                run.done.set()
                return run
            run = self._current = Run(reason)
        thread = threading.Thread(target=self._execute, args=(run,), daemon=True)
        thread.start()
        return run

    def run_scheduled(self, reason: str = "scheduled") -> Run | None:
        """Start a run unless one is in progress; ``None`` means it was skipped."""
        with self._lock:
            busy = self._current is not None
        if busy:
            self._log(f"{reason} collection skipped: one is already running")
            return None
        return self.start_or_join(reason)

    def refresh(self, timeout: float) -> bool:
        """Start a run, or join the one in progress, and wait up to ``timeout``.

        ``True`` only if the run finished in time and succeeded.
        """
        run = self.start_or_join("refresh")
        return run.done.wait(timeout) and run.ok

    def running(self) -> bool:
        with self._lock:
            return self._current is not None

    def _execute(self, run: Run) -> None:
        self._log(f"collection started ({run.reason})")
        try:
            self.runner(self.run_deadline_sec)
        except platform.DeadlineReached:
            self._log("collection timed out; collector stopped")
        except CollectionStopped:
            self._log("collection stopped: the service is stopping")
        except Exception as exc:
            # Only the type: a message may carry a path or provider data.
            self._log(f"collection failed ({type(exc).__name__})")
        else:
            run.ok = True
            self._log("collection finished")
        finally:
            with self._lock:
                self._current = None
            run.done.set()

    # --- Schedule -------------------------------------------------------------------------

    def catch_up_due(self, now: datetime) -> bool:
        """At start: collect at once if there is no data or the newest attempt is stale."""
        newest = newest_attempt(self.state_dir)
        return newest is None or now - newest > timedelta(seconds=self.interval_sec)

    def loop(self) -> None:
        """Catch up, then run on every boundary until ``wait`` says stop."""
        now = self.clock()
        if self.catch_up_due(now):
            self.run_scheduled("catch-up")
        target = next_collect_at(now, self.local_tz, self.interval_sec)
        while True:
            remaining = (target - self.clock()).total_seconds()
            if self._wait(min(MAX_WAIT_SEC, max(0.0, remaining))):
                return
            now = self.clock()
            if now >= target:
                self.run_scheduled()
                target = next_collect_at(now, self.local_tz, self.interval_sec)
            elif target - now > timedelta(seconds=self.interval_sec):
                # The wall clock went back: aim at the next boundary from the new time.
                target = next_collect_at(now, self.local_tz, self.interval_sec)

    def start(self) -> None:
        """Run ``loop`` in a background thread."""
        self._stop.clear()
        self.control.reset()
        with self._lock:
            self._closed = False
        self._thread = threading.Thread(target=self._loop_safely, name="headroom-scheduler")
        self._thread.daemon = True
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the schedule, refuse new runs, and end the run in progress as at its
        deadline (``SIGTERM``, grace, group kill), waiting for it to finish."""
        self._stop.set()
        with self._lock:
            self._closed = True
            run = self._current
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
        self.control.stop(RUN_GRACE_SEC)
        if run is not None:
            run.done.wait(RUN_GRACE_SEC + timeout)

    def _loop_safely(self) -> None:
        try:
            self.loop()
        except Exception as exc:
            # The page's overdue indicator (§6) shows a stalled schedule.
            self._log(f"collection schedule stopped ({type(exc).__name__})")

    def _log(self, line: str) -> None:
        _write(sys.stderr if self.log is None else self.log, line)
