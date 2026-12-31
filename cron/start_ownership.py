"""A run that loses its ``claimed`` -> ``running`` transition before it starts.

The executions ledger is the run's ownership record, and the claimed -> running CAS is the last
gate before any side effect. It matches 0 rows when the row is no longer this process's claim:

- another process adopted it (a restart-safe worker) or settled it. That owner runs or has
  run the attempt, so this fire stands down quietly.
- the row is gone or rolled back while this process still holds the job's fire claim. Seen in
  the field when ``cron/executions.db`` sat in a git-tracked home and a pre-commit stash swapped
  the committed copy in mid-tick. Nobody runs the occurrence. Dropping it was the bug: a finite
  one-shot had already spent its dispatch (``claim_dispatch``), so it never fired again, a
  manual run was refused, and the only trace was a WARNING.

The CAS can also raise on the same bad file (``attempt to write a readonly database``, a
malformed image). Its transaction rolled back, so the row never became ``running``: that is the
same loss, not a crash, and must not reach the crash path, which spends a one-shot.

In the second case nothing has run, so the occurrence goes back on the schedule (owner-fenced on
the fire claim) and the operator gets the job's normal failure notice.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any, Optional

logger = logging.getLogger("cron.scheduler")

# What a broken or swapped ledger file raises: sqlite3 errors and the I/O beneath them.
LEDGER_ERRORS = (sqlite3.Error, OSError)

_LOST_START_CAUSE = (
    "its record in the cron run ledger changed underneath the scheduler before the run began, "
    "so nothing ran.")
_LOST_START_SCHEDULED = (
    f"The scheduled run did not start: {_LOST_START_CAUSE} The job was put back on the schedule "
    "and fires on the next tick.")
_LOST_START_MANUAL = (
    f"The manual run did not start: {_LOST_START_CAUSE} Run it again; the job's schedule is "
    "unchanged.")


def lost_start_error(job: dict[str, Any]) -> str:
    """The user-facing text for *job*'s lost start. A manual extra fire is not re-fired by the
    tick, so only the scheduled occurrence may promise the next tick."""
    from cron import extra_fire

    return _LOST_START_MANUAL if extra_fire.is_extra(job) else _LOST_START_SCHEDULED


def mark_running_or_none(execution_id: str) -> Optional[dict[str, Any]]:
    """The claimed -> running CAS; ``None`` when this fire did not win it, including when the
    ledger raised (the rolled-back write left the row unstarted)."""
    from cron import scheduler

    try:
        return scheduler.mark_execution_running(execution_id)
    except LEDGER_ERRORS as exc:
        logger.error("Cron execution %s could not be marked running: %s", execution_id, exc)
        return None


def _held_elsewhere(execution_id: str) -> bool:
    """An unreadable ledger row is no proof that another owner runs the attempt."""
    from cron import executions

    try:
        return executions.execution_held_elsewhere(execution_id)
    except LEDGER_ERRORS as exc:
        logger.error("Cron execution %s ownership could not be read: %s", execution_id, exc)
        return False


def _finish(execution_id: str, error: str, delivery_outcome: Optional[str] = None) -> None:
    """Close the ledger row. On a broken ledger the reconcile sweep settles it later; raising
    here would send the fire down the crash path for a run that never started."""
    from cron import scheduler

    try:
        scheduler.finish_execution(
            execution_id, success=False, error=error, delivery_outcome=delivery_outcome)
    except LEDGER_ERRORS as exc:
        logger.error("Cron execution %s could not be closed as never started: %s", execution_id, exc)


def _hand_back(job: dict[str, Any], scheduled_instant: Optional[str]) -> None:
    """Undo what this fire's claim and dispatch took from *job*, in the store record."""
    from cron import extra_fire
    from cron.jobs import _hermes_now
    from cron.occurrences import pending_slot_stamp

    claim = job.get("fire_claim")
    manual = extra_fire.is_extra(job)  # read before the claim is cleared
    detail = lost_start_error(job)
    job["fire_claim"] = None
    now = _hermes_now()
    job["last_fire_error"] = {"at": now.isoformat(), "detail": detail}
    if manual or not isinstance(claim, dict):
        return  # a manual run took no dispatch and left the scheduled slot in place
    kind = (job.get("schedule") or {}).get("kind")
    if kind == "once":
        repeat = job.get("repeat") or {}
        if (repeat.get("times") or 0) > 0 and repeat.get("completed", 0) > 0:
            repeat["completed"] -= 1  # claim_dispatch spent it; nothing ran
        # The marker of a one-shot that was skipped, not missed: it keeps the job firing on the
        # next tick even past the one-shot grace window (missed_runs.retire_expired_oneshot).
        job["run_claim"] = {"outage": True}
    elif kind in {"cron", "interval"} and scheduled_instant:
        # The tick advanced next_run_at before dispatch; the due scan restores this slot once.
        job["pending_slot"] = pending_slot_stamp(scheduled_instant, now)


def release_unstarted_occurrence(job: dict[str, Any], fire_owner: Optional[str]) -> bool:
    """Put a never-started fire's occurrence back. False when *fire_owner* no longer holds the
    job's fire claim: another fire owns the job now, and its own bookkeeping stands."""
    from cron.jobs import _under_fire_fence, _with_job, save_jobs

    def apply(jobs, _i, stored):
        claim = stored.get("fire_claim")
        if fire_owner is not None and (not isinstance(claim, dict) or claim.get("by") != fire_owner):
            return False
        _hand_back(stored, job.get("_scheduled_instant"))
        save_jobs(jobs)
        return True

    job_id = str(job["id"])
    return bool(_under_fire_fence(job_id, lambda: _with_job(job_id, apply, False)))


def handle_lost_start(
    job: dict[str, Any], execution_id: str, fire_owner: Optional[str], *, adapters, loop,
) -> None:
    """The fire lost its start; decide whose occurrence it is and settle it."""
    from cron import scheduler
    from cron.executions import note_never_started

    job_id = job["id"]
    if _held_elsewhere(execution_id):
        logger.warning(
            "Cron job %s lost execution ownership before start; another owner holds execution %s",
            job_id, execution_id)
        return
    note_never_started(execution_id)
    error = lost_start_error(job)
    if not release_unstarted_occurrence(job, fire_owner):
        logger.warning(
            "Cron job %s lost execution ownership before start; its fire claim moved to another "
            "owner", job_id)
        _finish(execution_id, error)
        return
    logger.error(
        "Cron job %s lost execution ownership before start (execution %s); nothing ran, so the "
        "occurrence was put back on the schedule", job_id, execution_id)
    delivery_error, outcome = scheduler._deliver_crash_failure(
        job, error, adapters=adapters, loop=loop)
    if delivery_error:
        logger.error("Job '%s': lost-start notice was not delivered: %s", job_id, delivery_error)
    # Usually a no-op (the row is gone); the reconcile sweep settles it if it comes back.
    _finish(execution_id, error, outcome)
