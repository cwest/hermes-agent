"""Where a ``block_task`` call lands, and the unblock-loop count behind it.

``_route_block`` picks the status (``todo`` / ``blocked`` / ``triage``), the
event kind and the ``block_kind``/``block_recurrences`` update.
``_needs_input_was_answered`` decides whether a ``needs_input`` re-block is a
fresh round rather than a loop.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking).
"""

from __future__ import annotations

import sqlite3
from typing import Optional


def _needs_input_was_answered(conn: sqlite3.Connection, task_id: str, reason: Optional[str]) -> bool:
    """True when the previous block got an answer and this one asks something new.

    Both must hold: someone other than the assignee commented after the previous
    block (the window opens at the block, since the answer often lands before the
    unblock), and *reason* differs from that block's. A taste gate's second round
    is the shape: the human rejects O1-O3, the worker pitches O4-O6. The
    ``BLOCKED: <reason>`` echo ``hermes kanban block`` writes is not an answer.
    """
    prev = conn.execute(
        "SELECT payload, created_at FROM task_events WHERE task_id = ? "
        "AND kind IN ('blocked', 'block_loop_detected') ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    prev_reason = (_kb._json_dict(_kb._row_get(prev, "payload")).get("reason") or "").strip()
    if prev is None or prev_reason == (reason or "").strip():
        return False
    row = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (task_id,)).fetchone()
    assignee = _kb._canonical_assignee(_kb._nonblank_str(_kb._row_get(row, "assignee")))
    echo = f"BLOCKED: {prev_reason}"
    for comment in conn.execute(
        "SELECT author, body FROM task_comments WHERE task_id = ? AND created_at >= ?",
        (task_id, int(prev["created_at"])),
    ):
        author = _kb._canonical_assignee(_kb._nonblank_str(comment["author"]))
        if author and author != assignee and (comment["body"] or "").strip() != echo:
            return True
    return False


def _route_block(
    kind: Optional[str], reason: Optional[str], source_status: str, *,
    prev_kind: Optional[str], prev_recurrences: int, answered: bool = False,
) -> tuple[str, str, str, tuple, dict]:
    """``(new_status, event_kind, set_sql, params, payload)`` for :func:`block_task`.

    ``dependency`` never enters the human ``blocked`` bucket: it waits in
    ``todo`` for ``recompute_ready``, so a cron never sees a dependency-wait
    as something to "unblock". Callers that pass ``dependency`` with no
    incomplete parent are re-kinded to ``needs_input`` before this runs
    (see :func:`block_task`). Every other kind counts unblock-loop
    recurrences: block_task only fires from running/ready (AFTER an unblock
    returned the task to the pool), so a stored ``block_kind`` equal to the
    incoming one means blocked -> unblocked -> re-block for the same cause
    (un-typed None compares equal to a prior un-typed block). At
    ``BLOCK_RECURRENCE_LIMIT`` the task routes to ``triage`` for a human.
    ``answered`` (see :func:`_needs_input_was_answered`) restarts the count at
    1: a new question after a human reply is a fresh round, not a loop.
    """
    payload = {"reason": reason, "kind": kind, "source_status": source_status}
    if kind == "dependency":
        return "todo", "dependency_wait", "block_kind    = ?", (kind,), payload
    recurrences = prev_recurrences + 1 if prev_kind == kind and not answered else 1
    set_sql = "block_kind    = ?,\n                       block_recurrences = ?"
    payload = {"reason": reason, "kind": kind, "recurrences": recurrences, "source_status": source_status}
    if answered:
        payload["answered_reblock"] = True
    limit = _kb.BLOCK_RECURRENCE_LIMIT
    if recurrences >= limit:
        payload["limit"] = limit
        return "triage", "block_loop_detected", set_sql, (kind, recurrences), payload
    return "blocked", "blocked", set_sql, (kind, recurrences), payload


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
