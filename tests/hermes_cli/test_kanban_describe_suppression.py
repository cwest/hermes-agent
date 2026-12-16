"""The "dispatcher stuck" warnings name why ready work was held back.

``describe_suppression`` feeds both the embedded gateway dispatcher and the
standalone CLI daemon. A ready ``dir`` card deferred because another card is
running in place on the same root is a hold, not a broken profile: the warning
must name the busy root instead of pointing the operator at venv/PATH/credentials.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_dispatch_suppression as kbs


def test_workspace_busy_alone_names_the_count_and_root():
    res = kbd.DispatchResult(skipped_workspace_busy=[("t_code", "/srv/shared")])
    held = kbs.describe_suppression([res])
    assert "workspace_busy=1" in held
    assert "/srv/shared" in held


def test_workspace_busy_roots_are_deduplicated_and_capped_at_three():
    a = kbd.DispatchResult(skipped_workspace_busy=[("t1", "/r/a"), ("t2", "/r/a"), ("t3", "/r/b")])
    b = kbd.DispatchResult(skipped_workspace_busy=[("t4", "/r/c"), ("t5", "/r/d"), ("t6", "/r/e")])
    held = kbs.describe_suppression([a, None, b])
    assert "workspace_busy=6" in held
    assert held.count("/r/a") == 1
    shown = [r for r in ("/r/a", "/r/b", "/r/c", "/r/d", "/r/e") if r in held]
    assert shown == ["/r/a", "/r/b", "/r/c"]
    assert "+2 more" in held


def test_workspace_busy_joins_the_other_hold_reasons():
    res = kbd.DispatchResult(
        respawn_guarded=[("t_pr", "active_pr")],
        skipped_workspace_busy=[("t_code", "/srv/shared")],
        memory_pressure="elevated",
    )
    held = kbs.describe_suppression([res])
    assert "active_pr=1" in held
    assert "workspace_busy=1" in held
    assert "memory_pressure=elevated" in held


@pytest.mark.parametrize(
    ("res", "expected"),
    [
        (kbd.DispatchResult(respawn_guarded=[("a", "active_pr"), ("b", "recent_success"), ("c", "active_pr")]),
         "active_pr=2, recent_success=1"),
        (kbd.DispatchResult(rate_limited=["a", "b"]), "rate_limited=2"),
        (kbd.DispatchResult(skipped_locked=True), "skipped_locked=1"),
        (kbd.DispatchResult(memory_pressure="critical"), "memory_pressure=critical"),
        (kbd.DispatchResult(), ""),
    ],
)
def test_existing_hold_reasons_render_unchanged(res, expected):
    assert kbs.describe_suppression([res]) == expected


@pytest.mark.parametrize(
    ("results", "expected"),
    [
        ([kbd.DispatchResult(skipped_workspace_busy=[("t", "/r")])], True),
        ([kbd.DispatchResult(skipped_workspace_busy=[("t", "/r")]), None], True),
        ([kbd.DispatchResult()], False),
        ([kbd.DispatchResult(skipped_workspace_busy=[("t", "/r")], respawn_guarded=[("u", "active_pr")])], False),
        ([kbd.DispatchResult(skipped_workspace_busy=[("t", "/r")], auto_blocked=["u"])], False),
        ([kbd.DispatchResult(skipped_workspace_busy=[("t", "/r")]), kbd.DispatchResult(rate_limited=["u"])], False),
        ([kbd.DispatchResult(skipped_workspace_busy=[("t", "/r")], memory_pressure="critical")], False),
        # An unassigned ready card needs routing by the operator; the busy root is not the whole story.
        ([kbd.DispatchResult(skipped_workspace_busy=[("t", "/r")], skipped_unassigned=["u"])], False),
    ],
)
def test_held_only_by_busy_workspace(results, expected):
    assert kbs.held_only_by_busy_workspace(results) is expected


def _run_gateway_watcher(monkeypatch, caplog, res):
    import gateway.kanban_watchers as kw

    runner = object.__new__(kw.GatewayKanbanWatchersMixin)
    runner._running = True
    runner._kanban_dispatcher_lock_handle = None
    monkeypatch.setattr(runner, "_kanban_dispatcher_boot", lambda: (dict, object(), {}))
    monkeypatch.setattr(runner, "_release_kanban_dispatcher_lock", lambda: None, raising=False)

    class _Dispatcher:
        def __init__(self, *a, **k):
            pass

        def refresh_caps(self, _load):
            pass

        def tick_once(self):
            return [("board", res)]

        def ready_nonempty(self):
            return True

    ticks = {"n": 0}

    async def _direct(fn, *args):
        return fn(*args)

    async def _sleep(_delay):
        ticks["n"] += 1
        if ticks["n"] > kw._HEALTH_WINDOW:
            runner._running = False

    monkeypatch.setattr(kw, "_KanbanDispatcher", _Dispatcher)
    monkeypatch.setattr(kw, "_resolve_dispatcher_settings", lambda cfg, kb: SimpleNamespace(interval=1.0))
    monkeypatch.setattr(kw, "_to_thread_process_service", _direct)
    monkeypatch.setattr(kw, "_kanban_dispatch_allowed", lambda: True)
    monkeypatch.setattr(kw, "_resolve_auto_decompose_settings", lambda load_config: (False, 0))
    monkeypatch.setattr(kw, "_log_spawn_results", lambda results: False)
    monkeypatch.setattr(kbd, "reap_worker_zombies", list)
    monkeypatch.setattr(kw.asyncio, "sleep", _sleep)
    monkeypatch.setattr(runner, "_sleep_between_ticks", _sleep, raising=False)

    with caplog.at_level(logging.WARNING, logger=kw.logger.name):
        asyncio.run(asyncio.wait_for(runner._kanban_dispatcher_watcher(), timeout=5.0))
    stuck = [r.getMessage() for r in caplog.records if "dispatcher stuck" in r.getMessage()]
    assert stuck, [r.getMessage() for r in caplog.records]
    return stuck[0]


def test_gateway_stuck_warning_names_busy_workspace_not_profile_health(monkeypatch, caplog):
    res = kbd.DispatchResult(skipped_workspace_busy=[("t_code", "/srv/shared")])
    msg = _run_gateway_watcher(monkeypatch, caplog, res)
    assert "workspace_busy=1" in msg
    assert "/srv/shared" in msg
    assert "busy workspace" in msg
    assert "profile health" not in msg


def test_gateway_stuck_warning_keeps_profile_health_hint_for_other_holds(monkeypatch, caplog):
    res = kbd.DispatchResult(respawn_guarded=[("t_held", "active_pr")])
    msg = _run_gateway_watcher(monkeypatch, caplog, res)
    assert "Last tick held back: active_pr=1." in msg
    assert "profile health" in msg


def _run_cli_daemon(monkeypatch, capsys, res):
    from hermes_cli import kanban_ops

    def _fake_daemon(*, interval, max_spawn, failure_limit, on_tick):
        for _ in range(6):  # HEALTH_WINDOW consecutive bad ticks
            on_tick(res)

    class _Conn:
        def __enter__(self):
            return None

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(kanban_ops.kbd, "run_daemon", _fake_daemon)
    monkeypatch.setattr(kanban_ops.kbd, "has_spawnable_ready", lambda conn: True)
    monkeypatch.setattr(kanban_ops.kbc, "connect_closing", lambda: _Conn())
    monkeypatch.setattr(kanban_ops.kb, "init_db", lambda *a, **k: None)
    args = SimpleNamespace(force=True, interval=1, max=None, failure_limit=kbd.DEFAULT_FAILURE_LIMIT,
                           pidfile=None, verbose=False)
    kanban_ops._cmd_daemon(args)
    err = capsys.readouterr().err
    stuck = [line for line in err.splitlines() if "dispatcher stuck" in line]
    assert stuck, err
    return stuck[0]


def test_cli_daemon_stuck_warning_names_busy_workspace_not_profile_health(monkeypatch, capsys):
    res = kbd.DispatchResult(skipped_workspace_busy=[("t_code", "/srv/shared")])
    line = _run_cli_daemon(monkeypatch, capsys, res)
    assert "workspace_busy=1" in line
    assert "/srv/shared" in line
    assert "busy workspace" in line
    assert "profile health" not in line


def test_cli_daemon_stuck_warning_keeps_profile_health_hint_for_other_holds(monkeypatch, capsys):
    res = kbd.DispatchResult(rate_limited=["t_quota"])
    line = _run_cli_daemon(monkeypatch, capsys, res)
    assert "Last tick held back: rate_limited=1." in line
    assert "profile health" in line
