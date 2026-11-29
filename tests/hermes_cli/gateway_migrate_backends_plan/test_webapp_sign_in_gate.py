"""The Webapp the move turns on runs the dashboard's auth gate: a non-loopback ``webapp.public_url`` (or a
non-loopback bind) engages it even on a loopback listener, and with no sign-in provider the gateway refuses to
serve the Webapp. The plan says so before anything changes, and the post-move check stops waiting as soon as
the gateway reports the Webapp unavailable."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from hermes_cli import gateway_migrate_backends_apply as engine
from hermes_cli.gateway_migrate_backends_host import SystemHost
from tests.hermes_cli.test_gateway_migrate_backends_apply import (
    FakeHost,
    _args,
    _config_files,
    _nothing_applied,
    _plan,
)

_NO_SIGN_IN_ENV = {"PATH": "/usr/bin"}
_HASH = "scrypt$16384$8$1$c2FsdA==$aGFzaA=="


def _home_config(home, body: str) -> None:
    (home / "config.yaml").write_text("model:\n  default: fake-model\n" + body, encoding="utf-8")


def _unauthenticated_loopback_backend(home, monkeypatch, env=None) -> FakeHost:
    """A loopback ``hermes dashboard`` with no sign-in, launched with *env* (no sign-in keys by default)."""
    host = FakeHost(home, host="127.0.0.1")
    monkeypatch.setattr(host, "process_env", lambda pid: dict(_NO_SIGN_IN_ENV if env is None else env))
    real = host.http_status

    def no_sign_in(dial, port):
        status = real(dial, port)
        return {"ok": True, "auth_required": False} if status and host.old["active"] else status

    monkeypatch.setattr(host, "http_status", no_sign_in)
    return host


def _gate_blockers(out) -> list[str]:
    return [b for b in out["plan"]["blockers"] if "no sign-in provider" in b]


def test_a_public_url_without_a_provider_blocks_and_apply_changes_nothing(home, capsys, monkeypatch):
    _home_config(home, "webapp:\n  public_url: https://example.test\n")
    host = _unauthenticated_loopback_backend(home, monkeypatch)

    code, out = _plan(host, capsys)

    assert code == engine.EXIT_BLOCKED
    [blocker] = _gate_blockers(out)
    assert "webapp.public_url" in blocker and "https://example.test" in blocker
    assert "dashboard password" in blocker and blocker.endswith("Nothing changed.")

    before = _config_files(home)
    assert engine.cmd_apply(host, _args()) == engine.EXIT_BLOCKED
    _nothing_applied(host, home, before)
    assert host.old == {"enabled": True, "active": True}


@pytest.mark.parametrize("url", ["http://127.0.0.1:9119", "http://localhost:9119", "http://[::1]:9119"])
def test_a_loopback_public_url_needs_no_provider(home, capsys, monkeypatch, url):
    _home_config(home, f"webapp:\n  public_url: {url}\n")

    code, out = _plan(_unauthenticated_loopback_backend(home, monkeypatch), capsys)

    assert code == engine.EXIT_OK, out["plan"]["blockers"]
    assert _gate_blockers(out) == []


@pytest.mark.parametrize("dashboard", [
    f"dashboard:\n  basic_auth:\n    username: admin\n    password_hash: '{_HASH}'\n",
    "dashboard:\n  oauth:\n    client_id: 'agent:abc123'\n",
    "dashboard:\n  oauth:\n    self_hosted:\n      issuer: https://id.example\n      client_id: hermes\n",
])
def test_a_configured_provider_clears_the_public_url_gate(home, capsys, monkeypatch, dashboard):
    _home_config(home, "webapp:\n  public_url: https://example.test\n" + dashboard)

    code, out = _plan(_unauthenticated_loopback_backend(home, monkeypatch), capsys)

    assert code == engine.EXIT_OK, out["plan"]["blockers"]


def test_sign_in_keys_the_move_copies_from_the_launcher_count(home, capsys, monkeypatch):
    _home_config(home, "webapp:\n  public_url: https://example.test\n")
    env = {**_NO_SIGN_IN_ENV, "HERMES_DASHBOARD_BASIC_AUTH_USERNAME": "admin",
           "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": "pw-never-printed-31"}

    code, out = _plan(_unauthenticated_loopback_backend(home, monkeypatch, env), capsys)

    assert code == engine.EXIT_OK, out["plan"]["blockers"]


def test_a_configured_provider_whose_plugin_is_disabled_does_not_count(home, capsys, monkeypatch):
    _home_config(home, "webapp:\n  public_url: https://example.test\n"
                       f"dashboard:\n  basic_auth:\n    username: admin\n    password_hash: '{_HASH}'\n"
                       "plugins:\n  disabled:\n    - basic\n")

    code, out = _plan(_unauthenticated_loopback_backend(home, monkeypatch), capsys)

    assert code == engine.EXIT_BLOCKED and _gate_blockers(out)


def test_a_non_loopback_bind_without_a_provider_blocks(home, capsys, monkeypatch):
    """The old backend on a wildcard bind reported no sign-in providers it could list."""
    host = _unauthenticated_loopback_backend(home, monkeypatch)
    host.bind = "0.0.0.0"
    host.argv = [a if a != "127.0.0.1" else "0.0.0.0" for a in host.argv]

    code, out = _plan(host, capsys)

    assert code == engine.EXIT_BLOCKED
    [blocker] = _gate_blockers(out)
    assert "0.0.0.0" in blocker and "dashboard password" in blocker


def test_a_non_loopback_bind_with_a_public_url_offers_only_a_fix_that_clears_it(home, capsys, monkeypatch):
    """A loopback webapp.public_url cannot clear a gate the wildcard bind engages, so the plan never offers it."""
    _home_config(home, "webapp:\n  public_url: https://example.test\n")
    host = _unauthenticated_loopback_backend(home, monkeypatch)
    host.bind = "0.0.0.0"
    host.argv = [a if a != "127.0.0.1" else "0.0.0.0" for a in host.argv]

    code, out = _plan(host, capsys)

    assert code == engine.EXIT_BLOCKED
    [blocker] = _gate_blockers(out)
    assert "0.0.0.0" in blocker and "dashboard password" in blocker
    assert "loopback address (`" not in blocker and "config set webapp.public_url" not in blocker


def test_providers_the_old_backend_listed_count(home, capsys, monkeypatch):
    """A gated old backend that listed its providers proved one registers in this home (a plugin of its own
    included), so the gateway's gate finds it too."""
    _home_config(home, "webapp:\n  public_url: https://example.test\n")
    host = FakeHost(home, host="127.0.0.1")
    monkeypatch.setattr(host, "process_env", lambda pid: dict(_NO_SIGN_IN_ENV))

    code, out = _plan(host, capsys)  # FakeHost's old backend: auth_required, providers ["basic"]

    assert code == engine.EXIT_OK, out["plan"]["blockers"]


def test_verify_stops_at_once_when_the_gateway_reports_the_webapp_unavailable(home, capsys, monkeypatch):
    host = FakeHost(home)
    host.gateway_lies = True  # /api/status never answers 200
    monkeypatch.setattr(engine, "VERIFY_SECONDS", 300.0)
    slept: list[float] = []

    class StillWaiting(Exception):
        """The verify kept polling a gateway that had already said the Webapp will not come up."""

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) > 20:
            raise StillWaiting

    monkeypatch.setattr(host, "sleep", sleep)
    host.webapp_unavailable = (
        "Refusing to bind dashboard to 127.0.0.1 — webapp.public_url is set to https://example.test, but no "
        "auth providers are registered.\n\nConfigure an auth provider before exposing the dashboard:")

    code = engine.cmd_apply(host, _args())

    out = capsys.readouterr().out
    assert code != engine.EXIT_OK
    assert "Webapp unavailable" in out and "no auth providers are registered" in out
    assert "Configure an auth provider" not in out  # the reason's first paragraph only
    assert host.old["active"]  # rolled back


@pytest.mark.platforms("posix")  # unix socket transport
def test_the_host_reads_the_gateways_own_webapp_status_over_its_control_socket(home):
    """The real read: the gateway's own ``webapp-status`` verb on a real control socket of this home."""
    from gateway.control_socket import GatewayControlServer
    from gateway.webapp_listener import register_control_verbs

    async def scenario():
        async def read():
            return await asyncio.get_running_loop().run_in_executor(None, SystemHost(home).webapp_unavailable_reason)

        server = GatewayControlServer(home)
        runner = SimpleNamespace(session_control_server=server, session_api=None)
        register_control_verbs(runner, home, links_checked=False)
        assert await server.start()
        try:
            starting = await read()
            runner.webapp_status = {"state": "unavailable", "url": None,
                                    "reason": "Refusing to bind dashboard to 127.0.0.1 — no providers"}
            refused = await read()
            runner.webapp_status = {"state": "serving", "url": "http://127.0.0.1:9119", "reason": None}
            serving = await read()
        finally:
            await server.stop()
        return starting, refused, serving, await read()

    starting, refused, serving, gone = asyncio.run(scenario())

    assert starting is None and serving is None and gone is None
    assert refused == "Refusing to bind dashboard to 127.0.0.1 — no providers"
