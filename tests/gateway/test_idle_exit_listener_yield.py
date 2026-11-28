"""An auto-started (``--idle-exit``) gateway yields a listener port another process holds.

A client that runs ``hermes`` against a throwaway home (a copied ``~/.hermes`` checkout, an eval
sandbox) auto-starts a gateway for that home. A copied ``config.yaml`` carries the real gateway's
fixed webhook port. The throwaway gateway lost the bind, queued the webhook for reconnect, retried
at the backoff cap for hours, won the port inside the real gateway's ``/restart`` window and held
it: the supervised gateway could not bind its own webhook for 6h. Because a queued or connected
platform counts as messaging work, the throwaway gateway never retired either.

Unmanaged ``--idle-exit`` gateways now park a contested listener instead of retrying it, and a
parked platform no longer holds the gateway up. Supervised and hand-run gateways still retry, so
the owner wins its port back. Real sockets, a real ``WebhookAdapter`` and a real ``GatewayRunner``.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
from types import SimpleNamespace

import pytest

from gateway import run_idle_exit
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.webhook import WebhookAdapter
from gateway.run import GatewayRunner
from gateway.runtime_bootstrap import TicketStore
from gateway.status import flush_runtime_status_async, read_runtime_status, write_runtime_status


@pytest.fixture
def held_port():
    """A loopback port another process (here: this test) is listening on."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        yield holder.getsockname()[1]


def _webhook_config(port: int) -> PlatformConfig:
    return PlatformConfig(enabled=True, extra={"host": "127.0.0.1", "port": port})


def _adapter(port: int, *, unmanaged_idle_exit: bool) -> WebhookAdapter:
    adapter = WebhookAdapter(_webhook_config(port))
    adapter.gateway_runner = SimpleNamespace(_unmanaged_idle_exit=unmanaged_idle_exit)
    return adapter


@pytest.mark.asyncio
async def test_unmanaged_idle_exit_gateway_parks_a_webhook_port_another_process_holds(held_port):
    adapter = _adapter(held_port, unmanaged_idle_exit=True)
    try:
        assert await adapter.connect() is False
        assert adapter.has_fatal_error
        assert adapter.fatal_error_code == "webhook_port_in_use"
        assert adapter.fatal_error_retryable is False, "a retried bind takes the owner's port in its restart window"
        assert str(held_port) in adapter.fatal_error_message
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_supervised_gateway_keeps_contesting_its_webhook_port(held_port):
    """The owner side is unchanged: a transient failure the reconnect watcher retries until the port frees."""
    adapter = _adapter(held_port, unmanaged_idle_exit=False)
    try:
        assert await adapter.connect() is False
        assert not adapter.has_fatal_error
    finally:
        await adapter.disconnect()


def _runner(monkeypatch, tmp_path, port: int, *, unmanaged_idle_exit: bool) -> GatewayRunner:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner = GatewayRunner(GatewayConfig(platforms={Platform.WEBHOOK: _webhook_config(port)},
                                         sessions_dir=tmp_path / "sessions"))
    runner._unmanaged_idle_exit = unmanaged_idle_exit

    async def _no_secondary_profiles():
        return 0

    monkeypatch.setattr(runner, "_start_secondary_profile_adapters", _no_secondary_profiles)
    return runner


@pytest.mark.asyncio
async def test_idle_exit_gateway_never_queues_a_contested_webhook_and_it_stops_holding_the_gateway_up(
    monkeypatch, tmp_path, held_port,
):
    runner = _runner(monkeypatch, tmp_path, held_port, unmanaged_idle_exit=True)
    assert await runner.start() is True, "local clients and cron still need the gateway"
    try:
        assert Platform.WEBHOOK not in runner._failed_platforms, "queued = retried into the owner's port"
        assert Platform.WEBHOOK not in runner.adapters
        assert await flush_runtime_status_async()
        state = read_runtime_status()
        assert state["platforms"]["webhook"]["state"] == "fatal"
        assert state["platforms"]["webhook"]["error_code"] == "webhook_port_in_use"
        assert await asyncio.to_thread(run_idle_exit._messaging_busy, runner) is None
    finally:
        await runner.stop()


@pytest.mark.asyncio
async def test_supervised_gateway_queues_its_contested_webhook_for_reconnect(monkeypatch, tmp_path, held_port):
    runner = _runner(monkeypatch, tmp_path, held_port, unmanaged_idle_exit=False)
    assert await runner.start() is True
    try:
        assert Platform.WEBHOOK in runner._failed_platforms
    finally:
        await runner.stop()


def _idle_runner(tmp_path, monkeypatch, platforms):
    home = tmp_path / "home"
    home.mkdir()
    stops = []

    async def stop():
        stops.append(True)
        runner._running = False
    runner = SimpleNamespace(
        _running=True, _draining=False, adapters={Platform.LOCAL: object()}, _profile_adapters={},
        _profile_failed_platforms={}, _failed_platforms={}, config=SimpleNamespace(platforms=platforms),
        session_ticket_store=TicketStore("i", frozenset({str(home)})),
        session_runtime_descriptor={"state": "ready", "capabilities": ["x"]}, _exit_reason=None,
        _active_work_count=lambda: 0, _scale_to_zero_has_live_background_work=lambda: False, stop=stop)
    monkeypatch.setattr(run_idle_exit, "idle_exit_seconds", lambda r: 0.2)
    for probe in ("_ledger_busy", "_cron_busy", "_store_gates_busy", "_profile_start_busy"):
        monkeypatch.setattr(run_idle_exit, probe, lambda *_a: None)
    monkeypatch.setattr(run_idle_exit, "_kanban_busy", lambda: None)
    monkeypatch.setattr(run_idle_exit, "_served_homes", lambda r: [home])
    run_idle_exit.note_client_activity(runner)
    runner._idle_exit_last_activity -= 10
    return runner, stops


@pytest.mark.asyncio
async def test_a_parked_platform_does_not_keep_an_idle_gateway_up(tmp_path, monkeypatch):
    runner, stops = _idle_runner(tmp_path, monkeypatch, {Platform.WEBHOOK: PlatformConfig(enabled=True)})
    write_runtime_status(platform="webhook", platform_state="fatal", error_code="webhook_port_in_use",
                         error_message="Port 8644 already in use", wait_timeout=5)
    await asyncio.wait_for(run_idle_exit.unmanaged_idle_exit_watcher(runner), 10)
    await runner._idle_exit_stop_task
    assert stops == [True]
    assert runner.session_runtime_descriptor["drain_reason"] == run_idle_exit.IDLE_EXIT_REASON


@pytest.mark.parametrize("state", ["retrying", "connected", None])
def test_a_platform_that_is_not_parked_still_counts_as_messaging(tmp_path, monkeypatch, state):
    """Fail closed: only a platform this process published as parked stops counting."""
    runner, _stops = _idle_runner(tmp_path, monkeypatch, {Platform.WEBHOOK: PlatformConfig(enabled=True)})
    if state is not None:
        write_runtime_status(platform="webhook", platform_state=state, wait_timeout=5)
    assert "webhook" in run_idle_exit.busy_reason(runner, window=0.2)


def test_a_queued_platform_counts_even_when_its_last_attempt_was_published_fatal(tmp_path, monkeypatch):
    """A retryable failure is published ``fatal`` by the adapter before the runner queues it."""
    runner, _stops = _idle_runner(tmp_path, monkeypatch, {Platform.WEBHOOK: PlatformConfig(enabled=True)})
    write_runtime_status(platform="webhook", platform_state="fatal", wait_timeout=5)
    runner._failed_platforms[Platform.WEBHOOK] = {"attempts": 1}
    assert "webhook" in run_idle_exit.busy_reason(runner, window=0.2)


def test_a_fatal_entry_an_earlier_process_left_does_not_count_as_parked(tmp_path, monkeypatch):
    runner, _stops = _idle_runner(tmp_path, monkeypatch, {Platform.WEBHOOK: PlatformConfig(enabled=True)})
    status = tmp_path / "gateway_state.json"
    status.write_text(json.dumps({"platforms": {"webhook": {"state": "fatal", "writer_pid": os.getpid() + 1}}}),
                      encoding="utf-8")
    monkeypatch.setattr("gateway.status._get_runtime_status_path", lambda: status)
    assert "webhook" in run_idle_exit.busy_reason(runner, window=0.2)
