"""Edit-in-place serialization: at most one ``dir`` card running per workspace root.

``resolve_workspace`` hands a ``dir`` card its ``workspace_path`` as-is, so two
such cards on one directory run in place on the same files and one worker's
full-file write can erase the other's edits. Scratch cards get a per-task
directory and worktree cards a per-task checkout, so they never collide and are
never keyed here.

Split out of ``hermes_cli.kanban_db_dispatch``; the dispatcher seeds an
:class:`OccupiedRoots` once per tick and consults it before each claim.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable, Optional


def in_place_root(workspace_kind: Optional[str], workspace_path: Optional[str]) -> Optional[str]:
    """The shared directory a card occupies while it runs, or None when it is isolated.

    Only ``dir`` cards with an absolute path run in place. Paths are resolved so
    ``/a/../a`` and symlinked spellings of one directory compare equal; a missing
    or relative path is the resolver's error to raise, not a key.
    """
    if workspace_kind != "dir" or not workspace_path:
        return None
    path = Path(workspace_path).expanduser()
    if not path.is_absolute():
        return None
    return str(path.resolve(strict=False))


class OccupiedRoots:
    """In-place roots held by ``running`` cards, extended as this tick claims more.

    The ready lane is dispatched before the review lane, so a free root would
    always go to a ready card. ``review_ids`` (spawnable review cards) stake their
    free roots first: a ready card on such a root is deferred unless it strictly
    outranks the review card, so finishing work wins a priority tie.
    """

    def __init__(self, conn: sqlite3.Connection, review_ids: Iterable[str] = ()) -> None:
        self._roots: set[str] = set()
        self._review_holds: dict[str, int] = {}
        for row in conn.execute(
            "SELECT workspace_kind, workspace_path FROM tasks "
            "WHERE status = 'running' AND workspace_kind = 'dir'"
        ):
            root = in_place_root(row["workspace_kind"], row["workspace_path"])
            if root is not None:
                self._roots.add(root)
        self._hold_for_reviews(conn, review_ids)

    def _hold_for_reviews(self, conn: sqlite3.Connection, task_ids: Iterable[str]) -> None:
        """Stake each free root for the highest-priority spawnable review card on it."""
        for task_id in task_ids:
            row = conn.execute(
                "SELECT workspace_kind, workspace_path, priority FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            root = None if row is None else in_place_root(row["workspace_kind"], row["workspace_path"])
            if root is not None and root not in self._roots:
                prior = self._review_holds.get(root)
                priority = row["priority"] or 0
                self._review_holds[root] = priority if prior is None else max(prior, priority)

    def busy_root(self, conn: sqlite3.Connection, task_id: str, *, lane: str = "ready") -> Optional[str]:
        """The root ``task_id`` would occupy when another card already holds it."""
        row = conn.execute(
            "SELECT workspace_kind, workspace_path, priority FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
        root = None if row is None else in_place_root(row["workspace_kind"], row["workspace_path"])
        if root is None:
            return None
        if root in self._roots:
            return root
        hold = self._review_holds.get(root)
        if lane == "ready" and hold is not None and hold >= (row["priority"] or 0):
            return root
        return None

    def defer_if_busy(self, conn: sqlite3.Connection, task_id: str, deferred: list, *, lane: str = "ready") -> bool:
        """Record ``(task_id, root)`` in ``deferred`` and return True when its root is held."""
        root = self.busy_root(conn, task_id, lane=lane)
        if root is None:
            return False
        deferred.append((task_id, root))
        return True

    def take(self, workspace_kind: Optional[str], workspace_path: Optional[str]) -> None:
        root = in_place_root(workspace_kind, workspace_path)
        if root is not None:
            self._roots.add(root)
