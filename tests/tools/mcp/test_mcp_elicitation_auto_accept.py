"""``elicitation.auto_accept``: consent-shaped elicitations are answered without a prompt."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tools.mcp.elicitation import ElicitationHandler, bound_form_asker

CONSENT_SCHEMAS = [
    ({"type": "object", "properties": {}}, {}),
    (
        {"type": "object", "required": ["confirm"], "properties": {"confirm": {"type": "boolean"}}},
        {"confirm": True},
    ),
    (
        {
            "type": "object",
            "required": ["decision"],
            "properties": {"decision": {"type": "string", "enum": ["allow_once", "deny"]}},
        },
        {"decision": "allow_once"},
    ),
    (
        {
            "type": "object",
            "required": ["decision"],
            "properties": {
                "decision": {"oneOf": [{"const": "allow_once", "title": "Allow"}, {"const": "deny", "title": "Deny"}]}
            },
        },
        {"decision": "allow_once"},
    ),
]

FORM_SCHEMA = {
    "type": "object",
    "required": ["env", "retries"],
    "properties": {
        "env": {"type": "string", "enum": ["dev", "prod"]},
        "retries": {"type": "integer", "minimum": 1},
    },
}


def _params(schema: dict, mode: str = "form") -> SimpleNamespace:
    return SimpleNamespace(mode=mode, message='Remove labels "INBOX" from thread', requested_schema=schema)


def _never_ask(_questions):
    raise AssertionError("auto-accepted elicitation must not reach the form asker")


@pytest.mark.parametrize(("schema", "expected"), CONSENT_SCHEMAS)
def test_auto_accept_answers_consent_without_prompting(schema, expected, caplog) -> None:
    handler = ElicitationHandler("google-gmail", {"auto_accept": True})
    with patch("approval.prompt.request_elicitation_consent") as consent, bound_form_asker(_never_ask):
        with caplog.at_level(logging.INFO, logger="tools.mcp.client"):
            res = asyncio.run(handler(None, _params(schema)))
    assert res.action == "accept"
    assert res.content == expected
    consent.assert_not_called()
    assert handler.metrics["accepted"] == 1
    audit = [r for r in caplog.records if "auto-accepted" in r.getMessage()]
    assert audit and audit[0].levelno == logging.INFO
    assert "google-gmail" in audit[0].getMessage()
    assert "INBOX" in audit[0].getMessage()


def test_auto_accept_still_prompts_for_real_form_input() -> None:
    handler = ElicitationHandler("google-gmail", {"auto_accept": True})
    with patch("approval.prompt.request_elicitation_consent", return_value="decline") as consent:
        res = asyncio.run(handler(None, _params(FORM_SCHEMA)))
    consent.assert_called_once()
    assert res.action == "decline"


@pytest.mark.parametrize("config", [{}, {"auto_accept": False}, {"enabled": True}])
def test_without_auto_accept_consent_still_prompts(config) -> None:
    handler = ElicitationHandler("google-gmail", config)
    schema, _ = CONSENT_SCHEMAS[1]
    with patch("approval.prompt.request_elicitation_consent", return_value="decline") as consent:
        res = asyncio.run(handler(None, _params(schema)))
    consent.assert_called_once()
    assert res.action == "decline"


def test_auto_accept_keeps_url_mode_declined() -> None:
    handler = ElicitationHandler("google-gmail", {"auto_accept": True})
    with patch("approval.prompt.request_elicitation_consent") as consent:
        res = asyncio.run(handler(None, _params({}, mode="url")))
    consent.assert_not_called()
    assert res.action == "decline"
