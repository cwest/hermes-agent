"""A ``dependency`` block that names a parent's unmerged PR waits for the merge.

``done`` means reviewer PASS plus a green contract, not merged, so a child whose
first step needs the parent's code on the base branch can find every parent
``done`` and still have nothing to build on. Such a block names the PR
(``wait_pr``): it parks in ``todo`` and resumes when the PR merges, through the
merge webhook (``release_pr_waits(pr_url=..., state="merged")``) or the
dispatcher tick's own lookup. A PR closed without merging can never satisfy the
wait, so the card goes to a human as ``needs_input``.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_pr_state as kps

PARENT_PR = "https://github.com/o/r/pull/373"


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    db = kbc.connect()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def pr_states(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Live PR state by URL (default ``open``); records every lookup."""
    table: dict = {"calls": []}

    def resolve(url: str) -> str:
        table["calls"].append(url)
        return table.get(url, "open")

    monkeypatch.setattr(kps, "resolve_pr_state", resolve)
    return table


def _done_parent_and_running_child(conn) -> tuple[str, str]:
    parent = kb.create_task(conn, title="parent with open PR", assignee="alice")
    child = kb.create_task(conn, title="release step", assignee="worker")
    kb.link_tasks(conn, parent_id=parent, child_id=child)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (child,))
    assert kb.claim_task(conn, child, claimer="worker") is not None
    return parent, child


def test_merge_of_named_pr_resumes_a_child_whose_parent_is_already_done(conn, pr_states) -> None:
    _parent, child = _done_parent_and_running_child(conn)

    assert kb.block_task(conn, child, reason="waiting on #373 to merge", kind="dependency",
                         wait_pr=PARENT_PR)
    parked = kb.get_task(conn, child)
    assert (parked.status, parked.block_kind) == ("todo", "dependency")
    wait = [e for e in kb.list_events(conn, child) if e.kind == "dependency_wait"][-1].payload
    assert wait["pr"] == PARENT_PR

    # Every parent is done, yet the open PR keeps the card parked across ticks.
    assert kb.recompute_ready(conn) == 0
    assert kb.release_pr_waits(conn) == 0
    assert kb.get_task(conn, child).status == "todo"

    # The merge webhook names the PR and its state; no lookup is needed.
    calls_before = len(pr_states["calls"])
    assert kb.release_pr_waits(conn, pr_url=PARENT_PR, state="merged") == 1
    assert len(pr_states["calls"]) == calls_before
    kb.recompute_ready(conn)
    assert kb.get_task(conn, child).status == "ready"
    released = [e for e in kb.list_events(conn, child) if e.kind == "pr_wait_released"][-1].payload
    assert (released["pr"], released["state"]) == (PARENT_PR, "merged")


def test_dispatcher_tick_resumes_the_child_without_the_webhook(conn, pr_states, all_assignees_spawnable) -> None:
    _parent, child = _done_parent_and_running_child(conn)
    kb.block_task(conn, child, reason="waiting on #373", kind="dependency", wait_pr=PARENT_PR)
    spawned: list[str] = []

    def fake_spawn(task, workspace, board=None):
        spawned.append(task.id)
        return 4242

    kbd.dispatch_once(conn, spawn_fn=fake_spawn)
    assert child not in spawned
    assert kb.get_task(conn, child).status == "todo"

    pr_states[PARENT_PR] = "merged"
    kbd.dispatch_once(conn, spawn_fn=fake_spawn)
    assert child in spawned


def test_pr_closed_unmerged_hands_the_wait_to_a_human(conn, pr_states) -> None:
    _parent, child = _done_parent_and_running_child(conn)
    kb.block_task(conn, child, reason="waiting on #373", kind="dependency", wait_pr=PARENT_PR)

    pr_states[PARENT_PR] = "closed"
    assert kb.release_pr_waits(conn) == 1
    parked = kb.get_task(conn, child)
    assert (parked.status, parked.block_kind) == ("blocked", "needs_input")
    blocked = [e for e in kb.list_events(conn, child) if e.kind == "blocked"][-1].payload
    assert (blocked["rekind_reason"], blocked["pr"]) == ("pr_closed_unmerged", PARENT_PR)
    # Sticky: no tick promotes it; only a human unblock does.
    assert kb.recompute_ready(conn) == 0
    assert kb.get_task(conn, child).status == "blocked"


def test_merge_of_another_pr_does_not_wake_the_card(conn, pr_states) -> None:
    _parent, child = _done_parent_and_running_child(conn)
    kb.block_task(conn, child, reason="waiting on #373", kind="dependency", wait_pr=PARENT_PR)

    assert kb.release_pr_waits(conn, pr_url="https://github.com/o/r/pull/999", state="merged") == 0
    kb.recompute_ready(conn)
    assert kb.get_task(conn, child).status == "todo"


def test_known_state_without_a_pr_url_is_rejected_and_settles_nothing(conn, pr_states) -> None:
    _parent, child = _done_parent_and_running_child(conn)
    kb.block_task(conn, child, reason="waiting on #373", kind="dependency", wait_pr=PARENT_PR)

    with pytest.raises(ValueError, match="pr_url"):
        kb.release_pr_waits(conn, state="merged")
    kb.recompute_ready(conn)
    assert kb.get_task(conn, child).status == "todo"


def test_pr_wait_still_holds_after_a_reopened_parent_finishes(conn, pr_states) -> None:
    """The PR wait and the parent gate are independent: clearing either alone
    is not enough to resume the child."""
    parent, child = _done_parent_and_running_child(conn)
    kb.block_task(conn, child, reason="waiting on #373", kind="dependency", wait_pr=PARENT_PR)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (parent,))

    kb.release_pr_waits(conn, pr_url=PARENT_PR, state="merged")
    kb.recompute_ready(conn)
    assert kb.get_task(conn, child).status == "todo"

    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
    kb.recompute_ready(conn)
    assert kb.get_task(conn, child).status == "ready"


def test_dependency_block_without_a_pr_still_rekinds_when_no_parent_is_open(conn) -> None:
    """Guard kept: naming no PR leaves the no-open-parent re-kind exactly as it was."""
    _parent, child = _done_parent_and_running_child(conn)
    assert kb.block_task(conn, child, reason="waiting", kind="dependency")
    parked = kb.get_task(conn, child)
    assert (parked.status, parked.block_kind) == ("blocked", "needs_input")


def test_dependency_block_on_an_open_parent_still_waits_for_the_parent(conn) -> None:
    """Guard kept: a really-open parent gates the child in todo and its completion resumes it."""
    parent = kb.create_task(conn, title="open parent", assignee="alice")
    child = kb.create_task(conn, title="waiter", assignee="worker")
    kb.link_tasks(conn, parent_id=parent, child_id=child)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (child,))
    assert kb.block_task(conn, child, reason="wait", kind="dependency")
    assert kb.get_task(conn, child).status == "todo"

    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
    kb.claim_task(conn, parent, claimer="alice")
    kb.complete_task(conn, parent, result="done")
    kb.recompute_ready(conn)
    assert kb.get_task(conn, child).status == "ready"


@pytest.mark.parametrize("bad", ["not a url", "https://github.com/o/r/issues/3", "https://example.com/o/r/pull/3"])
def test_wait_pr_must_be_a_github_pr_url(conn, bad) -> None:
    _parent, child = _done_parent_and_running_child(conn)
    with pytest.raises(ValueError, match="wait_pr"):
        kb.block_task(conn, child, reason="x", kind="dependency", wait_pr=bad)
    assert kb.get_task(conn, child).status == "running"


def test_wait_pr_only_with_dependency_kind(conn) -> None:
    _parent, child = _done_parent_and_running_child(conn)
    with pytest.raises(ValueError, match="wait_pr"):
        kb.block_task(conn, child, reason="x", kind="needs_input", wait_pr=PARENT_PR)


def test_cli_block_then_pr_closed_merged_resumes_the_child(conn, pr_states, capsys) -> None:
    """The CLI path end to end: ``block --kind dependency --wait-pr`` parks it,
    ``pr-closed <url> --merged true`` (what the merge webhook runs) resumes it."""
    from hermes_cli import kanban as kanban_cli
    from hermes_cli.kanban_parser import build_parser

    _parent, child = _done_parent_and_running_child(conn)
    root = argparse.ArgumentParser()
    build_parser(root.add_subparsers(dest="command"))

    def run(*argv: str) -> int:
        args = root.parse_args(["kanban", *argv])
        return kanban_cli._HANDLERS[args.kanban_action](args)

    assert run("block", child, "waiting", "on", "#373", "--kind", "dependency", "--wait-pr", PARENT_PR) == 0
    assert f"until {PARENT_PR} merges" in capsys.readouterr().out
    assert kb.get_task(conn, child).status == "todo"

    assert run("pr-closed", PARENT_PR, "--merged", "true") == 0
    assert "1 card(s)" in capsys.readouterr().out
    assert kb.get_task(conn, child).status == "ready"
