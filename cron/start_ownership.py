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

In the second case nothing has run, so the occurrence goes back on the schedule (owner-fenced on
the fire claim) and the operator gets the job's normal failure notice.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger("cron.scheduler")

LOST_START_ERROR = (
    "The scheduled run did not start: its record in the cron run ledger changed underneath the "
    "scheduler before the run began, so nothing ran. The job was put back on the schedule and "
    "fires on the next tick."
)


def _hand_back(job: dict[str, Any], scheduled_instant: Optional[str]) -> None:
    """Undo what this fire's claim and dispatch took from *job*, in the store record."""
    from cron import extra_fire
    from cron.jobs import _hermes_now
    from cron.occurrences import pending_slot_stamp

    claim = job.get("fire_claim")
    manual = extra_fire.is_extra(job)  # read before the claim is cleared
    job["fire_claim"] = None
    now = _hermes_now()
    job["last_fire_error"] = {"at": now.isoformat(), "detail": LOST_START_ERROR}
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
    from cron.executions import execution_held_elsewhere, note_never_started

    job_id = job["id"]
    if execution_held_elsewhere(execution_id):
        logger.warning(
            "Cron job %s lost execution ownership before start; another owner holds execution %s",
            job_id, execution_id)
        return
    note_never_started(execution_id)
    if not release_unstarted_occurrence(job, fire_owner):
        logger.warning(
            "Cron job %s lost execution ownership before start; its fire claim moved to another "
            "owner", job_id)
        scheduler.finish_execution(execution_id, success=False, error=LOST_START_ERROR)
        return
    logger.error(
        "Cron job %s lost execution ownership before start (execution %s); nothing ran, so the "
        "occurrence was put back on the schedule", job_id, execution_id)
    delivery_error, outcome = scheduler._deliver_crash_failure(
        job, LOST_START_ERROR, adapters=adapters, loop=loop)
    if delivery_error:
        logger.error("Job '%s': lost-start notice was not delivered: %s", job_id, delivery_error)
    # Usually a no-op (the row is gone); the reconcile sweep settles it if it comes back.
    scheduler.finish_execution(
        execution_id, success=False, error=LOST_START_ERROR, delivery_outcome=outcome)
