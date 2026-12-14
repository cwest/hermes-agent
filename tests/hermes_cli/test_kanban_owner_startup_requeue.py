"""A run spawned into a gateway that has not finished starting is requeued, not charged to the card.

Regression for a card parked ``gave_up`` by a gateway restart it had nothing to do with. The restart
killed its worker (requeued uncharged: the owner recorded ``Gateway restarting``). The next run was
spawned while the new gateway was still starting; its managed worker never said hello
(``worker_lost reason=managed_worker_hello_timeout``) and the crash sweep charged it. The run after
that never heartbeat; its claim expired and the stale-lock reclaim charged it too, tripping the
breaker at 2/2.

Both attempts never reached a live owner because the owner was still starting: the same restart,
seen one step later. The discriminator is the owning gateway's own start time (its loop heartbeat)
against the run's start, plus proof the run never bound an interpreter or heartbeat. The same
failure well after startup, or a run that did reach its worker, still counts.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from gateway.shutdown_watchdog import write_loop_heartbeat
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_owner_recovery import OWNER_STARTING, OWNER_STARTUP_GRACE_SECONDS
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session, settle_claim

RESTART = "Gateway restarting"
HELLO_TIMEOUT = "managed_worker_hello_timeout"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kbd._recent_worker_exits.clear()
    kb.init_db()
    owner_root = tmp_path / "owner"
    owner_root.mkdir()
    store = open_persistence(profile_scope(home=owner_root), eager=True)
    with kbc.connect() as conn:
        yield conn, store, owner_root / "state.db", home
    store.close()


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def _gateway_started(home: Path, pid: int, seconds_ago: float) -> None:
    """The owning gateway's own loop heartbeat, as it writes it at boot."""
    write_loop_heartbeat(pid=pid, start_time=time.time() - seconds_ago, home=home)


def _owner_settles(store, session_id: str, request_id: str, outcome: str, result: dict | None) -> None:
    seed_session(store, session_id, "cli")
    epoch = store.runtime.begin_epoch(instance_id=f"owner:{request_id}")
    store.admissions.admit(epoch=epoch, principal_id="uid:501", session_id=session_id,
                           request_id=request_id, payload={"text": request_id})
    claimed = store.admissions.claim(epoch=epoch, session_id=session_id)
    settle_claim(store, claimed, outcome, result=result)


def _claim(conn, tid: str):
    host = kb._claimer_id().split(":", 1)[0]
    task = kb.claim_task(conn, tid, claimer=f"{host}:owner")
    assert task is not None
    kbd._set_worker_pid(conn, tid, _dead_pid())
    return task


def _admit(conn, store, ledger, tid: str, task, owner_pid: int, outcome: str, result: dict | None) -> None:
    run = task.current_run_id
    session_id, request_id = f"sess-{tid}-{run}", f'kanban:["default","{tid}",{run}]'
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "owner_admitted", {"db": str(ledger), "session_id": session_id,
                         "request_id": request_id, "pid": owner_pid, "birth": 1.0}, run_id=run)
    _owner_settles(store, session_id, request_id, outcome, result)


def _restart_kills_a_working_run(conn, store, ledger, tid: str, owner_pid: int) -> None:
    """A run that bound its interpreter and heartbeat, then died to its gateway's restart."""
    task = _claim(conn, tid)
    interpreter = _dead_pid()
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "worker_bound", {"pid": interpreter, "claim_lock": task.claim_lock,
                                                     "started_at": "x"}, run_id=task.current_run_id)
        kb._append_event(conn, tid, "worker_result", {"pid": interpreter, "claim_lock": task.claim_lock,
                         "exit_code": 130, "last_output": ""}, run_id=task.current_run_id)
    # Its heartbeat lands on tasks.last_heartbeat_at too, which the next claim does not reset.
    assert kbd.heartbeat_worker(conn, tid)
    _admit(conn, store, ledger, tid, task, owner_pid, "interrupted",
           {"result": {"final_response": "", "interrupted": True, "interrupt_message": RESTART}, "usage": {}})


def _hello_times_out(conn, store, ledger, tid: str, owner_pid: int) -> int:
    """The owner spawned the run's managed worker and it never said hello."""
    task = _claim(conn, tid)
    _admit(conn, store, ledger, tid, task, owner_pid, "failed", None)
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "worker_lost", {"reason": HELLO_TIMEOUT, "claim_lock": task.claim_lock,
                                                    "run_id": task.current_run_id, "pid": None, "bound": False},
                         run_id=task.current_run_id)
    return task.current_run_id


def _never_heartbeats(conn, tid: str, *, heartbeat: bool = False) -> int:
    """A run whose worker never reached an owner (no receipt, no bind) and whose claim then expired."""
    task = _claim(conn, tid)
    if heartbeat:
        assert kbd.heartbeat_worker(conn, tid)
    conn.execute("UPDATE tasks SET claim_expires=1 WHERE id=?", (tid,))
    conn.commit()
    return task.current_run_id


def _row(conn, tid):
    return tuple(conn.execute("SELECT status, consecutive_failures FROM tasks WHERE id=?", (tid,)).fetchone())


def _kinds(conn, tid):
    return [r[0] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=? ORDER BY id", (tid,))]


def _run_meta(conn, run_id):
    return json.loads(conn.execute("SELECT metadata FROM task_runs WHERE id=?", (run_id,)).fetchone()[0] or "{}")


def test_a_restart_then_a_hello_timeout_then_a_silent_run_never_trips_the_breaker(env):
    """The full shape: restart kill, hello timeout inside the new gateway's startup, never-heartbeat
    reclaim inside it. Every step requeues uncharged; the card ends ready with no failure counted."""
    conn, store, ledger, home = env
    tid = kb.create_task(conn, title="curation sweep", assignee="w")
    old_gateway, new_gateway = 53011, 8714

    _gateway_started(home, old_gateway, seconds_ago=3600)
    _restart_kills_a_working_run(conn, store, ledger, tid, old_gateway)
    kbd.detect_crashed_workers(conn)
    assert _row(conn, tid) == ("ready", 0)

    _gateway_started(home, new_gateway, seconds_ago=120)
    hello_run = _hello_times_out(conn, store, ledger, tid, new_gateway)
    kbd.detect_crashed_workers(conn)
    assert _row(conn, tid) == ("ready", 0)
    assert _run_meta(conn, hello_run)["owner_stopped"] == OWNER_STARTING

    _never_heartbeats(conn, tid)
    assert kb.release_stale_claims(conn) == 1

    assert _row(conn, tid) == ("ready", 0)
    assert "gave_up" not in _kinds(conn, tid)
    reclaimed = json.loads(conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='reclaimed' ORDER BY id DESC", (tid,)).fetchone()[0])
    assert reclaimed["owner_stopped"] == OWNER_STARTING


@pytest.mark.parametrize("gateway_age", [3 * OWNER_STARTUP_GRACE_SECONDS, None],
                         ids=["long-after-startup", "no-gateway-heartbeat"])
def test_a_hello_timeout_outside_a_startup_still_counts(env, gateway_age):
    conn, store, ledger, home = env
    tid = kb.create_task(conn, title="worker really failing", assignee="w")
    conn.execute("UPDATE tasks SET consecutive_failures=? WHERE id=?", (kbd.DEFAULT_FAILURE_LIMIT - 1, tid))
    conn.commit()
    if gateway_age is not None:
        _gateway_started(home, 8714, seconds_ago=gateway_age)
    _hello_times_out(conn, store, ledger, tid, 8714)

    kbd.detect_crashed_workers(conn)

    assert _row(conn, tid) == ("blocked", kbd.DEFAULT_FAILURE_LIMIT)
    assert "gave_up" in _kinds(conn, tid)


def test_a_hello_timeout_under_another_gateway_still_counts(env):
    """The startup on record is not the run's owner's (its receipt names another pid): it says
    nothing about this attempt."""
    conn, store, ledger, home = env
    tid = kb.create_task(conn, title="owned elsewhere", assignee="w")
    _gateway_started(home, 8714, seconds_ago=60)
    _hello_times_out(conn, store, ledger, tid, os.getpid() + 1_000_000)

    kbd.detect_crashed_workers(conn)

    assert _row(conn, tid) == ("ready", 1)


def test_a_worker_that_crashed_on_its_own_during_startup_still_counts(env):
    """A dead worker no owner ever admitted is the crash sweep's ordinary crash, startup or not."""
    conn, _store, _ledger, home = env
    tid = kb.create_task(conn, title="broken worker", assignee="w")
    _gateway_started(home, 8714, seconds_ago=60)
    _claim(conn, tid)

    kbd.detect_crashed_workers(conn)

    assert _row(conn, tid) == ("ready", 1)


@pytest.mark.parametrize("shape", [
    dict(gateway_age=3 * OWNER_STARTUP_GRACE_SECONDS, heartbeat=False),  # long after startup
    dict(gateway_age=60, heartbeat=True),                                 # it reached its worker
    dict(gateway_age=None, heartbeat=False),                              # no gateway heartbeat
], ids=["long-after-startup", "heartbeat", "no-gateway-heartbeat"])
def test_a_stale_reclaim_outside_the_startup_class_still_counts(env, shape):
    conn, _store, _ledger, home = env
    tid = kb.create_task(conn, title="silent", assignee="w")
    if shape["gateway_age"] is not None:
        _gateway_started(home, 8714, seconds_ago=shape["gateway_age"])
    _never_heartbeats(conn, tid, heartbeat=shape["heartbeat"])

    assert kb.release_stale_claims(conn) == 1

    assert _row(conn, tid) == ("ready", 1)
