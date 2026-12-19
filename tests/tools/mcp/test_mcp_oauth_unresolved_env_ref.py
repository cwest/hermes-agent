"""An ``oauth.client_id`` / ``client_secret`` written as ``${VAR}`` whose variable this process cannot
resolve keeps its literal placeholder after rendering. Comparing that placeholder with the client on
disk reads as a client change, which discarded a valid sign-in. Connect must fail closed naming the
variable and leave the stored tokens and client record untouched; a resolved ref that names a
genuinely different client still discards the old tokens."""

from __future__ import annotations

import asyncio
import json

import pytest

from tests.tools.mcp.fixtures import reset_mcp_state
from tools.mcp.auth import HermesTokenStorage, prepare_oauth_config
from tools.mcp.auth.flows import _invalidate_tokens_on_client_change
from tools.mcp.transport import _interpolate_env_vars, _require_rendered_remote, _UnresolvedMcpEnvError

pytest.importorskip("mcp.client.auth.oauth2")

_URL = "https://mcp.example.com/mcp"
_OLD_ID = "816660638584-old.apps.googleusercontent.com"


@pytest.fixture(autouse=True)
def _clean_mcp(monkeypatch):
    for var in ("MCP_UNSET_CLIENT_ID", "MCP_UNSET_CLIENT_SECRET", "MCP_NEW_CLIENT_ID"):
        monkeypatch.delenv(var, raising=False)
    with reset_mcp_state():
        yield


def _signed_in(name: str) -> HermesTokenStorage:
    """A server signed in under the configured client ``_OLD_ID``: tokens, metadata and the client record."""
    storage = HermesTokenStorage(name)
    storage._tokens_path().parent.mkdir(parents=True, exist_ok=True)
    storage._tokens_path().write_text(json.dumps({"access_token": "at", "token_type": "Bearer", "refresh_token": "rt"}))
    storage._meta_path().write_text(json.dumps({"issuer": "https://accounts.example.com"}))
    storage._client_info_path().write_text(json.dumps({
        "client_id": _OLD_ID, "client_secret": "old-secret", "redirect_uris": ["http://127.0.0.1:8420/callback"],
        "hermes_configured": True}))
    return storage


def _snapshot(storage: HermesTokenStorage) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in (storage._tokens_path(), storage._meta_path(), storage._client_info_path())}


def _config(client_id: str, client_secret: str = "old-secret") -> dict:
    return {"url": _URL, "auth": "oauth",
            "oauth": {"client_id": client_id, "client_secret": client_secret, "redirect_port": 8420}}


@pytest.mark.parametrize(("field", "var"), [("client_id", "MCP_UNSET_CLIENT_ID"),
                                            ("client_secret", "MCP_UNSET_CLIENT_SECRET")])
def test_connect_fails_closed_on_an_unresolved_oauth_client_ref(hermes_home, field, var) -> None:
    from tools.mcp.manager import _connect_server

    storage = _signed_in("gmail")
    before = _snapshot(storage)
    config = _config(_OLD_ID)
    config["oauth"][field] = f"${{{var}}}"

    with pytest.raises(_UnresolvedMcpEnvError) as excinfo:
        asyncio.run(_connect_server("gmail", config))

    assert f"${{{var}}}" in str(excinfo.value)
    assert f"oauth.{field}" in str(excinfo.value)
    assert excinfo.value.failure_class == "missing_credentials"
    assert _snapshot(storage) == before


def test_require_rendered_remote_flags_an_unresolved_oauth_ref_only_for_oauth_servers() -> None:
    rendered = _interpolate_env_vars(_config("${MCP_UNSET_CLIENT_ID}"))
    with pytest.raises(_UnresolvedMcpEnvError, match=r"\$\{MCP_UNSET_CLIENT_ID\}"):
        _require_rendered_remote("gmail", rendered)
    # An oauth block on a server that does not sign in with OAuth is never read: not a reason to refuse.
    bearer = {**rendered, "auth": "header"}
    assert _require_rendered_remote("gmail", bearer) is bearer


def test_provider_build_refuses_an_unresolved_client_ref_without_touching_storage(hermes_home) -> None:
    """Every path that builds a provider (``hermes mcp login``, ``mcp add``) passes through the
    pre-registration step, not just connect: it must refuse before rewriting the client record."""
    from tools.mcp.auth.coordinator import build_provider_kwargs

    storage = _signed_in("gmail")
    before = _snapshot(storage)
    oauth = _interpolate_env_vars(_config("${MCP_UNSET_CLIENT_ID}"))["oauth"]
    cfg, storage = prepare_oauth_config("gmail", _URL, oauth)

    with pytest.raises(ValueError, match=r"\$\{MCP_UNSET_CLIENT_ID\}"):
        build_provider_kwargs(cfg, storage, ssh_proxy_hint=False)

    assert _snapshot(storage) == before


def test_invalidation_is_a_no_op_for_a_placeholder_client_id(hermes_home) -> None:
    storage = _signed_in("gmail")
    before = _snapshot(storage)
    _invalidate_tokens_on_client_change(storage, "${MCP_UNSET_CLIENT_ID}", "old-secret")
    _invalidate_tokens_on_client_change(storage, _OLD_ID, "${MCP_UNSET_CLIENT_SECRET}")
    assert _snapshot(storage) == before


def test_a_resolved_ref_naming_a_new_client_still_discards_the_old_tokens(hermes_home, monkeypatch) -> None:
    from tools.mcp.auth.coordinator import build_provider_kwargs

    monkeypatch.setenv("MCP_NEW_CLIENT_ID", "new-client.apps.googleusercontent.com")
    storage = _signed_in("gmail")
    rendered = _require_rendered_remote("gmail", _interpolate_env_vars(_config("${MCP_NEW_CLIENT_ID}")))
    cfg, storage = prepare_oauth_config("gmail", _URL, rendered["oauth"])

    build_provider_kwargs(cfg, storage, ssh_proxy_hint=False)

    assert not storage._tokens_path().exists()
    assert not storage._meta_path().exists()
    assert json.loads(storage._client_info_path().read_text())["client_id"] == "new-client.apps.googleusercontent.com"


def test_a_placeholder_client_never_reads_as_a_dropped_sign_in(hermes_home) -> None:
    """Upstream's status probe asks whether the next connect would discard the stored sign-in; an unset
    ``${VAR}`` is refused before storage is touched, so the sign-in it reports must stay usable."""
    from tools.mcp.auth.flows import configured_client_drops_sign_in

    storage = _signed_in("gmail")
    for config in (_config("${MCP_UNSET_CLIENT_ID}"), _config(_OLD_ID, "${MCP_UNSET_CLIENT_SECRET}")):
        assert configured_client_drops_sign_in(storage, _interpolate_env_vars(config)["oauth"]) is False
