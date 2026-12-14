import dataclasses
import logging
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fake_platform import FakeChild, FakePlatform
from fastapi.testclient import TestClient

from headroom import platform, store, web
from headroom.models import BankedResets, ProviderRecord, Window

# A zone whose 10-minute boundaries differ from UTC's, so "local" is really exercised.
NEPAL = timezone(timedelta(hours=5, minutes=45))
FAKE_SECRET = "sk-fake-SECRET-token-0123456789"
ORDER = ["claude", "codex", "antigravity-gemini", "antigravity-3p"]


def local(hour: int, minute: int, second: int = 0, micro: int = 0) -> datetime:
    return datetime(2026, 12, 3, hour, minute, second, micro, tzinfo=NEPAL)


def record(provider: str, used: float = 25.0) -> ProviderRecord:
    when = datetime(2026, 12, 3, 13, 0, 0, tzinfo=UTC)
    return ProviderRecord(
        provider=provider,
        ok=True,
        fetched_at=when,
        attempted_at=when,
        five_hour=Window(used, when + timedelta(hours=2)),
        weekly=Window(used / 2, None),
        banked_resets=(BankedResets(2, when + timedelta(days=5)) if provider == "codex" else None),
        error=None,
    )


class Runner:
    def __init__(self, error: BaseException | None = None, hook=None):
        self.calls: list[float] = []
        self.error = error
        self.hook = hook

    def __call__(self, timeout: float) -> None:
        self.calls.append(timeout)
        if self.hook is not None:
            self.hook()
        if self.error is not None:
            raise self.error


class Clock:
    def __init__(self, value: float = 1000.0):
        self.value = value

    def __call__(self) -> float:
        return self.value


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    store.ensure_state_dir(path)
    return path


def make_client(
    state_dir: Path,
    *,
    runner: Runner | None = None,
    monotonic: Clock | None = None,
    now: datetime | None = None,
    settings: web.Settings | None = None,
    host: str = "localhost",
) -> tuple[TestClient, Runner, Clock]:
    runner = Runner() if runner is None else runner
    monotonic = Clock() if monotonic is None else monotonic
    now = local(18, 47) if now is None else now
    app = web.create_app(
        settings,
        state_dir,
        clock=lambda: now,
        monotonic=monotonic,
        collection_runner=runner,
        local_tz=NEPAL,
    )
    return TestClient(app, base_url=f"http://{host}"), runner, monotonic


# AC1 — usage


def test_usage_returns_four_records_in_card_order(state_dir):
    for provider in reversed(ORDER):
        store.write_record(state_dir, record(provider))
    client, _, _ = make_client(state_dir)

    response = client.get("/api/usage")

    assert response.status_code == 200
    body = response.json()
    assert [p["provider"] for p in body["providers"]] == ORDER
    assert body["providers"][1] == record("codex").to_dict()
    assert body["collectIntervalSec"] == 600
    assert response.headers["cache-control"] == "no-store"


def test_weekly_only_record_is_served_with_null_five_hour(state_dir):
    # A plan with only a weekly limit (issue #6): served as stored, fiveHour null, still ok.
    weekly_only = dataclasses.replace(record("codex"), five_hour=None)
    store.write_record(state_dir, weekly_only)
    client, _, _ = make_client(state_dir)

    served = client.get("/api/usage").json()["providers"][1]

    assert served == weekly_only.to_dict()
    assert served["ok"] is True and served["fiveHour"] is None
    assert served["weekly"] is not None and served["bankedResets"]["count"] == 2


@pytest.mark.parametrize(
    ("now", "expected_local"),
    [
        (local(18, 47), local(18, 50)),
        (local(18, 50), local(19, 0)),
        (local(18, 49, 59, 999999), local(18, 50)),
        (local(23, 55), local(0, 0) + timedelta(days=1)),
    ],
)
def test_next_collect_at_is_next_local_ten_minute_boundary(state_dir, now, expected_local):
    client, _, _ = make_client(state_dir, now=now)

    body = client.get("/api/usage").json()

    expected = expected_local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert body["nextCollectAt"] == expected
    # Local 18:50 in UTC+05:45 is 13:05Z: not a UTC 10-minute boundary.
    if now == local(18, 47):
        assert body["nextCollectAt"] == "2026-12-03T13:05:00Z"


def test_next_collect_at_defaults_to_server_local_time():
    now = datetime(2026, 12, 3, 13, 3, 0, tzinfo=UTC)
    result = web.next_collect_at(now)
    assert result > now
    assert result.astimezone().minute % 10 == 0
    assert result.astimezone().second == 0
    assert result - now <= timedelta(minutes=10)


def test_missing_or_corrupt_files_are_no_data_yet(state_dir):
    store.write_record(state_dir, record("codex"))
    (state_dir / "antigravity-gemini.json").write_text("{not json", encoding="utf-8")
    store.write_record(state_dir, record("antigravity-3p"))
    # A file holding another provider's record is not this provider's data.
    (state_dir / "antigravity-3p.json").write_text(
        (state_dir / "antigravity-3p.json").read_text().replace("antigravity-3p", "codex"),
        encoding="utf-8",
    )
    client, _, _ = make_client(state_dir)

    providers = client.get("/api/usage").json()["providers"]

    no_data = {
        "ok": False,
        "fetchedAt": None,
        "attemptedAt": None,
        "fiveHour": None,
        "weekly": None,
        "bankedResets": None,
        "error": "no data yet",
    }
    assert providers[0] == {"provider": "claude", **no_data}
    assert providers[1]["ok"] is True
    assert providers[2] == {"provider": "antigravity-gemini", **no_data}
    assert providers[3] == {"provider": "antigravity-3p", **no_data}


def test_missing_state_dir_is_no_data_yet(tmp_path):
    client, _, _ = make_client(tmp_path / "absent")
    providers = client.get("/api/usage").json()["providers"]
    assert [p["error"] for p in providers] == ["no data yet"] * 4


def test_every_api_response_is_no_store(state_dir):
    client, runner, monotonic = make_client(state_dir)
    responses = [
        client.get("/api/usage"),
        client.post("/api/refresh"),
        client.post("/api/refresh"),  # 429
        client.post("/api/refresh", headers={"Origin": "https://evil.example"}),  # 403
        client.get("/api/nope"),  # 404
        client.get("/api/usage", headers={"Host": "evil.example"}),  # 400
    ]
    assert [r.status_code for r in responses] == [200, 200, 429, 403, 404, 400]
    for response in responses:
        assert response.headers["cache-control"] == "no-store"
    monotonic.value += 30
    runner.error = RuntimeError("boom")
    failed = client.post("/api/refresh")
    assert failed.status_code == 502
    assert failed.headers["cache-control"] == "no-store"


def test_every_response_forbids_framing_and_sniffing(state_dir):
    client, _, _ = make_client(state_dir)
    responses = [
        client.get("/"),
        client.get("/styles.css"),
        client.get("/manifest.webmanifest"),
        client.get("/icons/claude.svg"),
        client.get("/api/usage"),
        client.post("/api/refresh"),
        client.post("/api/refresh"),  # 429
        client.post("/api/refresh", headers={"Origin": "https://evil.example"}),  # 403
        client.get("/nope.txt"),  # 404
        client.get("/api/usage", headers={"Host": "evil.example"}),  # 400
    ]
    assert [r.status_code for r in responses] == [200, 200, 200, 200, 200, 200, 429, 403, 404, 400]
    for response in responses:
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["content-security-policy"] == "frame-ancestors 'none'"
        assert response.headers["x-content-type-options"] == "nosniff"
    # Caching is unchanged.
    assert responses[0].headers["cache-control"] == "no-cache"
    assert responses[1].headers["cache-control"] == "max-age=3600"
    assert responses[4].headers["cache-control"] == "no-store"


# AC2 — Host check


def test_unknown_host_is_rejected(state_dir):
    client, runner, _ = make_client(state_dir, host="evil.example")
    assert client.get("/api/usage").status_code == 400
    assert client.get("/").status_code == 400
    assert client.post("/api/refresh").status_code == 400
    assert runner.calls == []


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "localhost:8787", "127.0.0.1:8787"])
def test_default_hosts_are_allowed(state_dir, host):
    client, _, _ = make_client(state_dir, host=host)
    assert client.get("/api/usage").status_code == 200


def test_host_from_env_is_allowed(state_dir):
    settings = web.Settings.from_env({"HEADROOM_ALLOWED_HOSTS": " box.tail1234.ts.net , other "})
    assert settings.allowed_hosts == ("localhost", "127.0.0.1", "box.tail1234.ts.net", "other")
    client, _, _ = make_client(state_dir, settings=settings, host="box.tail1234.ts.net")
    assert client.get("/api/usage").status_code == 200
    assert client.get("/api/usage", headers={"Host": "evil.example"}).status_code == 400


# AC3 — cross-site refresh


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Origin": "not a url"},
        {"Origin": "ftp://localhost"},
        {"Origin": "http://localhost:99999"},
        {"Origin": "http://localhost:8080"},  # port differs from Host's 8787
        {"Origin": "https://localhost"},  # 443 differs from Host's 8787
        {"Sec-Fetch-Site": "same-origin", "Origin": "https://evil.example"},
    ],
)
def test_cross_site_refresh_is_forbidden(state_dir, headers):
    client, runner, _ = make_client(state_dir, host="localhost:8787")
    response = client.post("/api/refresh", headers=headers)
    assert response.status_code == 403
    assert runner.calls == []


@pytest.mark.parametrize(
    ("host", "headers"),
    [
        ("localhost:8787", {}),
        ("localhost:8787", {"Origin": "http://localhost:8787"}),
        ("localhost:8787", {"Origin": "http://LOCALHOST:8787", "Sec-Fetch-Site": "same-origin"}),
        ("localhost:8787", {"Sec-Fetch-Site": "none"}),
        ("x.ts.net", {"Origin": "https://x.ts.net"}),
        ("x.ts.net:443", {"Origin": "https://x.ts.net"}),
        ("X.TS.NET", {"Origin": "https://x.ts.net:443"}),
        ("127.0.0.1:8787", {"Origin": "http://127.0.0.1:8787"}),
    ],
)
def test_same_origin_refresh_is_allowed(state_dir, host, headers):
    settings = web.Settings(allowed_hosts=("localhost", "127.0.0.1", "x.ts.net"))
    client, runner, _ = make_client(state_dir, settings=settings, host=host)
    response = client.post("/api/refresh", headers=headers)
    assert response.status_code == 200
    assert runner.calls == [120.0]


def test_cross_site_check_unit():
    assert web.is_cross_site({"host": "x.ts.net:443", "origin": "https://x.ts.net"}) is False
    assert web.is_cross_site({"host": "x.ts.net", "origin": "http://x.ts.net"}) is False
    assert web.is_cross_site({"host": "x.ts.net:80", "origin": "https://x.ts.net"}) is True
    assert web.is_cross_site({"origin": "https://x.ts.net"}) is True
    assert web.is_cross_site({}) is False


# AC4 — cooldown


def test_second_refresh_within_cooldown_is_429(state_dir):
    client, runner, monotonic = make_client(state_dir)
    assert client.post("/api/refresh").status_code == 200

    monotonic.value += 29.2
    response = client.post("/api/refresh")

    assert response.status_code == 429
    assert response.headers["retry-after"] == "1"
    assert response.json() == {"error": "cooldown", "retryAfterSec": 1}
    assert len(runner.calls) == 1

    monotonic.value += 0.8
    assert client.post("/api/refresh").status_code == 200
    assert len(runner.calls) == 2


def test_retry_after_rounds_up(state_dir):
    client, _, monotonic = make_client(state_dir)
    client.post("/api/refresh")
    first = client.post("/api/refresh")
    assert first.headers["retry-after"] == "30"
    monotonic.value += 12.5
    assert client.post("/api/refresh").json()["retryAfterSec"] == 18


def test_failed_refresh_still_starts_cooldown(state_dir):
    runner = Runner(error=subprocess.CalledProcessError(1, ["collector"]))
    client, _, monotonic = make_client(state_dir, runner=runner)
    assert client.post("/api/refresh").status_code == 502
    monotonic.value += 5
    response = client.post("/api/refresh")
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) >= 1
    assert len(runner.calls) == 1


def test_racing_refreshes_run_the_collector_once(state_dir):
    release = threading.Event()
    runner = Runner(hook=lambda: release.wait(5))
    client, _, _ = make_client(state_dir, runner=runner)
    start = threading.Barrier(2)
    statuses: list[int] = []

    def post() -> None:
        start.wait(5)
        statuses.append(client.post("/api/refresh").status_code)

    threads = [threading.Thread(target=post) for _ in range(2)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 5
    while not statuses and time.monotonic() < deadline:
        time.sleep(0.01)
    release.set()
    for thread in threads:
        thread.join(5)

    assert sorted(statuses) == [200, 429]
    assert len(runner.calls) == 1


# AC5 — runner failure and timeout


@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(1, ["collector"], output=FAKE_SECRET, stderr=FAKE_SECRET),
        subprocess.TimeoutExpired(["collector"], 90, output=FAKE_SECRET, stderr=FAKE_SECRET),
        FileNotFoundError(FAKE_SECRET),
        OSError(FAKE_SECRET),
    ],
)
def test_runner_failure_is_502_without_output(state_dir, error, caplog):
    caplog.set_level(logging.DEBUG)
    client, runner, _ = make_client(state_dir, runner=Runner(error=error))

    response = client.post("/api/refresh")

    assert response.status_code == 502
    assert response.json() == {"error": "refresh failed"}
    assert FAKE_SECRET not in response.text
    assert FAKE_SECRET not in caplog.text
    assert runner.calls == [120.0]


def test_successful_refresh_returns_fresh_usage(state_dir):
    runner = Runner(hook=lambda: store.write_record(state_dir, record("codex", used=80.0)))
    client, _, _ = make_client(state_dir, runner=runner)

    response = client.post("/api/refresh")

    assert response.status_code == 200
    body = response.json()
    assert body["providers"][1] == record("codex", used=80.0).to_dict()
    assert body["nextCollectAt"] == "2026-12-03T13:05:00Z"
    assert body["collectIntervalSec"] == 600


def test_default_refresh_runs_the_collector_child_through_the_platform_seam(state_dir, monkeypatch):
    # The scheduler's runner and its deadline kill are tested in tests/test_scheduler.py.
    fake = FakePlatform(
        child=FakeChild(b"codex ok\n", status=0),
        on_spawn=lambda: store.write_record(state_dir, record("codex", used=70.0)),
    )
    monkeypatch.setattr(platform, "current", lambda: fake)
    app = web.create_app(None, state_dir, clock=lambda: local(18, 47), local_tz=NEPAL)

    before = time.monotonic()
    response = TestClient(app, base_url="http://localhost").post("/api/refresh")

    assert response.status_code == 200
    assert response.json()["providers"][1] == record("codex", used=70.0).to_dict()
    [(command, deadline, stdin)] = fake.spawned
    assert command == (sys.executable, "-P", "-m", "headroom.collector", "--log-to-stdout")
    assert stdin is False
    assert before + 120.0 <= deadline <= time.monotonic() + 120.0
    assert fake.child.closed == 1


def test_collector_non_zero_exit_is_refresh_failed(state_dir, monkeypatch):
    fake = FakePlatform(child=FakeChild(b"codex not saved (OSError)\n", status=1))
    monkeypatch.setattr(platform, "current", lambda: fake)
    app = web.create_app(None, state_dir, local_tz=NEPAL)

    response = TestClient(app, base_url="http://localhost").post("/api/refresh")

    assert response.status_code == 502
    assert response.json() == {"error": "refresh failed"}
    assert fake.child.closed == 1


def test_default_refresh_on_unsupported_platform_is_refresh_failed(state_dir, monkeypatch):
    monkeypatch.setattr(platform, "current", lambda: platform.for_os("darwin"))
    app = web.create_app(None, state_dir, local_tz=NEPAL)

    response = TestClient(app, base_url="http://localhost").post("/api/refresh")

    assert response.status_code == 502
    assert response.json() == {"error": "refresh failed"}


# Built-in schedule (design §5): the app's lifespan runs it; Refresh shares its runs.


def test_lifespan_starts_the_schedule_with_catch_up_and_stops_it(state_dir):
    started = threading.Event()
    runner = Runner(hook=started.set)
    app = web.create_app(
        None, state_dir, clock=lambda: local(18, 47), collection_runner=runner, local_tz=NEPAL
    )
    with TestClient(app, base_url="http://localhost"):
        assert started.wait(5)  # No data yet: catch-up on start.
        assert app.state.scheduler._thread is not None
    assert app.state.scheduler._thread is None
    assert runner.calls == [120.0]


def test_collect_off_disables_the_schedule_and_refresh(state_dir):
    runner = Runner()
    settings = web.Settings(collect=False)
    app = web.create_app(settings, state_dir, collection_runner=runner, local_tz=NEPAL)
    with TestClient(app, base_url="http://localhost") as client:
        response = client.post("/api/refresh")
        assert app.state.scheduler._thread is None
    assert response.status_code == 502
    assert response.json() == {"error": "refresh failed"}
    assert runner.calls == []


def test_settings_collect_from_env():
    assert web.Settings.from_env({}).collect is True
    assert web.Settings.from_env({"HEADROOM_COLLECT": "on"}).collect is True
    assert web.Settings.from_env({"HEADROOM_COLLECT": " OFF "}).collect is False
    with pytest.raises(ValueError):
        web.Settings.from_env({"HEADROOM_COLLECT": "no"})


def test_refresh_during_a_scheduled_run_waits_for_it_without_a_second_run(state_dir):
    release = threading.Event()
    entered = threading.Event()

    def hook():
        entered.set()
        assert release.wait(5)
        store.write_record(state_dir, record("codex", used=90.0))

    runner = Runner(hook=hook)
    client, _, _ = make_client(state_dir, runner=runner)
    assert client.app.state.scheduler.run_scheduled() is not None
    assert entered.wait(5)
    statuses: list = []
    thread = threading.Thread(target=lambda: statuses.append(client.post("/api/refresh")))
    thread.start()
    time.sleep(0.1)
    assert statuses == []
    release.set()
    thread.join(5)

    [response] = statuses
    assert response.status_code == 200
    assert response.json()["providers"][1] == record("codex", used=90.0).to_dict()
    assert runner.calls == [120.0]


def test_refresh_waiting_past_its_timeout_is_502(state_dir):
    release = threading.Event()
    runner = Runner(hook=lambda: release.wait(5))
    settings = web.Settings(refresh_timeout_sec=0.05)
    client, _, _ = make_client(state_dir, runner=runner, settings=settings)
    response = client.post("/api/refresh")
    release.set()
    assert response.status_code == 502
    assert response.json() == {"error": "refresh failed"}


# AC6 — static files and logging


def test_index_is_served_no_cache(state_dir):
    client, _, _ = make_client(state_dir)
    for path in ("/", "/index.html"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert response.headers["cache-control"] == "no-cache"
        assert "Headroom" in response.text
    head = client.head("/")
    assert head.status_code == 200
    assert head.headers["cache-control"] == "no-cache"


def test_other_static_files_and_manifest(state_dir, tmp_path):
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!DOCTYPE html><title>Headroom</title>")
    (static / "manifest.webmanifest").write_text('{"name": "Headroom"}')
    (static / "app.js").write_text("console.log(1);")
    client, _, _ = make_client(state_dir, settings=web.Settings(static_dir=static))

    manifest = client.get("/manifest.webmanifest")
    script = client.get("/app.js")

    assert manifest.status_code == 200
    assert manifest.headers["content-type"] == "application/manifest+json"
    assert manifest.headers["cache-control"] == "max-age=3600"
    assert script.status_code == 200
    assert script.headers["cache-control"] == "max-age=3600"
    assert client.get("/").headers["cache-control"] == "no-cache"
    assert client.get("/missing.css").status_code == 404


def test_request_headers_never_appear_in_logs(state_dir, caplog):
    caplog.set_level(logging.DEBUG)
    marker = "someone@example.invalid-HEADER-MARKER"
    headers = {
        "Tailscale-User-Login": marker,
        "Tailscale-User-Name": marker,
        "X-Forwarded-For": marker,
        "User-Agent": marker,
        "Origin": f"https://{marker}",
    }
    client, _, _ = make_client(state_dir, runner=Runner(error=RuntimeError(marker)))
    client.get("/api/usage", headers=headers)
    client.get("/", headers=headers)
    client.post("/api/refresh", headers={k: v for k, v in headers.items() if k != "Origin"})
    client.post("/api/refresh", headers=headers)
    client.get("/api/usage", headers={**headers, "Host": marker})
    assert marker not in caplog.text


# AC7 — entry point


def test_settings_from_env():
    assert web.Settings.from_env({}).port == 8787
    assert web.Settings.from_env({}).allowed_hosts == ("localhost", "127.0.0.1")
    assert web.Settings.from_env({"HEADROOM_PORT": "9000"}).port == 9000
    with pytest.raises(ValueError):
        web.Settings.from_env({"HEADROOM_PORT": "0"})
    with pytest.raises(ValueError):
        web.Settings.from_env({"HEADROOM_PORT": "abc"})


@pytest.mark.parametrize(("env_port", "expected"), [(None, 8787), ("9123", 9123)])
def test_main_binds_loopback_on_headroom_port(monkeypatch, tmp_path, env_port, expected):
    import uvicorn

    seen = {}
    monkeypatch.setattr(sys, "platform", "linux")  # The entry point's support check passes.
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: seen.update(kwargs, app=app))
    monkeypatch.setenv("HEADROOM_STATE_DIR", str(tmp_path))
    if env_port is None:
        monkeypatch.delenv("HEADROOM_PORT", raising=False)
    else:
        monkeypatch.setenv("HEADROOM_PORT", env_port)

    web.main()

    assert seen["host"] == "127.0.0.1"
    assert seen["port"] == expected
    assert seen["proxy_headers"] is False
