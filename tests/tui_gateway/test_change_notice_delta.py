"""``diff_profile_sessions`` reads only the journaled rows when the change journal covers the span.

The delta path must build the same notices as the 10k-row window read it replaces, fall back to that read
whenever the journal cannot vouch for the span, and carry its baseline forward between broadcasts.
"""

from __future__ import annotations

import shutil

import pytest

from tests.tui_gateway.test_change_notice_characterization import _new_store, _Watcher
from tui_gateway import change_notice_log


def _refuse_window(*_args, **_kwargs):
    raise AssertionError("the 10k-row window was read although the journal covers the span")


def _refuse_delta(*_args, **_kwargs):
    raise AssertionError("the delta path was taken")


@pytest.fixture()
def store(tmp_path):
    return _new_store(tmp_path / "home", ((f"s{i}", f"Chat {i}", float(i), float(i)) for i in range(5)))


@pytest.mark.parametrize("statements", [
    ("UPDATE sessions SET title = 'Renamed' WHERE id = 's1'",),
    ("INSERT INTO sessions(id, source, title, started_at, last_activity_at) VALUES ('n1', 'cli', 'New', 10, 10)",),
    ("DELETE FROM sessions WHERE id = 's2'",),
    ("UPDATE sessions SET archived = 1 WHERE id = 's3'",),
    ("UPDATE sessions SET title = 'A' WHERE id = 's0'", "DELETE FROM sessions WHERE id = 's4'",
     "INSERT INTO sessions(id, source, title, started_at, last_activity_at) VALUES ('n2', 'cli', 'B', 11, 11)"),
    ("INSERT INTO sessions(id, source, title, started_at, last_activity_at) VALUES ('brief', 'cli', 'x', 12, 12)",
     "DELETE FROM sessions WHERE id = 'brief'", "UPDATE sessions SET title = 'C' WHERE id = 's1'"),
], ids=["rename", "insert", "delete", "archive", "mixed", "created-and-deleted"])
def test_delta_and_window_paths_produce_the_same_notice(store, tmp_path, monkeypatch, statements):
    window_home = tmp_path / "window-home"
    window_home.mkdir()
    shutil.copy(store, window_home / "state.db")
    by_delta, by_window = _Watcher(store), _Watcher(window_home / "state.db")
    by_delta.write(*statements)
    by_window.write(*statements)

    with monkeypatch.context() as patch:
        patch.setattr(change_notice_log, "_read_session_window", _refuse_window)
        delta_notice = by_delta.poll()
    with monkeypatch.context() as patch:
        patch.setattr(change_notice_log, "_read_session_delta", lambda *a, **k: None)
        window_notice = by_window.poll()

    assert delta_notice == window_notice
    assert delta_notice is not None and delta_notice["full_refresh"] is False
    assert by_delta.state.fingerprints == by_window.state.fingerprints


def test_delta_baseline_carries_forward(store, monkeypatch):
    watcher = _Watcher(store)
    monkeypatch.setattr(change_notice_log, "_read_session_window", _refuse_window)
    watcher.write("UPDATE sessions SET title = 'First' WHERE id = 's1'")
    assert watcher.poll()["session_ids"] == ["s1"]
    watcher.write("UPDATE sessions SET title = 'Second' WHERE id = 's2'")
    assert watcher.poll()["session_ids"] == ["s2"]  # s1 is in the carried baseline, not re-reported


def test_a_session_no_client_saw_is_not_reported_deleted(store, monkeypatch):
    """Created and deleted between two broadcasts of a store inside the window: the window read never saw it, so
    neither does the delta (no extra notice, no tree refetch, no count toward the bulk cap)."""
    watcher = _Watcher(store)
    monkeypatch.setattr(change_notice_log, "_read_session_window", _refuse_window)
    watcher.write(
        "INSERT INTO sessions(id, source, title, started_at, last_activity_at) VALUES ('brief', 'cli', 'x', 12, 12)",
        "DELETE FROM sessions WHERE id = 'brief'",
    )
    assert watcher.poll() is None
    watcher.write(
        "INSERT INTO sessions(id, source, title, started_at, last_activity_at) VALUES ('brief2', 'cli', 'x', 13, 13)",
        "DELETE FROM sessions WHERE id = 'brief2'",
        "UPDATE sessions SET title = 'Moved' WHERE id = 's0'",
    )
    assert watcher.poll() == {"profile": "default", "seq": 1, "full_refresh": False, "tree_changed": False,
                              "session_ids": ["s0"]}


def test_crossing_the_window_size_still_full_refreshes(store, monkeypatch):
    watcher = _Watcher(store)
    monkeypatch.setattr(change_notice_log, "MAX_TRACKED_ROWS", 5)
    watcher.write("INSERT INTO sessions(id, source, title, started_at, last_activity_at) VALUES ('n1', 'cli', 'New', 10, 10)")
    assert watcher.poll()["full_refresh"] is True


def test_a_journal_gap_falls_back_to_the_window(store):
    watcher = _Watcher(store)
    watcher.write("UPDATE sessions SET title = 'Renamed' WHERE id = 's1'", "DELETE FROM sessions_change_journal")
    assert watcher.poll() == {"profile": "default", "seq": 1, "full_refresh": False, "tree_changed": False,
                              "session_ids": ["s1"]}


def test_digest_signatures_never_take_the_delta_path(store, monkeypatch):
    watcher = _Watcher(store)
    watcher.write("DROP TRIGGER sessions_list_revision_update")
    watcher.state = watcher.sig()
    change_notice_log.seed_session_baseline(watcher.state)
    monkeypatch.setattr(change_notice_log, "_read_session_delta", _refuse_delta)
    watcher.write("UPDATE sessions SET title = 'Renamed' WHERE id = 's1'")
    watcher.poll()  # must not raise
