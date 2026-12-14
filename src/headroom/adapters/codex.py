"""Codex adapter (design §4.1): rate limits from ``codex app-server`` over stdio JSON-RPC.

The child is started through the platform's process runner (design §2.1), which bounds
every read and the shutdown by the total deadline. Stdout is read line by line; stderr is
discarded. Once the ``id: 2`` reply has been parsed the outcome is final and the remaining
deadline only bounds shutdown: close stdin, wait for the child to exit, then kill it and
everything it started.

Nothing from the provider's output is logged or put into exceptions.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from headroom import __version__
from headroom import platform as platforms
from headroom.models import (
    COMMAND_FAILED,
    COMMAND_NOT_FOUND,
    TIMED_OUT,
    UNEXPECTED_RESPONSE,
    BankedResets,
    Failure,
    Outcome,
    Success,
    Window,
)
from headroom.platform import Child, DeadlineReached, OutputTooLarge, Platform

PROVIDER_ID = "codex"
COMMAND: tuple[str, ...] = ("codex", "app-server")
DEADLINE_SEC = 20.0

FIVE_HOUR_MINS = 300
WEEKLY_MINS = 10080

# A single stdout line longer than this (without a newline) is not a reply we understand.
MAX_LINE_BYTES = 4 * 1024 * 1024

REQUESTS: tuple[dict[str, Any], ...] = (
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"clientInfo": {"name": "headroom", "version": __version__}},
    },
    {"jsonrpc": "2.0", "method": "initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read"},
)


class CodexAdapter:
    """Collects the ``codex`` record.

    ``command``, ``deadline`` and ``platform`` (default: the current OS's, resolved each
    run) are injectable for tests.
    """

    provider_ids: tuple[str, ...] = (PROVIDER_ID,)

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
        return {PROVIDER_ID: self.fetch()}

    def fetch(self) -> Outcome:
        runner = self.platform or platforms.current()
        deadline = time.monotonic() + self.deadline
        try:
            child = runner.spawn(self.command, deadline=deadline, stdin=True)
        except FileNotFoundError:
            return Failure(COMMAND_NOT_FOUND)
        except OSError:
            return Failure(COMMAND_FAILED)
        try:
            return _converse(child)
        finally:
            child.close()


def parse_reply(result: Any) -> Outcome:
    """Map the ``result`` of the ``id: 2`` reply to an outcome (never raises)."""
    try:
        return _parse_result(result)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return Failure(UNEXPECTED_RESPONSE)


def _parse_result(result: Any) -> Success:
    if not isinstance(result, dict):
        raise ValueError("result is not an object")
    rate_limits = result["rateLimits"]
    if not isinstance(rate_limits, dict):
        raise ValueError("rateLimits is not an object")

    # A slot that is missing or null holds no window. Any other slot must be a window
    # with a known duration, so a 5-hour window in a shape we don't recognise is never
    # mistaken for a plan without one.
    windows: dict[int, Window] = {}
    for key in ("primary", "secondary"):
        raw = rate_limits.get(key)
        if raw is None:
            continue
        if not isinstance(raw, dict):
            raise ValueError("window is not an object")
        mins = raw.get("windowDurationMins")
        if not _is_number(mins) or mins not in (FIVE_HOUR_MINS, WEEKLY_MINS):
            raise ValueError("unknown window duration")
        if mins in windows:
            raise ValueError("two windows with the same duration")
        windows[mins] = _parse_window(raw)
    # The weekly window is required; plans with only a weekly limit have no 5-hour window.
    five_hour = windows.get(FIVE_HOUR_MINS)
    weekly = windows[WEEKLY_MINS]

    return Success(five_hour=five_hour, weekly=weekly, banked_resets=_parse_banked(result))


def _parse_window(raw: dict[str, Any]) -> Window:
    used = raw["usedPercent"]
    if not _is_number(used):
        raise ValueError("usedPercent is not a number")
    resets = raw.get("resetsAt")
    return Window(used_pct=used, resets_at=None if resets is None else _epoch(resets))


def _parse_banked(result: dict[str, Any]) -> BankedResets | None:
    container = result.get("rateLimitResetCredits")
    if container is None:
        return None
    if not isinstance(container, dict):
        raise ValueError("rateLimitResetCredits is not an object")
    credits = container.get("credits")
    if credits is None:
        return None
    if not isinstance(credits, list):
        raise ValueError("credits is not a list")
    # Count the filtered list; ``availableCount`` is not trusted.
    expiries = [
        _epoch(credit["expiresAt"])
        for credit in credits
        if isinstance(credit, dict) and credit.get("status") == "available"
    ]
    if not expiries:
        return None
    return BankedResets(count=len(expiries), next_expires_at=min(expiries))


def _epoch(value: Any) -> datetime:
    if not _is_number(value):
        raise ValueError("timestamp is not a number")
    return datetime.fromtimestamp(value, UTC)


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _converse(child: Child) -> Outcome:
    """Send the requests and read until the ``id: 2`` reply, an error, EOF or the deadline."""
    try:
        # Keep stdin open afterwards: closing it makes the server exit early.
        child.send(b"".join(json.dumps(request).encode() + b"\n" for request in REQUESTS))
    except OSError:
        return Failure(COMMAND_FAILED)

    while True:
        try:
            line = child.read_line(MAX_LINE_BYTES)
        except DeadlineReached:
            return Failure(TIMED_OUT)
        except OutputTooLarge:
            return Failure(UNEXPECTED_RESPONSE)
        if line is None:
            # EOF, or the child exited: it will never reply.
            return Failure(COMMAND_FAILED)
        outcome = _handle_line(line)
        if outcome is not None:
            return outcome


def _handle_line(line: bytes) -> Outcome | None:
    """Return the final outcome this line decides, or ``None`` to keep reading."""
    if not line.strip():
        return None
    try:
        message = json.loads(line)
    except ValueError:
        return Failure(UNEXPECTED_RESPONSE)
    if not isinstance(message, dict):
        return None
    message_id = message.get("id")
    if type(message_id) is not int:
        return None
    if message_id == 1:
        return Failure(UNEXPECTED_RESPONSE) if "error" in message else None
    if message_id == 2:
        if "error" in message:
            return Failure(UNEXPECTED_RESPONSE)
        return parse_reply(message.get("result"))
    return None
