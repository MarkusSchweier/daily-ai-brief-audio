"""The `--test-run` no-delivery validation run (ADR-0019 D6).

The dangerous mistake this guards against is simple: `POST /v1/deployments/{production}/run`
would run the production prompt, whose step 4 exports `ENABLE_SUBSCRIBER_FANOUT=1` and
would email every confirmed subscriber. So the tool builds a no-delivery prompt, runs it
on a TEMPORARY deployment, and archives that again -- always.
"""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import FakeHttpClient, FakeResponse, make_platform

from brief_lifecycle import config
from brief_lifecycle.plan import Plan
from brief_lifecycle.platform_api import (
    FORBIDDEN_IN_TEST_PROMPT,
    NO_DELIVERY_STEP,
    PromptSurgeryError,
    build_no_delivery_prompt,
    guard_no_delivery,
    last_stop_reason,
    summarize_run,
)

PRODUCTION_PROMPT = config.production_initial_prompt()


# --- the prompt ---------------------------------------------------------------------


def test_the_real_production_prompt_still_has_the_shape_this_depends_on():
    """If the production prompt is restructured, this fails here rather than at 3am on a
    temporary deployment that then delivers."""
    assert "4) Run the delivery step:" in PRODUCTION_PROMPT
    assert "=== BEGIN GENERATED SOURCE URL LIST" in PRODUCTION_PROMPT
    assert "ENABLE_SUBSCRIBER_FANOUT=1" in PRODUCTION_PROMPT


def test_the_no_delivery_prompt_contains_no_delivery_trigger():
    prompt = build_no_delivery_prompt(PRODUCTION_PROMPT)
    for needle in FORBIDDEN_IN_TEST_PROMPT:
        assert needle not in prompt, needle
    assert "ENABLE_SUBSCRIBER_FANOUT" not in prompt
    assert "DO NOT DELIVER" in prompt


def test_the_no_delivery_prompt_keeps_the_research_half_and_the_source_block():
    prompt = build_no_delivery_prompt(PRODUCTION_PROMPT)
    assert "read-recent-briefs" in prompt  # step 0, read-only, deliberately kept
    assert "=== BEGIN GENERATED SOURCE URL LIST" in prompt
    assert "daily-ai-brief skill" in prompt
    assert NO_DELIVERY_STEP in prompt


def test_prompt_surgery_fails_loudly_on_an_unexpected_prompt():
    with pytest.raises(PromptSurgeryError, match="changed shape"):
        build_no_delivery_prompt("some other prompt entirely")


def test_the_guard_rejects_a_prompt_that_would_still_deliver():
    with pytest.raises(PromptSurgeryError, match="would deliver"):
        guard_no_delivery("do stuff, then export ENABLE_SUBSCRIBER_FANOUT=1")


# --- the run ---------------------------------------------------------------------


def _events(stop_reason: str = "end_turn", *, declined: int = 0) -> list[dict]:
    events: list[dict] = [
        {"type": "agent.tool_use", "id": "tu1", "name": "web_fetch", "input": {"url": "https://a/"}},
        {"type": "agent.tool_result", "tool_use_id": "tu1", "content": [{"text": "ok"}]},
        {"type": "agent.tool_use", "id": "tu2", "name": "web_fetch", "input": {"url": "https://b/"}},
        {
            "type": "agent.tool_result",
            "tool_use_id": "tu2",
            "is_error": True,
            "content": [{"text": "Web fetch error: url_not_in_prior_context"}],
        },
        {"type": "agent.tool_use", "id": "tu3", "name": "write", "input": {"path": "/workspace/AI Brief - 2026-12-13.md"}},
        {"type": "session.status_idle", "stop_reason": {"type": "requires_action"}},
    ]
    for _ in range(declined):
        events.append({"type": "session.status_idle", "stop_reason": {"type": "refusal"}})
    events.append({"type": "session.status_idle", "stop_reason": {"type": stop_reason}})
    return events


def test_dry_run_creates_no_deployment_and_runs_nothing():
    http = FakeHttpClient()
    plan = Plan(execute=False)
    platform = make_platform(plan, http)

    result = platform.run_no_delivery_test(
        agent_id="agent_TEST",
        agent_version=4,
        environment_id="env_TEST",
        task_prompt=build_no_delivery_prompt(PRODUCTION_PROMPT),
        deployment_name="dry",
    )

    assert result is None
    assert http.posts == []
    assert http.created_deployments == []


def test_a_real_test_run_creates_runs_and_archives_a_temporary_deployment():
    http = FakeHttpClient()
    http.session_events = _events()
    plan = Plan(execute=True)
    platform = make_platform(plan, http)

    result = platform.run_no_delivery_test(
        agent_id="agent_TEST",
        agent_version=4,
        environment_id="env_TEST",
        task_prompt=build_no_delivery_prompt(PRODUCTION_PROMPT),
        deployment_name="lifecycle-resume-no-delivery",
    )

    assert result is not None
    assert result.final_stop_reason == "end_turn"
    assert result.successful_fetches == 1
    assert result.rejected_fetches == 1
    assert result.declined_requests == 0
    assert result.files_written == ["/workspace/AI Brief - 2026-12-13.md"]
    assert "/v1/deployments" in http.posts
    assert "/v1/deployments/depl_TEMP/run" in http.posts
    assert "/v1/deployments/depl_TEMP/archive" in http.posts
    # It never ran the PRODUCTION deployment.
    assert f"/v1/deployments/{config.live_deployment_id()}/run" not in http.posts


def test_the_temporary_deployment_carries_no_schedule_and_the_pinned_agent_version():
    http = FakeHttpClient()
    http.session_events = _events()
    platform = make_platform(Plan(execute=True), http)
    platform.run_no_delivery_test(
        agent_id="agent_TEST",
        agent_version=4,
        environment_id="env_TEST",
        task_prompt=build_no_delivery_prompt(PRODUCTION_PROMPT),
        deployment_name="x",
    )
    (payload,) = http.created_deployments
    assert "schedule" not in payload
    assert payload["agent"] == {"id": "agent_TEST", "version": 4}
    assert payload["environment_id"] == "env_TEST"
    body = json.dumps(payload)
    for needle in FORBIDDEN_IN_TEST_PROMPT:
        assert needle not in body, needle


def test_the_temporary_deployment_is_archived_even_when_the_run_fails():
    http = FakeHttpClient()
    http.session_events = _events()
    http.fail_on["POST /v1/deployments/depl_TEMP/run"] = RuntimeError("boom")
    platform = make_platform(Plan(execute=True), http)

    with pytest.raises(RuntimeError, match="boom"):
        platform.run_no_delivery_test(
            agent_id="agent_TEST",
            agent_version=4,
            environment_id="env_TEST",
            task_prompt=build_no_delivery_prompt(PRODUCTION_PROMPT),
            deployment_name="x",
        )

    assert "/v1/deployments/depl_TEMP/archive" in http.posts


def test_the_temporary_deployment_is_archived_when_the_session_fails():
    http = FakeHttpClient()
    http.session_status_sequence = ["failed"]
    platform = make_platform(Plan(execute=True), http)

    with pytest.raises(RuntimeError, match="failed"):
        platform.run_no_delivery_test(
            agent_id="agent_TEST",
            agent_version=4,
            environment_id="env_TEST",
            task_prompt=build_no_delivery_prompt(PRODUCTION_PROMPT),
            deployment_name="x",
        )
    assert "/v1/deployments/depl_TEMP/archive" in http.posts


def test_an_idle_with_requires_action_is_not_treated_as_the_end():
    """The self-hosted sandbox goes idle at EVERY tool call. Polling must keep going."""
    http = FakeHttpClient()
    http.session_events = _events(stop_reason="requires_action")
    platform = make_platform(Plan(execute=True), http)

    with pytest.raises(TimeoutError):
        platform.run_no_delivery_test(
            agent_id="a",
            agent_version=None,
            environment_id="e",
            task_prompt=build_no_delivery_prompt(PRODUCTION_PROMPT),
            deployment_name="x",
            poll_interval_seconds=1.0,
            poll_timeout_seconds=5.0,
        )
    assert "/v1/deployments/depl_TEMP/archive" in http.posts


def test_transient_network_errors_are_retried():
    calls = {"n": 0}

    class FlakyClient(FakeHttpClient):
        def request(self, method, url, **kwargs):
            if url == "/v1/webhooks":
                calls["n"] += 1
                if calls["n"] < 3:
                    raise httpx.ConnectError("connection reset")
            return super().request(method, url, **kwargs)

    http = FlakyClient()
    sleeps: list[float] = []
    platform = make_platform(Plan(execute=False), http, sleep_calls=sleeps)

    assert platform.webhook_endpoints()[0]["state"] == "enabled"
    assert calls["n"] == 3
    assert sleeps, "the retry did not back off"


def test_retryable_status_codes_are_retried_then_surfaced():
    class ServerErrorClient(FakeHttpClient):
        def request(self, method, url, **kwargs):
            self.calls.append((method, url))
            return FakeResponse({}, status_code=503)

    platform = make_platform(Plan(execute=False), ServerErrorClient(), sleep_calls=[])
    with pytest.raises(httpx.HTTPStatusError):
        platform.webhook_endpoints()


# --- the event readers -----------------------------------------------------------


def test_last_stop_reason_takes_the_final_idle():
    assert last_stop_reason(_events()) == "end_turn"
    assert last_stop_reason([]) is None


def test_summarize_run_counts_declined_requests():
    summary = summarize_run(_events(declined=2))
    assert summary["declined_requests"] == 2
    assert summary["successful_fetches"] == 1
    assert summary["rejected_fetches"] == 1
