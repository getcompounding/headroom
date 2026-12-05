"""State directory, atomic record files and the last-good failure merge (design §2, §3)."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from headroom import platform
from headroom.models import ProviderRecord, failure_record


def resolve_state_dir(env: Mapping[str, str] | None = None) -> Path:
    """The state directory (§2).

    ``$HEADROOM_STATE_DIR``, else the platform's default (§2.1).
    """
    env = os.environ if env is None else env
    explicit = env.get("HEADROOM_STATE_DIR")
    if explicit:
        return Path(explicit).expanduser()
    return platform.current().default_state_dir(env)


def ensure_state_dir(path: Path) -> Path:
    """Create the state directory (and parents), restricted to the current user."""
    platform.current().make_private_dir(path)
    return path


def record_path(state_dir: Path, provider: str) -> Path:
    return state_dir / f"{provider}.json"


def write_record(state_dir: Path, record: ProviderRecord) -> Path:
    """Write a provider's record atomically and owner-only (see ``write_json``)."""
    return write_json(state_dir, record_path(state_dir, record.provider).name, record.to_dict())


def write_json(state_dir: Path, name: str, data: Any) -> Path:
    """Write ``data`` as ``state_dir/name`` atomically: temp file in ``state_dir``, fsync,
    ``os.replace``; owner-only through the platform."""
    target = state_dir / name
    text = json.dumps(data, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=state_dir, prefix=f".{target.stem}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            platform.current().protect_file(handle.fileno())
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise
    _fsync_dir(state_dir)
    return target


def read_record(state_dir: Path, provider: str) -> ProviderRecord | None:
    """The stored record for ``provider``, or ``None`` if missing, unparsable or not its own."""
    try:
        raw = record_path(state_dir, provider).read_text(encoding="utf-8")
        record = ProviderRecord.from_dict(json.loads(raw))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if record.provider != provider:
        return None
    return record


def write_failure(state_dir: Path, provider: str, error: str, now: datetime) -> ProviderRecord:
    """Merge a failure over the last good data (if any) and write it."""
    record = failure_record(provider, error, now, read_record(state_dir, provider))
    write_record(state_dir, record)
    return record


def _fsync_dir(path: Path) -> None:
    """Make the rename durable where directories can be opened (best effort elsewhere)."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
