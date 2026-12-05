"""Web service: usage API, rate-limited refresh and the static page (design §5).

The web service reads the collector's state files and the Claude Code feed file, and never
reads provider credentials or runs provider CLIs. The ``claude`` record is built from the
feed on every request (design §4.3), so it is as fresh as Claude Code's last report. It
also runs the collection schedule (``headroom.scheduler``): every collection, scheduled or
from Refresh, is the collector in a child process, started through one runner function
(``scheduler.run_collector``) that tests replace.
"""

from __future__ import annotations

import math
import mimetypes
import os
import threading
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from headroom import platform, scheduler, store
from headroom.adapters import claude
from headroom.models import NO_DATA_YET, PROVIDER_IDS, format_timestamp
from headroom.scheduler import COLLECT_INTERVAL_SEC, RUN_DEADLINE_SEC, next_collect_at, utc_now

BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = ("localhost", "127.0.0.1")
REFRESH_COOLDOWN_SEC = 30.0
REFRESH_TIMEOUT_SEC = 90.0
STATIC_DIR = Path(__file__).parent / "static"

MANIFEST_MEDIA_TYPE = "application/manifest+json"
# On every response (§5): the page may not be framed, and no response is MIME-sniffed.
SECURITY_HEADERS = {
    "x-frame-options": "DENY",
    "content-security-policy": "frame-ancestors 'none'",
    "x-content-type-options": "nosniff",
}
# Media types of the static page's files, pinned so they do not depend on the host's
# MIME database (the Windows registry maps ``.js`` and ``.woff2`` differently).
STATIC_MEDIA_TYPES: dict[str, str] = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "text/javascript",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".woff2": "font/woff2",
    ".txt": "text/plain",
    ".md": "text/markdown",
}

# Runs one collection given its total deadline in seconds; raises on failure.
CollectionRunner = Callable[[float], None]


@dataclass(frozen=True)
class Settings:
    port: int = DEFAULT_PORT
    allowed_hosts: tuple[str, ...] = DEFAULT_ALLOWED_HOSTS
    collect_interval_sec: int = COLLECT_INTERVAL_SEC
    refresh_cooldown_sec: float = REFRESH_COOLDOWN_SEC
    refresh_timeout_sec: float = REFRESH_TIMEOUT_SEC
    run_deadline_sec: float = RUN_DEADLINE_SEC
    collect: bool = True
    static_dir: Path = field(default=STATIC_DIR)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """``HEADROOM_PORT`` (default 8787), ``HEADROOM_ALLOWED_HOSTS`` (comma-separated) and
        ``HEADROOM_COLLECT`` (``off`` for a preview: no schedule, Refresh fails)."""
        env = os.environ if env is None else env
        port_text = env.get("HEADROOM_PORT", "").strip()
        port = int(port_text) if port_text else DEFAULT_PORT
        if not 1 <= port <= 65535:
            raise ValueError("HEADROOM_PORT is out of range")
        collect_text = env.get("HEADROOM_COLLECT", "").strip().lower()
        if collect_text not in ("", "on", "off"):
            raise ValueError("HEADROOM_COLLECT must be on or off")
        extra = [name.strip() for name in env.get("HEADROOM_ALLOWED_HOSTS", "").split(",")]
        hosts = list(DEFAULT_ALLOWED_HOSTS)
        for name in extra:
            if name and name not in hosts:
                hosts.append(name)
        return cls(port=port, allowed_hosts=tuple(hosts), collect=collect_text != "off")


def no_data_record(provider: str) -> dict[str, Any]:
    return {
        "provider": provider,
        "ok": False,
        "fetchedAt": None,
        "attemptedAt": None,
        "fiveHour": None,
        "weekly": None,
        "bankedResets": None,
        "error": NO_DATA_YET,
    }


def is_cross_site(headers: Mapping[str, str]) -> bool:
    """The §5 cross-site check for ``POST /api/refresh``. ``True`` means reject with 403."""
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None and fetch_site.strip().lower() not in ("same-origin", "none"):
        return True
    origin = headers.get("origin")
    if origin is None:
        return False
    origin_hp = _origin_host_port(origin)
    if origin_hp is None:
        return True
    origin_host, origin_port, default_port = origin_hp
    host_hp = _host_header_host_port(headers.get("host", ""), default_port)
    return host_hp is None or host_hp != (origin_host, origin_port)


_DEFAULT_PORTS = {"https": 443, "http": 80}


def _origin_host_port(origin: str) -> tuple[str, int, int] | None:
    """``(host, port, scheme default port)`` of a serialized origin, or ``None``."""
    try:
        parts = urlsplit(origin.strip())
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORTS or not parts.hostname:
            return None
        if parts.path not in ("", "/") or parts.query or parts.fragment or parts.username:
            return None
        default = _DEFAULT_PORTS[scheme]
        port = parts.port if parts.port is not None else default
    except ValueError:
        return None
    return parts.hostname.lower(), port, default


def _host_header_host_port(host: str, default_port: int) -> tuple[str, int] | None:
    try:
        parts = urlsplit("//" + host.strip())
        if not parts.hostname or parts.path or parts.query or parts.username:
            return None
        port = parts.port if parts.port is not None else default_port
    except ValueError:
        return None
    return parts.hostname.lower(), port


class _CachedStaticFiles(StaticFiles):
    """Static files with §5 cache headers and the web-manifest media type."""

    def file_response(
        self, full_path: Any, stat_result: os.stat_result, scope: Scope, status_code: int = 200
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        name = os.path.basename(str(full_path))
        if name == "index.html":
            response.headers["cache-control"] = "no-cache"
        else:
            response.headers["cache-control"] = "max-age=3600"
        if name.endswith(".webmanifest"):
            response.headers["content-type"] = MANIFEST_MEDIA_TYPE
        return response


def create_app(
    settings: Settings | None = None,
    state_dir: Path | None = None,
    *,
    clock: Callable[[], datetime] = utc_now,
    monotonic: Callable[[], float] = time.monotonic,
    collection_runner: CollectionRunner | None = None,
    local_tz: tzinfo | None = None,
    schedule_wait: Callable[[float], bool] | None = None,
) -> FastAPI:
    """Build the app. ``local_tz`` ``None`` means the server's local time zone.

    The collection schedule runs while the app's lifespan is active (under Uvicorn, or a
    ``TestClient`` used as a context manager) and ``settings.collect`` is on.
    ``collection_runner`` ``None`` means the collector child (``scheduler.run_collector``);
    ``schedule_wait`` replaces the schedule's sleep in tests (see ``Scheduler``).
    """
    settings = Settings() if settings is None else settings
    state_dir = store.resolve_state_dir() if state_dir is None else state_dir

    for extension, media_type in STATIC_MEDIA_TYPES.items():
        mimetypes.add_type(media_type, extension)

    collections = scheduler.Scheduler(
        state_dir,
        collection_runner,
        interval_sec=settings.collect_interval_sec,
        run_deadline_sec=settings.run_deadline_sec,
        clock=clock,
        local_tz=local_tz,
        wait=schedule_wait,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if settings.collect:
            collections.start()
        try:
            yield
        finally:
            collections.stop()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.scheduler = collections
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))

    @app.middleware("http")
    async def response_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        if request.url.path == "/api" or request.url.path.startswith("/api/"):
            response.headers["cache-control"] = "no-store"
        return response

    lock = threading.Lock()
    last_refresh: list[float | None] = [None]

    def usage_body() -> dict[str, Any]:
        now = clock()
        providers = []
        for provider in PROVIDER_IDS:
            if provider == claude.PROVIDER_ID:
                providers.append(claude.claude_record(state_dir, now).to_dict())
                continue
            record = store.read_record(state_dir, provider)
            providers.append(no_data_record(provider) if record is None else record.to_dict())
        return {
            "providers": providers,
            "collectIntervalSec": settings.collect_interval_sec,
            "nextCollectAt": format_timestamp(
                next_collect_at(now, local_tz, settings.collect_interval_sec)
            ),
        }

    @app.get("/api/usage")
    def usage() -> dict[str, Any]:
        return usage_body()

    @app.post("/api/refresh")
    def refresh(request: Request) -> Response:
        if is_cross_site(request.headers):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        with lock:
            now = monotonic()
            last = last_refresh[0]
            if last is not None and now - last < settings.refresh_cooldown_sec:
                retry = max(1, math.ceil(settings.refresh_cooldown_sec - (now - last)))
                return JSONResponse(
                    {"error": "cooldown", "retryAfterSec": retry},
                    status_code=429,
                    headers={"Retry-After": str(retry)},
                )
            last_refresh[0] = now
        # Starts a collection, or waits for the one already running (scheduled or not).
        if not settings.collect or not collections.refresh(settings.refresh_timeout_sec):
            return JSONResponse({"error": "refresh failed"}, status_code=502)
        return JSONResponse(usage_body())

    index_path = settings.static_dir / "index.html"

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    def index() -> Response:
        return FileResponse(index_path, headers={"Cache-Control": "no-cache"})

    app.mount("/", _CachedStaticFiles(directory=settings.static_dir), name="static")
    return app


def main() -> None:
    platform.exit_if_unsupported()
    import uvicorn

    settings = Settings.from_env()
    app = create_app(settings, store.resolve_state_dir())
    uvicorn.run(
        app,
        host=BIND_HOST,
        port=settings.port,
        proxy_headers=False,
        server_header=False,
    )
