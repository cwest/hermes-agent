# Change Watcher Poll Pacing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cut the change watcher's GIL time by porting upstream #178883 (unbound profiles on a 10 s beat) and #153784's slower per-watch intervals into `cwest/integration-v2`.

**Architecture:** Both changes live in `tui_gateway/change_watcher.py`. #178883 is cherry-picked with its author kept. #153784 is ported by hand onto the fork's diverged watch table, without its env knobs.

**Tech Stack:** Python 3.14, pytest via `scripts/run_tests.sh`.

**Spec:** `docs/plans/2026-12-31-watcher-poll-pacing-design.md`

## Global Constraints

- No new `HERMES_*` env vars and no new config keys.
- Intervals: sessions 2.0, skills 15.0, cron 5.0, platforms 5.0, pet 10.0, projects 10.0, pairing 10.0, bot_relay 3.0, model_catalog 2.0, groups 0.5 (seconds).
- `_UNBOUND_HOME_INTERVAL_S = 10.0`.
- Keep the fork's existing 4th tuple slots (payload fns) and the duty-cycle backoff untouched.
- Run tests with the Hermes git shim filtered off PATH: `export PATH=$(echo "$PATH" | tr ':' '\n' | grep -v '/.hermes/scripts/shims' | paste -sd: -)`.
- Credit: cherry-pick `0467a55` with `-x`; Task 2's commit carries `Co-authored-by: Alexandre Tostivint <53527080+atostivint@users.noreply.github.com>`.

## Review Focus

- A cross-profile sidebar showing a change in an unbound profile: must arrive within 10 s, never be dropped (covered by #178883's `test_an_unwatched_profile_is_reported_late_and_a_watched_one_at_once`).
- Bindings can't be determined (no runner): every home is probed every pass. Task 1 adds `test_unknown_bindings_probe_every_home`.
- A probe tick before the sessions interval: the digest must not run. Task 2's `test_sessions_probe_does_not_run_between_its_interval`.
- Open group room: `groups.changed` must stay at 0.5 s, so the tick stays 0.5 s. Task 2's `test_watch_tick_follows_the_fastest_watch`.
- Duty-cycle backoff tests that assume old base intervals must still mean the same thing after their clocks are rescaled (Task 2 Step 5).

---

### Task 1: Cherry-pick #178883 (unbound profiles on a slow beat)

**Files:**
- Modify: `gateway/session_authorities.py`, `tui_gateway/change_watcher.py` (via cherry-pick)
- Test: `tests/tui_gateway/test_change_watcher_bound_homes.py` (from the PR, plus one test)

**Interfaces:**
- Produces: `has_viewer(authority) -> bool`; `_bound_homes() -> frozenset[Path] | None`; `_home_waits(watch: str, resolved: Path) -> bool`; `_UNBOUND_HOME_INTERVAL_S: float`; `_home_probed_at: dict[tuple[str, Path], float]`.

- [ ] **Step 1: Bring in only the PR's test file and watch it fail**

Run: `git show 0467a55:tests/tui_gateway/test_change_watcher_bound_homes.py > tests/tui_gateway/test_change_watcher_bound_homes.py && scripts/run_tests.sh tests/tui_gateway/test_change_watcher_bound_homes.py -q`
Expected: FAIL (`_home_waits` / `has_viewer` missing). Then `rm tests/tui_gateway/test_change_watcher_bound_homes.py`.

- [ ] **Step 2: Cherry-pick**

Run: `git cherry-pick -x 0467a55` (signed per repo config). Expected: clean apply.

- [ ] **Step 3: Add `test_unknown_bindings_probe_every_home`**

With `_bound_homes` monkeypatched to return `None`, two successive `_home_waits("sessions", some_path)` calls 1 s apart both return `False`. Expect it to pass right away (it pins existing behavior).

- [ ] **Step 4: Run the watcher tests**

Run: `scripts/run_tests.sh tests/tui_gateway/test_change_watcher*.py tests/tui_gateway/test_skin_watcher_profile_scope.py tests/gateway/test_serving_authorities.py tests/gateway/test_session_authorities_multiplex.py -q`
Expected: all pass.

- [ ] **Step 5: Commit the test addition**

`test(tui-gateway): pin that unknown bindings probe every home`

### Task 2: Port #153784's per-watch intervals (no env knobs)

**Files:**
- Modify: `tui_gateway/change_watcher.py` (`_CHANGE_WATCHES`, new `_WATCH_TICK_S`, `_loop` sleep, the comment above the table, and the `_sessions_db_sig_cache` comment's "0.5 s")
- Test: `tests/tui_gateway/test_change_watcher.py`, plus clock fixups in `test_change_watcher_idle_cpu.py`, `test_change_watcher_scope.py` and any others that fail

**Interfaces:**
- Consumes: nothing from Task 1.
- Produces: `_WATCH_TICK_S: float = max(0.1, min(interval for interval, *_ in _CHANGE_WATCHES.values()))`.

- [ ] **Step 1: Write the failing tests** in `tests/tui_gateway/test_change_watcher.py`

```python
def test_watch_intervals_sit_on_or_above_their_broadcast_floor():
    expected = {"sessions.changed": 2.0, "skills.changed": 15.0, "cron.changed": 5.0,
                "platforms.changed": 5.0, "pet.changed": 10.0, "projects.changed": 10.0,
                "pairing.changed": 10.0, "bot_relay.outbox.pending": 3.0,
                "model_catalog.changed": 2.0, "groups.changed": 0.5}
    assert {k: v[0] for k, v in server._CHANGE_WATCHES.items()} == expected
    for event, floor in server._CHANGE_BROADCAST_FLOOR_S.items():
        assert server._CHANGE_WATCHES[event][0] >= floor or event == "groups.changed"

def test_watch_tick_follows_the_fastest_watch():
    assert server._WATCH_TICK_S == 0.5
```

Plus `test_sessions_probe_does_not_run_between_its_interval` from #153784, adapted to the fork's 4-slot sessions entry: unpack `interval, _sig, *rest` and rebuild the tuple with `rest`. Assertion: `calls == [1]` after `now=0.0` and `now=interval / 2`.

- [ ] **Step 2: Run and confirm they fail**

Run: `scripts/run_tests.sh tests/tui_gateway/test_change_watcher.py -q`
Expected: 3 FAIL (interval mismatch, no `_WATCH_TICK_S`, probe runs twice).

- [ ] **Step 3: Implement**

Set the intervals from Global Constraints in `_CHANGE_WATCHES`, keeping every existing 4th slot. Define `_WATCH_TICK_S` right after the table. `_loop` sleeps `_WATCH_TICK_S`. Replace the table comment with #153784's per-watch rationale, minus the env-var sentence. Add the floor note above `_CHANGE_BROADCAST_FLOOR_S`.

- [ ] **Step 4: Run the new tests**

Expected: PASS.

- [ ] **Step 5: Fix tests whose clocks assume the old intervals**

Run: `scripts/run_tests.sh tests/tui_gateway/test_change_watcher*.py tests/tui_gateway/test_skin_watcher_profile_scope.py -q`
For each failure caused only by a base interval (for example, skills probed at `now=10.0` now needs at least `15.0`), move the clock past the new interval, keeping each test's intent (seed, then the first due poll, then backoff doubling). Derive values from `server._CHANGE_WATCHES[...][0]` where the test already does. Any failure that isn't interval arithmetic: stop and investigate.

- [ ] **Step 6: Run the watcher tests plus the Task 1 set**

Expected: all pass.

- [ ] **Step 7: Commit**

`⚡️ perf(tui-gateway): probe each watch no faster than its event can change`, with a body naming upstream #153784, the dropped env knobs and the `AGENTS.md` rule, plus the co-author trailer.

### Task 3: Verify and document

- [ ] **Step 1:** Run `tests/tui_gateway/` with `-j 4`. Compare `.pytest_cache/v/cache/lastfailed` with `~/.claude/tmp-watch/baseline-lastfailed.json`. Expected: no node IDs outside the baseline.
- [ ] **Step 2:** Commit `docs/plans/` (design + plan) as `📝 docs(plans): …`.
