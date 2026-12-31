"""A due job that loses its ledger row between claim and start is re-fired, never dropped.

Field incident: ``cron/executions.db`` lived in a git-tracked home. A commit's pre-commit
stash swapped the HEAD copy of the file in for the hook run, so rows the ticker had just
claimed vanished; every ``claimed`` -> ``running`` CAS on that tick matched 0 rows and the
jobs were skipped with "lost execution ownership before start". The stash pop then brought the
rows back as phantom ``claimed`` rows. A finite one-shot had already spent its dispatch in
``claim_dispatch``, so it never fired again, ``cronjob run`` was refused, and nobody was told.

These tests reproduce that with the real tick, the real job store and the real ledger: the
ledger file is swapped out the same way after the tick's claims and put back afterwards.
"""
from __future__ import annotations

import logging
import shutil
import sqlite3
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import cron.jobs as jobs_mod

_LOST_START = "lost execution ownership before start"


@pytest.fixture
def home(tmp_path, monkeypatch):
    from cron import executions
    from cron import scheduler as sched

    hermes_home = tmp_path / ".hermes"
    (hermes_home / "cron").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setattr(jobs_mod, "HERMES_DIR", hermes_home)
    monkeypatch.setattr(jobs_mod, "CRON_DIR", hermes_home / "cron")
    monkeypatch.setattr(jobs_mod, "JOBS_FILE", hermes_home / "cron" / "jobs.json")
    monkeypatch.setattr(jobs_mod, "OUTPUT_DIR", hermes_home / "cron" / "output")
    monkeypatch.setattr(executions, "EXECUTIONS_FILE", hermes_home / "cron" / "executions.db")
    # Agent-free runs: no detached worker; run_job and delivery are stubbed per test.
    monkeypatch.setattr(sched, "_launch_external_cron_worker", lambda _job: False)
    sched._running_job_ids.clear()
    sched._last_dead_owner_reap_at.clear()
    yield hermes_home
    sched._running_job_ids.clear()


def _due_job(job_id: str, *, once: bool) -> dict:
    from hermes_time import now

    due = (now() - timedelta(seconds=5)).isoformat()
    schedule = ({"kind": "once", "run_at": due, "display": "once"} if once
                else {"kind": "interval", "minutes": 15, "display": "every 15m"})
    return {
        "id": job_id, "name": f"job {job_id}", "prompt": "do the thing",
        "schedule": schedule, "schedule_display": schedule["display"],
        "repeat": {"times": 1 if once else None, "completed": 0},
        "enabled": True, "state": "scheduled", "next_run_at": due,
        "deliver": "local", "created_at": due,
    }


def _install_runner(monkeypatch) -> list[str]:
    from cron import scheduler as sched

    started: list[str] = []

    def fake_run_job(job, **_kwargs):
        started.append(job["id"])
        return True, "out", "done", None

    monkeypatch.setattr(sched, "run_job", fake_run_job)
    return started


def _install_notice_spy(monkeypatch) -> list[tuple[str, bool]]:
    from cron import scheduler as sched

    notices: list[tuple[str, bool]] = []

    def spy(job, content, adapters=None, loop=None, *, for_failure=False):
        notices.append((job["id"], for_failure))

    monkeypatch.setattr(sched, "_deliver_result", spy)
    return notices


def _swap_ledger_after_claims(monkeypatch, home: Path, claims: int):
    """Swap ``executions.db`` for its pre-tick copy once ``claims`` rows are claimed, and hold
    every pool worker until then, so each job reaches its claimed -> running CAS on the
    swapped file. That is what a git checkout of a tracked ledger does mid-tick. Returns
    ``restore()``, which puts the claimed file back, as the stash pop does.
    """
    from cron import executions, scheduler as sched

    ledger = home / "cron" / "executions.db"
    executions.list_executions()  # the schema exists, so there is a HEAD copy to swap in
    head_copy = home / "executions.head.db"
    shutil.copyfile(ledger, head_copy)
    stashed = home / "executions.stashed.db"
    real_create, real_claim = sched.create_execution, sched.claim_job_for_fire
    swapped = threading.Event()
    created: list[str] = []

    def create_then_maybe_swap(job_id, **kwargs):
        record = real_create(job_id, **kwargs)
        created.append(record["id"])
        if len(created) == claims:
            shutil.copyfile(ledger, stashed)
            shutil.copyfile(head_copy, ledger)
            swapped.set()
        return record

    def claim_after_swap(job_id, **kwargs):
        assert swapped.wait(10), "the swap never happened"
        return real_claim(job_id, **kwargs)

    monkeypatch.setattr(sched, "create_execution", create_then_maybe_swap)
    monkeypatch.setattr(sched, "claim_job_for_fire", claim_after_swap)

    def restore() -> None:
        monkeypatch.setattr(sched, "create_execution", real_create)
        monkeypatch.setattr(sched, "claim_job_for_fire", real_claim)
        shutil.copyfile(stashed, ledger)

    return restore


def _job(job_id: str) -> dict:
    return next(j for j in jobs_mod.load_jobs() if j["id"] == job_id)


def _lost_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if _LOST_START in r.getMessage()]


def _lose_one_start(home, monkeypatch, caplog, job: dict):
    """Store *job*, lose its start on one tick, put the ledger back."""
    from cron import scheduler as sched

    jobs_mod.save_jobs([job])
    restore = _swap_ledger_after_claims(monkeypatch, home, claims=1)
    with caplog.at_level(logging.WARNING, logger="cron.scheduler"):
        sched.tick(verbose=False, sync=True)
    restore()
    assert _lost_records(caplog), "the swap must reproduce the field loss"


def test_due_jobs_on_one_tick_that_lose_their_rows_all_start_exactly_once(
        home, monkeypatch, caplog):
    """N due jobs on one tick (as at 09:00); the ledger is swapped mid-tick. Today every job is
    skipped and none comes back; every job must start exactly once, with no phantom row left."""
    from cron import executions, scheduler as sched

    ids = [f"recurring-{i}" for i in range(8)] + ["publish"]
    jobs_mod.save_jobs([_due_job(i, once=False) for i in ids[:-1]] + [_due_job("publish", once=True)])
    started = _install_runner(monkeypatch)
    _install_notice_spy(monkeypatch)
    restore = _swap_ledger_after_claims(monkeypatch, home, claims=len(ids))

    with caplog.at_level(logging.WARNING, logger="cron.scheduler"):
        sched.tick(verbose=False, sync=True)
    restore()
    assert {r.getMessage().split()[2] for r in _lost_records(caplog)} == set(ids)
    assert started == []

    sched._last_dead_owner_reap_at.clear()  # the next reap is not throttled away
    sched.tick(verbose=False, sync=True)

    assert sorted(started) == sorted(ids), "every due job runs, once"
    stuck = [r for r in executions.list_executions(limit=200)
             if r["status"] == "claimed" and r["started_at"] is None]
    assert stuck == [], "no phantom claimed rows survive"


def test_lost_start_is_an_error_with_a_failure_notice(home, monkeypatch, caplog):
    _install_runner(monkeypatch)
    notices = _install_notice_spy(monkeypatch)
    _lose_one_start(home, monkeypatch, caplog, _due_job("publish", once=True))

    assert all(r.levelno == logging.ERROR for r in _lost_records(caplog)), "never a silent WARNING"
    assert notices == [("publish", True)], "the notice leaves through the failure lane"


def test_one_shot_that_lost_its_start_fires_on_the_next_tick(home, monkeypatch, caplog):
    from cron import scheduler as sched

    started = _install_runner(monkeypatch)
    _install_notice_spy(monkeypatch)
    _lose_one_start(home, monkeypatch, caplog, _due_job("publish", once=True))
    handed_back = _job("publish")
    assert handed_back["repeat"]["completed"] == 0, "the dispatch is handed back"
    assert handed_back.get("fire_claim") is None

    sched.tick(verbose=False, sync=True)

    assert started == ["publish"]
    assert _job("publish")["repeat"]["completed"] == 1


def test_one_shot_that_lost_its_start_still_fires_after_its_grace_window(
        home, monkeypatch, caplog):
    """A lost start was skipped, not missed: the 120 s one-shot grace must not retire it."""
    from hermes_time import now
    from cron import scheduler as sched

    started = _install_runner(monkeypatch)
    _install_notice_spy(monkeypatch)
    _lose_one_start(home, monkeypatch, caplog, _due_job("publish", once=True))
    jobs = jobs_mod.load_jobs()
    jobs[0]["next_run_at"] = (now() - timedelta(minutes=20)).isoformat()
    jobs_mod.save_jobs(jobs)

    sched.tick(verbose=False, sync=True)

    assert started == ["publish"]


def test_manual_run_of_a_one_shot_that_lost_its_start_is_not_refused(
        home, monkeypatch, caplog):
    from tools.cronjob_tools import _execute_job_now

    started = _install_runner(monkeypatch)
    _install_notice_spy(monkeypatch)
    _lose_one_start(home, monkeypatch, caplog, _due_job("publish", once=True))

    result = _execute_job_now(_job("publish"))

    assert result.get("success") is True, result
    assert started == ["publish"]


def test_recurring_job_that_lost_its_start_gets_its_occurrence_back(
        home, monkeypatch, caplog):
    from cron import scheduler as sched

    started = _install_runner(monkeypatch)
    _install_notice_spy(monkeypatch)
    job = _due_job("hourly", once=False)
    _lose_one_start(home, monkeypatch, caplog, job)

    sched.tick(verbose=False, sync=True)
    assert started == ["hourly"], "the advanced-past occurrence is restored once"
    sched.tick(verbose=False, sync=True)
    assert started == ["hourly"], "and only once"


_LEDGER_ERRORS = [
    pytest.param(lambda: sqlite3.OperationalError("attempt to write a readonly database"),
                 id="readonly"),
    pytest.param(lambda: sqlite3.DatabaseError("database disk image is malformed"), id="malformed"),
    pytest.param(lambda: OSError(5, "Input/output error"), id="oserror"),
]


@pytest.mark.parametrize("make_error", _LEDGER_ERRORS)
def test_one_shot_whose_start_cas_raises_is_handed_back(home, monkeypatch, caplog, make_error):
    """The 09:15 shape: the claimed -> running CAS raises on a readonly or swapped ledger. Nothing
    ran, so the one-shot keeps its dispatch and fires on the next tick, with an ERROR and a
    failure notice, instead of being spent by the crash path."""
    from cron import scheduler as sched

    started = _install_runner(monkeypatch)
    notices = _install_notice_spy(monkeypatch)
    jobs_mod.save_jobs([_due_job("publish", once=True)])
    real_cas = sched.mark_execution_running

    def raising_cas(_execution_id):
        raise make_error()

    monkeypatch.setattr(sched, "mark_execution_running", raising_cas)
    with caplog.at_level(logging.WARNING, logger="cron.scheduler"):
        sched.tick(verbose=False, sync=True)
    monkeypatch.setattr(sched, "mark_execution_running", real_cas)

    assert started == []
    assert _job("publish")["repeat"]["completed"] == 0, "the dispatch is handed back"
    assert notices == [("publish", True)]
    lost = _lost_records(caplog)
    assert lost and all(r.levelno == logging.ERROR for r in lost)

    sched.tick(verbose=False, sync=True)
    assert started == ["publish"]


@pytest.mark.parametrize("make_error", _LEDGER_ERRORS)
def test_lost_start_whose_ownership_read_raises_is_still_handed_back(
        home, monkeypatch, caplog, make_error):
    """The ownership read after a lost start hits the same bad ledger file. That must not spend
    the one-shot through the crash path: an unreadable row is not proof another owner runs it."""
    from cron import executions, scheduler as sched

    started = _install_runner(monkeypatch)
    _install_notice_spy(monkeypatch)

    def raising_read(_execution_id):
        raise make_error()

    monkeypatch.setattr(executions, "execution_held_elsewhere", raising_read)
    _lose_one_start(home, monkeypatch, caplog, _due_job("publish", once=True))

    handed_back = _job("publish")
    assert handed_back["repeat"]["completed"] == 0, "the dispatch is handed back"
    assert handed_back["state"] != "completed"

    sched.tick(verbose=False, sync=True)
    assert started == ["publish"]


def test_manual_run_that_lost_its_start_does_not_promise_a_re_fire(home, monkeypatch):
    """A run-now ahead of the job's next slot is an extra fire: the tick does not re-fire it, so
    its notice must not say it will be."""
    from hermes_time import now
    from cron import scheduler as sched
    from tools.cronjob_tools import _execute_job_now

    started = _install_runner(monkeypatch)
    _install_notice_spy(monkeypatch)
    job = _due_job("hourly", once=False)
    job["next_run_at"] = (now() + timedelta(minutes=10)).isoformat()
    jobs_mod.save_jobs([job])
    monkeypatch.setattr(sched, "mark_execution_running", lambda _execution_id: None)

    _execute_job_now(_job("hourly"))

    assert started == []
    detail = _job("hourly")["last_fire_error"]["detail"]
    assert "next tick" not in detail
    assert "again" in detail, "it tells the user to run it again"


def test_lost_start_on_a_row_another_process_runs_is_left_to_that_process(
        home, monkeypatch, caplog):
    """A row a restart-safe worker adopted is not ours to settle: no notice, no hand-back."""
    from cron import executions, scheduler as sched

    jobs_mod.save_jobs([_due_job("publish", once=True)])
    started = _install_runner(monkeypatch)
    notices = _install_notice_spy(monkeypatch)
    real_create = sched.create_execution
    own_process_id = executions._PROCESS_ID

    def create_then_adopt_elsewhere(job_id, **kwargs):
        record = real_create(job_id, **kwargs)
        assert executions.mark_execution_handoff_pending(record["id"]) is not None
        executions._PROCESS_ID = "worker-process"
        try:
            assert executions.adopt_claimed_execution(record["id"]) is not None
        finally:
            executions._PROCESS_ID = own_process_id
        return record

    monkeypatch.setattr(sched, "create_execution", create_then_adopt_elsewhere)
    with caplog.at_level(logging.WARNING, logger="cron.scheduler"):
        sched.tick(verbose=False, sync=True)

    assert started == []
    assert notices == []
    assert _job("publish")["repeat"]["completed"] == 1, "the adopting worker owns that dispatch"
    lost = _lost_records(caplog)
    assert lost and all(r.levelno == logging.WARNING for r in lost)


def test_double_fire_guards_are_not_weakened(home, monkeypatch):
    """A job already in flight in this process is not dispatched again, and a live fire claim
    still blocks a second claimant."""
    from cron import scheduler as sched
    from cron.jobs import claim_job_for_fire

    jobs_mod.save_jobs([_due_job("publish", once=True), _due_job("hourly", once=False)])
    started = _install_runner(monkeypatch)
    _install_notice_spy(monkeypatch)

    owner = object()
    assert sched.try_register_running_job("hourly", owner=owner)
    try:
        sched.tick(verbose=False, sync=True)
    finally:
        sched.release_running_job("hourly", owner=owner)
    assert started == ["publish"], "the in-flight job is skipped"

    jobs_mod.save_jobs([_due_job("hourly", once=False)])
    assert isinstance(claim_job_for_fire("hourly", return_job=True), dict)
    assert claim_job_for_fire("hourly", return_job=True) is False, "a live fire claim wins"
