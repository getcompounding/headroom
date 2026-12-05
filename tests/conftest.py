"""Test-wide platform handling (design §2.1).

Tests marked ``linux`` exercise the Linux implementation (real child processes, ``/proc``,
file modes, systemd) and are skipped on other operating systems. Everywhere else the shared
logic runs against ``FakePlatform``, since no real implementation exists there.
"""

from __future__ import annotations

import sys

import pytest
from fake_platform import FakePlatform

from headroom import platform

ON_LINUX = sys.platform == "linux"


def pytest_collection_modifyitems(config, items):
    if ON_LINUX:
        return
    skip = pytest.mark.skip(reason="exercises the Linux platform implementation")
    for item in items:
        if "linux" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _portable_platform(monkeypatch):
    if not ON_LINUX:
        monkeypatch.setattr(platform, "current", FakePlatform)
