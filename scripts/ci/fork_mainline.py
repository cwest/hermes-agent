"""Measure the fork's contributor check against the branch a change targets.

Upstream's ``check_contributor_emails.py`` counts the authors in
``merge-base origin/main HEAD..HEAD``. The fork develops on its integration branch and never
moves its ``main`` mirror, so on the fork that range also holds every upstream commit since the
mirror was last synced, and the check fails on authors the change never touched. A step inserted
before the check points ``origin/main`` at the PR's base branch, so the range is the change's own
commits. A run with no PR base (a dispatch, a stable-release call) tests ``inputs.commit``, which
need not be the triggering ref's tip, so it points ``origin/main`` at HEAD: no new commits, as for
upstream's push to main. The upstream script is left unedited.
"""

from __future__ import annotations

import re

STEP_NAME = "Measure contributors against the branch this change targets (fork)"
_CHECK = re.compile(r"^(?P<dash>\s*)- name:\s*Check for unmapped contributor emails\s*$")
_IF = re.compile(r"^\s*if:\s*(?P<cond>.+?)\s*$")

_RUN = """\
if [ -z "$BASE_REF" ]; then
  git update-ref refs/remotes/origin/main HEAD
  echo "no PR base: origin/main -> HEAD, no new commits to attribute"
  exit 0
fi
git fetch --no-tags --quiet origin "+refs/heads/$BASE_REF:refs/remotes/origin/$BASE_REF"
git update-ref refs/remotes/origin/main "refs/remotes/origin/$BASE_REF"
echo "origin/main -> origin/$BASE_REF ($(git rev-parse --short origin/main))\""""


def _step(dash: str, cond: str | None) -> list[str]:
    key = dash + "  "
    lines = [f"{dash}- name: {STEP_NAME}"]
    if cond:
        lines.append(f"{key}if: {cond}")
    lines += [f"{key}env:", f"{key}  BASE_REF: ${{{{ github.base_ref }}}}", f"{key}run: |"]
    lines += [f"{key}  {ln}" for ln in _RUN.splitlines()]
    return [*lines, ""]


def retarget_mainline(text: str) -> str:
    """Insert the retarget step before the contributor check; a no-op when it is there."""
    if STEP_NAME in text:
        return text
    lines = text.splitlines()
    found = next(((k, m) for k, ln in enumerate(lines) if (m := _CHECK.match(ln))), None)
    if found is None:
        return text
    at, dash = found[0], found[1]["dash"]
    cond = None
    for ln in lines[at + 1:]:
        if ln.strip() and len(ln) - len(ln.lstrip()) <= len(dash):
            break
        if m := _IF.match(ln):
            cond = m["cond"]
            break
    out = [*lines[:at], *_step(dash, cond), *lines[at:]]
    eol = "\r\n" if "\r\n" in text else "\n"
    return eol.join(out) + (eol if text.endswith(("\n", "\r")) else "")
