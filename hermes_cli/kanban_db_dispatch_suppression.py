"""Why a dispatch tick held ready work back, for the "dispatcher stuck" warnings.

Split out of ``hermes_cli.kanban_db_dispatch``. Both the embedded gateway
dispatcher and the standalone CLI daemon read these to word their stuck warning.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Iterable
from typing import Optional

if TYPE_CHECKING:
    from hermes_cli.kanban_db_dispatch import DispatchResult

BUSY_ROOTS_SHOWN = 3


def describe_suppression(results: Iterable[Optional[DispatchResult]]) -> str:
    """One line naming why the tick(s) held ready work back, or ``""``.

    ``active_pr=1, recent_success=2, rate_limited=1, skipped_locked=1,
    workspace_busy=2 (/srv/shared), memory_pressure=critical`` — the
    respawn-guard reasons counted per task plus the tick-level holds; a
    workspace-busy hold names up to ``BUSY_ROOTS_SHOWN`` distinct roots. Feeds
    the "dispatcher stuck" warnings of the CLI daemon and the embedded gateway
    dispatcher, which otherwise report a bare zero-spawn count while
    ``hermes kanban tail`` is the only place the guard reason is written (#111910).
    """
    counts: dict[str, int] = {}
    pressure: Optional[str] = None
    busy_roots: dict[str, None] = {}  # insertion-ordered set
    for res in results:
        if res is None:
            continue
        for _task_id, reason in res.respawn_guarded:
            counts[reason] = counts.get(reason, 0) + 1
        if res.rate_limited:
            counts["rate_limited"] = counts.get("rate_limited", 0) + len(res.rate_limited)
        if res.skipped_locked:
            counts["skipped_locked"] = counts.get("skipped_locked", 0) + 1
        if res.skipped_workspace_busy:
            counts["workspace_busy"] = counts.get("workspace_busy", 0) + len(res.skipped_workspace_busy)
            for _task_id, root in res.skipped_workspace_busy:
                busy_roots.setdefault(root, None)
        if res.memory_pressure:
            pressure = res.memory_pressure
    parts = []
    for key, value in sorted(counts.items()):
        part = f"{key}={value}"
        if key == "workspace_busy" and busy_roots:
            roots = list(busy_roots)
            shown = ", ".join(roots[:BUSY_ROOTS_SHOWN])
            extra = len(roots) - BUSY_ROOTS_SHOWN
            part += f" ({shown}{f', +{extra} more' if extra > 0 else ''})"
        parts.append(part)
    if pressure:
        parts.append(f"memory_pressure={pressure}")
    return ", ".join(parts)


def held_only_by_busy_workspace(results: Iterable[Optional[DispatchResult]]) -> bool:
    """True when a busy ``dir`` workspace is the only thing that held the tick(s) back.

    Serializing cards on a shared root is intended, so the stuck warnings drop
    their "check profile health" hint for such a tick and say they are waiting
    on the busy workspace instead. Any other hold, spawn failure or unassigned
    ready card (which needs routing by the operator) keeps the hint.
    """
    busy = False
    for res in results:
        if res is None:
            continue
        if (res.respawn_guarded or res.rate_limited or res.skipped_locked
                or res.memory_pressure or res.auto_blocked or res.spawned
                or res.skipped_unassigned):
            return False
        busy = busy or bool(res.skipped_workspace_busy)
    return busy
