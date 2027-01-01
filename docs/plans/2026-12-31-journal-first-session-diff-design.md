# Journal-first session diff: design

## Why

After the watcher pacing change (#243), a 30 s GIL sample of the live gateway still had the change watcher at 13.8% of GIL time. 10.4% of that was one call: `diff_profile_sessions` → `_read_session_window` → `_change_window`. On every session-list change (at most once per 2 s per profile), that call reads and fingerprints the 10,000 most recently active session rows. On this host, the main store and easley both sit above 10k rows and change constantly while agents work. Slowing the probes did not help, because this diff runs once per change no matter how often the watcher probes.

The change journal already names every row each revision touched. When it covers the span since the last broadcast, the diff only needs those rows.

## Goals

- When the journal covers the span, the diff reads only the touched rows, so its cost grows with the change rather than with the 10k window.
- Payloads (`session_ids`, `deleted_ids`, `tree_changed`, `full_refresh`) stay the same as today's for every change the journal can describe.
- Every case the journal can't vouch for falls back to today's window read, unchanged.

## Non-goals

- No change to probe cadence, broadcast floors, `MAX_TRACKED_ROWS`, or the full-refresh rules.
- No schema or trigger changes.

## Anti-goals

- A missed sidebar update. If there's any doubt, take the window read or send a full refresh.

## Why the journal is complete enough

The `sessions_list_revision_{insert,delete,update}` triggers write `(revision, session_id)` for every insert, every delete, and every update that changes any of the 23 `SESSION_PROJECTION_FIELDS`, which are exactly the fields the fingerprints cover. Two inputs sit outside the triggers:

- `is_branch` comes from `model_config._branched_from`. It's written at creation (an insert) or together with a `parent_session_id` change (journaled).
- `COALESCE(last_activity_at, started_at)` only orders the window. It doesn't change any fingerprint.

`_journaled_ids` already refuses a span the journal doesn't fully cover: it requires `len(rows) == revision - since`.

## Approaches

1. **New `session_change_delta` verb, window read as fallback (chosen).**
2. A `journal_only` flag on `session_change_window`. Rejected because it overloads the window contract, and `rows` would mean two different things.
3. Shrink `MAX_TRACKED_ROWS`. Rejected because the cost still grows with the window, and more stores overflow into full refreshes.

## Design

- `persistence/housekeeping/maintenance.py`:
  - `SessionChangeDelta(revision: int, touched: frozenset[str], rows: Mapping[str, SessionFingerprint], overflow: bool)`
  - `SessionMaintenance.session_change_delta(*, since_revision: int, max_ids: int, max_rows: int, busy_timeout_s: float = 0.05) -> Optional[SessionChangeDelta]`
  - One snapshot. Returns None when there's no `sessions`/`id`, when any revision trigger or the journal is missing, when the journal doesn't cover `(since_revision, revision]`, or when more than `max_ids` distinct ids were touched.
  - `rows` fingerprints the touched sessions that still exist.
  - `overflow` is the index-only `OFFSET max_rows` probe.
- SQLite implements it by sharing the column and branch-expression setup with `_change_window`. The reference backend (no journal) returns None.
- `tui_gateway/change_notice_log.py`: `diff_profile_sessions` tries the delta first, but only when all of these hold:
  - `before` and `after` exist
  - `before.fingerprints` and `before.revision` are set
  - both signatures carry a revision cookie
  - `_requires_full_refresh` is false

  On a delta:
  - `current` = the before-baseline with the touched rows replaced, and deleted ids removed.
  - `changed` = touched ids whose fingerprint differs (or that are new).
  - `deleted` = touched ids no longer present.
  - The baseline becomes `current`, with `revision` and `truncated` taken from the delta.
  - The existing rules still apply: overflow-crossing, more than 64 ids, lineage transitions, and `tree_changed`.

  On None, it falls through to today's code unchanged.

## Behaviour differences (accepted)

- In an overflowing store, a row that enters the top 10k only because of activity is no longer reported as changed, since nothing visible moved.
- The baseline can grow past 10k entries as new sessions arrive. It's bounded by the store's row count.

## Left to the builder

- Helper names and test file placement, following existing patterns.
