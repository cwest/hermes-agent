"""Find and signal the live members of a process group by pgid, not by parent link.

Every terminal job leads its own session and process group. A grandchild whose parent
exits is reparented to init but stays in that group, so a parent/child walk from the
job's root (``psutil.Process.children``) can no longer find it, while a group scan
still can. POSIX only: callers gate on the platform.
"""

from __future__ import annotations

import logging
import os
import signal
import time
from contextlib import suppress
from typing import Iterable

logger = logging.getLogger(__name__)


def group_members(pgid: int, *, born_after: float | None = None) -> list:
    """Live, non-zombie ``psutil.Process`` objects whose process group is *pgid*.

    *born_after* (epoch seconds) drops processes created before it, so a group number
    recycled onto a stranger cannot pull in that stranger's older processes. Never
    returns this process or a member of this process's own group."""
    if pgid is None or pgid <= 1:
        return []
    try:
        import psutil
    except ImportError:
        return []
    own = {os.getpid()}
    with suppress(OSError):
        if os.getpgrp() == pgid:
            return []
    members = []
    try:
        candidates = list(psutil.process_iter(["pid", "status", "create_time"]))
    except Exception:  # health: allow BLE001 -- a failed scan must never break the kill it serves
        logger.debug("process-group scan failed", exc_info=True)
        return []
    for proc in candidates:
        if proc.pid in own:
            continue
        try:
            if os.getpgid(proc.pid) != pgid or proc.info["status"] == psutil.STATUS_ZOMBIE:
                continue
            if born_after is not None and (proc.info["create_time"] or 0) < born_after:
                continue
        except (OSError, psutil.Error, KeyError, TypeError):
            continue
        members.append(proc)
    return members


def is_alive(proc) -> bool:
    """A ``psutil.Process`` that still runs (identity-checked) and is not a zombie."""
    import psutil

    try:
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except (psutil.Error, OSError):
        return False


def signal_members(members: Iterable, sig: int) -> list[int]:
    """Send *sig* to each member; return the pids that refused it (EPERM). psutil
    re-checks each process's identity first, so a recycled pid is never signalled."""
    import psutil

    refused = []
    for proc in members:
        try:
            proc.send_signal(sig)
        except psutil.NoSuchProcess:
            continue
        except (psutil.AccessDenied, PermissionError):
            refused.append(proc.pid)
        except (psutil.Error, OSError):
            continue
    return refused


def reap_members(members: list, grace: float) -> list[int]:
    """SIGTERM every member, wait up to *grace* seconds, SIGKILL the rest (``grace <= 0``:
    SIGTERM only, the ``daemon_term_grace_seconds`` contract). Returns survivor pids."""
    live = [p for p in members if is_alive(p)]
    if not live:
        return []
    signal_members(live, signal.SIGTERM)
    if grace <= 0:
        return [p.pid for p in live if is_alive(p)]
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and any(is_alive(p) for p in live):
        time.sleep(0.05)
    signal_members([p for p in live if is_alive(p)], signal.SIGKILL)  # windows-footgun: ok — POSIX only (module docstring)
    settle = time.monotonic() + 1.0
    while time.monotonic() < settle and any(is_alive(p) for p in live):
        time.sleep(0.05)
    return [p.pid for p in live if is_alive(p)]
