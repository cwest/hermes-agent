"""Reclaim per-checkout dependency state whose checkout is gone.

Dependency state lives under ``<home>/installs/<install_key>`` where the key hashes the
checkout path (:func:`pm.environments.install_key`). Every ``hermes -w`` worktree, review tree
or scratch clone that boots the agent therefore commits a full environment (venv, test venv,
PM runtime, ~200 MB each), and nothing removed it when the tree was deleted: one developer
host carried 402 such orphans (80 GB) after a fortnight of worktree campaigns.

The state dir records the checkout it belongs to in ``inputs/.project-root`` (written by
:func:`pm.environments.record_activation_inputs`). A missing path alone does not prove the
checkout is gone: a data root shared with a container (``-v ~/.hermes:/opt/data``) or an
unmounted volume records paths this process cannot see. So a dir is an orphan only when its
checkout sat where this process can see that it was deleted -- under the data root that owns
``installs/`` (scratch clones, the runtime checkout) or directly in a ``.worktrees/`` dir that
still exists. Removal still fails closed on anything a live process could hold: the install
lock, or a dependency / PM runtime generation lease.

A checkout elsewhere (``~/.cache/review-1/head``, a scratch clone outside the data root) can never
be proved deleted, so its missing checkout alone would keep the state forever. It is reclaimed
once the state has also gone unused for ``worktrees.install_state_retention_days``: every sync
recreates ``inputs/`` and every launch takes a generation lease (moving its
dir under ``leases/``), so a checkout that still exists behind a mount boundary and is used at all
keeps its state. One unused for longer is rebuilt by ``hermes pm repair`` / the next activation.

The same retention applies to a checkout that still exists: review trees, bake-off runs and
throwaway clones are rarely deleted, and each pins 0.8-2 GB here. Two states are exempt however
idle they look, because a long-running gateway syncs nothing: the data root's own checkout
(``<root>/hermes-agent``) and the checkout this process runs from.

A state that is kept still sheds generations its selection superseded: dependency generations
(``environments/``, under the rules :func:`hermes_cli.runtime_state.collect_generations` applies to
the running install) and test environments (``test-environment/gen-*``, a day after the switch, so
a suite started on the old one finishes). :func:`reclaim_plan` lists all of it without touching
anything, for ``hermes pm gc --dry-run``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

from pm.filesystem import lock_fd, long_root, unlock_fd

logger = logging.getLogger(__name__)


def _provably_deleted(root: Path, data_root: Path) -> bool:
    if root.exists():
        return False
    return root.is_relative_to(data_root) or (root.parent.name == ".worktrees" and root.parent.is_dir())


def _last_used(state: Path) -> float:
    """Newest mtime among what a sync (``inputs/`` is recreated, ``facts.json`` rewritten) or a
    launch (a generation's lease dir, under ``leases/`` or an earlier release's ``.leases``)
    moves. Not the state dir itself: a part-way removal moves it, and that must not restart the
    clock for the retry."""
    paths = [state / "inputs", state / "facts.json", state / "test-environment" / "active.json",
             *state.glob("leases/*/*")]
    for generations in (state / "environments", state / "pm-runtime" / "generations"):
        if generations.is_dir():
            paths += [generation / ".leases" for generation in generations.iterdir()]
    mtimes = [0.0]
    for path in paths:
        with contextlib.suppress(OSError):
            mtimes.append(path.lstat().st_mtime)
    return max(mtimes)


def _retention_seconds(data_root: Path) -> float | None:
    """The store-wide retention, from the config of the data root that owns ``installs/``.
    Every profile of that root shares the store, so the active profile's config must not decide
    for the others: a named profile without the key would apply the default to a state the root
    opted out of reclaiming."""
    from hermes_cli.config import cfg_get, load_config_readonly
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(data_root)
    try:
        days = cfg_get(load_config_readonly(), "worktrees", "install_state_retention_days", default=14)
    finally:
        reset_hermes_home_override(token)
    return days * 86400 if isinstance(days, (int, float)) and days > 0 else None


def _live_keys(data_root: Path) -> frozenset[str]:
    """State keys of installs a long-lived process may run from without ever syncing."""
    from pm.environments import install_key
    from pm import paths

    return frozenset({install_key(data_root / "hermes-agent"), install_key(paths.repo_root())})


def _recorded_root(state: Path) -> Path | None:
    record = state / "inputs" / ".project-root"
    if not state.is_dir() or not record.is_file():
        return None
    try:
        root = record.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return None
    return Path(root) if root else None


def _reclaim_reason(state: Path, data_root: Path, retention: float | None, live: frozenset[str]) -> str | None:
    """Why *state* goes whole, or None to keep it. Dirs without a record are never touched."""
    root = _recorded_root(state)
    if root is None:
        return None
    present = root.exists()
    if not present and _provably_deleted(root, data_root):
        return "checkout deleted"
    if retention is None or state.name in live:
        return None
    idle = time.time() - _last_used(state)
    if idle <= retention:
        return None
    return f"unused {round(idle / 86400)} days, checkout {'present' if present else 'missing'}"


def _is_orphan(state: Path, data_root: Path, retention: float | None, live: frozenset[str]) -> bool:
    return _reclaim_reason(state, data_root, retention, live) is not None


def orphan_install_states(installs: Path) -> list[Path]:
    """State dirs whose recorded checkout is provably deleted, or that have gone unused past the
    retention period (whether or not the checkout still exists), except the live installs'.
    Dirs without a record are left alone."""
    if not installs.is_dir():
        return []
    data_root = installs.resolve().parent
    retention = _retention_seconds(installs.parent)
    live = _live_keys(data_root)
    return [state for state in sorted(installs.iterdir()) if _is_orphan(state, data_root, retention, live)]


@contextlib.contextmanager
def _install_lock(state: Path):
    """Hold the state's install lock (``runtime_lock``'s) without waiting: yields False while
    another process holds it, or when it cannot even be opened."""
    from hermes_cli.runtime_state import install_lock_paths
    from pm.filesystem import moved_lock

    with contextlib.ExitStack() as stack:
        try:
            held = stack.enter_context(moved_lock(*install_lock_paths(state), timeout=0))
        except OSError:
            held = False
        yield held


def _lease_held_readonly(generation: Path) -> bool:
    """``leases_held`` without pruning the stale lease files it finds: removing one moves its
    lease dir's mtime, which :func:`_last_used` reads, so a dry run would restart the idle clock."""
    from hermes_cli.runtime_state import lease_dirs

    for leases in lease_dirs(generation):
        for lease in leases.glob("*"):
            try:
                fd = os.open(lease, os.O_RDWR)
            except FileNotFoundError:
                continue
            except OSError:
                return True
            try:
                if not lock_fd(fd, wait=False):
                    return True
                unlock_fd(fd)
            finally:
                os.close(fd)
    return False


def _leased(state: Path, held=None) -> bool:
    """True while a generation lease (dependency env or PM runtime) is held."""
    from hermes_cli.runtime_state import leases_held

    held = held or leases_held
    for generations in (state / "environments", state / "pm-runtime" / "generations"):
        if generations.is_dir():
            for generation in generations.iterdir():
                if generation.is_dir() and held(generation):
                    return True
    return False


@contextlib.contextmanager
def _test_environment_lock(state: Path):
    """Hold ``test-environment/.install.lock`` (``ensure_project_environment``'s) without waiting:
    yields False while a build holds it. A build creates its ``gen-*`` before selecting it."""
    lock = state / "test-environment" / ".install.lock"
    if not lock.is_file():
        yield True
        return
    try:
        fd = os.open(lock, os.O_RDWR)
    except OSError:
        yield False
        return
    try:
        held = lock_fd(fd, wait=False)
        try:
            yield held
        finally:
            if held:
                unlock_fd(fd)
    finally:
        os.close(fd)


def _test_environment_building(state: Path) -> bool:
    """A probe, released at once rather than held through the removal: the removal deletes that
    lock file, and an open handle to it would make every removal on Windows stop part-way. A build
    that starts between the probe and the removal of a state idle past the retention loses its
    environment and rebuilds it on the next activation."""
    with _test_environment_lock(state) as free:
        return not free


# A generation younger than this may be one a launcher is about to select, and a test run may
# still be reading the test environment it replaced; the running install's collector waits as long.
_SETTLE_SECONDS = 86400
_TEST_GENERATION = re.compile(r"gen-[0-9a-f]{32}")


def _selected_generation(state: Path) -> Path | None:
    """The dependency generation *state* selects, or None when that cannot be read for sure."""
    # _read_recorded_venv takes a state dir, so it reads another checkout's selection too.
    from pm.environments import _read_recorded_venv

    try:
        venv = _read_recorded_venv(state)
    except RuntimeError:
        return None
    return venv.parent if venv is not None else None


def _superseded_environments(state: Path, held) -> list[Path]:
    """``environments/`` generations nothing selects or leases, past the settle period. Mirrors
    ``collect_generations``: only lease-managed generations, never while a publication is open."""
    generations = state / "environments"
    if not generations.is_dir() or (state / "publication.json").exists():
        return []
    selected = _selected_generation(state)
    if selected is None:
        return []
    now = time.time()
    found = []
    for generation in sorted(generations.iterdir()):
        marker = generation / ".lease-managed"
        if generation.is_symlink() or not generation.is_dir() or generation.resolve() == selected.resolve():
            continue
        with contextlib.suppress(OSError):
            if marker.is_file() and now - marker.stat().st_mtime >= _SETTLE_SECONDS and not held(generation):
                found.append(generation)
    return found


def _superseded_test_environments(state: Path) -> list[Path]:
    """``test-environment/gen-*`` other than the selected one, once the selection has settled."""
    root = state / "test-environment"
    try:
        selection = root / "active.json"
        active = json.loads(selection.read_text(encoding="utf-8-sig")).get("generation")
        settled = time.time() - selection.stat().st_mtime >= _SETTLE_SECONDS
    except (OSError, ValueError, AttributeError):
        return []
    if not isinstance(active, str) or not _TEST_GENERATION.fullmatch(active) or not settled:
        return []
    return [generation for generation in sorted(root.iterdir())
            if _TEST_GENERATION.fullmatch(generation.name) and generation.name != active
            and generation.is_dir() and not generation.is_symlink()]


def _superseded(state: Path) -> list[Path]:
    """Read-only: pruning a stale lease file moves its lease dir's mtime, which :func:`_last_used`
    reads, so the probe alone would make an idle state look used."""
    return _superseded_environments(state, _lease_held_readonly) + _superseded_test_environments(state)


def retire_superseded_generations(installs: Path) -> list[Path]:
    """Remove the superseded generations of every state under *installs*; returns what went.

    Each state is re-read under its install lock and the test environment's build lock, which
    every selection change holds, so nothing selected or being built is listed. A removed
    generation's lease dir goes with it, so no stale lease file is left to move the idle clock."""
    from hermes_cli.runtime_state import collect_lease_dirs

    if not installs.is_dir():
        return []
    removed: list[Path] = []
    for state in sorted(installs.iterdir()):
        if not state.is_dir() or not _superseded(state):
            continue
        with _install_lock(state) as locked, _test_environment_lock(state) as building_free:
            if not locked or not building_free:
                logger.debug("install state %s is busy; superseded generations kept", state.name)
                continue
            for generation in _superseded(state):
                shutil.rmtree(long_root(generation), ignore_errors=True)
                if not generation.exists():
                    removed.append(generation)
            collect_lease_dirs(state / "leases" / "environments", state / "environments")
    return removed


def disk_bytes(path: Path) -> int:
    """Allocated bytes under *path*, symlinks not followed (hardlinked files count once per link)."""
    total = 0
    for directory, dirs, files in os.walk(long_root(path)):
        for name in (*dirs, *files):
            with contextlib.suppress(OSError):
                info = os.lstat(os.path.join(directory, name))
                total += getattr(info, "st_blocks", 0) * 512 or info.st_size
    return total


def reclaim_plan(installs: Path) -> list[tuple[Path, str]]:
    """What ``collect_orphan_install_states`` and ``retire_superseded_generations`` would remove,
    each with its reason; reads only (no lease pruning), so a dry run moves no idle clock.

    A held install lock or test-environment build lock is not consulted: the collectors re-check
    it and skip, so the plan may name a dir a busy process keeps this time."""
    if not installs.is_dir():
        return []
    data_root = installs.resolve().parent
    retention = _retention_seconds(installs.parent)
    live = _live_keys(data_root)
    plan: list[tuple[Path, str]] = []
    for state in sorted(installs.iterdir()):
        reason = _reclaim_reason(state, data_root, retention, live)
        if reason is not None and not _leased(state, _lease_held_readonly):
            plan.append((state, reason))
        elif state.is_dir():
            plan += [(generation, "superseded generation")
                     for generation in _superseded(state)]
    return plan


_KEPT_UNTIL_LAST = frozenset({"inputs", ".install.lock", "locks"})


def _unlink_locks(state: Path) -> None:
    for lock in (state / ".install.lock", *(state / "locks").glob("*")):
        with contextlib.suppress(OSError):
            lock.unlink()
    with contextlib.suppress(OSError):
        (state / "locks").rmdir()


def _remove_contents(state: Path) -> bool:
    """Remove everything but the record and the held lock; True when nothing else is left.
    The record goes last, and only once everything else is gone: the startup prune runs on a
    daemon thread and a removal can fail part-way (an open file on Windows, a read-only dir), and
    a dir that lost its record first would never be recognised again."""
    for child in state.iterdir():
        if child.name in _KEPT_UNTIL_LAST:
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(long_root(child), ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                child.unlink()
    return not any(child.name not in _KEPT_UNTIL_LAST for child in state.iterdir())


def collect_orphan_install_states(installs: Path) -> list[Path]:
    """Remove every unheld orphan state dir under *installs*; returns what was removed.

    Each candidate is re-checked under its install lock right before removal: removing a large
    orphan takes long enough for another state to be synced or launched (lease taken and
    released) since the candidates were listed, and that use must keep it."""
    if not installs.is_dir():
        return []
    data_root = installs.resolve().parent
    retention = _retention_seconds(installs.parent)
    live = _live_keys(data_root)
    removed: list[Path] = []
    for state in [s for s in sorted(installs.iterdir()) if _is_orphan(s, data_root, retention, live)]:
        with _install_lock(state) as locked:
            if (not locked or _test_environment_building(state)
                    or not _is_orphan(state, data_root, retention, live) or _leased(state)):
                logger.debug("orphan install state %s is held or back in use; skipped", state.name)
                continue
            emptied = _remove_contents(state)
            if emptied:  # still under the lock: only the record is left, so it goes last
                shutil.rmtree(long_root(state / "inputs"), ignore_errors=True)
                # POSIX: unlink while still holding it. A launcher already waiting on this file
                # then sees it gone once it gets the lock and retries on a fresh one (lock_path);
                # unlinked after release, the path could be a file that launcher just made.
                if os.name != "nt":
                    _unlink_locks(state)
        if not emptied:
            logger.debug("orphan install state %s only partly removed; retried next pass", state.name)
            continue
        # Non-recursive: a launch from a checkout recreated at the same path may have taken the
        # lock the moment it was released and written here; its files make rmdir fail, not vanish.
        if os.name == "nt":  # an open file cannot be unlinked: a waiting launcher keeps it
            _unlink_locks(state)
        with contextlib.suppress(OSError):
            state.rmdir()
        if not state.exists():
            removed.append(state)
    return removed
