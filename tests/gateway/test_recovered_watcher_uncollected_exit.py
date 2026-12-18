"""A notify_on_complete process recovered across a gateway restart always ends in a delivery.

Recovery re-adopts a gateway-spawned process as a bare PID: its stdout pipe and exit status
died with the old gateway. When that PID exits, the registry prunes the entry rather than
invent an exit code, and ``get()`` returns None. The watcher read that None as "nothing to
report" and ended silently, so the agent never heard the process finish. Real registry,
real child process; only the turn injection is stubbed.
"""
import asyncio
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner
from terminal_backends.process_registry import ProcessRegistry, ProcessSession


def _exited_child_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL)
    proc.wait(timeout=30)
    return proc.pid


def _recovered(registry: ProcessRegistry, pid: int) -> ProcessSession:
    session = ProcessSession(
        id="proc_recovered1", command="review-guard --wait", task_id="t1", cwd="/srv/review-job",
        started_at=time.time(), pid=pid, pid_scope="host", detached=True, host_start_time=None,
        notify_on_complete=True, watcher_interval=5, watcher_platform="telegram", watcher_chat_id="123",
    )
    registry._running[session.id] = session
    return session


def _runner(monkeypatch, tmp_path) -> GatewayRunner:
    (tmp_path / "config.yaml").write_text("display:\n  background_process_notifications: concise\n")
    import gateway.run as gateway_run
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    runner = GatewayRunner(GatewayConfig())
    runner.adapters[Platform.TELEGRAM] = SimpleNamespace(send=AsyncMock(), handle_message=AsyncMock())
    runner._enqueue_process_completion_notification = AsyncMock(return_value=True)
    return runner


@pytest.mark.platforms("linux", "macos")
@pytest.mark.asyncio
async def test_recovered_notify_process_that_exits_unobserved_is_delivered(monkeypatch, tmp_path):
    import terminal_backends.process_registry as pr_module
    registry = ProcessRegistry()
    monkeypatch.setattr(registry, "_write_checkpoint", lambda *a, **k: None)
    monkeypatch.setattr(pr_module, "process_registry", registry)
    session = _recovered(registry, _exited_child_pid())

    async def _instant_sleep(*_a, **_kw):
        pass
    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)
    runner = _runner(monkeypatch, tmp_path)

    await runner._run_process_watcher({
        "session_id": session.id, "check_interval": 5, "platform": "telegram", "chat_id": "123",
        "notify_on_complete": True,
    })

    runner._enqueue_process_completion_notification.assert_awaited_once()
    text, evt = runner._enqueue_process_completion_notification.await_args.args
    assert evt["session_id"] == session.id
    assert evt["exit_code"] is None, "no exit status was collected; none may be invented"
    assert evt["completion_reason"] == "uncollected"
    assert "review-guard --wait" in text and "/srv/review-job" in text
    assert "exit code unknown" in text
    # The prune itself still claims nothing: poll/list do not report a collected exit.
    assert registry.poll(session.id)["status"] == "not_found"
    assert all(row["session_id"] != session.id for row in registry.list_sessions())


@pytest.mark.platforms("linux", "macos")
@pytest.mark.asyncio
async def test_refused_uncollected_delivery_is_retried_not_dropped(monkeypatch, tmp_path):
    """A refused injection keeps retrying the loss; it is not dropped after the first tick."""
    import terminal_backends.process_registry as pr_module
    registry = ProcessRegistry()
    monkeypatch.setattr(registry, "_write_checkpoint", lambda *a, **k: None)
    monkeypatch.setattr(pr_module, "process_registry", registry)
    session = _recovered(registry, _exited_child_pid())

    async def _instant_sleep(*_a, **_kw):
        pass
    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)
    runner = _runner(monkeypatch, tmp_path)
    runner._enqueue_process_completion_notification = AsyncMock(side_effect=[False, True])

    await runner._run_process_watcher({
        "session_id": session.id, "check_interval": 5, "platform": "telegram", "chat_id": "123",
        "notify_on_complete": True,
    })

    assert runner._enqueue_process_completion_notification.await_count == 2
    second = runner._enqueue_process_completion_notification.await_args_list[1].args[1]
    assert second["completion_reason"] == "uncollected"
