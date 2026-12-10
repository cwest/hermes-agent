"""A catalog turn's auto-started gateway ends with the turn.

``hermes -z`` starts a detached ``gateway run --idle-exit`` for its throwaway home, and that daemon
otherwise stays up for ``gateway.unmanaged_idle_exit_seconds`` (600 s) after the turn. The catalog
files drive dozens of rows concurrently, so every finished row held a ~300 MB idle daemon until its
pytest process exited, and the last rows of a file cold-booted their gateways beside all of them.
"""

from __future__ import annotations

from pathlib import Path

import psutil

from tests.e2e.core.providers._catalog_helpers import discover_catalog, drive_turn


def _running_against(root: Path) -> list[str]:
    """Live processes whose HERMES_HOME lies under ``root`` (string compare only: resolving another
    process's home would touch paths outside the test's sandbox)."""
    prefix = str(root.resolve())
    found = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            home = proc.environ().get("HERMES_HOME", "")
        except (psutil.Error, OSError, SystemError):
            continue
        if home == prefix or home.startswith(prefix + "/"):
            found.append(f"{proc.pid}: {' '.join(proc.info['cmdline'] or [])[:160]}")
    return found


def test_turn_leaves_no_process_running_against_its_home(tmp_path: Path) -> None:
    catalog = discover_catalog()
    row = next(r for r in catalog if r.skip_reason() is None and r.dialect and r.name != "xai")
    turn = drive_turn(row, tmp_path, catalog)
    assert turn.rc == 0, f"{row.name}: premise: the turn completes\n{turn.detail()}"
    survivors = _running_against(tmp_path)
    assert not survivors, f"{row.name}: processes still running against the turn's home: {survivors}"
