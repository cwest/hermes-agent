"""A worktree a LaunchAgent runs from must never be reaped.

``launchagent_holding`` names the first ``~/Library/LaunchAgents`` plist whose program, arguments,
working directory, environment values or watch paths sit at or under a path. Every automatic
worktree remover asks it before deleting: the kanban completion cleanup
(``_cleanup_worktree_workspace``) and the CLI startup pruner (``_prune_candidates``).
"""

from __future__ import annotations

import logging
import os
import plistlib
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import worktree_ops
from hermes_cli.launchagent_refs import launchagent_holding


def _git(*args: str) -> None:
    result = subprocess.run(["git", *args], capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"


def _write_plist(agents: Path, label: str, **keys) -> Path:
    agents.mkdir(parents=True, exist_ok=True)
    path = agents / f"{label}.plist"
    path.write_bytes(plistlib.dumps({"Label": label, **keys}))
    return path


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    wt = tmp_path / "repo" / ".worktrees" / "t_abc123"
    wt.mkdir(parents=True)
    return wt


# ---------------------------------------------------------------------------
# The predicate (explicit agents dir: runs on every OS)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("keys", [
    lambda wt: {"ProgramArguments": ["/usr/bin/python3", str(wt / "serve.py"), "--port", "9"]},
    lambda wt: {"Program": str(wt / "bin" / "server")},
    lambda wt: {"WorkingDirectory": str(wt)},
    lambda wt: {"EnvironmentVariables": {"APP_ROOT": str(wt / "deploy"), "PATH": "/usr/bin"}},
    lambda wt: {"WatchPaths": [str(wt / "conf")]},
    lambda wt: {"ProgramArguments": ["/bin/app", f"--config={wt / 'files.conf'}"]},
], ids=["ProgramArguments", "Program", "WorkingDirectory", "EnvironmentVariables", "WatchPaths",
        "option=value"])
def test_each_launchd_key_holds_the_tree(tmp_path: Path, tree: Path, keys) -> None:
    agents = tmp_path / "LaunchAgents"
    _write_plist(agents, "com.example.svc", **keys(tree))
    assert launchagent_holding(tree, agents) == "com.example.svc"


def test_unrelated_and_sibling_paths_do_not_hold(tmp_path: Path, tree: Path) -> None:
    agents = tmp_path / "LaunchAgents"
    sibling = tree.parent / (tree.name + "-other")  # shares the string prefix, not the directory
    _write_plist(agents, "com.example.elsewhere", ProgramArguments=["/opt/app", str(sibling / "x")],
                 WorkingDirectory=str(tree.parent.parent))
    assert launchagent_holding(tree, agents) is None


def test_malformed_and_odd_plists_are_skipped(tmp_path: Path, tree: Path) -> None:
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    (agents / "broken.plist").write_bytes(b"<plist><dict><key>Label</key>")
    (agents / "binary.plist").write_bytes(b"bplist00" + b"\xff" * 40)
    (agents / "not-utf8.plist").write_bytes(b"\xff\xfe<plist>\x00")
    (agents / "unreadable.plist").mkdir()  # read_bytes raises IsADirectoryError
    (agents / "list-root.plist").write_bytes(plistlib.dumps(["not", "a", "dict"]))
    _write_plist(agents, "com.example.odd", ProgramArguments="not-a-list", WatchPaths=7)
    assert launchagent_holding(tree, agents) is None
    held = _write_plist(agents, "com.example.real", WorkingDirectory=str(tree))
    assert launchagent_holding(tree, agents) == "com.example.real"
    held.unlink()


def test_label_falls_back_to_the_file_name(tmp_path: Path, tree: Path) -> None:
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    (agents / "com.example.nolabel.plist").write_bytes(plistlib.dumps({"WorkingDirectory": str(tree)}))
    assert launchagent_holding(tree, agents) == "com.example.nolabel"


def test_missing_agents_dir_is_a_no_op(tmp_path: Path, tree: Path) -> None:
    assert launchagent_holding(tree, tmp_path / "nope") is None


def test_path_list_values_and_symlinked_trees_match(tmp_path: Path, tree: Path) -> None:
    agents = tmp_path / "LaunchAgents"
    _write_plist(agents, "com.example.pathlist",
                 EnvironmentVariables={"PATH": f"/usr/bin{os.pathsep}{tree / 'bin'}{os.pathsep}/bin"})
    assert launchagent_holding(tree, agents) == "com.example.pathlist"

    link = tmp_path / "linked-tree"
    link.symlink_to(tree, target_is_directory=True)
    assert launchagent_holding(link, agents) == "com.example.pathlist"


@pytest.mark.platforms("linux", "windows")
def test_default_lookup_is_a_no_op_off_macos(tmp_path: Path, tree: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_REAL_HOME", str(tmp_path))
    _write_plist(tmp_path / "Library" / "LaunchAgents", "com.example.svc", WorkingDirectory=str(tree))
    assert launchagent_holding(tree) is None


# ---------------------------------------------------------------------------
# Kanban completion cleanup (default lookup: the real account's LaunchAgents)
# ---------------------------------------------------------------------------


@pytest.fixture
def pushed_worktree(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    _git("init", "--bare", str(origin))
    project = tmp_path / "project"
    _git("clone", str(origin), str(project))
    _git("-C", str(project), "config", "user.email", "t@example.com")
    _git("-C", str(project), "config", "user.name", "t")
    (project / "README.md").write_text("hello\n", encoding="utf-8")
    _git("-C", str(project), "add", "README.md")
    _git("-C", str(project), "commit", "-m", "init")
    _git("-C", str(project), "push", "origin", "HEAD")
    target = project / ".worktrees" / "t_24e88e75"
    kbw._ensure_git_worktree(project, target, "wt/t_24e88e75")
    return target


@pytest.fixture
def real_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "account"
    home.mkdir()
    monkeypatch.setenv("HERMES_REAL_HOME", str(home))
    return home / "Library" / "LaunchAgents"


@pytest.mark.platforms("macos")
def test_cleanup_preserves_a_worktree_a_launchagent_runs_from(
    pushed_worktree: Path, real_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write_plist(real_home, "com.example.copyparty", WorkingDirectory=str(pushed_worktree),
                 ProgramArguments=["/opt/copyparty", "-c", str(pushed_worktree / "files.conf")])
    with caplog.at_level(logging.INFO):
        kbw._cleanup_worktree_workspace("t_24e88e75", str(pushed_worktree))
    assert pushed_worktree.is_dir()
    assert "com.example.copyparty" in caplog.text


@pytest.mark.platforms("macos")
def test_cleanup_still_removes_when_no_launchagent_references_it(
    pushed_worktree: Path, real_home: Path
) -> None:
    _write_plist(real_home, "com.example.elsewhere", WorkingDirectory=str(pushed_worktree.parent.parent))
    (real_home / "broken.plist").write_bytes(b"garbage")
    kbw._cleanup_worktree_workspace("t_24e88e75", str(pushed_worktree))
    assert not pushed_worktree.exists()


# ---------------------------------------------------------------------------
# CLI startup pruner
# ---------------------------------------------------------------------------


@pytest.mark.platforms("macos")
def test_startup_pruner_never_proposes_a_launchagent_tree(
    tmp_path: Path, real_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    worktrees = tmp_path / "repo" / ".worktrees"
    held = worktrees / "office-preview"   # a non-kanban name, so the pruner would otherwise take it
    free = worktrees / "scratch-lane"
    held.mkdir(parents=True)
    free.mkdir()
    _write_plist(real_home, "com.example.preview", ProgramArguments=["/bin/sh", str(held / "run.sh")])
    future = 10 ** 10  # every tree is past every tier
    with caplog.at_level(logging.INFO, logger="cli"):
        names = [e.name for e, _m, _f in worktree_ops._prune_candidates(worktrees, 24, future, pins={})]
    assert names == ["scratch-lane"]
    assert "com.example.preview" in caplog.text


@pytest.mark.platforms("macos")
def test_sweep_plan_and_attended_prune_name_the_launchagent(tmp_path: Path, real_home: Path) -> None:
    from hermes_cli import worktree_gc, worktree_sweep

    repo = tmp_path / "repo"
    held = repo / ".worktrees" / "office-preview"
    held.mkdir(parents=True)
    _write_plist(real_home, "com.example.preview", WorkingDirectory=str(held))

    plan = worktree_sweep.plan_sweep(str(repo), 24, settings={}, now=10 ** 10)
    assert [(d.name, d.action) for d in plan] == [("office-preview", "skip-launchagent")]
    assert "com.example.preview" in plan[0].reason

    verdict, reason, _ = worktree_gc._classify_tree(worktree_ops, str(repo), held, {}, None)
    assert verdict == "keep" and "com.example.preview" in reason
