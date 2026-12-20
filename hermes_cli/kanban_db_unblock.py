"""``unblock_task`` and the lane it resumes into.

By default a card returns to the phase it was blocked from (``review`` when a reviewer
blocked it). A blocker that knows the answer is the maker's to act on records
``resume_lane='ready'`` on the block (``kanban_block``/``kanban block --resume-lane``), and
the unblock then lands in ``ready`` under the card's ready-lane owner: a reviewer asking
the human to pick between concepts the maker then installs. ``to=`` overrides both.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached late-bound via
``_kb`` (import-cycle breaking).
"""

from __future__ import annotations

import sqlite3
import time
from typing import Optional

RESUME_LANES = ("ready", "review")


def validate_resume_lane(lane: Optional[str]) -> Optional[str]:
    """*lane* when it is ``None`` or a resumable lane, else ``ValueError``."""
    if lane is not None and lane not in RESUME_LANES:
        raise ValueError(f"resume lane must be one of {list(RESUME_LANES)} or None")
    return lane


def _recorded_resume_lane(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """``resume_lane`` from the newest ``blocked`` event, when that block is the current one."""
    row = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? "
        "AND kind IN ('blocked', 'block_loop_detected', 'unblocked') ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None or row["kind"] == "unblocked":
        return None
    lane = _kb._json_dict(row["payload"]).get("resume_lane")
    return lane if lane in RESUME_LANES else None


def _ready_owner(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """The ``ready`` lane of the card's owner map, else the implementer its review recorded."""
    from hermes_cli.kanban_db_dispatch_active_pr import _owner_map

    owner = _owner_map(conn, task_id).get("ready")
    if not owner:
        handoff = _kb._json_dict(_kb._row_get(_kb._latest_event(conn, task_id, "review_requested"), "payload"))
        owner = handoff.get("implementer")
    return _kb._canonical_assignee(_kb._nonblank_str(owner))


def _review_owner(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    from hermes_cli.kanban_db_dispatch_active_pr import _reviewer_for

    return _reviewer_for(conn, task_id)


_LANE_OWNER = {"ready": _ready_owner, "review": _review_owner}


def _hand_to_lane_owner(conn: sqlite3.Connection, task_id: str, lane: str) -> Optional[str]:
    """Reassign to *lane*'s owner inside the caller's txn; the new assignee, or None."""
    owner = _LANE_OWNER[lane](conn, task_id)
    current = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not owner or current is None or current["assignee"] == owner:
        return None
    conn.execute("UPDATE tasks SET assignee = ? WHERE id = ?", (owner, task_id))
    # ``from`` marks a real handoff, which lifts the active_pr guard for the maker.
    _kb._append_event(conn, task_id, "assigned", {"assignee": owner, "from": current["assignee"]})
    return owner


def _blocked_maker(conn: sqlite3.Connection, task_id: str, unblocked_id: int, left_off: str) -> Optional[str]:
    """The assignee a ready-lane block was raised under: the ``from`` of the handoff the
    unblock made, else the still-current assignee. None for a review-lane block."""
    if left_off != "ready":
        return None
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'assigned' AND id > ? "
        "ORDER BY id LIMIT 1", (task_id, unblocked_id),
    ).fetchone()
    maker = _kb._json_dict(_kb._row_get(row, "payload")).get("from") if row else None
    if maker is None:
        maker = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (task_id,)).fetchone()["assignee"]
    return _kb._canonical_assignee(_kb._nonblank_str(maker))


def record_review_entry(conn: sqlite3.Connection, task_id: str) -> None:
    """Write the ``review_requested`` provenance :func:`request_review` writes for a card
    the newest unblock sent to ``review``, once, when it lands there (at the unblock, or
    at the promotion out of ``todo`` when a parent held it). ``request_changes`` and
    ``reopen_review_task`` route the card back to its ``implementer``: the ready-lane
    owner, else the prior handoff's implementer, else the maker the block was raised
    under. The reviewer is the review-lane owner, else the prior handoff's."""
    unblocked = conn.execute(
        "SELECT id, payload FROM task_events WHERE task_id = ? AND kind = 'unblocked' "
        "ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    data = _kb._json_dict(_kb._row_get(unblocked, "payload"))
    if unblocked is None or data.get("resume_status") != "review" or conn.execute(
        "SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'review_requested' AND id > ?",
        (task_id, unblocked["id"]),
    ).fetchone():
        return
    maker = _blocked_maker(conn, task_id, unblocked["id"], data.get("left_off", "review"))
    prior = _kb._json_dict(_kb._row_get(_kb._latest_event(conn, task_id, "review_requested"), "payload"))
    _kb._append_event(conn, task_id, "review_requested", {
        "summary": None,
        "implementer": _ready_owner(conn, task_id) or maker,
        "reviewer": _review_owner(conn, task_id) or _kb._canonical_assignee(_kb._nonblank_str(prior.get("reviewer"))),
    })


def unblock_task(
    conn: sqlite3.Connection, task_id: str, *, to: Optional[str] = None,
    allow_loop_parked: bool = False,
) -> bool:
    """``blocked``/``scheduled`` -> its resumable phase (parent re-gated), closing any
    leaked run first. The phase is *to* when given, else the block's recorded
    ``resume_lane``, else where it left off (``review`` for a reviewer's block).
    Resuming into the other lane than the one it left (``ready`` from a review block, or
    ``review`` from a maker block) hands the card to that lane's owner. Landing in
    ``review`` records the ``review_requested`` handoff a bounce routes back on. A card the
    loop breaker parked (in ``triage``, or moved on by an older version) needs
    ``allow_loop_parked``: pass it for a person."""
    validate_resume_lane(to)
    now = int(time.time())
    with _kb.write_txn(conn):
        status = _kb._task_status(conn, task_id)
        held = status in ("triage", "blocked", "scheduled") and _kb.is_loop_parked(conn, task_id)
        if (held and not allow_loop_parked) or (status not in ("blocked", "scheduled") and not held):
            return False
        left_off = "ready" if status == "scheduled" else _kb._resume_status_from_events(conn, task_id)
        recorded = _recorded_resume_lane(conn, task_id) if status == "blocked" else None
        resume_status = to or recorded or left_off
        _kb._reclaim_dangling_run(
            conn, task_id, statuses=(status,), now=now,
            note="invariant recovery on unblock",
        )
        # Re-gate on parent completion before restoring the source phase.
        landing_status = _kb._landing_status_after_parents(conn, task_id)
        new_status = "review" if landing_status == "ready" and resume_status == "review" else landing_status
        # ``block_kind``/``block_recurrences`` deliberately survive the unblock:
        # resetting them is the amnesia that let cron-unblock <-> re-block loop
        # unbounded; only complete_task clears them. ``consecutive_failures``
        # (the dispatcher's spawn/crash counter) IS reset — a deliberate unblock
        # is a fresh start for the retry budget.
        cur = conn.execute(
            "UPDATE tasks SET status = ?, current_run_id = NULL, scheduled_until = NULL, "
            "consecutive_failures = 0, last_failure_error = NULL "
            "WHERE id = ? AND status = ?", (new_status, task_id, status),
        )
        if cur.rowcount != 1:
            return False
        payload = {"status": new_status, "resume_status": resume_status}
        if resume_status != left_off:
            payload["left_off"] = left_off
        _kb._append_event(
            conn, task_id, "unblocked",
            payload if new_status != "ready" or resume_status != "ready" or left_off != "ready" else None,
        )
        # Crossing between the maker's and the reviewer's lane hands the card to the other owner.
        reassigned = _hand_to_lane_owner(conn, task_id, resume_status) if resume_status != left_off else None
        if new_status == "review":
            record_review_entry(conn, task_id)
    if reassigned:
        _kb.notify_task_updated(conn, task_id, ("assignee",))
    return True


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
