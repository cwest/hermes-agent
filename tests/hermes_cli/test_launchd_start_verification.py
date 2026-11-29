"""`hermes gateway start` on launchd reports success only once launchd runs the job.

`launchctl kickstart` (without ``-k``) exits 0 for a job launchd is still tearing down after a bootout
(``launchctl print``: ``state = SIGTERMed`` with the OLD pid) and does nothing; when the teardown
finishes the job is gone, so a start that trusted the exit code printed "✓ Service started" with no
gateway running. These tests drive ``launchd_start()`` against a stateful stand-in for launchctl.
"""
import subprocess
from types import SimpleNamespace

import pytest

import hermes_cli.gateway as gateway_cli
from hermes_cli import gateway_launchd, gateway_service_owner

LABEL = "ai.hermes.gateway"
DOMAIN = "gui/501"
TARGET = f"{DOMAIN}/{LABEL}"


class FakeLaunchd:
    """One launchd job. ``state`` None = not loaded; otherwise launchctl print's ``state`` value."""

    def __init__(self, *, state=None, pid=None, kickstart_starts=True, teardown_polls=0):
        self.state, self.pid = state, pid
        self.kickstart_starts = kickstart_starts
        self.teardown_polls = teardown_polls  # prints while SIGTERMed before the job unloads
        self.calls = []
        self._next_pid = 5000

    def _spawn(self):
        self._next_pid += 1
        self.state, self.pid = "running", self._next_pid

    def run(self, cmd, *args, check=False, **kwargs):
        if cmd[0] != "launchctl":
            raise AssertionError(f"unexpected command {cmd}")
        verb = cmd[1]
        self.calls.append(verb)
        if len(self.calls) > 500:
            raise AssertionError(f"launchctl called {len(self.calls)} times without settling: {self.calls[-6:]}")
        rc, stdout = getattr(self, f"_{verb}")(cmd)
        if check and rc:
            raise subprocess.CalledProcessError(rc, cmd, output=stdout, stderr="")
        return SimpleNamespace(returncode=rc, stdout=stdout, stderr="")

    def _print(self, cmd):
        assert cmd[2] == TARGET
        if self.state == "SIGTERMed":
            if self.teardown_polls <= 0:
                self.state, self.pid = None, None
            self.teardown_polls -= 1
        if self.state is None:
            return 113, ""
        lines = [f"{TARGET} = {{", f"\tstate = {self.state}"]
        if self.pid is not None:
            lines.append(f"\tpid = {self.pid}")
        lines += ["\tendpoints = {", "\t\tstate = active", "\t}", "}"]
        return 0, "\n".join(lines) + "\n"

    def _kickstart(self, cmd):
        if self.state is None:
            return 113, ""
        if self.state == "not running" and self.kickstart_starts:
            self._spawn()
        return 0, ""

    def _bootstrap(self, cmd):
        if self.state is not None:
            return 5, ""
        self._spawn()  # RunAtLoad
        return 0, ""

    def _bootout(self, cmd):
        self.state, self.pid = None, None
        return 0, ""

    def _list(self, cmd):
        if self.state is None:
            return 113, ""
        pid_line = f'\t"PID" = {self.pid};\n' if self.pid is not None else ""
        return 0, f'{{\n\t"Label" = "{LABEL}";\n{pid_line}}};\n'


@pytest.fixture
def launchd(tmp_path, monkeypatch):
    plist = tmp_path / f"{LABEL}.plist"
    plist.write_text("<plist/>", encoding="utf-8")
    monkeypatch.setattr(gateway_service_owner, "refuse_foreign_launchd_plist", lambda verb: None)
    monkeypatch.setattr(gateway_cli, "get_launchd_plist_path", lambda: plist)
    monkeypatch.setattr(gateway_cli, "get_launchd_label", lambda: LABEL)
    monkeypatch.setattr(gateway_cli, "_launchd_domain", lambda: DOMAIN)
    monkeypatch.setattr(gateway_launchd, "_launchd_domain", lambda: DOMAIN)
    monkeypatch.setattr(gateway_cli, "refresh_launchd_plist_if_needed", lambda: False)
    monkeypatch.setattr(gateway_cli, "_clear_launchd_unsupported_marker", lambda: None)

    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(gateway_launchd.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(gateway_launchd.time, "sleep", lambda s: setattr(clock, "now", clock.now + s))

    def install(fake):
        monkeypatch.setattr(subprocess, "run", fake.run)
        return fake

    return install


def test_idle_job_started_by_kickstart_reports_success(launchd, capsys):
    fake = launchd(FakeLaunchd(state="not running"))

    gateway_cli.launchd_start()

    assert "✓ Service started" in capsys.readouterr().out
    assert fake.state == "running"
    assert "bootstrap" not in fake.calls


def test_kickstart_exit_zero_without_a_running_pid_fails_loudly(launchd, capsys):
    """kickstart returns 0 but launchd never runs the job: no ✓ line, nonzero exit."""
    launchd(FakeLaunchd(state="not running", kickstart_starts=False))

    with pytest.raises(SystemExit) as excinfo:
        gateway_cli.launchd_start()

    out = capsys.readouterr().out
    assert excinfo.value.code not in (0, None)
    assert "✓ Service started" not in out
    assert "not running" in out


def test_job_unloaded_by_an_in_flight_bootout_is_bootstrapped_then_reported(launchd, capsys):
    """The 2026-11-29 race: a bootout is still tearing the job down (SIGTERMed, old pid), kickstart is a
    no-op that exits 0, then the job unloads. Start must bootstrap it and succeed once a NEW pid runs."""
    fake = launchd(FakeLaunchd(state="SIGTERMed", pid=4242, teardown_polls=6))

    gateway_cli.launchd_start()

    out = capsys.readouterr().out
    assert "✓ Service started" in out
    # Exactly one bootstrap, after the teardown: bootstrapping over the dying registration is EIO.
    assert fake.calls.count("bootstrap") == 1
    assert fake.state == "running" and fake.pid not in (None, 4242)


def test_teardown_that_never_finishes_fails_instead_of_hanging(launchd, capsys):
    launchd(FakeLaunchd(state="SIGTERMed", pid=4242, teardown_polls=10**6))

    with pytest.raises(SystemExit) as excinfo:
        gateway_cli.launchd_start()

    assert excinfo.value.code not in (0, None)
    assert "✓ Service started" not in capsys.readouterr().out


def test_a_domain_launchctl_print_rejects_is_verified_through_launchctl_list(launchd, capsys):
    """macOS-26 per-user domains can fail ``launchctl print`` while ``launchctl list`` still reports
    the pid: a running job there must not be read as "not loaded" and bootstrapped over (EIO)."""
    fake = launchd(FakeLaunchd(state="not running"))
    fake._print = lambda cmd: (125, "")

    gateway_cli.launchd_start()

    assert "✓ Service started" in capsys.readouterr().out
    assert "bootstrap" not in fake.calls


def _reject_print_and_kickstart(fake):
    """``print`` and ``kickstart`` exit 125 while ``list`` still sees the label idle (no PID): the job is
    registered in some domain, but not one this domain-targeted launchctl can manage."""
    fake._print = lambda cmd: (125, "")
    real_kickstart = fake._kickstart
    fake._kickstart = lambda cmd: real_kickstart(cmd) if "bootstrap" in fake.calls else (125, "")


def test_kickstart_rejected_for_a_label_list_sees_idle_bootstraps_instead_of_spinning(launchd, capsys):
    fake = launchd(FakeLaunchd(state="not running"))
    _reject_print_and_kickstart(fake)

    gateway_cli.launchd_start()

    assert "✓ Service started" in capsys.readouterr().out
    assert fake.calls.count("kickstart") <= 2
    assert "bootstrap" in fake.calls and fake.pid is not None


def test_kickstart_and_bootstrap_rejected_degrade_to_the_detached_gateway(launchd, monkeypatch, capsys):
    """A domain that rejects print, kickstart AND bootstrap (macOS 26+) reaches the detached fallback."""
    fake = launchd(FakeLaunchd(state="not running"))
    fake._print = fake._kickstart = fake._bootstrap = lambda cmd: (125, "")
    spawned = []
    monkeypatch.setattr(gateway_cli, "_write_launchd_unsupported_marker", lambda: None)
    monkeypatch.setattr(gateway_cli, "_spawn_detached_gateway", lambda: spawned.append(True) or True)

    gateway_cli.launchd_start()

    out = capsys.readouterr().out
    assert spawned == [True]
    assert "Started gateway as a background process" in out
    assert "✓ Service started" not in out


@pytest.fixture
def missing_plist(launchd, monkeypatch):
    gateway_cli.get_launchd_plist_path().unlink()
    monkeypatch.setattr(gateway_cli, "generate_launchd_plist", lambda: "<plist>new</plist>")
    monkeypatch.setattr(gateway_cli, "_prepare_service_launcher", lambda: None)
    monkeypatch.setattr(gateway_service_owner, "refuse_temp_home_service_write", lambda *a: False)
    return launchd


def test_regenerated_plist_start_reports_success_once_running(missing_plist, capsys):
    fake = missing_plist(FakeLaunchd(state=None))

    gateway_cli.launchd_start()

    assert "✓ Service started" in capsys.readouterr().out
    assert fake.state == "running"


def test_regenerated_plist_whose_job_never_runs_fails(missing_plist, capsys):
    """bootstrap + kickstart both exit 0 but launchd never gives the job a pid."""
    fake = missing_plist(FakeLaunchd(state=None, kickstart_starts=False))
    fake._bootstrap = lambda cmd: (setattr(fake, "state", "not running"), (0, ""))[1]

    with pytest.raises(SystemExit) as excinfo:
        gateway_cli.launchd_start()

    assert excinfo.value.code not in (0, None)
    assert "✓ Service started" not in capsys.readouterr().out
