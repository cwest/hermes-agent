"""The base-side worktree lives under the primary checkout's ``.worktrees/`` and never outlives its use."""

from __future__ import annotations

import pytest

from scripts.ci import lint_baseline
from tests.ci.lint_baseline.helpers import REPO, _git, _init_repo


def _registered_worktrees(repo) -> list[str]:
    out = _git(repo, "worktree", "list", "--porcelain")
    return [line.removeprefix("worktree ") for line in out.splitlines() if line.startswith("worktree ")]


def test_base_worktree_is_under_primary_worktrees_dir_and_removed(tmp_path):
    repo, base_sha = _init_repo(tmp_path)
    primary = repo.resolve()

    with lint_baseline._base_worktree(repo, base_sha) as wt:
        assert wt.resolve().parent == primary / ".worktrees"
        assert (wt / "pkg/existing.py").is_file()
        assert _git(wt, "rev-parse", "HEAD") == base_sha

    assert not wt.exists()
    assert str(wt) not in _registered_worktrees(repo)


def test_base_worktree_from_linked_worktree_lands_under_primary(tmp_path):
    repo, base_sha = _init_repo(tmp_path)
    linked = repo / ".worktrees" / "feature"
    _git(repo, "worktree", "add", "-q", "-b", "feature", str(linked))

    with lint_baseline._base_worktree(linked, base_sha) as wt:
        assert wt.resolve().parent == repo.resolve() / ".worktrees"

    assert not wt.exists()


def test_base_worktree_removed_when_body_raises(tmp_path):
    repo, base_sha = _init_repo(tmp_path)

    with pytest.raises(RuntimeError, match="boom"), lint_baseline._base_worktree(repo, base_sha) as wt:
        assert wt.is_dir()
        raise RuntimeError("boom")

    assert not wt.exists()
    assert str(wt) not in _registered_worktrees(repo)


def test_repo_gitignores_worktrees_dir():
    # The base worktree sits inside the head tree, so full-tree ruff/ty runs must not see it.
    _git(REPO, "check-ignore", "-q", ".worktrees/lint-base-0123456789ab-1/x.py")
