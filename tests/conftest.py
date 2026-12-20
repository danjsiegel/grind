from __future__ import annotations

import json
from pathlib import Path

import pytest

from grind.state.quack import _terminate_pid

# Every module that imports ensure_local_quack_server by name. A test that stubs
# Quack auto-start must stub all of them, or the unstubbed one starts a real server.
QUACK_AUTOSTART_MODULES = ("grind.state.store", "grind.engine.orchestrator", "grind.cli")


@pytest.fixture(autouse=True)
def _stop_quack_servers_started_by_test(tmp_path: Path):
    """Stop any local Quack server a test started under its tmp_path.

    The server runs in its own session, so it outlives the test process; without
    this, each run leaks servers that keep listening on the shared Quack port.
    """
    yield
    for info_path in tmp_path.rglob("quack/server.json"):
        try:
            pid = int(json.loads(info_path.read_text(encoding="utf-8")).get("pid", 0))
        except (OSError, ValueError, AttributeError):
            continue
        _terminate_pid(pid)
