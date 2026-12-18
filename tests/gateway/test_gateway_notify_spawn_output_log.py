"""A gateway's notify_on_complete background process reports its real exit after a restart.

A gateway re-adopts its jobs from the checkpoint after a restart. In pipe mode the child's
stdout and exit status die with the old gateway, so the next one could only say "it ended,
cause unknown". A notify_on_complete spawn on a host whose jobs outlive it writes to the
profile's output log and records its exit, the contract worker spawns already use, so the
adopting gateway's log reader collects the real exit code and output.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMMAND = 'sleep 2; echo FIRST_$((40+2)); sleep 1; echo SECOND_$((6*7)); (exit 7)'


def _run(script: str, env: dict) -> list:
    out = subprocess.run([sys.executable, '-c', textwrap.dedent(script)], env=env, cwd=ROOT, capture_output=True,
                         text=True, encoding='utf-8', timeout=60, check=False)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.mark.platforms("posix")
def test_restart_recovered_notify_process_reports_its_real_exit(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ('HERMES_HOME', 'PYTHONPATH')}
    env.update(HERMES_HOME=str(home), PYTHONPATH=str(ROOT))
    # The old gateway (its jobs outlive it) starts the process, then dies without reaping it.
    session_id, output_log = _run(f'''
        import json, os
        from terminal_backends.process_registry import process_registry
        process_registry._jobs_outlive_host = True
        session = process_registry.spawn_local({COMMAND!r}, cwd={str(tmp_path)!r}, log_output=True)
        print(json.dumps([session.id, session.output_log]), flush=True)
        os._exit(0)
    ''', env)
    assert output_log, 'a notify_on_complete gateway spawn must be log-backed'
    result = _run(f'''
        import json
        from terminal_backends.process_registry import ProcessRegistry
        registry = ProcessRegistry()
        assert registry.recover_from_checkpoint() == 1
        print(json.dumps(registry.wait({session_id!r}, timeout=30)))
    ''', env)
    assert result['status'] == 'exited', result
    # Exit status and output are the job's own (a host login-shell rc may prepend its noise).
    assert result['exit_code'] == 7 and result['output'].endswith('FIRST_42\nSECOND_42\n'), result


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("jobs_outlive_host, log_output, use_pty", [
    (False, True, False),   # an owning host (CLI): its jobs die with it, nothing to recover
    (True, False, False),   # no completion promised: a dev server's output stays off disk
    (True, True, True),     # PTY asked for: the PTY reader keeps the job
])
def test_other_spawns_keep_their_pipe_or_pty(tmp_path, monkeypatch, jobs_outlive_host, log_output, use_pty):
    from terminal_backends.process_registry import ProcessRegistry
    from tests.waiting import wait_until
    registry = ProcessRegistry()
    monkeypatch.setattr(registry, '_write_checkpoint', lambda *a, **k: None)
    registry._jobs_outlive_host = jobs_outlive_host
    session = registry.spawn_local('exit 0', cwd=str(tmp_path), log_output=log_output, use_pty=use_pty)
    wait_until(lambda: session.exited, timeout=15, what='the job to exit')
    assert session.output_log == ''


def test_background_spawn_asks_for_a_log_exactly_when_it_promises_a_completion(monkeypatch):
    from types import SimpleNamespace
    from tools import terminal_tool_background as bg
    calls = []
    registry = SimpleNamespace(spawn_local=lambda **kw: calls.append(kw) or SimpleNamespace())
    for notify in (True, False):
        bg._spawn(registry, env=SimpleNamespace(env={}), env_type='local', command='true', cwd='/', effective_task_id='t',
                  task_id='t', session_key='', effective_pty=False, notify_on_complete=notify)
    assert [c['log_output'] for c in calls] == [True, False]
