"""The plan's "would a sign-in provider register?" answer agrees with real plugin discovery in the same home: the
bundled providers' own ``register`` decides, so a provider whose settings change cannot drift from the plan."""

from __future__ import annotations

import pytest

from hermes_cli import gateway_migrate_backends_plan as plan_mod
from tests.hermes_cli.test_gateway_migrate_backends_apply import FakeHost

_HASH = "scrypt$16384$8$1$c2FsdA==$aGFzaA=="

_CASES = {
    "nothing": ("", {}),
    "basic in config": (f"dashboard:\n  basic_auth:\n    username: admin\n    password_hash: '{_HASH}'\n", {}),
    "basic without a password": ("dashboard:\n  basic_auth:\n    username: admin\n", {}),
    "basic disabled": (f"dashboard:\n  basic_auth:\n    username: admin\n    password_hash: '{_HASH}'\n"
                       "plugins:\n  disabled:\n    - basic\n", {}),
    "basic in the environment": ("", {"HERMES_DASHBOARD_BASIC_AUTH_USERNAME": "admin",
                                      "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": "pw-contract-1"}),
    "nous": ("dashboard:\n  oauth:\n    client_id: 'agent:abc123'\n", {}),
    "nous with a malformed client": ("dashboard:\n  oauth:\n    client_id: 'abc123'\n", {}),
    "self-hosted": ("dashboard:\n  oauth:\n    self_hosted:\n      issuer: https://id.example\n"
                    "      client_id: hermes\n", {}),
    "session token": ("", {"HERMES_DASHBOARD_SESSION_TOKEN": "tok-contract-2"}),
    "session token opted out": ("dashboard:\n  session_token_auth:\n    enabled: false\n",
                                {"HERMES_DASHBOARD_SESSION_TOKEN": "tok-contract-2"}),
}


@pytest.mark.parametrize("case", list(_CASES))
def test_the_plan_predicts_what_discovery_registers(home, monkeypatch, case):
    from hermes_cli.dashboard_auth import list_providers
    from hermes_cli.dashboard_auth.registry import clear_providers
    from hermes_cli.plugins import discover_plugins

    config, env = _CASES[case]
    (home / "config.yaml").write_text("model:\n  default: fake-model\n" + config, encoding="utf-8")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    host = FakeHost(home)
    plan = plan_mod.BackendPlan(home=str(home))
    predicted = plan_mod._sign_in_configured(plan, host, host.effective_config())

    clear_providers()
    try:
        discover_plugins(force=True)
        registered = [p.name for p in list_providers()]
    finally:
        clear_providers()

    assert predicted == bool(registered), registered
