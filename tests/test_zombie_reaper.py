"""Zombie reaper: orphaned children must be reaped, not accumulated.

A ControlPersist mux master or a network-dropped session ssh dies on its
own; nothing in the request paths waits for it, and when this process is
PID 1 (container ENTRYPOINT) nothing external reaps it either — the
production leak was 54 zombies over 87 days.  These tests pin the
mechanism: a spawned child that exits without an explicit wait() gets
collected by the reaper thread within a bounded window.
"""

import os
import subprocess
import time

import pytest

from sandbox_mcp.server import SandboxServer


@pytest.fixture
def server(monkeypatch):
    """A SandboxServer with mocked backends (same pattern as test_server)."""
    from unittest.mock import patch

    monkeypatch.setenv("SANDBOX_MCP_DEFAULT_MACHINE_ENABLED", "false")
    with (
        patch("sandbox_mcp.server.DockerBackend"),
        patch("sandbox_mcp.server.SSHBackend"),
    ):
        yield SandboxServer()


def _zombie_count() -> int:
    """Count this process's zombie children via /proc (linux-only)."""
    my_pid = str(os.getpid())
    count = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/status", "rb") as fh:
                ppid = None
                state = None
                for line in fh:
                    if line.startswith(b"State:"):
                        state = line.split()[1]
                    elif line.startswith(b"PPid:"):
                        ppid = line.split()[1]
                        break
            if ppid == my_pid.encode() and state == b"Z":
                count += 1
        except OSError:
            continue
    return count


def test_reaper_collects_orphaned_child(server):
    """A child that exits without wait() is reaped within the poll window."""
    # spawn a child that exits immediately; deliberately never wait() on it
    subprocess.Popen(["sh", "-c", "exit 0"])
    deadline = time.monotonic() + 5 * SandboxServer._REAPER_INTERVAL + 2
    while time.monotonic() < deadline:
        if _zombie_count() == 0:
            break
        time.sleep(0.1)
    assert _zombie_count() == 0, "reaper left a zombie behind"


def test_reaper_leaves_live_children_alone(server):
    """A running child is not disturbed; once it exits, it is reaped."""
    proc = subprocess.Popen(["sh", "-c", "sleep 30"])
    try:
        time.sleep(0.2)
        assert _zombie_count() == 0
    finally:
        proc.kill()
        proc.wait()  # explicit reaper path still works
    assert _zombie_count() == 0
