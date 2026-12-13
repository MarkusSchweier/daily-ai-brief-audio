"""Behaviour tests for `site/app.js`'s response handling (docs/adr/0019 D3).

Before the hibernation work, `.then()` ignored the response entirely and showed the
"check your inbox" success text for ANY answer -- so a paused 503 would have read as a
successful sign-up. These tests drive the real, unmodified `site/app.js` through
`tests/site_app_js_harness.mjs` (a ~60-line DOM + fetch stub) under node, rather than
grepping the source, so the assertions are about what a visitor actually sees.

Skipped if node is not installed; the file is pure, dependency-free ESM otherwise.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_HARNESS = Path(__file__).resolve().parent / "site_app_js_harness.mjs"
_NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(_NODE is None, reason="node is not installed")

_SUCCESS_FRAGMENT = "check your inbox"


def _submit(response: str) -> dict:
    completed = subprocess.run(
        [_NODE, str(_HARNESS), response],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_paused_503_shows_the_paused_copy_and_never_the_success_text():
    result = _submit("503")
    assert result["fetchCalls"] == 1
    assert "paused" in result["text"].lower()
    assert "not been signed up" in result["text"].lower()
    assert _SUCCESS_FRAGMENT not in result["text"].lower()
    assert result["state"] == "error"
    # The form keeps its values, so the visitor can resubmit after the pause ends.
    assert result["formResetCalls"] == 0


def test_successful_200_still_shows_the_neutral_success_text():
    result = _submit("200")
    assert _SUCCESS_FRAGMENT in result["text"].lower()
    assert result["state"] == ""
    assert result["formResetCalls"] == 1


@pytest.mark.parametrize("status", ["400", "429", "500"])
def test_other_non_2xx_answers_do_not_claim_success_and_leak_nothing(status):
    """Enumeration-neutral (public-subscriptions AC-9/AC-14): one generic message for
    every other failure, identical regardless of the address submitted."""
    result = _submit(status)
    assert _SUCCESS_FRAGMENT not in result["text"].lower()
    assert "paused" not in result["text"].lower()
    assert result["text"] == "Something went wrong submitting the form. Please try again shortly."
    assert result["state"] == "error"
    assert result["formResetCalls"] == 0


def test_network_failure_keeps_todays_generic_message():
    result = _submit("network-error")
    assert result["text"] == "Something went wrong submitting the form. Please try again shortly."
    assert result["state"] == "error"


def test_submit_button_is_re_enabled_in_every_branch():
    for response in ("200", "503", "500", "network-error"):
        assert _submit(response)["submitDisabled"] is False
