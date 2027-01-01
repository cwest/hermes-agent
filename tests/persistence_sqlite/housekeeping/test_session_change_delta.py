"""``session_change_delta`` on SQLite: the rows the change journal names since a revision, in one snapshot."""

from __future__ import annotations

import time
from contextlib import closing
import sqlite3

import pytest

from persistence import SessionId
from persistence.conversation.sessions import NewSession
from persistence.sqlite.housekeeping import maintenance as sqlite_maintenance
from persistence_assembly import open_persistence, profile_scope


@pytest.fixture()
def store(tmp_path):
    with open_persistence(profile_scope(home=tmp_path), eager=True) as opened:
        now = time.time()
        for offset, sid in enumerate(("a", "b", "c")):
            opened.sessions.create(NewSession(session_id=SessionId(sid), source="cli", cwd="/repo"))
            opened.sessions.touch_activity(SessionId(sid), now + offset, description="busy", provenance="agent")
        yield opened


def _base(store):
    return store.maintenance.session_change_window(max_rows=10_000, max_outside=64).revision


def _delta(store, since, **kw):
    kw.setdefault("max_ids", 64)
    kw.setdefault("max_rows", 10_000)
    return store.maintenance.session_change_delta(since_revision=since, **kw)


def test_delta_names_only_the_rows_changed_since_the_revision(store, tmp_path):
    since = _base(store)
    store.sessions.set_title(SessionId("b"), "renamed")
    store.sessions.delete(SessionId("c"), media_root=str(tmp_path / "media"))
    store.sessions.create(NewSession(session_id=SessionId("d"), source="cli", cwd="/repo"))

    delta = _delta(store, since)
    now = store.maintenance.session_change_window(max_rows=10_000, max_outside=64)

    assert delta.touched == frozenset({"b", "c", "d"})
    assert sorted(delta.rows) == ["b", "d"]
    assert delta.rows["b"] == now.rows["b"] and delta.rows["d"] == now.rows["d"]
    assert delta.revision == now.revision
    assert delta.overflow is False


def test_delta_with_no_change_is_empty(store):
    since = _base(store)
    delta = _delta(store, since)
    assert (delta.touched, dict(delta.rows), delta.revision) == (frozenset(), {}, since)


def test_delta_refuses_a_span_the_journal_no_longer_covers(store, tmp_path):
    since = _base(store)
    store.sessions.set_title(SessionId("a"), "renamed")
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        conn.execute("DELETE FROM sessions_change_journal")
        conn.commit()
    assert _delta(store, since) is None


def test_delta_refuses_more_than_max_ids(store):
    since = _base(store)
    for sid in ("a", "b", "c"):
        store.sessions.set_title(SessionId(sid), f"renamed {sid}")
    assert _delta(store, since, max_ids=2) is None
    assert _delta(store, since, max_ids=3).touched == frozenset({"a", "b", "c"})


def test_delta_reports_overflow_from_the_row_count(store):
    since = _base(store)
    assert _delta(store, since, max_rows=2).overflow is True
    assert _delta(store, since, max_rows=3).overflow is False


def test_delta_does_not_read_the_window(store, monkeypatch):
    since = _base(store)
    store.sessions.set_title(SessionId("a"), "renamed")

    def window_read(*_args, **_kwargs):
        raise AssertionError("the delta must not read the window")

    monkeypatch.setattr(sqlite_maintenance, "_change_window", window_read)
    assert sorted(_delta(store, since).rows) == ["a"]
