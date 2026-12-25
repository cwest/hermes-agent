"""An operator reopening a finished card lifts ``active_pr``; automatic moves into ``ready`` do not.

A card that passed review with its PR still open, then moved ``done -> todo`` for rework and
gated on a parent, reached ``ready`` only through the automatic promote. Neither the reopen nor
the promote counted as a handoff, so the guard held the card behind its own PR with no worker
until someone blocked and unblocked it by hand. The reopen IS the handoff: the operator is
asking the implementer to work that same PR again, so no duplicate can come of it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_pr_state as kps
from hermes_cli.kanban_db_dispatch_active_pr import active_pr_reason

PR = "https://github.com/o/r/pull/116"


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kps, "resolve_pr_state", lambda _url: "open")
    monkeypatch.setattr(kps, "resolve_pr_head", lambda _url: "aa3946c05a8cf56b0a7f83e7ee9ff6bd53a89f62")
    monkeypatch.setattr(kps, "resolve_pr_card_markers", lambda _url: None)
    kb.init_db()
    with kbc.connect() as db:
        yield db


def _dashboard():
    """The kanban dashboard plugin's API module, loaded from its file."""
    path = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("kanban_dashboard_reopened_done_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _now(conn) -> int:
    return int(conn.execute("SELECT strftime('%s','now')").fetchone()[0])


def _backdate_comments(conn, tid: str, seconds: int = 120) -> None:
    with kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET created_at = created_at - ? WHERE task_id = ?", (seconds, tid))


def _finished_with_open_pr(conn, title: str = "essay") -> str:
    """A card whose run opened ``PR``, commented it, and completed: the PR is still open."""
    tid = kb.create_task(conn, title=title, assignee="author")
    assert kb.claim_task(conn, tid) is not None
    kb.add_comment(conn, tid, "author", f"Draft PR opened: {PR}")
    _backdate_comments(conn, tid)
    assert kb.complete_task(conn, tid, summary="passed review")
    assert kb.get_task(conn, tid).status == "done"
    return tid


def _promote_through_parent(conn, tid: str) -> None:
    """Gate ``tid`` on an unfinished parent, finish the parent, and let the automatic promote run."""
    parent = kb.create_task(conn, title="research", assignee="researcher")
    kb.link_tasks(conn, parent, tid)
    assert kb.get_task(conn, tid).status == "todo"
    assert kb.claim_task(conn, parent) is not None
    assert kb.complete_task(conn, parent, summary="done")
    kb.recompute_ready(conn)
    assert kb.get_task(conn, tid).status == "ready"


def test_a_done_card_reopened_to_todo_and_promoted_through_a_parent_is_not_held(conn) -> None:
    """PR comment, completed, ``done -> todo``, a parent link, the automatic promote."""
    tid = _finished_with_open_pr(conn)
    assert _dashboard()._set_status_direct(conn, tid, "todo")
    _promote_through_parent(conn, tid)
    kinds = [e.kind for e in kb.list_events(conn, tid)]
    assert kinds.index("completed") < kinds.index("status") < kinds.index("linked") < kinds.index("promoted")
    assert active_pr_reason(conn, tid, _now(conn)) is None
    assert kbd.check_respawn_guard(conn, tid) is None


def test_a_done_card_dragged_straight_to_ready_is_not_held(conn) -> None:
    tid = _finished_with_open_pr(conn)
    assert _dashboard()._drag_to(conn, tid, "ready")
    assert kbd.check_respawn_guard(conn, tid) is None


def test_an_archived_card_reopened_to_ready_is_not_held(conn) -> None:
    tid = _finished_with_open_pr(conn)
    assert kb.archive_task(conn, tid)
    assert _dashboard()._drag_to(conn, tid, "ready")
    assert kb.get_task(conn, tid).status == "ready"
    assert kbd.check_respawn_guard(conn, tid) is None


def test_a_done_card_invalidated_by_its_ancestors_reopen_is_not_held(conn) -> None:
    """Reopening an ancestor retracts a finished descendant to ``todo``: the same rework request."""
    ancestor = kb.create_task(conn, title="outline", assignee="planner")
    assert kb.claim_task(conn, ancestor) is not None
    assert kb.complete_task(conn, ancestor, summary="outlined")
    tid = kb.create_task(conn, title="essay", assignee="author", parents=[ancestor])
    assert kb.claim_task(conn, tid) is not None
    kb.add_comment(conn, tid, "author", f"Draft PR opened: {PR}")
    _backdate_comments(conn, tid)
    assert kb.complete_task(conn, tid, summary="passed review")
    assert _dashboard()._set_status_direct(conn, ancestor, "ready")
    assert kb.get_task(conn, tid).status == "todo"
    assert kb.claim_task(conn, ancestor) is not None
    assert kb.complete_task(conn, ancestor, summary="re-outlined")
    kb.recompute_ready(conn)
    assert kb.get_task(conn, tid).status == "ready"
    assert kbd.check_respawn_guard(conn, tid) is None


def test_a_pr_comment_after_the_reopen_holds_again(conn) -> None:
    """The reopen hands off the PR that existed then; a newer PR link from a later run is guarded."""
    tid = _finished_with_open_pr(conn)
    assert _dashboard()._set_status_direct(conn, tid, "ready")
    with kb.write_txn(conn):
        conn.execute("UPDATE task_events SET created_at = created_at - 60 WHERE task_id = ?", (tid,))
    kb.add_comment(conn, tid, "author", f"Pushed rework to {PR}")
    assert active_pr_reason(conn, tid, _now(conn)) == "active_pr"


def test_a_crash_back_to_ready_stays_held(conn) -> None:
    tid = kb.create_task(conn, title="crash", assignee="author")
    assert kb.claim_task(conn, tid) is not None
    kb.add_comment(conn, tid, "author", f"Opened {PR}")
    _backdate_comments(conn, tid)
    assert kb.reclaim_task(conn, tid, reason="worker crashed")
    assert kb.get_task(conn, tid).status == "ready"
    assert active_pr_reason(conn, tid, _now(conn)) == "active_pr"


def test_a_dependency_promote_with_no_reopen_stays_held(conn) -> None:
    """``todo -> ready`` because a parent finished is a dependency wait ending, not a handoff."""
    tid = kb.create_task(conn, title="essay", assignee="author")
    kb.add_comment(conn, tid, "author", f"Opened {PR}")
    _backdate_comments(conn, tid)
    _promote_through_parent(conn, tid)
    assert active_pr_reason(conn, tid, _now(conn)) == "active_pr"


def test_a_running_descendant_retracted_by_an_ancestor_reopen_stays_held(conn) -> None:
    """A retraction mid-run interrupts the implementer: a respawn could duplicate its PR."""
    ancestor = kb.create_task(conn, title="outline", assignee="planner")
    assert kb.claim_task(conn, ancestor) is not None
    assert kb.complete_task(conn, ancestor, summary="outlined")
    tid = kb.create_task(conn, title="essay", assignee="author", parents=[ancestor])
    assert kb.claim_task(conn, tid) is not None
    kb.add_comment(conn, tid, "author", f"Draft PR opened: {PR}")
    _backdate_comments(conn, tid)
    assert _dashboard()._set_status_direct(conn, ancestor, "ready")
    assert kb.get_task(conn, tid).status == "todo"
    assert active_pr_reason(conn, tid, _now(conn)) == "active_pr"
