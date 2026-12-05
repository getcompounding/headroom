"""Linux implementation of the platform seams (design §2.1).

- **Process runner:** children run in their own session and process group
  (``start_new_session=True``), so the group id is the child's pid. A child is never reaped
  before ``killpg``, so that group id cannot have been reused when it is killed. Stdout is
  read through ``selectors`` with the deadline enforced, never an unbounded ``read()``.
- **State location and protection:** ``$XDG_STATE_HOME/headroom``, else
  ``~/.local/state/headroom``; directory mode ``0700``, file mode ``0600``.
- **Start at login:** ``systemd/headroom.service`` and ``scripts/install-units.sh``
  (design §7); not called from Python.

Nothing from a child's output is logged here.
"""

from __future__ import annotations

import contextlib
import os
import selectors
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from headroom.platform import DeadlineReached, OutputTooLarge

# How often to check whether the child has exited while waiting for output or shutdown.
POLL_SEC = 0.05
READ_CHUNK = 65536

DIR_MODE = 0o700
FILE_MODE = 0o600


def has_exited(pid: int) -> bool:
    """Whether the child has exited, without reaping it (so its group id stays reserved)."""
    try:
        status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return True
    return status is not None


class LinuxChild:
    """A child in its own process group; see ``headroom.platform.Child``."""

    def __init__(self, proc: subprocess.Popen[bytes], deadline: float) -> None:
        self.proc = proc
        self.deadline = deadline
        self._buffer = bytearray()
        # Guards the group signals against the reap in ``close``: once the child is
        # reaped its pid (the group id) may be reused, so nothing is signalled after that.
        # Reentrant, so a signal handler in the same thread cannot deadlock on it.
        self._lock = threading.RLock()
        self._released = False

    @property
    def pid(self) -> int:
        return self.proc.pid

    def send(self, data: bytes) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def read_line(self, max_bytes: int) -> bytes | None:
        assert self.proc.stdout is not None
        fd = self.proc.stdout.fileno()
        buffer = self._buffer
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while True:
                newline = buffer.find(b"\n")
                if newline >= 0:
                    line = bytes(buffer[:newline])
                    del buffer[: newline + 1]
                    return line
                if len(buffer) > max_bytes:
                    raise OutputTooLarge

                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise DeadlineReached
                if not selector.select(min(remaining, POLL_SEC)):
                    # No output pending: a child that has exited will write no more, even
                    # if a leftover grandchild still holds stdout open.
                    if has_exited(self.proc.pid):
                        return None
                    continue
                chunk = os.read(fd, READ_CHUNK)
                if not chunk:
                    return None
                buffer += chunk

    def read_all(self, max_bytes: int, *, deadline: float | None = None) -> bytes:
        """Read stdout until EOF, or until the child has exited and no output is pending.

        The second condition stops a leftover grandchild that still holds stdout open from
        keeping the read going. Bytes already read stay in ``self._buffer`` if
        ``DeadlineReached`` is raised, so a caller that stops the child can pass a short
        ``deadline`` to drain what it wrote before and while stopping.
        """
        assert self.proc.stdout is not None
        limit = self.deadline if deadline is None else deadline
        fd = self.proc.stdout.fileno()
        output = self._buffer
        if len(output) > max_bytes:
            raise OutputTooLarge
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while True:
                remaining = limit - time.monotonic()
                if remaining <= 0:
                    raise DeadlineReached
                if not selector.select(min(remaining, POLL_SEC)):
                    if has_exited(self.proc.pid):
                        # The child may have written just before exiting: take what is
                        # already in the pipe, without waiting on a lingering grandchild.
                        while selector.select(0):
                            chunk = os.read(fd, READ_CHUNK)
                            if not chunk:
                                break
                            output += chunk
                            if len(output) > max_bytes:
                                raise OutputTooLarge
                        data = bytes(output)
                        output.clear()
                        return data
                    continue
                chunk = os.read(fd, READ_CHUNK)
                if not chunk:
                    data = bytes(output)
                    output.clear()
                    return data
                output += chunk
                if len(output) > max_bytes:
                    raise OutputTooLarge

    def exit_status(self) -> int:
        """Wait for the child to exit and return its status without reaping it."""
        while True:
            try:
                result = os.waitid(os.P_PID, self.proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                return -1  # Not our child any more; its status is unknown.
            if result is not None:
                if result.si_code == os.CLD_EXITED:
                    return result.si_status
                return -result.si_status
            if time.monotonic() >= self.deadline:
                raise DeadlineReached
            time.sleep(POLL_SEC)

    def _signal_group(self, signum: int) -> bool:
        """Signal the child's group unless it has been released; ``False`` if it has."""
        with self._lock:
            if self._released:
                return False
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.proc.pid, signum)
            return True

    def terminate(self, grace: float) -> None:
        """``SIGTERM`` to the group, wait up to ``grace`` for the child, then ``SIGKILL``."""
        if not self._signal_group(signal.SIGTERM):
            return
        end = time.monotonic() + grace
        while not has_exited(self.proc.pid) and time.monotonic() < end:
            time.sleep(POLL_SEC)
        self._signal_group(signal.SIGKILL)

    def close(self) -> None:
        """Close stdin, wait for exit until the deadline, then kill the process group and reap.

        The kill and reap are in ``finally``, so an exception during the wait (such as the
        collector's stop request, §4) still ends the child.
        """
        proc = self.proc
        try:
            if proc.stdin is not None:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
            while not has_exited(proc.pid) and time.monotonic() < self.deadline:
                time.sleep(POLL_SEC)
        finally:
            with self._lock:
                if not self._released:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=2)
                    self._released = proc.returncode is not None
            if proc.stdout is not None:
                proc.stdout.close()


class LinuxPlatform:
    """``headroom.platform.Platform`` for Linux."""

    name = "linux"

    def spawn(self, command: Sequence[str], *, deadline: float, stdin: bool) -> LinuxChild:
        proc = subprocess.Popen(
            tuple(command),
            stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return LinuxChild(proc, deadline)

    def default_state_dir(self, env: Mapping[str, str]) -> Path:
        """``$XDG_STATE_HOME/headroom``, else ``~/.local/state/headroom``."""
        xdg = env.get("XDG_STATE_HOME")
        if xdg:
            return Path(xdg).expanduser() / "headroom"
        return Path.home() / ".local" / "state" / "headroom"

    def make_private_dir(self, path: Path) -> None:
        """Create with mode ``0700`` and tighten an existing directory to ``0700``."""
        path.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
        os.chmod(path, DIR_MODE)

    def protect_file(self, fd: int) -> None:
        os.fchmod(fd, FILE_MODE)


PLATFORM = LinuxPlatform()
