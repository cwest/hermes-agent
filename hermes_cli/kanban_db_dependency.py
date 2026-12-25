"""Dependency gating for a card: the parent gate, and a wait on a parent's PR merging.

The parent gate (:func:`_parents_satisfied`, :func:`unsatisfied_parents`,
:func:`_landing_status_after_parents`) releases a child once every direct parent
is ``done``/``archived``.

``done`` means reviewer PASS plus a green completion contract, not merged, so a
card can find every parent ``done`` while the code it needs is still an open PR.
Without something to wait on, :func:`block_task` re-kinds that block to sticky
``needs_input`` and only a human resumes it. A block that names the PR
(``wait_pr``) parks in ``todo`` instead, and :func:`release_pr_waits` clears the
wait when the PR merges. Two callers reach it: the merge webhook (``pr_url`` and
``state`` from the event, no lookup) and every dispatcher tick (a live ``gh``
lookup per waiting card, so a missed webhook still wakes the card). A PR closed
without merging can never satisfy the wait, so the card goes to a human as
``needs_input``.

Split out of ``hermes_cli.kanban_db``; origin-resident helpers are reached
late-bound via ``_kb`` (import-cycle breaking).
"""

from __future__ import annotations

import re
import sqlite3
from typing import Optional

_WAIT_PR_RE = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]*")

# States that end a wait without a merge: the PR can no longer land.
_DEAD_PR_STATES = frozenset({"closed", "not_found"})


def _parents_satisfied(conn: sqlite3.Connection, task_id: str) -> bool:
    """Return whether every direct parent is terminal for dependency gating."""
    return conn.execute(
        "SELECT 1 FROM task_links l "
        "JOIN tasks p ON p.id = l.parent_id "
        "WHERE l.child_id = ? "
        "AND p.status NOT IN ('done', 'archived') LIMIT 1", (task_id,),
    ).fetchone() is None


def unsatisfied_parents(conn: sqlite3.Connection, task_id: str) -> list[tuple[str, str]]:
    """``(parent_id, status)`` for every direct parent :func:`_parents_satisfied`
    still counts as open (``done`` / ``archived`` release the child), in id
    order, so a refusal or a board view can name the blockers instead of the
    caller guessing. Read-only."""
    rows = conn.execute(
        "SELECT p.id, p.status FROM task_links l "
        "JOIN tasks p ON p.id = l.parent_id "
        "WHERE l.child_id = ? AND p.status NOT IN ('done', 'archived') "
        "ORDER BY p.id", (task_id,),
    ).fetchall()
    return [(row["id"], row["status"]) for row in rows]


def _landing_status_after_parents(conn: sqlite3.Connection, task_id: str) -> str:
    """``ready`` if every parent is terminal else ``todo`` — the re-gate shared by
    unblock/reopen so neither can spawn a child whose upstream is unfinished."""
    return "ready" if _parents_satisfied(conn, task_id) else "todo"


def promote_after_pr_waits(conn: sqlite3.Connection, failure_limit: int | None = None) -> int:
    """The dispatcher tick's promotion: settle PR waits first, so a merge seen
    this tick is promoted this tick, then :func:`recompute_ready`."""
    release_pr_waits(conn)
    return _kb.recompute_ready(conn, failure_limit=failure_limit)


def validate_wait_pr(wait_pr: Optional[str], kind: Optional[str]) -> Optional[str]:
    """The canonical PR URL, or None. Raises ``ValueError`` before any write."""
    if wait_pr is None:
        return None
    if kind != "dependency":
        raise ValueError("wait_pr is only valid with kind='dependency'")
    value = wait_pr.strip().rstrip("/") if isinstance(wait_pr, str) else ""
    if not _WAIT_PR_RE.fullmatch(value):
        raise ValueError(f"wait_pr must be a GitHub PR URL (https://github.com/OWNER/REPO/pull/N), got {wait_pr!r}")
    return value


def resolve_dependency_kind(
    conn: sqlite3.Connection, task_id: str, kind: Optional[str], wait_pr: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """``(kind, rekind_reason)`` for :func:`block_task`.

    ``dependency`` waits on an incomplete parent or a named PR. With neither, it
    would park in ``todo`` and ``recompute_ready`` would promote and respawn it
    context-free on the next tick, so it is re-kinded to sticky ``needs_input``.
    """
    if kind == "dependency" and wait_pr is None and _parents_satisfied(conn, task_id):
        return "needs_input", "no_open_parent"
    return kind, None


def release_pr_waits(
    conn: sqlite3.Connection, *, pr_url: Optional[str] = None, state: Optional[str] = None,
) -> int:
    """Settle ``todo`` cards waiting on a PR; returns how many left the wait.

    ``pr_url`` limits the pass to cards waiting on that PR. ``state`` is the PR's
    state when the caller already knows it (the merge webhook) and requires
    ``pr_url``; otherwise each
    distinct PR is looked up once with ``gh``, outside the write transaction.
    ``merged`` clears the wait (the parent gate still applies on the next
    ``recompute_ready``); ``closed``/``not_found`` hands the card to a human as
    ``needs_input``; ``open``/``unknown`` keep it waiting.
    """
    from hermes_cli import kanban_pr_state as _kps

    if state is not None and pr_url is None:
        # A known state describes one PR; without the URL it would settle every wait.
        raise ValueError("release_pr_waits: state requires pr_url")
    canonical = validate_wait_pr(pr_url, "dependency") if pr_url is not None else None
    sql = "SELECT id, wait_pr FROM tasks WHERE status = 'todo' AND wait_pr IS NOT NULL"
    rows = conn.execute(sql + (" AND wait_pr = ?" if canonical else ""), (canonical,) if canonical else ()).fetchall()
    states = {url: state for url in {r["wait_pr"] for r in rows}} if state else {}
    for url in {r["wait_pr"] for r in rows} - states.keys():
        states[url] = _kps.resolve_pr_state(url)
    released: list[str] = []
    handed_off: list[tuple[str, str]] = []
    with _kb.write_txn(conn):
        for row in rows:
            outcome = _settle(conn, row["id"], row["wait_pr"], states[row["wait_pr"]])
            if outcome == "released":
                released.append(row["id"])
            elif outcome == "blocked":
                handed_off.append((row["id"], row["wait_pr"]))
    for task_id, url in handed_off:
        _kb._fire_task_hook("kanban_task_blocked", _kb.get_task(conn, task_id), task_id, None,
                            reason=f"{url} closed without merging")
    return len(released) + len(handed_off)


def _settle(conn: sqlite3.Connection, task_id: str, url: str, state: str) -> Optional[str]:
    """Apply one PR state to one waiting card: ``released``, ``blocked`` or None
    (still waiting, or a concurrent unblock/re-block already moved it)."""
    if state == "merged":
        if not conn.execute(
            "UPDATE tasks SET wait_pr = NULL WHERE id = ? AND status = 'todo' AND wait_pr = ?", (task_id, url),
        ).rowcount:
            return None
        _kb._append_event(conn, task_id, "pr_wait_released", {"pr": url, "state": state})
        return "released"
    if state not in _DEAD_PR_STATES:
        return None
    # Keep the lane the dependency block left (``review`` for a reviewer's wait)
    # so the human's unblock resumes it there.
    source_status = _kb._resume_status_from_events(conn, task_id)
    if not conn.execute(
        "UPDATE tasks SET status = 'blocked', block_kind = 'needs_input', block_recurrences = 1, wait_pr = NULL "
        "WHERE id = ? AND status = 'todo' AND wait_pr = ?", (task_id, url),
    ).rowcount:
        return None
    _kb._append_event(conn, task_id, "blocked", {
        "reason": f"waited on {url} to merge, but it is {state}; the wait can never be satisfied",
        "kind": "needs_input", "recurrences": 1, "source_status": source_status,
        "requested_kind": "dependency", "rekind_reason": "pr_closed_unmerged", "pr": url,
    })
    return "blocked"


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
