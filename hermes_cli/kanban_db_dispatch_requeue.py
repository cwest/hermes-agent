"""The ``recent_success`` respawn guard and which ``task_events`` count as a
deliberate re-queue that lifts it (plus the handoff predicate ``active_pr`` shares).

Split out of ``hermes_cli.kanban_db_respawn_guard``; ``_json_or`` and ``_rows_since``
are reached late-bound (import-cycle breaking).
"""

from __future__ import annotations

import sqlite3
from typing import Optional

REQUEUE_KINDS = (
    "status", "promoted", "promoted_manual", "unblocked", "reclaimed",
    "changes_requested", "review_reopened", "assigned", "status_changed",
)
REQUEUE_KINDS_SQL = ", ".join(f"'{k}'" for k in REQUEUE_KINDS)

# Lanes a card leaves only by a human decision. Moving a card out of one is that
# decision, so it hands the card back even to the profile that already holds it.
HUMAN_HELD_LANES = frozenset({"blocked", "triage"})

# Lanes a card rests in once its work is finished. Only an operator moves a card out of one,
# and doing so asks for that work again, its open PR included.
FINISHED_LANES = frozenset({"done", "archived"})


def held_by_recent_success(conn: sqlite3.Connection, task_id: str, now: int, window: int) -> bool:
    """A completed run within ``window`` with no deliberate re-queue after it.
    A re-queue (done→ready drag, promotion, unblock, reclaim, a review bounce,
    a handoff to another profile) means "run it again"; without the exemption
    a rework bounce would sit silently held until the window elapses."""
    from hermes_cli.kanban_db_respawn_guard import _rows_since

    success = max((t for t, _ in _rows_since(
        conn, "task_runs", task_id, now - window, "AND outcome = 'completed'")), default=None)
    return success is not None and not any(is_requeue_event(e["kind"], e["payload"]) for _, e in _rows_since(
        conn, "task_events", task_id, success, f"AND kind IN ({REQUEUE_KINDS_SQL})", cols=", kind, payload"))


def is_requeue_event(kind: str, payload: Optional[str]) -> bool:
    """A deliberate move that lifts ``recent_success``. ``assigned`` counts only
    as a real handoff to another profile; ``status_changed`` (written by
    out-of-tree board tooling) only when it lands the card in ``ready``."""
    if kind == "assigned":
        return is_handoff_event(kind, payload)
    if kind == "status_changed":
        from hermes_cli.kanban_db import _json_or
        data = _json_or(payload, {})
        return isinstance(data, dict) and data.get("to") == "ready"
    return True


def _moves_owner(data: dict) -> bool:
    """A no-op re-assign (dev→dev via CLI/dashboard/``reassign --reclaim``), an
    unassign, or the dispatcher's own ``kanban.default_assignee`` write would
    otherwise lift ``active_pr`` for the very implementer that opened the PR."""
    if data.get("source") == "kanban.default_assignee":
        return False
    to = data.get("assignee")
    return bool(to) and "from" in data and data["from"] != to


def _leaves_human_lane(data: dict) -> bool:
    """``todo -> ready`` is a dependency wait ending and a ``running -> ready``
    drag is a reclaim: neither is anyone deciding the card should resume."""
    return data.get("from") in HUMAN_HELD_LANES


def _releases_to_ready(data: dict) -> bool:
    """A direct drag writes ``status`` for every lane, so ``blocked -> triage`` or
    ``blocked -> todo`` leaves a held lane without releasing the card; whatever
    later lands it in ``ready`` from there is automatic."""
    return data.get("status") == "ready" and _leaves_human_lane(data)


def _reopens_finished_card(data: dict) -> bool:
    """An operator reopening a ``done``/``archived`` card, by a direct drag (``from``) or by
    reopening an ancestor, which retracts the finished descendant (``previous_status``). The
    landing lane does not matter: a card reopened into ``todo`` behind a parent still reaches
    ``ready`` only through the automatic promote, which is no handoff of its own."""
    prior = data.get("from", data.get("previous_status"))
    return prior in FINISHED_LANES and data.get("status") not in FINISHED_LANES


def _status_hands_off(data: dict) -> bool:
    return _releases_to_ready(data) or _reopens_finished_card(data)


# Kinds whose payload decides whether they are a handoff. The other handoff
# kinds (``unblocked``, the review bounces) are one by definition: only a
# deliberate human or reviewer act writes them. ``promoted_manual`` always
# lands in ``ready``.
_PAYLOAD_RULES = {
    "assigned": _moves_owner,
    "promoted_manual": _leaves_human_lane,
    "status": _status_hands_off,
}


def is_handoff_event(kind: str, payload: Optional[str]) -> bool:
    """Whether ``kind`` names a profile that must now work on the card's open PR:
    an ``assigned`` to a DIFFERENT profile, a promotion out of a human-held lane, a
    status move from one into ``ready``, a status move reopening a finished card, or a kind
    with no payload rule. Payloads written before
    ``from`` was recorded are not trusted as handoffs: fail closed."""
    rule = _PAYLOAD_RULES.get(kind)
    if rule is None:
        return True
    from hermes_cli.kanban_db import _json_or
    data = _json_or(payload, {})
    return isinstance(data, dict) and rule(data)
