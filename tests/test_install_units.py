"""``scripts/install-units.sh`` and the ``systemd/`` unit template (design §7).

Every run here puts a fake ``systemctl`` and ``loginctl`` first on ``PATH`` and points
``HOME`` and ``XDG_CONFIG_HOME`` at a temporary directory, so the host's user manager and
unit directory are never touched.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install-units.sh"
UNIT = "headroom.service"
OLD_UNITS = ("headroom-collect.timer", "headroom-collect.service", "headroom-web.service")
CHECKOUT = str(ROOT.resolve())

# The systemd unit is the Linux implementation of start at login (design §2.1).
pytestmark = pytest.mark.linux

FAKE_TOOL = """#!/bin/sh
echo "$(basename "$0") $*" >> "{log}"
"""

FRESH_PLAN = [
    "install headroom.service",
    "systemctl --user daemon-reload",
    "systemctl --user enable headroom.service",
    "systemctl --user restart headroom.service",
]
MIGRATION_PLAN = [
    "migrate: disable headroom-collect.timer headroom-web.service",
    "migrate: stop headroom-collect.timer headroom-collect.service headroom-web.service",
    "migrate: remove headroom-collect.timer",
    "migrate: remove headroom-collect.service",
    "migrate: remove headroom-web.service",
]
SYSTEMCTL_CALLS = [
    "systemctl --user daemon-reload",
    "systemctl --user enable headroom.service",
    "systemctl --user restart headroom.service",
]


@pytest.fixture
def sandbox(tmp_path):
    """Fake ``systemctl``/``loginctl`` and a temporary home; returns (env, home, call log)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    for tool in ("systemctl", "loginctl"):
        fake = bin_dir / tool
        fake.write_text(FAKE_TOOL.format(log=log))
        fake.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "LC_ALL": "C",
    }
    assert shutil.which("systemctl", path=env["PATH"]) == str(bin_dir / "systemctl")
    return env, home, log


def run(env, *args):
    return subprocess.run(
        [str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30, check=False
    )


def split_sections(output: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current = None
    for line in output.splitlines():
        if line.startswith("### "):
            current = line[4:]
            sections[current] = []
        else:
            assert current is not None, "output before the first section header"
            sections[current].append(line)
    return {name: "\n".join(lines).rstrip("\n") + "\n" for name, lines in sections.items()}


def directives(unit_text: str) -> list[str]:
    return [line for line in unit_text.splitlines() if line and not line.startswith("#")]


def unit_dir(home: Path) -> Path:
    return home / ".config" / "systemd" / "user"


def install_old_units(home: Path) -> dict[str, str]:
    """The three units of earlier versions, plus an unrelated unit that must survive."""
    directory = unit_dir(home)
    directory.mkdir(parents=True)
    files = {name: f"[Unit]\nDescription=old {name}\n" for name in OLD_UNITS}
    files["other.service"] = "[Unit]\nDescription=not Headroom's\n"
    for name, text in files.items():
        (directory / name).write_text(text)
    return files


def snapshot(home: Path) -> dict[str, str]:
    return {str(p.relative_to(home)): p.read_text() for p in sorted(home.rglob("*")) if p.is_file()}


def needs_venv():
    for binary in ("headroom-collect", "headroom-web", "headroom-statusline"):
        if not (ROOT / ".venv" / "bin" / binary).exists():
            pytest.skip("run `uv sync` first: the script checks the virtualenv")


def test_dry_run_prints_the_rendered_unit_and_plan_and_changes_nothing(sandbox):
    env, home, log = sandbox
    result = run(env, "--dry-run")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert not log.exists(), "--dry-run must not call systemctl or loginctl"
    assert list(home.iterdir()) == [], "--dry-run must not write files"

    sections = split_sections(result.stdout)
    assert tuple(sections) == (UNIT, "plan")
    assert "@CHECKOUT@" not in result.stdout
    assert sections["plan"].splitlines() == FRESH_PLAN

    unit = directives(sections[UNIT])
    for line in (
        "Restart=on-failure",
        "RestartSec=5",
        "NoNewPrivileges=yes",
        "UMask=0077",
        f"WorkingDirectory={CHECKOUT}",
        "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "EnvironmentFile=-%h/.config/headroom/env",
        f"ExecStart={CHECKOUT}/.venv/bin/headroom-web",
        "WantedBy=default.target",
    ):
        assert line in unit
    # The schedule is built in: no timer, no oneshot collector, no TimeoutStartSec.
    assert not any(line.startswith(("Type=", "TimeoutStartSec=")) for line in unit)


def test_dry_run_plans_the_migration_and_changes_nothing(sandbox):
    env, home, log = sandbox
    install_old_units(home)
    before = snapshot(home)

    result = run(env, "--dry-run")

    assert result.returncode == 0, result.stderr
    assert split_sections(result.stdout)["plan"].splitlines() == MIGRATION_PLAN + FRESH_PLAN
    assert not log.exists()
    assert snapshot(home) == before


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="systemd-analyze missing")
def test_rendered_unit_passes_systemd_analyze_verify(sandbox, tmp_path):
    if not (ROOT / ".venv" / "bin" / "headroom-web").exists():
        pytest.skip("run `uv sync` first: verify checks that ExecStart exists")
    env, _, _ = sandbox
    result = run(env, "--dry-run")
    assert result.returncode == 0, result.stderr

    rendered = tmp_path / "rendered"
    rendered.mkdir()
    (rendered / UNIT).write_text(split_sections(result.stdout)[UNIT])
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    verify = subprocess.run(
        ["systemd-analyze", "--user", "verify", str(rendered / UNIT)],
        env={**env, "XDG_RUNTIME_DIR": str(runtime)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    # verify exits 0 on some parse problems ("ignoring"), so also require silence.
    assert verify.returncode == 0, verify.stderr
    assert verify.stderr == "", verify.stderr


def test_fresh_install_writes_and_enables_the_unit_idempotently(sandbox):
    needs_venv()
    env, home, log = sandbox
    expected = split_sections(run(env, "--dry-run").stdout)[UNIT]
    directory = unit_dir(home)

    for _ in range(2):
        result = run(env)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[: len(FRESH_PLAN)] == FRESH_PLAN
        assert sorted(p.name for p in directory.iterdir()) == [UNIT]
        assert (directory / UNIT).read_text() == expected
        assert (directory / UNIT).stat().st_mode & 0o777 == 0o644

    assert log.read_text().splitlines() == SYSTEMCTL_CALLS * 2


def test_migration_from_the_three_old_units_is_idempotent(sandbox):
    needs_venv()
    env, home, log = sandbox
    files = install_old_units(home)
    expected = split_sections(run(env, "--dry-run").stdout)[UNIT]
    directory = unit_dir(home)

    first = run(env)
    assert first.returncode == 0, first.stderr
    assert first.stdout.splitlines()[: len(MIGRATION_PLAN) + len(FRESH_PLAN)] == (
        MIGRATION_PLAN + FRESH_PLAN
    )
    assert sorted(p.name for p in directory.iterdir()) == ["headroom.service", "other.service"]
    assert (directory / UNIT).read_text() == expected
    assert (directory / "other.service").read_text() == files["other.service"]
    assert log.read_text().splitlines() == [
        "systemctl --user disable headroom-collect.timer headroom-web.service",
        "systemctl --user stop headroom-collect.timer headroom-collect.service"
        " headroom-web.service",
        *SYSTEMCTL_CALLS,
    ]

    # A second run finds nothing to migrate and installs the same unit again.
    log.unlink()
    second = run(env)
    assert second.returncode == 0, second.stderr
    assert "migrate:" not in second.stdout
    assert sorted(p.name for p in directory.iterdir()) == ["headroom.service", "other.service"]
    assert log.read_text().splitlines() == SYSTEMCTL_CALLS


def test_partial_old_install_migrates_what_is_there(sandbox):
    needs_venv()
    env, home, log = sandbox
    directory = unit_dir(home)
    directory.mkdir(parents=True)
    (directory / "headroom-collect.service").write_text("[Unit]\n")

    result = run(env)

    assert result.returncode == 0, result.stderr
    assert "migrate: disable" not in result.stdout
    assert log.read_text().splitlines() == [
        "systemctl --user stop headroom-collect.service",
        *SYSTEMCTL_CALLS,
    ]
    assert sorted(p.name for p in directory.iterdir()) == [UNIT]


def test_failed_systemctl_stops_the_install(sandbox):
    needs_venv()
    env, home, _ = sandbox
    install_old_units(home)
    fake = Path(env["PATH"].split(os.pathsep)[0]) / "systemctl"
    fake.write_text("#!/bin/sh\nexit 1\n")

    result = run(env)

    assert result.returncode != 0
    # Nothing was removed or installed after the failed step.
    assert sorted(p.name for p in unit_dir(home).iterdir()) == sorted([*OLD_UNITS, "other.service"])


def test_unknown_arguments_are_rejected(sandbox):
    env, home, log = sandbox
    for args in (("--dryrun",), ("--dry-run", "extra")):
        result = run(env, *args)
        assert result.returncode == 2
        assert "usage:" in result.stderr
    assert not log.exists()
    assert list(home.iterdir()) == []


def test_checkout_path_needing_escapes_is_refused(sandbox, tmp_path):
    env, home, log = sandbox
    checkout = tmp_path / "my checkout"
    shutil.copytree(ROOT / "systemd", checkout / "systemd")
    (checkout / "scripts").mkdir()
    shutil.copy2(SCRIPT, checkout / "scripts" / SCRIPT.name)
    result = subprocess.run(
        [str(checkout / "scripts" / SCRIPT.name), "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert "checkout path" in result.stderr
    assert not log.exists()
    assert list(home.iterdir()) == []


def test_install_prints_the_claude_statusline_snippet_without_editing_settings(sandbox):
    if not (ROOT / ".venv" / "bin" / "headroom-statusline").exists():
        pytest.skip("run `uv sync` first: the script checks the virtualenv")
    env, home, _ = sandbox
    result = run(env)
    assert result.returncode == 0, result.stderr
    snippet = result.stdout[result.stdout.index('  "statusLine": {') :]
    assert json.loads("{" + snippet + "}") == {
        "statusLine": {
            "type": "command",
            "command": f"{CHECKOUT}/.venv/bin/headroom-statusline",
        }
    }
    assert "docs/install.md" in result.stdout
    assert not (home / ".claude").exists(), "must not create or edit Claude Code settings"


def test_dry_run_does_not_print_the_snippet(sandbox):
    env, _, _ = sandbox
    assert "statusLine" not in run(env, "--dry-run").stdout
