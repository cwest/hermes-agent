"""``active_pr`` holds a card only on its own PR, never on another card's PR linked in a comment.

A profile that owns two cards posts a coordination note on one of them pointing at the other
card's draft PR ("the venue file is already on PR X"). The author is an owner of both cards, so
the owner filter let the link through and the guard held the wrong card in ``ready`` for hours.
A PR whose body carries a ``<!-- card:<id> -->`` marker naming only other cards is a
cross-reference, unless this card's own run recorded it. A PR with no marker, or a body ``gh``
cannot read, still holds: the guard fails closed.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_dispatch_active_pr as ap
from hermes_cli import kanban_pr_state as kps

OTHER_PR = "https://github.com/o/r/pull/87"
OWN_PR = "https://github.com/o/r/pull/90"


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kps, "resolve_pr_state", lambda _url: "open")
    kb.init_db()
    with kbc.connect() as db:
        yield db


@pytest.fixture
def bodies(monkeypatch: pytest.MonkeyPatch) -> dict:
    """PR card markers by URL (absent = unresolvable); records each lookup in ``calls``."""
    table: dict = {"calls": []}

    def resolve(url: str):
        table["calls"].append(url)
        return table.get(url)

    monkeypatch.setattr(kps, "resolve_pr_card_markers", resolve)
    return table


def _card_with_owner_link(conn, url: str) -> str:
    """A ready card whose owner profile posted ``url`` in a comment."""
    tid = kb.create_task(conn, title="pitch", assignee="baldwin")
    kb.add_comment(conn, tid, "baldwin", f"Coordination note: the venue file is already on draft PR {url}.")
    return tid


def _tick(conn) -> list[str]:
    spawned: list[str] = []
    kbd.dispatch_once(conn, spawn_fn=lambda task, ws, board=None: spawned.append(task.id) or 0)
    return spawned


def _guard_events(conn, tid: str) -> list:
    return conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'respawn_guarded'", (tid,),
    ).fetchall()


def test_an_owner_link_to_another_cards_pr_does_not_hold_the_card(conn, bodies) -> None:
    tid = _card_with_owner_link(conn, OTHER_PR)
    bodies[OTHER_PR] = frozenset({"t_0025f62e"})

    assert ap.active_pr_reason(conn, tid, int(time.time())) is None
    assert _tick(conn) == [tid]
    assert _guard_events(conn, tid) == []


def test_a_pr_whose_marker_names_this_card_holds_it(conn, bodies) -> None:
    tid = _card_with_owner_link(conn, OWN_PR)
    bodies[OWN_PR] = frozenset({tid})

    assert ap.active_pr_reason(conn, tid, int(time.time())) == "active_pr"
    assert _tick(conn) == []


@pytest.mark.parametrize("markers", [None, frozenset()], ids=["unresolvable", "no-marker"])
def test_a_pr_without_a_readable_foreign_marker_still_holds(conn, bodies, markers) -> None:
    tid = _card_with_owner_link(conn, OWN_PR)
    if markers is not None:
        bodies[OWN_PR] = markers

    assert ap.active_pr_reason(conn, tid, int(time.time())) == "active_pr"


def test_a_foreign_marked_pr_this_cards_own_run_recorded_still_holds(conn, bodies) -> None:
    tid = _card_with_owner_link(conn, OWN_PR)
    bodies[OWN_PR] = frozenset({"t_someoneelse"})
    assert kb.claim_task(conn, tid) is not None
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE task_runs SET metadata = ?, ended_at = ?, outcome = 'blocked', status = 'blocked' "
            "WHERE task_id = ?",
            (json.dumps({"pr_url": OWN_PR}), int(time.time()), tid),
        )
        conn.execute("UPDATE tasks SET status = 'ready', current_run_id = NULL, claim_lock = NULL, "
                     "claim_expires = NULL, worker_pid = NULL WHERE id = ?", (tid,))

    assert ap.active_pr_reason(conn, tid, int(time.time())) == "active_pr"


def test_a_comment_linking_both_its_own_and_a_foreign_pr_holds_on_its_own(conn, bodies) -> None:
    tid = kb.create_task(conn, title="pitch", assignee="baldwin")
    kb.add_comment(conn, tid, "baldwin", f"Mine is {OWN_PR}; the venue file lives on {OTHER_PR}.")
    bodies[OTHER_PR] = frozenset({"t_0025f62e"})
    bodies[OWN_PR] = frozenset({tid})

    held = ap._held_by(conn, tid, int(time.time()))
    assert held is not None and held[0] == OWN_PR


def _fake_run(monkeypatch, *, returncode=0, stdout="", stderr="", raises=None):
    def run(*_args, **_kwargs):
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(kps.subprocess, "run", run)


@pytest.mark.real_pr_state
@pytest.mark.parametrize("body,expected", [
    ("Intro\n\n<!-- card:t_0025f62e -->\n", frozenset({"t_0025f62e"})),
    ("<!--card:t_abc123--> and <!-- card:t_def456 -->", frozenset({"t_abc123", "t_def456"})),
    ("mentions card:t_abc123 in prose", frozenset()),
    ("", frozenset()),
])
def test_marker_resolver_reads_card_markers_from_the_pr_body(monkeypatch, body, expected) -> None:
    _fake_run(monkeypatch, stdout=json.dumps({"body": body}))
    assert kps.resolve_pr_card_markers(OTHER_PR) == expected


@pytest.mark.real_pr_state
@pytest.mark.parametrize("kwargs", [
    {"returncode": 1, "stderr": "gh: not logged in"},
    {"stdout": "not json"},
    {"stdout": json.dumps({"body": 7})},
    {"raises": FileNotFoundError("gh")},
    {"raises": subprocess.TimeoutExpired("gh", 20)},
])
def test_marker_resolver_fails_open_to_none(monkeypatch, kwargs) -> None:
    _fake_run(monkeypatch, **kwargs)
    assert kps.resolve_pr_card_markers(OTHER_PR) is None


def test_tests_never_reach_gh_for_markers_without_opting_in() -> None:
    assert kps.resolve_pr_card_markers(OTHER_PR) is None
