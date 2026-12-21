"""Which macOS LaunchAgent, if any, runs from a path.

A linked worktree can be a LaunchAgent's code or working directory (a preview server pointed at
a lane before its PR merges). launchd re-reads those paths on every restart, so removing the tree
leaves the agent unable to start even though git sees nothing unsaved. Automatic worktree removers
ask :func:`launchagent_holding` first and keep the tree when it names a label.
"""

from __future__ import annotations

import os
import plistlib
import unicodedata
from pathlib import Path
from typing import Iterator, Optional
from xml.parsers.expat import ExpatError

from hermes_constants import get_real_home
from hermes_platform.host.facts import os_family


def _lexical(value: str) -> Path:
    # NFC: macOS hands back decomposed names. Lexical only: a plist string is never stat'd.
    return Path(unicodedata.normalize("NFC", os.path.normpath(os.path.expanduser(value))))


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        yield from (v for v in value if isinstance(v, str))
    elif isinstance(value, dict):
        yield from (v for v in value.values() if isinstance(v, str))


def _path_candidates(plist: dict) -> Iterator[str]:
    for key in ("Program", "ProgramArguments", "WorkingDirectory", "EnvironmentVariables", "WatchPaths"):
        for text in _strings(plist.get(key)):
            # "--config=/path" carries its path after the "="; PATH-style values hold several.
            for part in (text, text.partition("=")[2]):
                yield from (p for p in part.split(os.pathsep) if p.startswith(("/", "~")))


def default_launchagents_dir() -> Optional[Path]:
    """The OS account's ``~/Library/LaunchAgents`` on macOS (never a profile HOME), else None."""
    if os_family() != "darwin":
        return None
    return Path(get_real_home()) / "Library" / "LaunchAgents"


def launchagent_holding(path: Path | str, agents_dir: Optional[Path] = None) -> Optional[str]:
    """Label of the first LaunchAgent whose program, arguments, working directory, environment
    values or watch paths sit at or under *path*; None when none does.

    *agents_dir* defaults to :func:`default_launchagents_dir`; a missing directory, or any host
    other than macOS, answers None. A plist that cannot be read or parsed is skipped.
    """
    agents_dir = agents_dir if agents_dir is not None else default_launchagents_dir()
    if agents_dir is None or not agents_dir.is_dir():
        return None
    # The tree as given and as resolved (/var -> /private/var, a symlinked repo): a plist may name either.
    roots = {_lexical(str(path)), _lexical(os.path.realpath(os.path.expanduser(str(path))))}
    for plist_path in sorted(agents_dir.glob("*.plist")):
        try:
            plist = plistlib.loads(plist_path.read_bytes())
        except (OSError, ValueError, ExpatError):  # unreadable; InvalidFileException is a ValueError
            continue
        if not isinstance(plist, dict):
            continue
        if any(_lexical(c).is_relative_to(r) for c in _path_candidates(plist) for r in roots):
            label = plist.get("Label")
            return label if isinstance(label, str) and label else plist_path.stem
    return None
