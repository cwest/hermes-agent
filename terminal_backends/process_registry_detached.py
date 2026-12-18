"""Supervision of recovered host-PID sessions (no Popen handle) for ProcessRegistry.

Recovery after a restart re-adopts a pipe-mode process as a bare PID: its stdout pipe and
exit status died with the old owner. When that PID ends, nothing can say how, so no exit
code is invented and poll/list stop showing the entry. A ``notify_on_complete`` watcher was
still promised a notice, though, so the loss is held for it (``uncollected_exit``) instead
of vanishing into "no such process".
"""

import threading
import time
from typing import TYPE_CHECKING, Callable, Optional

if TYPE_CHECKING:
    from terminal_backends.process_registry import ProcessSession

UNCOLLECTED = "uncollected"
# A watcher polls every few seconds; an hour covers a gateway stalled across a restart.
_UNCOLLECTED_RETENTION_SECONDS = 3600


class ProcessDetachedMixin:
    """The subclass supplies ``_detached_host_fate``, ``_is_host_pid_alive``, ``_write_checkpoint``,
    ``_lock``, ``_running`` and ``_finished``. See ProcessRegistry."""

    _lock: threading.Lock
    _running: dict
    _finished: dict
    _uncollected: dict
    # Supplied by ProcessCheckpointMixin; annotated (not stubbed) so the MRO keeps the real one.
    _write_checkpoint: Callable[..., None]

    def _detached_host_fate(self, pid: Optional[int], expected_start: Optional[int]) -> str:
        raise NotImplementedError

    @staticmethod
    def _is_host_pid_alive(pid: Optional[int]) -> bool:
        raise NotImplementedError

    def _refresh_detached_session(self, session: Optional["ProcessSession"]) -> Optional["ProcessSession"]:
        """Re-attach, close, or prune a recovered host-PID session.

        A completion is not queued here: recovery has no waitable handle, so it
        never collected an exit status.
        """
        if session is None or session.exited or not session.detached or session.pid_scope != "host" or session.output_log:
            return session  # a log-backed adoption's reader collects the recorded exit itself
        fate = self._detached_host_fate(session.pid, session.host_start_time)
        if fate == "running":
            return session
        if fate == "gone":
            return self._prune_uncollected_detached(session)
        self._close_reused_detached(session)
        return session

    def _close_reused_detached(self, session: "ProcessSession") -> None:
        """Close an entry whose PID was recycled onto another process.

        The stranger is not signalled, and no completion is queued: we never
        collected an exit status for the process we spawned.
        """
        with session._lock:
            if session.exited:
                return
            session._append_locked("", final=True)
            session.exited, session.completion_reason = True, UNCOLLECTED
        with self._lock:
            if session.id in self._running:
                session.exited_at = time.time()
                self._running.pop(session.id, None)
            self._finished[session.id] = session
        self._write_checkpoint()
        session._completion_event.set()

    def _prune_uncollected_detached(self, session: "ProcessSession") -> Optional["ProcessSession"]:
        """Drop a recovered entry whose PID is gone, without inventing an exit.

        An owned systemd scope stays reachable so kill can still reap it. A
        scope-less entry is removed: poll/list must not report a collected exit.
        A notify_on_complete entry's watcher reads the loss from ``uncollected_exit``.
        """
        with session._lock:
            session._append_locked("", final=True)
            session.exited, session.completion_reason = True, UNCOLLECTED
        with self._lock:
            self._running.pop(session.id, None)
            if session.systemd_unit:
                self._finished[session.id] = session
            else:
                self._finished.pop(session.id, None)
                if session.notify_on_complete:
                    self._uncollected[session.id] = (time.monotonic(), session)
        self._write_checkpoint()
        session._completion_event.set()
        return session if session.systemd_unit else None

    def uncollected_exit(self, session_id: str) -> Optional["ProcessSession"]:
        """A pruned notify_on_complete session whose PID ended unobserved (exit code None,
        ``completion_reason`` "uncollected"), for its watcher's notice; else None."""
        with self._lock:
            entry = self._uncollected.get(session_id)
        return entry[1] if entry else None

    def _prune_uncollected_records(self) -> None:
        """Forget loss records past their retention (hold ``_lock``)."""
        cutoff = time.monotonic() - _UNCOLLECTED_RETENTION_SECONDS
        for sid in [sid for sid, (at, _s) in self._uncollected.items() if at < cutoff]:
            del self._uncollected[sid]

    def _uncollected_gone(self, session: Optional["ProcessSession"]) -> bool:
        """True when a detached entry was closed without a collected exit status
        and the PID is no longer alive. List/poll must not report that as exited."""
        return bool(
            session is not None and session.exited and session.exit_code is None
            and session.detached and session.pid_scope == "host"
            and not self._is_host_pid_alive(session.pid))
