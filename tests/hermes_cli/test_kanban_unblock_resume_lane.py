"""Unblock routing by ``resume_lane``: a reviewer's needs_input block whose answer the
maker acts on returns the card to ``ready`` under its ready-lane owner, not to review."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def conn(tmp_path: Path):
    db = kbc.connect(tmp_path / "kanban.db")
    try:
        yield db
    finally:
        db.close()


def _in_review(conn, *, owner_map: str | None = "{ready: maker, review: checker}"):
    task_id = kb.create_task(conn, title="Hero illustration", assignee="maker")
    if owner_map is not None:
        kb.add_comment(conn, task_id, "triager", f"[audit] actor=triager stage=submit\nnotes: state_owners={owner_map}")
    build = kb.claim_task(conn, task_id, claimer="maker:1")
    assert kb.request_review(conn, task_id, summary="three concepts", reviewer="checker",
                             expected_run_id=build.current_run_id)
    review = kb.claim_review_task(conn, task_id)
    assert review is not None
    return task_id, review


def _block_from_review(conn, task_id, review, **kw) -> None:
    assert kb.block_task(conn, task_id, reason="needs Casey's pick of a concept", kind="needs_input",
                         expected_run_id=review.current_run_id, **kw)


def test_resume_lane_ready_unblocks_to_ready_under_the_owner_map_ready_owner(conn) -> None:
    task_id, review = _in_review(conn)
    _block_from_review(conn, task_id, review, resume_lane="ready")
    assert kb.unblock_task(conn, task_id)
    task = kb.get_task(conn, task_id)
    assert (task.status, task.assignee) == ("ready", "maker")
    assigned = [e for e in kb.list_events(conn, task_id) if e.kind == "assigned"][-1]
    assert assigned.payload == {"assignee": "maker", "from": "checker"}


def test_default_reviewer_block_still_unblocks_to_review_under_the_reviewer(conn) -> None:
    task_id, review = _in_review(conn)
    _block_from_review(conn, task_id, review)
    assert kb.unblock_task(conn, task_id)
    task = kb.get_task(conn, task_id)
    assert (task.status, task.assignee) == ("review", "checker")


def test_explicit_to_overrides_the_recorded_resume_lane(conn) -> None:
    task_id, review = _in_review(conn)
    _block_from_review(conn, task_id, review, resume_lane="ready")
    assert kb.unblock_task(conn, task_id, to="review")
    task = kb.get_task(conn, task_id)
    assert (task.status, task.assignee) == ("review", "checker")


def test_ready_owner_falls_back_to_the_recorded_implementer_without_an_owner_map(conn) -> None:
    task_id, review = _in_review(conn, owner_map=None)
    _block_from_review(conn, task_id, review)
    assert kb.unblock_task(conn, task_id, to="ready")
    task = kb.get_task(conn, task_id)
    assert (task.status, task.assignee) == ("ready", "maker")


def test_resume_lane_ready_with_an_open_parent_waits_in_todo_under_the_maker(conn) -> None:
    parent = kb.create_task(conn, title="Upstream", assignee="planner")
    task_id, review = _in_review(conn)
    _block_from_review(conn, task_id, review, resume_lane="ready")
    kb.link_tasks(conn, parent, task_id)
    assert kb.unblock_task(conn, task_id)
    task = kb.get_task(conn, task_id)
    assert (task.status, task.assignee) == ("todo", "maker")


def test_resume_lane_is_validated_at_block_and_unblock(conn) -> None:
    task_id, review = _in_review(conn)
    with pytest.raises(ValueError):
        kb.block_task(conn, task_id, reason="x", kind="needs_input",
                      expected_run_id=review.current_run_id, resume_lane="done")
    _block_from_review(conn, task_id, review)
    with pytest.raises(ValueError):
        kb.unblock_task(conn, task_id, to="done")
    assert kb.get_task(conn, task_id).status == "blocked"


def test_a_stale_resume_lane_from_an_earlier_block_cycle_is_ignored(conn) -> None:
    task_id, review = _in_review(conn)
    _block_from_review(conn, task_id, review, resume_lane="ready")
    assert kb.unblock_task(conn, task_id, to="review")
    review = kb.claim_review_task(conn, task_id)
    # A different kind: a second same-kind block would trip the loop breaker into triage.
    assert kb.block_task(conn, task_id, reason="reviewer lost access", kind="capability",
                         expected_run_id=review.current_run_id)
    assert kb.unblock_task(conn, task_id)
    task = kb.get_task(conn, task_id)
    assert (task.status, task.assignee) == ("review", "checker")


@pytest.fixture
def home_conn(tmp_path: Path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    db = kbc.connect()
    try:
        yield db
    finally:
        db.close()


def test_reviewer_tool_block_records_resume_lane_and_tool_unblock_routes_by_it(home_conn, monkeypatch) -> None:
    import json

    from tools import kanban_tools as kt

    task_id, review = _in_review(home_conn)
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(review.current_run_id))
    out = json.loads(kt._handle_block({"reason": "needs Casey's pick", "kind": "needs_input", "resume_lane": "ready"}))
    assert out["ok"] is True
    assert out["resume_lane"] == "ready"
    blocked = [e for e in kb.list_events(home_conn, task_id) if e.kind == "blocked"][-1]
    assert blocked.payload["resume_lane"] == "ready"

    monkeypatch.delenv("HERMES_KANBAN_TASK")
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID")
    monkeypatch.setattr(kt, "_require_orchestrator_tool", lambda _name: None)
    out = json.loads(kt._handle_unblock({"task_id": task_id}))
    assert (out["status"], out["assignee"]) == ("ready", "maker")


def test_tool_block_rejects_an_unknown_resume_lane(home_conn, monkeypatch) -> None:
    import json

    from tools import kanban_tools as kt

    task_id, review = _in_review(home_conn)
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(review.current_run_id))
    out = json.loads(kt._handle_block({"reason": "x", "kind": "needs_input", "resume_lane": "done"}))
    assert out.get("ok") is not True
    assert kb.get_task(home_conn, task_id).status == "running"


def test_cli_block_resume_lane_then_plain_unblock_lands_with_the_maker(home_conn) -> None:
    from hermes_cli import kanban as kc

    task_id, _review = _in_review(home_conn)
    # The operator form of a reviewer's block (no worker run to own).
    assert kb.block_task(home_conn, task_id, reason="pick", kind="needs_input", resume_lane="ready")
    kc.run_slash(f"unblock {task_id}")
    task = kb.get_task(home_conn, task_id)
    assert (task.status, task.assignee) == ("ready", "maker")


def test_cli_unblock_to_review_overrides_the_recorded_lane(home_conn) -> None:
    from hermes_cli import kanban as kc

    task_id, review = _in_review(home_conn)
    _block_from_review(home_conn, task_id, review, resume_lane="ready")
    kc.run_slash(f"unblock --to review {task_id}")
    task = kb.get_task(home_conn, task_id)
    assert (task.status, task.assignee) == ("review", "checker")


def test_cli_block_accepts_resume_lane(home_conn) -> None:
    from hermes_cli import kanban as kc

    task_id = kb.create_task(home_conn, title="t", assignee="maker")
    kc.run_slash(f"block {task_id} need a pick --kind needs_input --resume-lane review")
    blocked = [e for e in kb.list_events(home_conn, task_id) if e.kind == "blocked"][-1]
    assert blocked.payload["resume_lane"] == "review"


# Every entry into ``review`` leaves the ``review_requested`` provenance that
# ``request_changes`` and ``reopen_review_task`` route the card back to the maker on.

def _maker_blocked(conn, *, owner_map: str | None = "{ready: maker, review: checker}", **kw) -> str:
    task_id = kb.create_task(conn, title="Build the thing", assignee="maker")
    if owner_map is not None:
        kb.add_comment(conn, task_id, "triager", f"[audit] actor=triager stage=submit\nnotes: state_owners={owner_map}")
    build = kb.claim_task(conn, task_id, claimer="maker:1")
    assert kb.block_task(conn, task_id, reason="needs a human grant", kind="needs_input",
                         expected_run_id=build.current_run_id, **kw)
    return task_id


def _review_requested(conn, task_id) -> list:
    return [e for e in kb.list_events(conn, task_id) if e.kind == "review_requested"]


def _bounce_lands_with_the_maker(conn, task_id) -> None:
    task = kb.get_task(conn, task_id)
    assert (task.status, task.assignee) == ("review", "checker")
    review = kb.claim_review_task(conn, task_id)
    assert review is not None
    ok, who = kb.request_changes(conn, task_id, reason="fix the edge case",
                                 expected_run_id=review.current_run_id)
    assert (ok, who) == (True, "maker")
    task = kb.get_task(conn, task_id)
    assert (task.status, task.assignee) == ("ready", "maker")


def test_maker_block_resuming_into_review_can_be_bounced_back_to_the_maker(conn) -> None:
    task_id = _maker_blocked(conn, resume_lane="review")
    assert kb.unblock_task(conn, task_id)
    assert _review_requested(conn, task_id)[-1].payload == {
        "summary": None, "implementer": "maker", "reviewer": "checker",
    }
    _bounce_lands_with_the_maker(conn, task_id)


def test_explicit_unblock_to_review_from_a_maker_block_can_be_bounced(conn) -> None:
    task_id = _maker_blocked(conn)
    assert kb.unblock_task(conn, task_id, to="review")
    _bounce_lands_with_the_maker(conn, task_id)


def test_without_an_owner_map_the_blocked_maker_is_the_implementer(conn) -> None:
    task_id = _maker_blocked(conn, owner_map=None)
    assert kb.unblock_task(conn, task_id, to="review")
    payload = _review_requested(conn, task_id)[-1].payload
    assert payload["implementer"] == "maker"
    assert kb.reopen_review_task(conn, task_id)
    task = kb.get_task(conn, task_id)
    assert (task.status, task.assignee) == ("ready", "maker")


def test_reviewer_block_resuming_into_review_keeps_the_recorded_implementer(conn) -> None:
    task_id, review = _in_review(conn, owner_map=None)
    _block_from_review(conn, task_id, review)
    assert kb.unblock_task(conn, task_id)
    assert _review_requested(conn, task_id)[-1].payload == {
        "summary": None, "implementer": "maker", "reviewer": "checker",
    }
    review = kb.claim_review_task(conn, task_id)
    assert kb.request_changes(conn, task_id, reason="again", expected_run_id=review.current_run_id) == (True, "maker")


def test_unblock_into_ready_records_no_review_request(conn) -> None:
    task_id = _maker_blocked(conn)
    assert kb.unblock_task(conn, task_id, to="ready")
    assert kb.get_task(conn, task_id).status == "ready"
    assert _review_requested(conn, task_id) == []


def test_unblock_into_review_behind_an_open_parent_records_the_handoff_on_promotion(conn) -> None:
    parent = kb.create_task(conn, title="Upstream", assignee="planner")
    task_id = _maker_blocked(conn, resume_lane="review")
    kb.link_tasks(conn, parent, task_id)
    assert kb.unblock_task(conn, task_id)
    assert kb.get_task(conn, task_id).status == "todo"
    assert _review_requested(conn, task_id) == []
    # The parent finishing promotes it into review: that entry records the handoff.
    kb.claim_task(conn, parent, claimer="planner:1")
    assert kb.complete_task(conn, parent, result="done", force=True)
    kb.recompute_ready(conn)
    assert kb.get_task(conn, task_id).status == "review"
    assert len(_review_requested(conn, task_id)) == 1
    _bounce_lands_with_the_maker(conn, task_id)


def test_request_review_then_request_changes_is_unchanged(conn) -> None:
    task_id, review = _in_review(conn)
    assert len(_review_requested(conn, task_id)) == 1
    assert kb.request_changes(conn, task_id, reason="nope", expected_run_id=review.current_run_id) == (True, "maker")
    assert len(_review_requested(conn, task_id)) == 1
