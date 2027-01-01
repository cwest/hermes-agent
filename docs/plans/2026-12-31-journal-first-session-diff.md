# Journal-first Session Diff Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When the change journal covers the span, make `diff_profile_sessions` read only the journaled rows instead of the 10k-row window.

**Architecture:** Add a new store verb, `session_change_delta` (protocol, SQLite, reference returning None). `diff_profile_sessions` tries it first and falls back to `session_change_window` unchanged.

**Tech Stack:** Python 3.14, SQLite, pytest via `scripts/run_tests.sh`.

**Spec:** `docs/plans/2026-12-31-journal-first-session-diff-design.md`

## Global Constraints

- Run tests with the git shim off PATH. Commit and push through `scripts/run-in-hermes-env`, with the launchd SSH agent for signing.
- No schema or trigger changes. No change to `MAX_TRACKED_ROWS` (10,000) or `MAX_DELTA_SESSION_IDS` (64).
- The delta path's payload must equal the window path's payload for any journal-describable change.

## Review Focus

- The journal is pruned between broadcasts (span not covered), so the window fallback must run. Task 1's `test_delta_refuses_a_span_the_journal_no_longer_covers`.
- A burst of more than 64 distinct touched ids must give None, then the window path, then a full refresh as today. Task 1's `test_delta_refuses_more_than_max_ids`.
- A store crossing 10k rows between broadcasts must still full-refresh. Task 2's `test_delta_path_full_refreshes_when_the_store_crosses_the_window`.
- A session created and deleted inside one span must be reported in `deleted_ids` (as the overflow path does today), not crash. Task 2's `test_delta_path_reports_a_session_created_and_deleted_in_one_span`.
- A digest-fallback store (no revision cookie) never takes the delta path. Task 2's `test_digest_signatures_never_take_the_delta_path`.

---

### Task 1: `session_change_delta` verb

**Files:**
- Modify: `persistence/housekeeping/maintenance.py` (dataclass and protocol method)
- Modify: `persistence/sqlite/housekeeping/maintenance.py` (implementation, sharing the column setup with `_change_window`)
- Modify: `tests/contracts/_reference/housekeeping/maintenance.py` (returns None)
- Test: `tests/persistence_sqlite/housekeeping/test_session_change_delta.py`, plus one contract test in `tests/contracts/housekeeping/test_session_change_window_contract.py`

**Interfaces:**
- Produces: `SessionChangeDelta(revision: int, touched: frozenset[str], rows: Mapping[str, SessionFingerprint], overflow: bool)`; `maintenance.session_change_delta(*, since_revision: int, max_ids: int, max_rows: int, busy_timeout_s: float = 0.05) -> Optional[SessionChangeDelta]`.

- [ ] **Step 1: Failing SQLite tests**, using `open_persistence(profile_scope(home=tmp_path), eager=True)`:
  - `test_delta_names_only_the_rows_changed_since_the_revision`: seed a, b, c. `base = session_change_window(...)`. Set the title of b, delete c, create d. Then `delta.touched == {"b", "c", "d"}`, `sorted(delta.rows) == ["b", "d"]`, `delta.rows["b"] == window_now.rows["b"]`, and `delta.revision == window_now.revision`.
  - `test_delta_with_no_change_is_empty`: the same revision gives `touched == frozenset()` and `rows == {}`.
  - `test_delta_refuses_a_span_the_journal_no_longer_covers`: delete journal rows (`DELETE FROM sessions_change_journal`) after edits, so the result is None.
  - `test_delta_refuses_more_than_max_ids`: touching 3 ids with `max_ids=2` gives None.
  - `test_delta_reports_overflow_from_the_row_count`: 3 rows with `max_rows=2` gives `overflow is True`; with `max_rows=10` it's False.
  - `test_delta_does_not_read_the_window`: monkeypatch `sqlite_maintenance._change_window` to raise; `session_change_delta` still answers.
- [ ] **Step 2:** Run the file. Expected: FAIL (no attribute `session_change_delta`).
- [ ] **Step 3:** Implement. Extract `_projection_columns(conn) -> tuple[fields, columns, branch_idx] | None` from `_change_window` and reuse it. Fetch the touched rows in `_OUTSIDE_IDS_PER_QUERY` chunks inside the same `BEGIN` snapshot as `session_change_window`. Add the protocol docstring in the style of its neighbours. The reference returns None.
- [ ] **Step 4:** Contract test `test_a_store_without_a_journal_has_no_delta`. It runs on every backend: a backend whose window reports `revision is None` must return None from `session_change_delta`. Run the SQLite file plus the contract suite. Expected: PASS.
- [ ] **Step 5:** Commit `✨ feat(persistence): read a session change delta from the journal`.

### Task 2: `diff_profile_sessions` takes the delta first

**Files:**
- Modify: `tui_gateway/change_notice_log.py` (add `_read_session_delta` mirroring `_read_session_window`'s exception handling; branch in `diff_profile_sessions`)
- Test: `tests/tui_gateway/test_change_notice_delta.py`

**Interfaces:**
- Consumes: Task 1's `session_change_delta`.

- [ ] **Step 1: Failing tests.** Build `ProfileSessionSig` before/after pairs over a real `state.db` (use `seed_session_baseline` for `before`, and `change_watcher`'s signature helper or `_session_rows_sig` for the revision cookie):
  - `test_delta_and_window_paths_produce_the_same_payload` (parametrized over title edit / insert / delete / archive): run once normally, and once with `_read_session_delta` forced to return None. The payloads are equal apart from `seq`.
  - `test_the_window_is_not_read_when_the_journal_covers_the_span`: monkeypatch `_read_session_window` to raise after seeding; the diff still returns the delta payload.
  - `test_delta_path_full_refreshes_when_the_store_crosses_the_window`: patch `MAX_TRACKED_ROWS` small, and cross it, so `full_refresh` is True.
  - `test_delta_path_reports_a_session_created_and_deleted_in_one_span`: the id appears in `deleted_ids`.
  - `test_digest_signatures_never_take_the_delta_path`: a `before.sig` without a revision cookie must not call `_read_session_delta` (monkeypatched to raise).
  - `test_delta_baseline_carries_forward`: two successive diffs. The second compares against the merged baseline, and an unchanged row isn't reported.
- [ ] **Step 2:** Run. Expected: FAIL (`_read_session_delta` missing / the window was read).
- [ ] **Step 3:** Implement per the spec's Design section.
- [ ] **Step 4:** Run the new file plus all `test_change_notice*` and `test_change_watcher*`. Expected: PASS.
- [ ] **Step 5:** Commit `⚡️ perf(tui-gateway): diff session changes from the journal, not the 10k window`.

### Task 3: Verify

- [ ] **Step 1:** Run the baseline set (`~/.claude/jf/tests.txt`) and compare it with `~/.claude/jf/baseline-keep.log`. Expected: no new failures.
- [ ] **Step 2:** Commit the docs.
- [ ] **Step 3:** After deploy, take a 30 s py-spy `--gil` sample. Expected: the `_change_window` share is well below the 10.4% before.
