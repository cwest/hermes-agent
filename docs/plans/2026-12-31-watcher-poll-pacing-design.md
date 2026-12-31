# Change watcher poll pacing: design

## Why

The gateway's `hermes-change-watcher` thread probes all 12 profile session stores every 0.5 s. When it finds a change, it fingerprints up to 10,000 session rows per store. All of this runs in Python under the GIL. On this host (main and easley each have more than 10k session rows, and about 1,000 sessions were active in the last day), py-spy put the sessions watch at roughly 12–16% of GIL time. That work competes with WebSocket heartbeats, which is how the web UI ends up reporting "gateway connection closed" and "host offline."

Upstream has open, unmerged PRs for this exact cost. This change ports two of them into the fork.

## Goals

- Probe sessions no faster than the 2 s broadcast floor that already throttles them.
- Slow the other watches to intervals that match how fast their sources really change.
- Probe profiles that no client is bound to on a 10 s beat instead of every pass.
- Keep both upstream authors credited (cherry-pick where the patch applies; port with a co-author trailer where it doesn't).

## Non-goals

- No new configuration. `AGENTS.md` rejects new `HERMES_*` env vars for non-secret behavior, so #153784's `HERMES_WATCH_*` knobs are dropped. A `config.yaml` knob (as in #170087) is out of scope.
- No change to the diff window (`MAX_TRACKED_ROWS`), the broadcast floors, or the cost backoff.
- Not moving the watcher out of process.

## Anti-goals

- A change that loses a sidebar update. A slower probe may be late, never silent.
- A probe interval of 0 or less, which would spin the thread.

## Approaches

1. **Port the defaults, no knobs (chosen).** Cherry-pick #178883 (Cody, `0467a55`). Port #153784's (Alexandre Tostivint, `f5bacf5`) intervals and tick-follows-fastest by hand, because the fork's watch table has diverged.
2. Port #153784 verbatim, env knobs included. Rejected because it breaks the `AGENTS.md` rule.
3. Option 1 plus a `gateway.change_watch_interval_scale` config knob from #170087. Rejected for now: about twice the work, and the fix doesn't need it.

## Design

New intervals in `_CHANGE_WATCHES` (`tui_gateway/change_watcher.py`):

| Watch | Before | After |
|---|---|---|
| sessions.changed | 0.5 s | 2 s |
| skills.changed | 5 s | 15 s |
| cron.changed | 1 s | 5 s |
| platforms.changed | 2 s | 5 s |
| pet / projects / pairing | 2 s | 10 s |
| bot_relay.outbox.pending | 1 s | 3 s |
| model_catalog.changed | 2 s | 2 s (fork-only; unchanged) |
| groups.changed | 0.5 s | 0.5 s |

- The loop sleeps `_WATCH_TICK_S = max(0.1, min(intervals))` instead of a fixed 0.5 s. Today that's still 0.5 s because of `groups`.
- The fork's existing payload functions (the fourth tuple slot) and duty-cycle backoff stay exactly as they are.
- #178883 as written: `has_viewer()` in `gateway/session_authorities.py`, plus `_bound_homes()` and `_home_waits()` with `_UNBOUND_HOME_INTERVAL_S = 10.0`, gating the per-home session digest and secondary skin probes. A connecting client clears `_home_probed_at`. If the set of bound homes can't be determined, every home is probed.

## Left to the builder

- Test updates that assume the old intervals (for example, skills tests at `now=10.0`).
- Comment wording.
