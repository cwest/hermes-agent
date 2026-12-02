"""Find foreground terminal wrappers whose Hermes is gone, and kill or report their trees.

Every foreground terminal command runs as ``bash -c <wrapper script>`` that the spawning
Hermes process awaits (``environment_session_env._wrap_command_script``): it sources the session
snapshot (``source /dev/fd/N`` / ``__hermes_d``), runs the command, keeps its status in
``__hermes_ec`` and prints the ``__HERMES_CWD_<session>__`` marker. When that Hermes dies
without killing the command, or cannot kill it (a sandbox that denies signals to other
processes answers EPERM), the wrapper is reparented to init (or the user's subreaper) and
nothing ever waits on it again: a wedged child then runs unattended until someone notices.

An orphan here is a wrapper that (1) carries that signature, (2) has no live spawner (its
parent is init or a subreaper), (3) is older than ``min_age`` and (4) is not a background
job some registry still tracks (re-adopted jobs sit at ppid 1 too, and are owned). Its tree
is the wrapper, its descendants and the members of its process group (the wrapper leads
its own session, so a member whose parent exited is still found).
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

# Present in every wrapper script and in no normal shell invocation: the exit-status holder and
# the CWD marker the wrapper prints last. The wrapper spells its markers in two quoted halves
# (``__HERMES''_CWD_``, terminal_backends.environment_session_env._marker_line_printf); an older
# wrapper still running from before that change spells it whole.
_EXIT_HOLDER = "__hermes_ec=$?"
_CWD_MARKERS = ("__HERMES''_CWD_", "__HERMES_CWD_")
_SHELLS = frozenset({"bash", "sh", "zsh"})
# Parents that adopt orphans: init/launchd, and the systemd --user subreaper on Linux.
_ADOPTERS = frozenset({"launchd", "systemd", "init"})
DEFAULT_MIN_AGE_SECONDS = 300.0
MODES = ("kill", "report", "off")


@dataclass
class OrphanedWrapper:
    wrapper_pid: int
    age_seconds: float
    command_preview: str
    member_pids: list[int] = field(default_factory=list)
    killed: bool = False
    survivors: list[int] = field(default_factory=list)
    # Identity-checked psutil handles for the kill (a recycled pid is never signalled).
    procs: list = field(default_factory=list, repr=False, compare=False)


def is_terminal_wrapper_cmdline(argv) -> bool:
    """``argv`` is a shell running a Hermes terminal wrapper script (``bash -c <script>``)."""
    if not argv or len(argv) < 3:
        return False
    if os.path.basename(str(argv[0])).lstrip("-") not in _SHELLS or "-c" not in argv[1:-1]:
        return False
    script = str(argv[-1])
    return _EXIT_HOLDER in script and any(marker in script for marker in _CWD_MARKERS)


def _hermes_root() -> Path:
    from hermes_constants import get_default_hermes_root
    return Path(get_default_hermes_root())


def tracked_job_pids() -> set[int]:
    """Pids of background jobs a registry tracks: this process's registry plus every profile's
    ``processes.json`` checkpoint under the Hermes root (a served profile's own gateway, a
    managed worker, or the next boot re-adopts those)."""
    import json

    pids: set[int] = set()
    try:
        from terminal_backends.process_registry import process_registry
        with process_registry._lock:
            pids.update(s.pid for s in process_registry._running.values() if s.pid)
    except Exception:
        logger.debug("orphan sweep: registry read failed", exc_info=True)
    root = _hermes_root()
    for path in (root / "processes.json", *root.glob("profiles/*/processes.json")):
        try:
            entries = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        for entry in entries if isinstance(entries, list) else ():
            pid = entry.get("pid") if isinstance(entry, dict) else None
            if isinstance(pid, int) and pid > 1:
                pids.add(pid)
    return pids


def _spawner_gone(proc) -> bool:
    import psutil

    try:
        ppid = proc.ppid()
        if ppid in (0, 1):
            return True
        return psutil.Process(ppid).name() in _ADOPTERS
    except psutil.Error:
        return False  # unprovable: never touch


def _tree(proc) -> list:
    """The wrapper, its descendants, and the members of its own process group born after it."""
    import psutil

    from tools.process_group_reap import group_members

    members = {proc.pid: proc}
    try:
        for child in proc.children(recursive=True):
            members.setdefault(child.pid, child)
        if os.getpgid(proc.pid) == proc.pid:
            for member in group_members(proc.pid, born_after=proc.create_time() - 1.0):
                members.setdefault(member.pid, member)
    except (psutil.Error, OSError):
        logger.debug("orphan sweep: tree of pid %d partly unreadable", proc.pid, exc_info=True)
    return list(members.values())


def _preview(argv) -> str:
    from agent.redact import redact_sensitive_text

    script = str(argv[-1]) if argv else ""
    # The user's command sits in the ``eval '...'`` line; show that, not the snapshot plumbing.
    line = next((ln for ln in script.splitlines() if ln.startswith("eval ")), script[:200])
    return redact_sensitive_text(line[:200], code_file=True)


def find_orphaned_wrappers(*, min_age: float = DEFAULT_MIN_AGE_SECONDS,
                           tracked_pids: set[int] | None = None) -> list[OrphanedWrapper]:
    """Orphaned terminal wrappers of this user, with each tree's member pids (POSIX)."""
    if os.name != "posix":
        return []
    try:
        import psutil
    except ImportError:
        return []
    tracked = tracked_job_pids() if tracked_pids is None else tracked_pids
    me, uid, now = os.getpid(), os.getuid(), time.time()  # windows-footgun: ok — os.name == "posix" checked above
    found = []
    for proc in psutil.process_iter(["pid", "uids", "cmdline", "create_time"]):
        try:
            if proc.pid == me or proc.pid in tracked or (proc.info["uids"] and proc.info["uids"].real != uid):
                continue
            argv = proc.info["cmdline"] or []
            if not is_terminal_wrapper_cmdline(argv):
                continue
            age = now - (proc.info["create_time"] or now)
            if age < min_age or not _spawner_gone(proc):
                continue
            members = [p for p in _tree(proc) if p.pid not in tracked]
            found.append(OrphanedWrapper(proc.pid, age, _preview(argv), sorted(p.pid for p in members),
                                         procs=members))
        except (psutil.Error, OSError):
            continue
    return found


def sweep_orphaned_terminal_wrappers(*, mode: str = "kill", min_age: float = DEFAULT_MIN_AGE_SECONDS,
                                     tracked_pids: set[int] | None = None,
                                     grace: float | None = None) -> list[OrphanedWrapper]:
    """Find orphaned wrappers; in ``kill`` mode SIGTERM→SIGKILL each tree, in ``report`` mode only
    log them. ``off`` does nothing. Returns what was found (``killed``/``survivors`` filled in)."""
    if mode not in MODES:
        mode = "kill"
    if mode == "off":
        return []
    from tools.process_group_reap import reap_members

    if grace is None:
        from terminal_backends.process_registry import ProcessRegistry
        grace = ProcessRegistry._daemon_term_grace_seconds()  # falls back to 2.0 on a broken config
    orphans = find_orphaned_wrappers(min_age=min_age, tracked_pids=tracked_pids)
    for orphan in orphans:
        if mode == "kill":
            orphan.survivors = reap_members(orphan.procs, max(grace, 0.5))
            orphan.killed = not orphan.survivors
            logger.warning(
                "Killed orphaned terminal command (wrapper pid %d, %d process(es), up %.0fs, "
                "spawner gone): %s%s", orphan.wrapper_pid, len(orphan.member_pids), orphan.age_seconds,
                orphan.command_preview,
                f"; still alive: {orphan.survivors}" if orphan.survivors else "")
        else:
            logger.warning(
                "Orphaned terminal command still running (wrapper pid %d, processes %s, up %.0fs, "
                "spawner gone): %s", orphan.wrapper_pid, orphan.member_pids, orphan.age_seconds,
                orphan.command_preview)
    return orphans


def configured_mode() -> str:
    """``terminal.orphan_sweep`` from config.yaml: ``kill`` (default), ``report`` or ``off``.
    An unreadable config raises: ``run_configured_sweep`` logs it and sweeps nothing."""
    from hermes_cli.config import load_config_readonly

    raw = (load_config_readonly().get("terminal") or {}).get("orphan_sweep", "kill")
    # YAML reads a bare ``off`` as False; it must disable the sweep, not fall back to kill.
    value = "off" if raw is False else str(raw).strip().lower()
    return value if value in MODES else "kill"


def run_configured_sweep() -> list[OrphanedWrapper]:
    """The gateway entry point: one sweep in the configured mode, never raising."""
    try:
        return sweep_orphaned_terminal_wrappers(mode=configured_mode(), min_age=DEFAULT_MIN_AGE_SECONDS)
    except Exception:  # health: allow BLE001 -- gateway chore boundary; traceback logged below
        logger.warning("Orphaned terminal command sweep failed", exc_info=True)
        return []
