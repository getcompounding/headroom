"""Normalized provider record (design §3) and the fixed error messages."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

PROVIDER_IDS: tuple[str, ...] = ("claude", "codex", "antigravity-gemini", "antigravity-3p")

TIMED_OUT = "timed out"
COMMAND_NOT_FOUND = "command not found"
COMMAND_FAILED = "command failed"
UNEXPECTED_RESPONSE = "unexpected response"

# Errors the collector may write.
ERRORS: frozenset[str] = frozenset(
    {
        TIMED_OUT,
        COMMAND_NOT_FOUND,
        COMMAND_FAILED,
        UNEXPECTED_RESPONSE,
    }
)
# Errors only the web service produces: a missing or unparsable state file, and a Claude Code
# feed that no interactive session has updated recently (design §3, §4.3).
NO_DATA_YET = "no data yet"
NO_RECENT_SESSION = "no recent session"
# Every error a served record may carry.
RECORD_ERRORS: frozenset[str] = ERRORS | {NO_DATA_YET, NO_RECENT_SESSION}


def format_timestamp(value: datetime) -> str:
    """ISO 8601 UTC with ``Z`` and whole seconds. Naive datetimes are taken as UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_timestamp(value: str) -> datetime:
    """Parse an ISO 8601 timestamp; raises ``ValueError`` when malformed or naive."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp without time zone")
    return parsed.astimezone(UTC)


def normalize_pct(value: float) -> float:
    """Clamp a percentage to 0-100 and round it to one decimal."""
    number = float(value)
    if math.isnan(number):
        raise ValueError("percentage is NaN")
    return round(min(100.0, max(0.0, number)), 1)


@dataclass(frozen=True)
class Window:
    used_pct: float
    resets_at: datetime | None

    def __post_init__(self) -> None:
        if isinstance(self.used_pct, bool) or not isinstance(self.used_pct, int | float):
            raise TypeError("usedPct is not a number")
        object.__setattr__(self, "used_pct", normalize_pct(self.used_pct))
        if self.resets_at is not None:
            _require_aware(self.resets_at, "resetsAt")

    def to_dict(self) -> dict[str, Any]:
        return {
            "usedPct": self.used_pct,
            "resetsAt": None if self.resets_at is None else format_timestamp(self.resets_at),
        }

    @classmethod
    def from_dict(cls, data: Any) -> Window:
        if not isinstance(data, dict):
            raise ValueError("window is not an object")
        used = data["usedPct"]
        if isinstance(used, bool) or not isinstance(used, int | float):
            raise ValueError("usedPct is not a number")
        resets = data["resetsAt"]
        if resets is not None and not isinstance(resets, str):
            raise ValueError("resetsAt is not a string")
        return cls(used, None if resets is None else parse_timestamp(resets))


@dataclass(frozen=True)
class BankedResets:
    count: int
    next_expires_at: datetime

    def __post_init__(self) -> None:
        if isinstance(self.count, bool) or not isinstance(self.count, int) or self.count < 1:
            raise ValueError("count is not a positive integer")
        _require_aware(self.next_expires_at, "nextExpiresAt")

    def to_dict(self) -> dict[str, Any]:
        return {"count": self.count, "nextExpiresAt": format_timestamp(self.next_expires_at)}

    @classmethod
    def from_dict(cls, data: Any) -> BankedResets:
        if not isinstance(data, dict):
            raise ValueError("bankedResets is not an object")
        count = data["count"]
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("count is not a positive integer")
        expires = data["nextExpiresAt"]
        if not isinstance(expires, str):
            raise ValueError("nextExpiresAt is not a string")
        return cls(count, parse_timestamp(expires))


@dataclass(frozen=True)
class Success:
    """An adapter's successful outcome for one provider id.

    A success always has a weekly window. The 5-hour window is ``None`` when the provider
    reports none (a plan with only a weekly limit). A window's ``resets_at`` may be ``None``.
    Invalid values raise here, inside the adapter's ``collect()``.
    """

    five_hour: Window | None
    weekly: Window
    banked_resets: BankedResets | None = None

    def __post_init__(self) -> None:
        if self.five_hour is not None and not isinstance(self.five_hour, Window):
            raise TypeError("fiveHour is not a Window")
        if not isinstance(self.weekly, Window):
            raise TypeError("a success needs a weekly window")
        if self.banked_resets is not None and not isinstance(self.banked_resets, BankedResets):
            raise TypeError("bankedResets is not BankedResets")


@dataclass(frozen=True)
class Failure:
    """An adapter's failed outcome for one provider id; ``error`` is one of ``ERRORS``."""

    error: str

    def __post_init__(self) -> None:
        if self.error not in ERRORS:
            raise ValueError("not a fixed error message")


Outcome = Success | Failure


@dataclass(frozen=True)
class ProviderRecord:
    provider: str
    ok: bool
    fetched_at: datetime | None
    attempted_at: datetime | None
    five_hour: Window | None
    weekly: Window | None
    banked_resets: BankedResets | None
    error: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "ok": self.ok,
            "fetchedAt": _ts_or_none(self.fetched_at),
            "attemptedAt": _ts_or_none(self.attempted_at),
            "fiveHour": None if self.five_hour is None else self.five_hour.to_dict(),
            "weekly": None if self.weekly is None else self.weekly.to_dict(),
            "bankedResets": None if self.banked_resets is None else self.banked_resets.to_dict(),
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ProviderRecord:
        """Validate a stored record; raises ``ValueError``/``KeyError``/``TypeError``."""
        if not isinstance(data, dict):
            raise ValueError("record is not an object")
        provider = data["provider"]
        ok = data["ok"]
        error = data["error"]
        if not isinstance(provider, str) or not isinstance(ok, bool):
            raise ValueError("bad provider or ok")
        if error is not None and not isinstance(error, str):
            raise ValueError("bad error")
        return cls(
            provider=provider,
            ok=ok,
            fetched_at=_parse_ts_or_none(data["fetchedAt"]),
            attempted_at=_parse_ts_or_none(data["attemptedAt"]),
            five_hour=None if data["fiveHour"] is None else Window.from_dict(data["fiveHour"]),
            weekly=None if data["weekly"] is None else Window.from_dict(data["weekly"]),
            banked_resets=(
                None
                if data["bankedResets"] is None
                else BankedResets.from_dict(data["bankedResets"])
            ),
            error=error,
        )


def success_record(provider: str, outcome: Success, now: datetime) -> ProviderRecord:
    return ProviderRecord(
        provider=provider,
        ok=True,
        fetched_at=now,
        attempted_at=now,
        five_hour=outcome.five_hour,
        weekly=outcome.weekly,
        banked_resets=outcome.banked_resets,
        error=None,
    )


def failure_record(
    provider: str, error: str, now: datetime, previous: ProviderRecord | None
) -> ProviderRecord:
    """Failure merge (§3): keep the previous good data, mark the attempt as failed."""
    if error not in ERRORS:
        raise ValueError("not a fixed error message")
    if previous is not None and previous.provider != provider:
        previous = None
    return ProviderRecord(
        provider=provider,
        ok=False,
        fetched_at=None if previous is None else previous.fetched_at,
        attempted_at=now,
        five_hour=None if previous is None else previous.five_hour,
        weekly=None if previous is None else previous.weekly,
        banked_resets=None if previous is None else previous.banked_resets,
        error=error,
    )


def _require_aware(value: Any, name: str) -> None:
    if not isinstance(value, datetime):
        raise TypeError(f"{name} is not a datetime")
    if value.tzinfo is None:
        raise ValueError(f"{name} has no time zone")


def _ts_or_none(value: datetime | None) -> str | None:
    return None if value is None else format_timestamp(value)


def _parse_ts_or_none(value: Any) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("timestamp is not a string")
    return parse_timestamp(value)
