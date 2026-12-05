"""Platform seams: every OS-specific operation Headroom needs (design §2.1).

The rest of the package is portable and reaches the operating system only through the
``Platform`` interface below. ``current()`` picks the implementation for ``sys.platform``;
only Linux has one (``headroom.platform.linux``). A port to another OS adds one module that
implements every member of ``Platform`` and one entry in ``for_os``.

Implementation modules are imported lazily, so ``import headroom`` and every module that
uses this interface import on any OS; POSIX-only calls live inside the implementation.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

UNSUPPORTED_MESSAGE = "Headroom supports Linux only for now; see docs/porting.md"


class UnsupportedPlatform(Exception):
    """No implementation exists for this operating system."""


class DeadlineReached(Exception):
    """The child's total deadline passed before the requested output was complete."""


class OutputTooLarge(Exception):
    """The child's output exceeded the caller's limit."""


class Child(Protocol):
    """A child process (a provider CLI, or the collector) started by ``Platform.spawn``,
    bounded by one total deadline.

    Every method that waits stops at the deadline given to ``spawn``. Nothing from the
    child's output is logged by an implementation.
    """

    def send(self, data: bytes) -> None:
        """Write ``data`` to the child's stdin and flush it, keeping stdin open.

        Raises ``OSError`` if the write fails.
        """
        ...

    def read_line(self, max_bytes: int) -> bytes | None:
        """The next stdout line without its newline, or ``None`` at end of output.

        End of output is stdout EOF, or the child having exited with no output pending
        (even if a leftover grandchild still holds stdout open). Raises
        ``DeadlineReached``, or ``OutputTooLarge`` when more than ``max_bytes`` arrive
        without a newline.
        """
        ...

    def read_all(self, max_bytes: int, *, deadline: float | None = None) -> bytes:
        """All of stdout, until EOF or until the child has exited and no output is pending.

        ``deadline`` overrides the child's own deadline for this call (used to drain
        remaining output after ``terminate``). Bytes already read before
        ``DeadlineReached`` stay buffered for a follow-up drain. Raises ``DeadlineReached``
        or ``OutputTooLarge``.
        """
        ...

    def exit_status(self) -> int:
        """Wait for the child to exit and return its status (negative for a signal).

        Raises ``DeadlineReached``.
        """
        ...

    def terminate(self, grace: float) -> None:
        """Stop the child early: ask it and its process group to stop (``SIGTERM`` on
        Linux), wait up to ``grace`` seconds for the child to exit, then kill the group.

        Used to end a run before its deadline would (the web service's collector run at
        its deadline or at shutdown, §5; the collector's current CLI when it is asked to
        stop, §4). It gives the child a chance to stop what *it* started, which a group
        kill cannot reach when those run in their own groups. It does not release the
        child: ``close`` is still called. Safe to call from another thread while a read
        is in progress, and does nothing once ``close`` has released the child.
        """
        ...

    def close(self) -> None:
        """Close stdin, wait for the child to exit until the deadline, then kill the child
        and everything in its process group, and release it. The kill and release happen
        even if the wait is interrupted. Always called exactly once."""
        ...


class Platform(Protocol):
    """The OS-specific operations, one group per seam (design §2.1)."""

    name: str

    # Process runner (design §4, §5): provider CLIs, and the collector run by the web service.
    def spawn(self, command: Sequence[str], *, deadline: float, stdin: bool) -> Child:
        """Start ``command`` with stdout piped, stderr discarded, and stdin piped when
        ``stdin`` is true (otherwise empty). ``deadline`` is a ``time.monotonic()`` value
        bounding every later call on the child, including ``close``.

        Raises ``FileNotFoundError`` when the command does not exist and ``OSError`` when
        it cannot be started.
        """
        ...

    # State location and file protection (design §2, §3).
    def default_state_dir(self, env: Mapping[str, str]) -> Path:
        """The state directory when ``$HEADROOM_STATE_DIR`` is not set."""
        ...

    def make_private_dir(self, path: Path) -> None:
        """Create ``path`` (and parents) if needed and restrict it to the current user."""
        ...

    def protect_file(self, fd: int) -> None:
        """Restrict the open file ``fd`` to the current user."""
        ...


def for_os(name: str) -> Platform:
    """The implementation for a ``sys.platform`` value; raises ``UnsupportedPlatform``."""
    if name == "linux":
        from headroom.platform import linux

        return linux.PLATFORM
    raise UnsupportedPlatform(UNSUPPORTED_MESSAGE)


def current() -> Platform:
    """The implementation for this OS; raises ``UnsupportedPlatform``."""
    return for_os(sys.platform)


def exit_if_unsupported() -> None:
    """At an entry point's start: print one line and exit 1 on an OS with no implementation."""
    try:
        for_os(sys.platform)
    except UnsupportedPlatform:
        sys.stderr.write(UNSUPPORTED_MESSAGE + "\n")
        sys.stderr.flush()
        sys.exit(1)
