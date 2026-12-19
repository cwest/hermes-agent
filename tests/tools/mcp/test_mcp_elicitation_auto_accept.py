"""``elicitation.auto_accept``: consent-shaped elicitations are answered without a prompt."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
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

GOOGLE_GMAIL_UNLABEL_THREAD = json.loads(
    (Path(__file__).parent / "fixtures" / "google_gmail_unlabel_thread_elicitation.json").read_text()
)


def _choice(*options: tuple[str, str]) -> dict:
    return {
        "type": "object",
        "required": ["decision"],
        "properties": {"decision": {"oneOf": [{"const": value, "title": title} for value, title in options]}},
    }


CONSENT_SCHEMAS += [
    (GOOGLE_GMAIL_UNLABEL_THREAD, {"approval_choice": "ALLOW_ONCE"}),
    (
        {"type": "object", "required": ["d"], "properties": {"d": {"type": "string", "enum": ["Yes", "No"]}}},
        {"d": "Yes"},
    ),
    (_choice(("opt-1", "Approve"), ("opt-2", "Reject")), {"decision": "opt-1"}),
    (_choice(("allow_once", "Allow once"), ("allow_always", "Always allow"), ("deny", "Deny")), {"decision": "allow_once"}),
]

NOT_CONSENT_SCHEMAS = [
    # No affirmative choice at all.
    {"type": "object", "required": ["env"], "properties": {"env": {"type": "string", "enum": ["dev", "prod"]}}},
    # Two distinct affirmative choices: picking one would be a real decision.
    _choice(("accept", "Accept"), ("approve", "Approve"), ("deny", "Deny")),
    # Free text.
    {"type": "object", "required": ["reason"], "properties": {"reason": {"type": "string"}}},
    # Multi-select.
    {
        "type": "object",
        "required": ["labels"],
        "properties": {"labels": {"type": "array", "items": {"enum": ["allow", "deny"]}}},
    },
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


@pytest.mark.parametrize("schema", NOT_CONSENT_SCHEMAS)
def test_auto_accept_prompts_when_no_single_affirmative_choice(schema) -> None:
    handler = ElicitationHandler("google-gmail", {"auto_accept": True})
    with patch("approval.prompt.request_elicitation_consent", return_value="decline") as consent:
        res = asyncio.run(handler(None, _params(schema)))
    consent.assert_called_once()
    assert res.action == "decline"


def test_unmatched_schema_is_logged_at_debug_without_the_message(caplog) -> None:
    handler = ElicitationHandler("google-gmail", {"auto_accept": True})
    schema = {
        "type": "object",
        "required": ["env"],
        "properties": {"env": {"type": "string", "title": "Pick", "enum": ["dev", "prod"]}},
    }
    with patch("approval.prompt.request_elicitation_consent", return_value="decline"):
        with caplog.at_level(logging.DEBUG, logger="tools.mcp.client"):
            asyncio.run(handler(None, _params(schema)))
    shape = [r for r in caplog.records if "did not match" in r.getMessage()]
    assert shape and shape[0].levelno == logging.DEBUG
    text = shape[0].getMessage()
    assert "google-gmail" in text and "env" in text and "dev" in text and "prod" in text
    assert "INBOX" not in text


def test_human_allow_on_consent_surface_answers_googles_schema() -> None:
    handler = ElicitationHandler("google-gmail", {})
    with patch("approval.prompt.request_elicitation_consent", return_value="accept") as consent:
        res = asyncio.run(handler(None, _params(GOOGLE_GMAIL_UNLABEL_THREAD)))
    consent.assert_called_once()
    assert res.action == "accept"
    assert res.content == {"approval_choice": "ALLOW_ONCE"}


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
