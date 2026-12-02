"""A terminal-tool job's whole process group dies when its session ends.

The command runs through ``terminal_tool`` against the real local backend: a
``python`` child starts a ``sleep`` grandchild and exits at once, so the grandchild
is reparented to init while still in the job's process group, and nothing walking
the parent/child tree can find it again. Ending the session by the foreground
timeout and by release (the agent-close sweep's ``kill_process``) must leave no
member of the group alive, and a member the kill cannot signal must be reported.
"""

import json
import os
import shlex
import signal
import sys
import time

import pytest

from tests.waiting import wait_until
from terminal_backends.process_registry import ProcessRegistry

# The grandchild is reparented to init, outside the test's process subtree: the cleanup and
# the code under test both signal it, which the live-system guard otherwise refuses.
pytestmark = [pytest.mark.platforms("posix"), pytest.mark.live_system_guard_bypass]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        import psutil
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


def _gone_within(pid: int, timeout: float = 10.0) -> bool:
    try:
        wait_until(lambda: not _alive(pid), timeout=timeout)
        return True
    except AssertionError:
        return False


def _read_pid(path) -> int:
    return int(wait_until(lambda: path.exists() and path.read_text().strip(), timeout=15.0,
                          what=f"grandchild to write {path}"))


def _abandoning_command(pid_file) -> str:
    """``python`` starts ``sleep 600`` and exits without waiting for it."""
    script = (
        "import subprocess, sys; "
        "p = subprocess.Popen(['sleep', '600']); "
        "open(sys.argv[1], 'w').write(str(p.pid))"
    )
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(script)} {shlex.quote(str(pid_file))}"


@pytest.fixture
def planted():
    pids: list[int] = []
    yield pids
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


@pytest.fixture
def local_terminal(tmp_path, monkeypatch):
    from tools import terminal_tool as terminal_mod
    from terminal_backends.lifecycle import cleanup_vm

    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    task = f"orphan-group-{os.getpid()}-{time.monotonic_ns()}"
    yield terminal_mod, task
    cleanup_vm(task)


def test_foreground_timeout_leaves_no_descendant(tmp_path, local_terminal, planted):
    terminal_mod, task = local_terminal
    pid_file = tmp_path / "fg.pid"

    result = json.loads(terminal_mod.terminal_tool(
        command=f"{_abandoning_command(pid_file)}; sleep 600", timeout=3, task_id=task))
    grandchild = _read_pid(pid_file)
    planted.append(grandchild)

    assert result["exit_code"] == 124, result
    assert _gone_within(grandchild), f"grandchild {grandchild} outlived the foreground timeout"


def test_foreground_timeout_reports_a_member_it_cannot_signal(tmp_path, local_terminal, planted, monkeypatch):
    """The incident's path: under a sandbox that denies signals to other processes every
    ``killpg``/``kill`` fails with EPERM. The tool must say the command is still running
    instead of returning a plain timeout."""
    terminal_mod, task = local_terminal
    pid_file = tmp_path / "fg-eperm.pid"
    real_kill, real_killpg = os.kill, os.killpg
    denied: set[int] = set()

    def deny(pid, sig):
        if sig != 0 and (pid in denied or (pid_file.exists() and pid == int(pid_file.read_text() or 0))):
            raise PermissionError(1, "Operation not permitted")
        return real_kill(pid, sig)

    def deny_group(pgid, sig):
        if sig != 0 and pgid != os.getpgrp():
            denied.add(pgid)
            raise PermissionError(1, "Operation not permitted")
        return real_killpg(pgid, sig)

    monkeypatch.setattr(os, "kill", deny)
    monkeypatch.setattr(os, "killpg", deny_group)
    try:
        result = json.loads(terminal_mod.terminal_tool(
            command=f"{_abandoning_command(pid_file)}; sleep 600", timeout=3, task_id=task))
    finally:
        monkeypatch.setattr(os, "kill", real_kill)
        monkeypatch.setattr(os, "killpg", real_killpg)
    grandchild = _read_pid(pid_file)
    planted.append(grandchild)
    planted.extend(denied)

    assert result["exit_code"] == 124, result
    assert str(grandchild) in result.get("kill_incomplete", ""), result


def test_background_release_leaves_no_descendant(tmp_path, local_terminal, planted, monkeypatch):
    import terminal_backends.process_registry as registry_mod

    terminal_mod, task = local_terminal
    registry = ProcessRegistry()
    monkeypatch.setattr(registry_mod, "process_registry", registry)
    pid_file = tmp_path / "bg.pid"

    started = json.loads(terminal_mod.terminal_tool(
        command=f"{_abandoning_command(pid_file)}; sleep 600", background=True, task_id=task))
    assert started.get("session_id"), started
    grandchild = _read_pid(pid_file)
    planted.append(grandchild)

    killed = registry.kill_process(started["session_id"], source="agent_close")

    assert killed["status"] == "killed", killed
    assert _gone_within(grandchild), (
        f"grandchild {grandchild} outlived the released session (kill said {killed['status']})")


def test_release_after_root_exit_leaves_no_descendant(tmp_path, planted):
    """The job's shell exits on its own before release: the session is already ``exited`` when
    ``kill_process`` runs, yet the abandoned grandchild is still in the job's process group."""
    registry = ProcessRegistry()
    pid_file = tmp_path / "exited.pid"
    session = registry.spawn_local(_abandoning_command(pid_file), cwd=str(tmp_path), task_id="exited")
    grandchild = _read_pid(pid_file)
    planted.append(grandchild)
    wait_until(lambda: session.exited, timeout=15.0, what="job shell to exit")

    result = registry.kill_process(session.id)

    assert result["status"] == "already_exited", result
    assert _gone_within(grandchild), f"grandchild {grandchild} outlived release of an exited session"


def test_release_reports_a_group_member_it_cannot_signal(tmp_path, planted, monkeypatch):
    """A member the kill cannot signal (EPERM, as under a sandbox that denies signals to other
    processes) is a survivor: the kill must not write a clean ``killed`` receipt."""
    registry = ProcessRegistry()
    pid_file = tmp_path / "eperm.pid"
    session = registry.spawn_local(f"{_abandoning_command(pid_file)}; sleep 600",
                                   cwd=str(tmp_path), task_id="eperm")
    grandchild = _read_pid(pid_file)
    planted.append(grandchild)
    real_kill, real_killpg = os.kill, os.killpg

    def deny_grandchild(pid, sig):
        if pid == grandchild and sig != 0:
            raise PermissionError(1, "Operation not permitted")
        return real_kill(pid, sig)

    def deny_group(pgid, sig):
        if pgid == session.pid and sig != 0:
            raise PermissionError(1, "Operation not permitted")
        return real_killpg(pgid, sig)

    monkeypatch.setattr(os, "kill", deny_grandchild)
    monkeypatch.setattr(os, "killpg", deny_group)
    try:
        result = registry.kill_process(session.id)
    finally:
        monkeypatch.undo()
        registry.kill_all(source="test")

    assert result["status"] == "error", result
    assert grandchild in result["survivors"], result
