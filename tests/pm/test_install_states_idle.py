"""Install state that nothing has used for the retention period is reclaimed even while its
checkout still exists, and a kept state sheds the generations its selection superseded
(``pm/install_states.py``). The running install, the data root's own checkout and anything a live
process leases are kept."""

from __future__ import annotations

import json
import os
import time

import pytest

from pm.environments import install_key
from pm.filesystem import lock_fd
from pm.install_states import (
    collect_orphan_install_states,
    reclaim_plan,
    retire_superseded_generations,
)

DAY = 86400


def _age(path, days):
    then = time.time() - days * DAY
    for item in sorted(path.rglob("*"), reverse=True) + [path]:
        os.utime(item, (then, then), follow_symlinks=False)


def _state(installs, key, checkout, *, generations=("sel",), selected="sel"):
    state = installs / key
    (state / "inputs").mkdir(parents=True)
    (state / "inputs" / ".project-root").write_text(str(checkout), encoding="utf-8")
    for name in generations:
        venv = state / "environments" / name / "venv"
        venv.mkdir(parents=True)
        (venv / "pyvenv.cfg").write_text("", encoding="utf-8")
        (state / "environments" / name / ".lease-managed").touch()
    if selected is not None:
        environment = state / "environments" / selected / "venv"
        (state / "facts.json").write_text(
            json.dumps({"packages": {"venv": {"environment": str(environment)}}, "schema": 1}), encoding="utf-8")
    return state


def _hold_lease(generation):
    leases = generation.parent.parent / "leases" / "environments" / generation.name
    leases.mkdir(parents=True, exist_ok=True)
    fd = os.open(leases / "reader", os.O_CREAT | os.O_RDWR, 0o600)
    assert lock_fd(fd, wait=False)
    return fd


def test_idle_state_of_an_existing_checkout_is_reclaimed_after_retention(tmp_path):
    installs = tmp_path / "home" / "installs"
    checkouts = tmp_path / "src"
    for name in ("idle", "fresh", "leased"):
        (checkouts / name).mkdir(parents=True)
    idle = _state(installs, "aaaa", checkouts / "idle")
    fresh = _state(installs, "bbbb", checkouts / "fresh")
    leased = _state(installs, "cccc", checkouts / "leased")
    _age(idle, 30)
    _age(leased, 30)
    fd = _hold_lease(leased / "environments" / "sel")
    try:
        assert collect_orphan_install_states(installs) == [idle]
    finally:
        os.close(fd)
    assert not idle.exists() and fresh.is_dir() and leased.is_dir()


def test_live_install_is_never_reclaimed_whole(tmp_path, monkeypatch):
    """The data root's own checkout and the install this process runs from may go weeks without a
    sync (a gateway syncs nothing while it runs): idle as they look, both stay."""
    import pm.paths

    home = tmp_path / "home"
    installs = home / "installs"
    root_checkout = home / "hermes-agent"
    running = tmp_path / "running-checkout"
    root_checkout.mkdir(parents=True)
    running.mkdir()
    monkeypatch.setattr(pm.paths, "repo_root", lambda: running)
    root_state = _state(installs, install_key(root_checkout), root_checkout)
    running_state = _state(installs, install_key(running), running)
    _age(root_state, 60)
    _age(running_state, 60)

    assert reclaim_plan(installs) == []
    assert collect_orphan_install_states(installs) == []
    assert root_state.is_dir() and running_state.is_dir()


def test_superseded_dependency_generations_are_retired_and_the_rest_kept(tmp_path):
    installs = tmp_path / "home" / "installs"
    (tmp_path / "src").mkdir()
    state = _state(installs, "aaaa", tmp_path / "src", generations=("sel", "old", "young", "held"))
    for name in ("sel", "old", "held"):
        _age(state / "environments" / name, 3)
    fd = _hold_lease(state / "environments" / "held")
    try:
        removed = retire_superseded_generations(installs)
    finally:
        os.close(fd)
    assert removed == [state / "environments" / "old"]
    # "young" may be a generation a launcher is about to select; "held" still runs a process.
    assert sorted(p.name for p in (state / "environments").iterdir()) == ["held", "sel", "young"]


def test_retiring_a_generation_with_a_stale_lease_keeps_the_idle_clock(tmp_path):
    """A superseded generation's lease dir with a file an exited process left goes with the
    generation; pruning that file first would move the dir's mtime and make the state look used."""
    from pm.install_states import _last_used

    installs = tmp_path / "home" / "installs"
    (tmp_path / "src").mkdir()
    state = _state(installs, "aaaa", tmp_path / "src", generations=("sel", "old"))
    stale = state / "leases" / "environments" / "old" / "exited-reader"
    stale.parent.mkdir(parents=True)
    stale.touch()
    _age(state, 10)
    before = _last_used(state)

    assert retire_superseded_generations(installs) == [state / "environments" / "old"]

    assert not stale.parent.exists()
    assert _last_used(state) == before
    assert time.time() - _last_used(state) > 9 * DAY


def test_without_a_readable_selection_no_generation_is_retired(tmp_path):
    installs = tmp_path / "home" / "installs"
    (tmp_path / "src").mkdir()
    state = _state(installs, "aaaa", tmp_path / "src", generations=("a", "b"), selected=None)
    _age(state, 3)
    assert retire_superseded_generations(installs) == []
    (state / "facts.json").write_text("{not json", encoding="utf-8")
    assert retire_superseded_generations(installs) == []
    assert sorted(p.name for p in (state / "environments").iterdir()) == ["a", "b"]


def _test_environment(state, active, others, *, selected_days_ago):
    root = state / "test-environment"
    for name in (active, *others):
        (root / name / "venv").mkdir(parents=True)
    (root / "active.json").write_text(json.dumps({"generation": active}), encoding="utf-8")
    then = time.time() - selected_days_ago * DAY
    os.utime(root / "active.json", (then, then))
    return root


@pytest.mark.parametrize(("selected_days_ago", "retired"), [(3, True), (0, False)])
def test_superseded_test_environment_generations_are_retired_once_settled(tmp_path, selected_days_ago, retired):
    """A test run started on the previous generation keeps it for a day after the switch."""
    installs = tmp_path / "home" / "installs"
    (tmp_path / "src").mkdir()
    state = _state(installs, "aaaa", tmp_path / "src")
    active, old = "gen-" + "1" * 32, "gen-" + "2" * 32
    root = _test_environment(state, active, [old], selected_days_ago=selected_days_ago)
    removed = retire_superseded_generations(installs)
    assert (root / old in removed) is retired
    assert (root / old).exists() is not retired and (root / active).is_dir()


def test_test_environment_mid_build_is_left_alone(tmp_path):
    """A build holds test-environment/.install.lock and creates its gen-* before selecting it."""
    installs = tmp_path / "home" / "installs"
    (tmp_path / "src").mkdir()
    state = _state(installs, "aaaa", tmp_path / "src")
    active, building = "gen-" + "1" * 32, "gen-" + "3" * 32
    root = _test_environment(state, active, [building], selected_days_ago=3)
    fd = os.open(root / ".install.lock", os.O_CREAT | os.O_RDWR, 0o600)
    assert lock_fd(fd, wait=False)
    _age(state, 30)
    try:
        assert retire_superseded_generations(installs) == []
        assert collect_orphan_install_states(installs) == []
    finally:
        os.close(fd)
    assert (root / building).is_dir()
    assert collect_orphan_install_states(installs) == [state]


def test_plan_lists_without_removing_or_restarting_the_idle_clock(tmp_path):
    """The dry run touches nothing: a stale lease file it finds stays, so the state's last-used
    time (which lease dirs feed) does not move."""
    installs = tmp_path / "home" / "installs"
    for name in ("idle", "kept"):
        (tmp_path / "src" / name).mkdir(parents=True)
    idle = _state(installs, "aaaa", tmp_path / "src" / "idle")
    kept = _state(installs, "bbbb", tmp_path / "src" / "kept", generations=("sel", "old"))
    stale = idle / "leases" / "environments" / "sel" / "exited-reader"
    stale.parent.mkdir(parents=True)
    stale.touch()
    _age(idle, 30)
    _age(kept / "environments", 3)
    before = stale.parent.stat().st_mtime

    plan = reclaim_plan(installs)

    assert [(path, reason.split(",")[0]) for path, reason in plan] == [
        (idle, "unused 30 days"), (kept / "environments" / "old", "superseded generation")]
    assert stale.exists() and stale.parent.stat().st_mtime == before
    assert (kept / "environments" / "old").is_dir()


def test_pm_gc_counts_the_running_installs_own_generations_as_its_own(tmp_path, monkeypatch, capsys):
    """The running install's collector runs before the store-wide sweep, so its superseded
    generations are reported as dependency generations, not as some other checkout's."""
    import pm.environments
    import pm.paths
    from pm import cli as pm_cli

    installs = tmp_path / "home" / "installs"
    running = tmp_path / "running"
    running.mkdir()
    state = _state(installs, install_key(running), running, generations=("sel", "old"))
    _age(state / "environments", 3)
    monkeypatch.setattr(pm.environments, "installs_root", lambda: installs)
    monkeypatch.setattr(pm.paths, "repo_root", lambda: running)
    monkeypatch.setattr(pm.paths, "writable_store_root", lambda: tmp_path / "store")
    monkeypatch.setattr("pm.lock.Facts", lambda root: None)
    monkeypatch.setattr(pm_cli, "_gc_store", lambda store, facts: (0, 0))

    assert pm_cli.cmd_gc(None) == 0

    out = capsys.readouterr().out
    assert "removed 1 dependency generations" in out and "0 superseded generation(s)" in out
    assert sorted(p.name for p in (state / "environments").iterdir()) == ["sel"]


def test_pm_gc_dry_run_reports_the_reclaimable_total_and_removes_nothing(tmp_path, monkeypatch, capsys):
    import pm.environments
    from pm import cli as pm_cli

    installs = tmp_path / "home" / "installs"
    (tmp_path / "src").mkdir()
    idle = _state(installs, "aaaa", tmp_path / "src")
    (idle / "environments" / "sel" / "venv" / "blob").write_bytes(b"x" * 2**20)
    _age(idle, 30)
    monkeypatch.setattr(pm.environments, "installs_root", lambda: installs)
    # Dispatch as the PM runtime does once it is the interpreter (main() re-execs into it).
    monkeypatch.setattr("pm.runtime.is_runtime", lambda: True)

    assert pm_cli.main(["gc", "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "aaaa  (unused 30 days, checkout present)" in out
    assert f"reclaimable under {installs}" in out and "gc --dry-run: 0.00 GiB" in out
    assert idle.is_dir()
