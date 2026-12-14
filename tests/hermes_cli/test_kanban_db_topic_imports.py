"""Every ``hermes_cli.kanban_db_*`` topic module imports first in a fresh interpreter.

``kanban_db`` imports names from its topic modules at its foot, and the topic modules
reach ``kanban_db`` back. A topic module that imports ``kanban_db`` at its top raises a
circular ``ImportError`` when it is the first thing imported, which no in-process test
sees once anything has imported ``kanban_db``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TOPIC_MODULES = sorted(f"hermes_cli.{p.stem}" for p in (REPO / "hermes_cli").glob("kanban_db_*.py"))


@pytest.mark.parametrize("module", TOPIC_MODULES)
def test_topic_module_imports_first_in_a_fresh_interpreter(module: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=REPO, capture_output=True, text=True, timeout=120, check=False,
    )
    assert proc.returncode == 0, proc.stderr
