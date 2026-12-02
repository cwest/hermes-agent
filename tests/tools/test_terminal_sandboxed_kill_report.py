"""The incident, reproduced: Hermes inside ``sandbox-exec`` with ``(deny signal (target others))``.

A round-2 eval replay ran the agent under that profile. Its foreground command's group could
not be signalled (``killpg``/``kill`` answer EPERM for a process in another session), so the
timeout kill failed silently, the tool reported a plain timeout, and the command's tree ran on
launchd for three days. The kill still cannot succeed in that sandbox, but the result must say
the command is still running, whichever timeout path (the wait loop or the execute backstop)
returns it.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests.waiting import wait_until

pytestmark = [pytest.mark.platforms("macos"), pytest.mark.live_system_guard_bypass]

_REPO = Path(__file__).resolve().parents[2]

_CHILD = textwrap.dedent("""
    import json, os, sys
    sys.path.insert(0, sys.argv[1])
    from terminal_backends.local import LocalEnvironment
    env = LocalEnvironment(cwd=sys.argv[2], timeout=30)
    cmd = (f"{sys.executable} -c 'import subprocess, sys, time; "
           f"p = subprocess.Popen([\\"sleep\\", \\"900\\"]); open(sys.argv[1], \\"w\\").write(str(p.pid)); "
           f"time.sleep(900)' {sys.argv[3]}")
    result = env.execute(cmd, timeout=3)
    print(json.dumps({k: result.get(k) for k in ("returncode", "kill_incomplete")}), flush=True)
    os._exit(0)
""")


def _sandbox_applies() -> bool:
    """False inside another sandbox: macOS refuses a nested ``sandbox_apply`` (exit 71)."""
    exe = shutil.which("sandbox-exec")
    if not exe:
        return False
    probe = subprocess.run([exe, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=30, check=False)
    return probe.returncode == 0


def test_sandboxed_timeout_reports_the_tree_it_could_not_kill(tmp_path):
    if not _sandbox_applies():
        pytest.skip("needs macOS sandbox-exec outside another sandbox")
    profile = tmp_path / "deny-signal.sb"
    profile.write_text("(version 1)\n(allow default)\n(deny signal (target others))\n")
    child = tmp_path / "child.py"
    child.write_text(_CHILD)
    pid_file = tmp_path / "grandchild.pid"
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HERMES_HOME": str(home), "PYTHONPATH": str(_REPO)}
    grandchild = None
    try:
        done = subprocess.run(
            ["sandbox-exec", "-f", str(profile), sys.executable, str(child), str(_REPO), str(tmp_path),
             str(pid_file)],
            env=env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL, check=False)
        grandchild = int(wait_until(lambda: pid_file.exists() and pid_file.read_text().strip(), timeout=10.0))
        lines = [ln for ln in done.stdout.splitlines() if ln.startswith("{")]
        assert lines, done.stdout + done.stderr
        result = json.loads(lines[-1])

        assert result["returncode"] == 124, result
        assert result["kill_incomplete"] and str(grandchild) in result["kill_incomplete"], result
    finally:
        _reap_tree_of(grandchild)


def _reap_tree_of(grandchild):
    """Outside the sandbox nothing stops the kill: take down the whole leftover group."""
    if grandchild is None:
        return
    try:
        os.killpg(os.getpgid(grandchild), signal.SIGKILL)
    except OSError:
        pass
