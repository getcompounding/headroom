"""Platform seams (design §2.1): the selector, unsupported-OS startup, and the Linux
implementation's state location.
"""

import sys
from pathlib import Path

import pytest

from headroom import collector, platform, web
from headroom.platform import linux

MESSAGE = "Headroom supports Linux only for now; see docs/porting.md\n"


# --- Selector and unsupported-OS startup (AC4) ---------------------------------------------


def test_linux_selects_the_linux_implementation():
    assert platform.for_os("linux") is linux.PLATFORM
    assert linux.PLATFORM.name == "linux"


@pytest.mark.parametrize("name", ["darwin", "win32", "cygwin", "freebsd14"])
def test_other_operating_systems_are_unsupported(name):
    with pytest.raises(platform.UnsupportedPlatform):
        platform.for_os(name)


@pytest.mark.parametrize("name", ["darwin", "win32"])
@pytest.mark.parametrize("entry_point", [collector.main, web.main], ids=["collect", "web"])
def test_entry_points_exit_at_startup_on_unsupported_os(monkeypatch, capsys, name, entry_point):
    import uvicorn

    monkeypatch.setattr(sys, "platform", name)
    monkeypatch.setattr(collector, "run", lambda *a, **k: pytest.fail("collector ran"))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("web server started"))

    with pytest.raises(SystemExit) as exit_info:
        entry_point()

    assert exit_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.err == MESSAGE
    assert captured.out == ""


def test_supported_os_passes_the_startup_check(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    platform.exit_if_unsupported()


# --- Linux implementation ------------------------------------------------------------------


@pytest.mark.linux
def test_linux_default_state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    plat = linux.PLATFORM
    assert plat.default_state_dir({"XDG_STATE_HOME": "/x"}) == Path("/x/headroom")
    assert plat.default_state_dir({"XDG_STATE_HOME": ""}) == tmp_path / ".local/state/headroom"
    assert plat.default_state_dir({}) == tmp_path / ".local" / "state" / "headroom"


def test_no_systemctl_call_remains_in_src():
    # Collection, scheduled and manual, runs as a child process (design §5).
    src = Path(platform.__file__).resolve().parents[1]
    offenders = [p.name for p in src.rglob("*.py") if "systemctl" in p.read_text()]
    assert offenders == []


@pytest.mark.linux
def test_linux_terminate_kills_a_child_that_ignores_sigterm_after_the_grace():
    import time

    from process_helpers import group_gone

    child = linux.PLATFORM.spawn(
        ["sh", "-c", 'trap "" TERM; sleep 60 & wait'],
        deadline=time.monotonic() + 30,
        stdin=False,
    )
    time.sleep(0.2)
    start = time.monotonic()
    child.terminate(0.3)
    assert 0.3 <= time.monotonic() - start < 2
    assert group_gone(child.pid)
    child.close()
    child.terminate(0.3)  # After close (released): does nothing, signals no one.


@pytest.mark.linux
def test_linux_terminate_returns_when_the_child_exits_on_sigterm():
    import time

    child = linux.PLATFORM.spawn(["sleep", "60"], deadline=time.monotonic() + 30, stdin=False)
    start = time.monotonic()
    child.terminate(5.0)
    assert time.monotonic() - start < 2
    assert child.exit_status() == -15
    child.close()


@pytest.mark.linux
def test_linux_read_all_buffers_across_deadline_and_drains_after_terminate():
    import time

    script = (
        "import signal, sys, time\n"
        "def on_term(s, f):\n"
        "    sys.stdout.write('after\\n')\n"
        "    sys.stdout.flush()\n"
        "    sys.exit(143)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        "sys.stdout.write('before\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(60)\n"
    )
    child = linux.PLATFORM.spawn(
        [sys.executable, "-c", script], deadline=time.monotonic() + 0.5, stdin=False
    )
    try:
        with pytest.raises(platform.DeadlineReached):
            child.read_all(4096)
        child.terminate(2.0)
        assert child.read_all(4096, deadline=time.monotonic() + 1.0) == b"before\nafter\n"
    finally:
        child.close()
