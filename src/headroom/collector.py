"""Collector runner and adapter interface (design §4).

Each adapter declares the provider ids it owns and returns one outcome per id. The runner
isolates adapters from each other, turns exceptions and missing outcomes into
``unexpected response`` records, and never logs exception messages (they may carry
provider data). It does not enforce timeouts; each adapter owns its own deadline.

``SIGTERM`` (how the web service stops a run at its deadline or at shutdown, §5) makes
``headroom-collect`` stop the provider CLI it is running, which runs in its own process
group where a kill of the collector's group cannot reach it, and exit with status 143
without writing the remaining records.
"""

from __future__ import annotations

import contextlib
import copy
import signal
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, TextIO

from headroom import platform, store
from headroom.adapters.antigravity import AntigravityAdapter
from headroom.adapters.codex import CodexAdapter
from headroom.models import (
    UNEXPECTED_RESPONSE,
    Failure,
    Outcome,
    Success,
    failure_record,
    success_record,
)
from headroom.platform import Child, Platform


class Adapter(Protocol):
    """A provider adapter: ``collect()`` returns an outcome for each id in ``provider_ids``."""

    provider_ids: tuple[str, ...]

    def collect(self) -> Mapping[str, Outcome]: ...


# Exit status after a stop request (128 + SIGTERM, as a shell reports it).
TERMINATED_STATUS = 143
# How long the current provider CLI gets to stop on a stop request before its group is
# killed. The web service allows the collector a few seconds in all (§5).
CLI_GRACE_SEC = 1.0


class Terminated(BaseException):
    """A stop request (``SIGTERM``). A ``BaseException``, so the runner's per-adapter
    isolation does not swallow it."""


# Registered adapters, run in this order (§2: Codex, Antigravity). Claude Code is not
# collected: its status-line feed is read by the web service on each request (§4.3).
ADAPTERS: list[Adapter] = [CodexAdapter(), AntigravityAdapter()]


def utc_now() -> datetime:
    return datetime.now(UTC)


def run(
    adapters: Sequence[Adapter],
    state_dir: Path,
    *,
    clock: Callable[[], datetime] = utc_now,
    log: TextIO | None = None,
) -> int:
    """Run every adapter and write one record per provider id. Returns the exit code."""
    log = sys.stderr if log is None else log
    try:
        store.ensure_state_dir(state_dir)
    except OSError as exc:
        _log(log, f"headroom-collect cannot create state directory ({type(exc).__name__})")
        return 1

    exit_code = 0
    for adapter in adapters:
        try:
            outcomes = adapter.collect()
            exception_type = None
        except Exception as exc:
            outcomes = {}
            exception_type = type(exc).__name__
        if not isinstance(outcomes, Mapping):
            outcomes = {}

        for provider in adapter.provider_ids:
            outcome = outcomes.get(provider)
            suffix = ""
            if not isinstance(outcome, Success | Failure):
                outcome = Failure(UNEXPECTED_RESPONSE)
                if exception_type is not None:
                    suffix = f" ({exception_type})"
            if not _record(state_dir, provider, outcome, suffix, clock(), log):
                exit_code = 1
    return exit_code


def _record(
    state_dir: Path, provider: str, outcome: Outcome, suffix: str, now: datetime, log: TextIO
) -> bool:
    """Build, log and write one provider's record. Returns ``False`` if it was not written."""
    record = None
    if isinstance(outcome, Success):
        try:
            record = success_record(provider, outcome, now)
            record.to_dict()  # Serializable, so the write cannot fail on the data itself.
        except Exception as exc:
            record = None
            outcome = Failure(UNEXPECTED_RESPONSE)
            suffix = f" ({type(exc).__name__})"
    if record is None:
        assert isinstance(outcome, Failure)
        record = failure_record(
            provider, outcome.error, now, store.read_record(state_dir, provider)
        )

    if isinstance(outcome, Success):
        _log(log, f"{provider} ok")
    else:
        _log(log, f"{provider} {outcome.error}{suffix}")

    try:
        store.write_record(state_dir, record)
    except Exception as exc:
        _log(log, f"{provider} not saved ({type(exc).__name__})")
        return False
    return True


def _log(log: TextIO, line: str) -> None:
    log.write(line + "\n")
    log.flush()


class StopOnRequest:
    """A ``Platform`` proxy for the adapters: once ``stopping`` is set, closing a child
    first terminates it (``Child.terminate``), so a stop request ends the current CLI at
    once instead of waiting out the adapter's deadline in ``close``.

    Also tracks every spawned child not yet closed and defers raising ``Terminated`` while
    ``inner.spawn`` is in progress, so a ``SIGTERM`` landing during ``spawn`` (after
    ``fork``) or before the adapter's ``try:`` still terminates and closes the new child
    in ``run_until_stopped`` without modifying the OS signal mask that the child inherits.
    """

    def __init__(self, inner: Platform, grace: float = CLI_GRACE_SEC) -> None:
        self.inner = inner
        self.grace = grace
        self.stopping = False
        self._spawning = False
        self._deferred = False
        self._open: list[_StoppableChild] = []

    def request_stop(self) -> None:
        """Record a stop request and raise ``Terminated`` unless a spawn is in progress."""
        if self.stopping:
            return
        self.stopping = True
        if self._spawning:
            self._deferred = True
            return
        raise Terminated

    def spawn(self, command: Sequence[str], *, deadline: float, stdin: bool) -> Child:
        self._spawning = True
        try:
            wrapped = _StoppableChild(
                self.inner.spawn(command, deadline=deadline, stdin=stdin), self
            )
            self._open.append(wrapped)
        finally:
            self._spawning = False
            if self._deferred:
                self._deferred = False
                raise Terminated
        return wrapped

    def _discard(self, child: _StoppableChild) -> None:
        with contextlib.suppress(ValueError):
            self._open.remove(child)

    def close_open(self) -> None:
        """Terminate (when stopping) and close every tracked child not yet closed."""
        for child in list(self._open):
            child.close()

    def __getattr__(self, name: str):
        return getattr(self.inner, name)


class _StoppableChild:
    def __init__(self, child: Child, owner: StopOnRequest) -> None:
        self.child = child
        self.owner = owner
        self._closed = False

    def send(self, data: bytes) -> None:
        self.child.send(data)

    def read_line(self, max_bytes: int) -> bytes | None:
        return self.child.read_line(max_bytes)

    def read_all(self, max_bytes: int, *, deadline: float | None = None) -> bytes:
        return self.child.read_all(max_bytes, deadline=deadline)

    def exit_status(self) -> int:
        return self.child.exit_status()

    def terminate(self, grace: float) -> None:
        self.child.terminate(grace)

    def close(self) -> None:
        if self._closed:
            return
        try:
            if self.owner.stopping:
                self.child.terminate(self.owner.grace)
        except Terminated:
            # Stop arrived before ``self.child.close`` ran: terminate first so ``close``
            # does not wait out the adapter's deadline.
            self.child.terminate(self.owner.grace)
            raise
        finally:
            try:
                # A stop request arriving during this wait still kills and releases the
                # child (``Child.close`` kills in ``finally``).
                self.child.close()
            finally:
                self._closed = True
                self.owner._discard(self)


def stoppable_adapters(adapters: Sequence[Adapter], stopper: StopOnRequest) -> list[Adapter]:
    """Copies of ``adapters`` that start their CLIs through ``stopper``. An adapter given
    its own platform (tests) keeps it."""
    result = []
    for adapter in adapters:
        if getattr(adapter, "platform", "") is None:
            adapter = copy.copy(adapter)
            adapter.platform = stopper  # type: ignore[attr-defined]
        result.append(adapter)
    return result


def install_stop_handler(stopper: StopOnRequest) -> None:
    """On the first ``SIGTERM``, set ``stopper.stopping`` and raise ``Terminated``
    (deferred until ``spawn`` finishes if one is in progress)."""

    def on_stop(signum, frame) -> None:
        stopper.request_stop()

    signal.signal(signal.SIGTERM, on_stop)


def run_until_stopped(
    adapters: Sequence[Adapter], state_dir: Path, *, log: TextIO, stopper: StopOnRequest
) -> int:
    """``run`` with stop handling; returns the exit code (``TERMINATED_STATUS`` if stopped)."""
    try:
        return run(stoppable_adapters(adapters, stopper), state_dir, log=log)
    except Terminated:
        stopper.stopping = True
        stopper.close_open()
        _log(log, "headroom-collect stopped")
        return TERMINATED_STATUS


def main(argv: Sequence[str] | None = None) -> None:
    """``headroom-collect``: one pass. ``--log-to-stdout`` writes the log lines to stdout
    instead of stderr; the web service runs the collector that way and relays them (§5)."""
    platform.exit_if_unsupported()
    args = sys.argv[1:] if argv is None else argv
    log = sys.stdout if "--log-to-stdout" in args else sys.stderr
    stopper = StopOnRequest(platform.current())
    install_stop_handler(stopper)
    sys.exit(run_until_stopped(ADAPTERS, store.resolve_state_dir(), log=log, stopper=stopper))


if __name__ == "__main__":
    main()
