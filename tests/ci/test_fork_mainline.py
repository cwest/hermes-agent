"""scripts/ci/fork_mainline.py: the contributor check measures a change against the fork's branch.

Upstream's check counts the authors in ``merge-base origin/main HEAD..HEAD``. The fork develops on
its integration branch and never moves its ``main`` mirror, so on the fork that range holds every
upstream commit since the mirror was last synced, and the check fails on authors the PR never
touched.
"""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "fork_mainline.py"
CHECK = ROOT / "scripts" / "ci" / "check_contributor_emails.py"
GUARDS = ROOT / ".github" / "workflows" / "repo-guards.yml"

UPSTREAM = """\
jobs:
  guards:
    runs-on: blacksmith-2vcpu-ubuntu-2404
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1

      # ── python or catalog lane: contributor attribution ──

      - name: Check for unmapped contributor emails
        id: check-emails
        if: ${{ !cancelled() && (inputs.python || inputs.catalog) }}
        run: python3 scripts/ci/check_contributor_emails.py

      - name: Upload review status artifact (contributor check)
        if: always() && steps.check-emails.outcome != 'skipped'
"""


def _load():
    spec = importlib.util.spec_from_file_location("fork_mainline", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _steps(text: str) -> list[dict]:
    return YAML(typ="safe").load(text)["jobs"]["guards"]["steps"]


def _env(author: str = "t@t") -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GITHUB_"))}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="A",
               GIT_AUTHOR_EMAIL=author, GIT_COMMITTER_NAME="A", GIT_COMMITTER_EMAIL=author)
    return env


def _git(repo: Path, *args: str, author: str = "teknium@x.org") -> str:
    return subprocess.run(["git", *args], cwd=repo, env=_env(author), capture_output=True,
                          text=True, check=True, timeout=60).stdout.strip()


def _commit(repo: Path, name: str, author: str) -> None:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", name, author=author)


def test_the_retarget_step_runs_right_before_the_contributor_check_under_its_condition():
    steps = _steps(_load().retarget_mainline(UPSTREAM))
    names = [s.get("name") for s in steps]
    at = names.index("Check for unmapped contributor emails")
    retarget = steps[at - 1]
    assert retarget["if"] == steps[at]["if"]
    assert retarget["env"]["BASE_REF"] == "${{ github.base_ref }}"
    assert len(steps) == len(_steps(UPSTREAM)) + 1


def test_retargeting_is_idempotent_and_leaves_other_workflows_alone():
    mod = _load()
    once = mod.retarget_mainline(UPSTREAM)
    assert mod.retarget_mainline(once) == once
    other = "jobs:\n  a:\n    steps:\n      - run: echo hi\n"
    assert mod.retarget_mainline(other) == other


def test_a_pr_is_judged_on_its_own_authors_not_the_upstream_commits_its_base_carries(tmp_path):
    """The fork's base branch carries upstream commits by authors the fork never maps; a PR
    that adds only mapped authors passes once origin/main is its base, and fails before."""
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    (seed / "contributors" / "emails").mkdir(parents=True)
    (seed / "contributors" / "emails" / "me@fork.org").write_text("me\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "map")
    _git(seed, "checkout", "-q", "-b", "cwest/integration-v2")
    _commit(seed, "upstream-change", "stranger@upstream.org")  # past the stale main mirror
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(remote))
    _git(tmp_path, "clone", "-q", str(remote), str(work))
    _git(work, "checkout", "-q", "-b", "topic", "origin/cwest/integration-v2")
    _commit(work, "fork-fix", "me@fork.org")

    def check() -> subprocess.CompletedProcess:
        env = dict(_env(), RUNNER_TEMP=str(tmp_path / "rt"), GITHUB_OUTPUT=str(tmp_path / "out"))
        return subprocess.run([sys.executable, str(CHECK)], cwd=work, env=env, capture_output=True,
                              text=True, check=False, timeout=120)

    stale = check()
    assert stale.returncode == 1 and "stranger@upstream.org" in stale.stdout

    retarget = _steps(_load().retarget_mainline(UPSTREAM))[1]
    env = dict(_env(), BASE_REF="cwest/integration-v2")
    subprocess.run(["bash", "-e", "-c", retarget["run"]], cwd=work, env=env, check=True, timeout=60)
    assert _git(work, "rev-parse", "origin/main") == _git(work, "rev-parse", "origin/cwest/integration-v2")
    assert check().returncode == 0, check().stdout


def test_a_run_with_no_pr_base_attributes_no_commits_whatever_ref_triggered_it(tmp_path):
    """A dispatch or a stable-release call tests ``inputs.commit``, not the triggering ref, and
    has no base to measure against: like upstream's push to main, it has no new commits."""
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "cwest/integration-v2")
    _commit(work, "under-test", "stranger@upstream.org")
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(remote))
    _git(work, "remote", "add", "origin", str(remote))
    _commit(work, "newer-tip", "other@upstream.org")
    _git(work, "push", "-q", "origin", "cwest/integration-v2")
    _git(work, "checkout", "-q", "HEAD~1")  # the commit under test is not the branch tip
    retarget = _steps(_load().retarget_mainline(UPSTREAM))[1]
    env = dict(_env(), BASE_REF="", GITHUB_REF_NAME="cwest/integration-v2")
    subprocess.run(["bash", "-e", "-c", retarget["run"]], cwd=work, env=env, check=True, timeout=60)
    assert _git(work, "rev-parse", "origin/main") == _git(work, "rev-parse", "HEAD")
    assert "GITHUB_REF" not in retarget["run"] and "github.ref" not in retarget["run"]


def test_the_committed_repository_guards_carry_the_retarget():
    steps = _steps(GUARDS.read_text(encoding="utf-8"))
    names = [s.get("name") for s in steps]
    at = names.index("Check for unmapped contributor emails")
    assert names[at - 1] == _load().STEP_NAME
