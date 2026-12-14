"""Antigravity adapter (design §4.2): two records from one ``agy usage --json`` run.

``agy usage --json`` makes no LLM call. The child is started through the platform's
process runner (design §2.1) with stdin and stderr closed off; stdout is read until EOF (or
child exit) within the total deadline, which also bounds shutdown.

Nothing from the provider's output is logged or put into exceptions.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from headroom import platform as platforms
from headroom.models import (
    COMMAND_FAILED,
    COMMAND_NOT_FOUND,
    TIMED_OUT,
    UNEXPECTED_RESPONSE,
    Failure,
    Outcome,
    Success,
    Window,
    parse_timestamp,
)
from headroom.platform import DeadlineReached, OutputTooLarge, Platform

GEMINI = "antigravity-gemini"
THIRD_PARTY = "antigravity-3p"
COMMAND: tuple[str, ...] = ("agy", "usage", "--json")
DEADLINE_SEC = 20.0

# Record id -> (fiveHour bucket id, weekly bucket id). Each bucket must carry the window.
BUCKETS: dict[str, tuple[str, str]] = {
    GEMINI: ("gemini-5h", "gemini-weekly"),
    THIRD_PARTY: ("3p-5h", "3p-weekly"),
}
FIVE_HOUR_WINDOW = "5h"
WEEKLY_WINDOW = "weekly"

# An unused pool reports this reset time; agy 1.5.30 instead leaves `reset_time` out.
# Either, or a null `reset_time`, means no active window.
UNUSED_RESET = datetime(1970, 1, 1, tzinfo=UTC)

MAX_OUTPUT_BYTES = 4 * 1024 * 1024


class AntigravityAdapter:
    """Collects both Antigravity records.

    ``command``, ``deadline`` and ``platform`` (default: the current OS's, resolved each
    run) are injectable.
    """

    provider_ids: tuple[str, ...] = (GEMINI, THIRD_PARTY)

    def __init__(
        self,
        command: Sequence[str] = COMMAND,
        deadline: float = DEADLINE_SEC,
        *,
        platform: Platform | None = None,
    ) -> None:
        self.command = tuple(command)
        self.deadline = deadline
        self.platform = platform

    def collect(self) -> Mapping[str, Outcome]:
        stdout = self.run()
        if isinstance(stdout, Failure):
            return dict.fromkeys(self.provider_ids, stdout)
        return parse_output(stdout)

    def run(self) -> bytes | Failure:
        """Run the command once; return its stdout, or the failure that applies to both."""
        runner = self.platform or platforms.current()
        deadline = time.monotonic() + self.deadline
        try:
            child = runner.spawn(self.command, deadline=deadline, stdin=False)
        except FileNotFoundError:
            return Failure(COMMAND_NOT_FOUND)
        except OSError:
            return Failure(COMMAND_FAILED)
        try:
            stdout = child.read_all(MAX_OUTPUT_BYTES)
            status = child.exit_status()
        except DeadlineReached:
            return Failure(TIMED_OUT)
        except OutputTooLarge:
            return Failure(UNEXPECTED_RESPONSE)
        except OSError:
            return Failure(COMMAND_FAILED)
        finally:
            child.close()
        if status != 0:
            return Failure(COMMAND_FAILED)
        return stdout


def parse_output(stdout: bytes | str) -> dict[str, Outcome]:
    """Map ``agy usage --json`` stdout to one outcome per record id (never raises)."""
    unexpected = Failure(UNEXPECTED_RESPONSE)
    try:
        document = json.loads(stdout)
        buckets = _guarded_buckets(document)
    except (KeyError, TypeError, ValueError, OverflowError):
        return dict.fromkeys(BUCKETS, unexpected)
    return {record: _parse_record(buckets, ids) for record, ids in BUCKETS.items()}


def _guarded_buckets(document: Any) -> list[dict[str, Any]]:
    """Apply the guard (§4.2) and return every bucket object across all groups."""
    if not isinstance(document, dict):
        raise ValueError("not an object")
    command = document["command"]
    if (
        document["status"] != "SUCCESS"
        or type(document["num_turns"]) is not int
        or document["num_turns"] != 0
        or not isinstance(command, dict)
        or command["name"] != "usage"
    ):
        raise ValueError("guard failed")
    groups = command["data"]["groups"]
    if not isinstance(groups, list):
        raise ValueError("groups is not a list")
    buckets: list[dict[str, Any]] = []
    for group in groups:
        if isinstance(group, dict) and isinstance(group.get("buckets"), list):
            buckets.extend(b for b in group["buckets"] if isinstance(b, dict))
    return buckets


def _parse_record(buckets: list[dict[str, Any]], ids: tuple[str, str]) -> Outcome:
    five_hour_id, weekly_id = ids
    try:
        return Success(
            five_hour=_window(buckets, five_hour_id, FIVE_HOUR_WINDOW),
            weekly=_window(buckets, weekly_id, WEEKLY_WINDOW),
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return Failure(UNEXPECTED_RESPONSE)


def _window(buckets: list[dict[str, Any]], bucket_id: str, window: str) -> Window:
    matches = [b for b in buckets if b.get("id") == bucket_id]
    if len(matches) != 1:
        raise ValueError("bucket missing or duplicated")
    bucket = matches[0]
    if bucket.get("window") != window:
        raise ValueError("bucket window mismatch")
    remaining = bucket["remaining_fraction"]
    if isinstance(remaining, bool) or not isinstance(remaining, int | float):
        raise ValueError("remaining_fraction is not a number")
    used_pct = round((1 - remaining) * 100, 1)
    reset = bucket.get("reset_time")
    if reset is None:
        return Window(used_pct=used_pct, resets_at=None)
    if not isinstance(reset, str):
        raise ValueError("reset_time is not a string")
    resets_at = parse_timestamp(reset)
    return Window(used_pct=used_pct, resets_at=None if resets_at == UNUSED_RESET else resets_at)
