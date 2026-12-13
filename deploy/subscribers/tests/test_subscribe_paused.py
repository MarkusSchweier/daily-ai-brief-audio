"""Tests for the paused sign-up state (docs/adr/0019 D3, PRD suspend-resume.md
FR-6/AC-6).

The requirement is not "answers 503" but "stores no row and sends no email, and says so"
-- so these tests assert on the absence of the write and of the send, and on the fact
that the table/SES clients are not even constructed on the `handler()` path.
"""

from __future__ import annotations

import json

import subscriber_common as common
import pytest
from conftest import import_handler

_module = import_handler("subscribe")
_handle = _module._handle


def _event(body: dict) -> dict:
    return {
        "body": json.dumps(body),
        "headers": {"content-type": "application/json"},
        "requestContext": {"http": {"sourceIp": "203.0.113.5"}},
    }


_VALID_BODY = {"email": "paused.reader@example.com", "firstName": "Ada", "lastName": "Lovelace"}


@pytest.fixture
def paused(monkeypatch):
    monkeypatch.setenv(_module.SIGNUPS_PAUSED_ENV_VAR, "true")


@pytest.fixture
def not_paused(monkeypatch):
    monkeypatch.delenv(_module.SIGNUPS_PAUSED_ENV_VAR, raising=False)


# --- Paused ----------------------------------------------------------------------


def test_paused_writes_no_row_and_sends_no_email(paused, subscribers_table, ses_client):
    before = ses_client.get_send_quota()["SentLast24Hours"]

    resp = _handle(_event(_VALID_BODY), subscribers_table, ses_client)

    assert resp["statusCode"] == 503
    assert common.get_subscriber(subscribers_table, _VALID_BODY["email"]) is None
    assert ses_client.get_send_quota()["SentLast24Hours"] == before


def test_paused_response_says_the_brief_is_paused(paused, subscribers_table, ses_client):
    body = _handle(_event(_VALID_BODY), subscribers_table, ses_client)["body"]
    assert "paused" in body.lower()
    assert "haven't signed you up" in body.lower()
    # It must not read like the success page.
    assert "check your inbox" not in body.lower()


def test_paused_handler_entrypoint_touches_neither_dynamodb_nor_ses(paused, monkeypatch):
    """ADR-0019 D3: the 503 happens BEFORE `get_table()` and before the SES client
    exists, so the toggle cannot be defeated by an IAM/connectivity problem and costs
    nothing per request."""

    def _explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("paused sign-up must not construct an AWS client")

    monkeypatch.setattr(_module, "get_table", _explode)
    monkeypatch.setattr(_module.boto3, "client", _explode)

    resp = _module.handler(_event(_VALID_BODY), None)
    assert resp["statusCode"] == 503


def test_paused_also_short_circuits_an_otherwise_invalid_submission(paused, subscribers_table, ses_client):
    """No token minted, no honeypot branch, no validation branch -- one answer for
    everyone while paused (and so nothing about the address is observable either)."""
    for body in (
        {"email": "not-an-email", "firstName": "Ada", "lastName": "Lovelace"},
        {"email": "ada@example.com", "firstName": "", "lastName": ""},
        {**_VALID_BODY, "website": "http://spam.example"},
    ):
        resp = _handle(_event(body), subscribers_table, ses_client)
        assert resp["statusCode"] == 503


@pytest.mark.parametrize("value", ["true", "True", "TRUE", "1", "yes", "on"])
def test_paused_spellings_that_mean_paused(monkeypatch, value):
    monkeypatch.setenv(_module.SIGNUPS_PAUSED_ENV_VAR, value)
    assert _module.signups_paused() is True


@pytest.mark.parametrize("value", ["false", "False", "FALSE", "0", "no", "off", "", "   ", "anything-else"])
def test_values_that_do_not_mean_paused(monkeypatch, value):
    """`bool("false")` is True -- the CloudFormation parameter's literal "false" must not
    take the public sign-up form down. Unrecognized values fail OPEN, deliberately."""
    monkeypatch.setenv(_module.SIGNUPS_PAUSED_ENV_VAR, value)
    assert _module.signups_paused() is False


def test_unset_environment_variable_means_running(not_paused):
    assert _module.signups_paused() is False


# --- Not paused: unchanged behaviour ------------------------------------------------


def test_not_paused_still_creates_the_pending_row_and_sends(not_paused, subscribers_table, ses_client):
    resp = _handle(_event(_VALID_BODY), subscribers_table, ses_client)

    assert resp["statusCode"] == 200
    item = common.get_subscriber(subscribers_table, _VALID_BODY["email"])
    assert item is not None
    assert item["status"] == common.STATUS_PENDING
    assert "confirmToken" in item
    assert ses_client.get_send_quota()["SentLast24Hours"] >= 1


def test_explicit_false_behaves_exactly_like_unset(monkeypatch, subscribers_table, ses_client):
    monkeypatch.setenv(_module.SIGNUPS_PAUSED_ENV_VAR, "false")
    resp = _handle(_event(_VALID_BODY), subscribers_table, ses_client)
    assert resp["statusCode"] == 200
    assert common.get_subscriber(subscribers_table, _VALID_BODY["email"]) is not None
