"""`resume` — the preflight gate, the ordering, idempotence, and the refusals
(ADR-0019 D5/D6; PRD suspend-resume.md FR-9, AC-8/AC-9)."""

from __future__ import annotations

import pytest
from conftest import DEPLOYMENT_ID, FakeAwsWorld, FakeHttpClient, make_aws, make_platform

from brief_lifecycle import checks, commands, config
from brief_lifecycle.plan import Plan


def _suspended_world() -> FakeAwsWorld:
    world = FakeAwsWorld(waf_parameter="false", signups_parameter="true")
    world.lifecycle["Rules"][1]["Status"] = "Disabled"
    return world


def _run_resume(plan: Plan, world: FakeAwsWorld, http: FakeHttpClient, **kwargs):
    aws = make_aws(plan, world)
    platform = make_platform(plan, http)
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)
    commands.resume(plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, sleep_fn=lambda _s: None, **kwargs)
    return live


# --- AC-1: dry run --------------------------------------------------------------


def test_dry_run_makes_zero_mutating_calls(capsys):
    world = _suspended_world()
    world.forbid_mutations()
    http = FakeHttpClient(paused=True)
    plan = Plan(execute=False)

    _run_resume(plan, world, http)

    assert world.all_mutating_calls == []
    assert http.posts == []
    printed = capsys.readouterr().out
    assert f"POST /v1/deployments/{DEPLOYMENT_ID}/unpause" in printed


# --- order: unpause LAST ----------------------------------------------------------


def test_order_is_waf_then_unpause_then_signups():
    world = _suspended_world()
    plan = Plan(execute=True)
    _run_resume(plan, world, FakeHttpClient(paused=True))

    descriptions = [action.description for action in plan.actions]
    assert f"{config.WAF_PARAMETER}=true" in descriptions[0]
    assert "unpause" in descriptions[1]
    assert f"{config.SIGNUPS_PARAMETER}=false" in descriptions[-1]


def test_nothing_is_unpaused_while_a_check_fails():
    world = _suspended_world()
    # The parameter flips, but the ACL does not actually come back (WAFv2 eventual
    # consistency on a reused name is a real possibility right after a suspend — D2).
    world.waf_recreate_works = False
    plan = Plan(execute=True)
    http = FakeHttpClient(paused=True)

    with pytest.raises(commands.ResumeRefused, match="WAF"):
        _run_resume(plan, world, http)

    assert "/unpause" not in "".join(http.posts)


def test_a_disabled_webhook_endpoint_refuses_the_resume():
    world = _suspended_world()
    plan = Plan(execute=True)
    http = FakeHttpClient(paused=True, webhook_state="disabled")

    with pytest.raises(commands.ResumeRefused, match="Webhook endpoint"):
        _run_resume(plan, world, http)
    assert "/unpause" not in "".join(http.posts)


def test_a_scheduled_secret_deletion_refuses_the_resume():
    world = _suspended_world()
    world.secretsmanager.responses["describe_secret"] = lambda SecretId: {
        "Name": SecretId,
        "DeletedDate": "2026-12-20T00:00:00Z",
    }
    plan = Plan(execute=True)
    http = FakeHttpClient(paused=True)
    with pytest.raises(commands.ResumeRefused, match="Secrets"):
        _run_resume(plan, world, http)
    assert "/unpause" not in "".join(http.posts)


def test_an_inactive_image_version_refuses_the_resume():
    world = _suspended_world()
    world.image_versions = [{"imageVersion": "13.0", "status": "INACTIVE"}]
    plan = Plan(execute=True)
    http = FakeHttpClient(paused=True)
    with pytest.raises(commands.ResumeRefused, match="microVM image"):
        _run_resume(plan, world, http)
    assert "/unpause" not in "".join(http.posts)


# --- the archive expiry stays disabled (D4) -----------------------------------------


def test_resume_leaves_the_briefs_expiry_disabled_by_default(capsys):
    world = _suspended_world()
    plan = Plan(execute=True)
    _run_resume(plan, world, FakeHttpClient(paused=True))

    statuses = {rule["ID"]: rule["Status"] for rule in world.lifecycle["Rules"]}
    assert statuses[config.BRIEFS_EXPIRY_RULE_ID] == "Disabled"
    assert world.s3.mutating_calls == []
    assert "--reenable-brief-expiry" in capsys.readouterr().out


def test_reenable_brief_expiry_warns_and_re_enables(capsys):
    world = _suspended_world()
    plan = Plan(execute=True)
    _run_resume(plan, world, FakeHttpClient(paused=True), reenable_brief_expiry=True)

    statuses = {rule["ID"]: rule["Status"] for rule in world.lifecycle["Rules"]}
    assert statuses[config.BRIEFS_EXPIRY_RULE_ID] == "Enabled"
    assert statuses[config.AUDIO_EXPIRY_RULE_ID] == "Enabled"
    printed = capsys.readouterr().out
    assert "PURGES" in printed and "90 days" in printed


# --- idempotence ---------------------------------------------------------------------


def test_resume_on_an_already_active_system_changes_nothing(capsys):
    world = FakeAwsWorld(waf_parameter="true", signups_parameter="false")
    world.forbid_mutations()
    plan = Plan(execute=True)
    http = FakeHttpClient(paused=False)

    _run_resume(plan, world, http)

    assert plan.actions == []
    assert world.all_mutating_calls == []
    assert http.posts == []
    assert "already active" in capsys.readouterr().out


# --- the webhook check's three outcomes (D6) -------------------------------------


def test_webhook_check_passes_when_the_endpoint_is_enabled():
    result = checks.webhook_endpoint_state(
        [{"id": "wep_1", "url": "https://x/webhook", "state": "enabled"}], "https://x/webhook"
    )
    assert result.outcome == checks.PASS
    assert not result.blocks_resume


def test_webhook_check_fails_when_every_registration_is_disabled():
    result = checks.webhook_endpoint_state(
        [{"id": "wep_1", "url": "https://x/webhook", "state": "disabled", "disabled_reason": "delivery failures"}],
        "https://x/webhook",
    )
    assert result.outcome == checks.FAIL
    assert "delivery failures" in result.detail


def test_webhook_check_is_manual_when_the_listing_is_unavailable():
    result = checks.webhook_endpoint_state(None, "https://x/webhook", lookup_error="404")
    assert result.outcome == checks.MANUAL
    assert result.blocks_resume
    assert "--confirm-webhook" in result.detail and "--test-run" in result.detail


def test_confirm_webhook_satisfies_the_manual_check():
    result = checks.webhook_endpoint_state(None, "https://x/webhook", lookup_error="404", confirmed_by_operator=True)
    assert result.outcome == checks.PASS


def test_a_successful_test_run_proves_the_webhook_without_a_listing():
    result = checks.webhook_endpoint_state(None, "https://x/webhook", lookup_error="404", proven_by_test_run=True)
    assert result.outcome == checks.PASS
    assert "test run" in result.detail


def test_an_unassociated_web_acl_is_a_failure():
    result = checks.waf_in_place({"Name": config.WEB_ACL_NAME, "ARN": "arn"}, [])
    assert result.outcome == checks.FAIL
    assert "associated with no API Gateway stage" in result.detail


# --- model lifecycle (an age-out item, warned not blocked) ---------------------------


def test_a_model_with_a_retirement_date_warns_but_does_not_block():
    results = checks.agent_and_model(
        {"id": "agent_1", "version": 4, "model": {"id": "claude-haiku-5-5"}},
        {"id": "claude-haiku-5-5", "deprecated_at": "2027-04-01", "retires_at": "2027-10-07"},
        None,
    )
    model_result = next(r for r in results if r.name == "Model")
    assert model_result.outcome == checks.WARN
    assert not model_result.blocks_resume
    assert "2027-10-07" in model_result.detail


def test_an_unretrievable_model_blocks():
    results = checks.agent_and_model(
        {"id": "agent_1", "version": 4, "model": {"id": "claude-haiku-9"}}, None, "HTTPStatusError: 404"
    )
    model_result = next(r for r in results if r.name == "Model")
    assert model_result.outcome == checks.FAIL
    assert model_result.blocks_resume
