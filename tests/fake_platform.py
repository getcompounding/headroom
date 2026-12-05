"""A scripted, portable ``headroom.platform.Platform`` for tests on any OS.

It starts no process: ``spawn`` records the command and returns a ``FakeChild`` that
replays scripted stdout. File protection is recorded but
otherwise a no-op, so the shared store logic can run where no real implementation exists.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from headroom.platform import DeadlineReached, OutputTooLarge


class FakeChild:
    """Replays ``stdout``; ``hang`` makes every read hit the deadline."""

    def __init__(self, stdout: bytes = b"", status: int = 0, *, hang: bool = False) -> None:
        self.stdout = bytearray(stdout)
        self.status = status
        self.hang = hang
        self.sent = bytearray()
        self.closed = 0
        self.terminated: list[float] = []
        self.read_deadlines: list[float | None] = []

    def send(self, data: bytes) -> None:
        self.sent += data

    def read_line(self, max_bytes: int) -> bytes | None:
        if self.hang:
            raise DeadlineReached
        newline = self.stdout.find(b"\n")
        if newline < 0:
            if len(self.stdout) > max_bytes:
                raise OutputTooLarge
            return None
        line = bytes(self.stdout[:newline])
        del self.stdout[: newline + 1]
        return line

    def read_all(self, max_bytes: int, *, deadline: float | None = None) -> bytes:
        self.read_deadlines.append(deadline)
        if self.hang:
            raise DeadlineReached
        if len(self.stdout) > max_bytes:
            raise OutputTooLarge
        data = bytes(self.stdout)
        self.stdout.clear()
        return data

    def exit_status(self) -> int:
        if self.hang:
            raise DeadlineReached
        return self.status

    def terminate(self, grace: float) -> None:
        self.terminated.append(grace)
        self.hang = False

    def close(self) -> None:
        self.closed += 1


class FakePlatform:
    name = "fake"

    def __init__(
        self,
        *,
        child: FakeChild | None = None,
        spawn_error: OSError | None = None,
        on_spawn: Callable[[], None] | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self.child = child
        self.spawn_error = spawn_error
        self.on_spawn = on_spawn
        self.state_dir = state_dir
        self.spawned: list[tuple[tuple[str, ...], float, bool]] = []
        self.protected: list[int] = []

    def spawn(self, command: Sequence[str], *, deadline: float, stdin: bool) -> FakeChild:
        self.spawned.append((tuple(command), deadline, stdin))
        if self.spawn_error is not None:
            raise self.spawn_error
        if self.on_spawn is not None:
            self.on_spawn()
        if self.child is None:
            raise FileNotFoundError("no scripted child")
        return self.child

    def default_state_dir(self, env: Mapping[str, str]) -> Path:
        if self.state_dir is None:
            raise OSError("no default state directory in tests")
        return self.state_dir

    def make_private_dir(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)

    def protect_file(self, fd: int) -> None:
        self.protected.append(fd)
