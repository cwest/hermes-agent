"""Behavior of the orphaned terminal-wrapper sweep.

A foreground terminal command runs inside a ``bash -c <wrapper script>`` that Hermes awaits.
When the Hermes process dies without killing it (or could not, as under a sandbox that denies
signals), the wrapper is reparented to init and nothing ever waits on or reaps it. The sweep
finds such wrappers by their script signature and kills (or reports) their whole tree.
"""

import os
import shlex
import signal
import subprocess
import sys
import time

import pytest

from tests.waiting import wait_until
from terminal_backends.environment_session_env import _cwd_marker, _wrap_command_script
from tools.terminal_orphan_sweep import (
    find_orphaned_wrappers,
    is_terminal_wrapper_cmdline,
    sweep_orphaned_terminal_wrappers,
)

pytestmark = [pytest.mark.platforms("posix"), pytest.mark.live_system_guard_bypass]


def _wrapper_script(command: str, tmp_path) -> str:
    return _wrap_command_script(
        command, quoted_cwd=shlex.quote(str(tmp_path)), quoted_snap=shlex.quote(str(tmp_path / "snap")),
        snap_tmp_template=shlex.quote(str(tmp_path / "snap.tmp.XXXXXXXXXX")), passthrough_names=(),
        snapshot_ready=False, cwd_marker=_cwd_marker("sweeptest"))


def test_signature_matches_the_wrapper_and_nothing_else(tmp_path):
    script = _wrapper_script("sleep 1", tmp_path)

    assert is_terminal_wrapper_cmdline(["/bin/bash", "-c", script])
    # A wrapper started before the split-marker spelling (f5c928b549) is still recognised.
    legacy = script.replace("__HERMES''_CWD_", "__HERMES_CWD_")
    assert legacy != script and is_terminal_wrapper_cmdline(["/bin/bash", "-c", legacy])
    assert not is_terminal_wrapper_cmdline(["/bin/bash", "-c", "sleep 1"])
    assert not is_terminal_wrapper_cmdline(["/bin/bash", "-lic", "set +m; sleep 1"])
    assert not is_terminal_wrapper_cmdline(["python3", "-c", script])
    assert not is_terminal_wrapper_cmdline([])


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    import psutil
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@pytest.fixture
def planted_orphan(tmp_path):
    """A wrapper whose spawner already exited, with a child of its own, as the incident left."""
    pid_file = tmp_path / "orphan.pids"
    child = f"{shlex.quote(sys.executable)} -c 'import time; time.sleep(600)' & echo $$ $! > {shlex.quote(str(pid_file))}; wait"
    script = _wrapper_script(child, tmp_path)
    launcher = (
        "import subprocess, sys; "
        "subprocess.Popen(['/bin/bash', '-c', sys.argv[1]], start_new_session=True, "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
    )
    subprocess.run([sys.executable, "-c", launcher, script], check=True, timeout=30)
    text = wait_until(lambda: pid_file.exists() and pid_file.read_text().strip(), timeout=15.0,
                      what="planted orphan to start")
    wrapper, grandchild = (int(x) for x in text.split())
    import psutil
    wait_until(lambda: psutil.Process(wrapper).ppid() != os.getpid(), timeout=5.0)
    yield wrapper, grandchild
    for pid in (grandchild, wrapper):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def test_report_mode_finds_the_orphan_and_leaves_it_running(planted_orphan):
    wrapper, grandchild = planted_orphan

    found = sweep_orphaned_terminal_wrappers(mode="report", min_age=0.0, tracked_pids=set())

    hit = [o for o in found if o.wrapper_pid == wrapper]
    assert hit, found
    assert grandchild in hit[0].member_pids
    assert hit[0].killed is False
    assert _alive(wrapper) and _alive(grandchild)


def test_kill_mode_reaps_the_whole_orphaned_tree(planted_orphan):
    wrapper, grandchild = planted_orphan

    found = sweep_orphaned_terminal_wrappers(mode="kill", min_age=0.0, tracked_pids=set())

    assert any(o.wrapper_pid == wrapper and o.killed for o in found), found
    wait_until(lambda: not _alive(grandchild) and not _alive(wrapper), timeout=10.0,
               what="orphaned tree to die")


def test_a_tracked_process_is_never_an_orphan(planted_orphan):
    """A recovered background job (re-adopted from a checkpoint after a restart) also sits at
    ppid 1 with the wrapper signature, and is owned: it must be left alone."""
    wrapper, grandchild = planted_orphan

    assert not [o for o in find_orphaned_wrappers(min_age=0.0, tracked_pids={wrapper})
                if o.wrapper_pid == wrapper]
    sweep_orphaned_terminal_wrappers(mode="kill", min_age=0.0, tracked_pids={wrapper})
    assert _alive(wrapper) and _alive(grandchild)


def test_a_young_orphan_waits_for_the_minimum_age(planted_orphan):
    wrapper, _ = planted_orphan

    assert not [o for o in find_orphaned_wrappers(min_age=3600.0, tracked_pids=set())
                if o.wrapper_pid == wrapper]


def test_a_wrapper_with_a_live_spawner_is_not_an_orphan(tmp_path):
    script = _wrapper_script("sleep 600", tmp_path)
    proc = subprocess.Popen(["/bin/bash", "-c", script], start_new_session=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert not [o for o in find_orphaned_wrappers(min_age=0.0, tracked_pids=set())
                    if o.wrapper_pid == proc.pid]
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


def test_tracked_pids_include_every_profile_checkpoint(tmp_path, monkeypatch):
    import json

    from tools.terminal_orphan_sweep import tracked_job_pids

    root = tmp_path / "root"
    (root / "profiles" / "worker").mkdir(parents=True)
    (root / "processes.json").write_text(json.dumps([{"session_id": "a", "pid": 1111}]))
    (root / "profiles" / "worker" / "processes.json").write_text(json.dumps([{"session_id": "b", "pid": 2222}]))
    monkeypatch.setattr("tools.terminal_orphan_sweep._hermes_root", lambda: root)

    assert {1111, 2222} <= tracked_job_pids()


@pytest.mark.parametrize("configured, expected", [
    (None, "kill"), ("report", "report"), ("off", "off"), ("KILL", "kill"), ("bogus", "kill")])
def test_configured_mode_reads_terminal_orphan_sweep(tmp_path, monkeypatch, configured, expected):
    from tools.terminal_orphan_sweep import configured_mode

    home = tmp_path / "home"
    home.mkdir()
    cfg = f"terminal:\n  orphan_sweep: {configured}\n" if configured is not None else "{}\n"
    (home / "config.yaml").write_text(cfg)
    monkeypatch.setenv("HERMES_HOME", str(home))

    assert configured_mode() == expected


def test_report_mode_from_config_spares_the_orphan(planted_orphan, tmp_path, monkeypatch):
    from tools import terminal_orphan_sweep as sweep_mod

    wrapper, grandchild = planted_orphan
    home = tmp_path / "cfg-home"
    home.mkdir()
    (home / "config.yaml").write_text("terminal:\n  orphan_sweep: report\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(sweep_mod, "DEFAULT_MIN_AGE_SECONDS", 0.0)
    monkeypatch.setattr(sweep_mod, "tracked_job_pids", lambda: set())

    found = sweep_mod.run_configured_sweep()

    assert any(o.wrapper_pid == wrapper and not o.killed for o in found), found
    assert _alive(wrapper) and _alive(grandchild)
