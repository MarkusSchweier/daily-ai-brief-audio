"""The resume gate after the review: sign-up ordering (B3), the retried WAF check (B3)
and what counts as a successful `--test-run` (H2)."""

from __future__ import annotations

import io

import pytest
from conftest import DEPLOYMENT_ID, FakeAwsWorld, FakeHttpClient, make_aws, make_platform

from brief_lifecycle import checks, commands, config
from brief_lifecycle.plan import Plan
# Imported under an underscore name so pytest does not try to collect the dataclass
# as a test class (it starts with 'Test').
from brief_lifecycle.platform_api import TestRunResult as _TestRunResult


def _suspended_world() -> FakeAwsWorld:
    world = FakeAwsWorld(waf_parameter="false", signups_parameter="true")
    world.lifecycle["Rules"][1]["Status"] = "Disabled"
    return world


def _resume(world: FakeAwsWorld, http: FakeHttpClient, **kwargs) -> Plan:
    plan = Plan(execute=True, out=io.StringIO())
    aws = make_aws(plan, world)
    platform = make_platform(plan, http)
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)
    commands.resume(
        plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, sleep_fn=lambda _s: None, **kwargs
    )
    return plan


# --- B3: sign-ups re-open after the gate, not before ------------------------------


def test_signups_reopen_only_after_every_check_has_passed():
    world = _suspended_world()
    plan = _resume(world, FakeHttpClient(paused=True))

    descriptions = [action.description for action in plan.actions]
    waf_index = next(i for i, d in enumerate(descriptions) if config.WAF_PARAMETER in d)
    signups_index = next(i for i, d in enumerate(descriptions) if config.SIGNUPS_PARAMETER in d)
    unpause_index = next(i for i, d in enumerate(descriptions) if "unpause" in d)

    assert waf_index < unpause_index < signups_index
    assert signups_index == len(descriptions) - 1, "sign-ups are the last action of all"


@pytest.mark.parametrize("failure", ["raises", "does not take"])
def test_a_failed_unpause_leaves_signups_closed(failure, monkeypatch):
    world = _suspended_world()

    def _unpause(self, deployment_id):
        if failure == "raises":
            raise TimeoutError("platform unavailable")

    monkeypatch.setattr(commands.PlatformOps, "unpause", _unpause)
    with pytest.raises((TimeoutError, commands.ResumeRefused)):
        _resume(world, FakeHttpClient(paused=True))

    assert world.stack_parameters[config.SUBSCRIBERS_STACK][config.SIGNUPS_PARAMETER] == "true"


def test_resume_refuses_a_stale_deployment_id_before_changing_anything(monkeypatch):
    world = _suspended_world()
    other = {"id": "depl_REAL", "name": "real", "schedule": {"upcoming_runs_at": ["2026-12-14T05:07:00Z"]}}
    monkeypatch.setattr(commands.PlatformOps, "live_deployments", lambda self: [other])
    with pytest.raises(commands.ResumeRefused, match="depl_REAL"):
        _resume(world, FakeHttpClient(paused=True))

    assert world.stack_parameters[config.MANAGED_AGENT_STACK][config.WAF_PARAMETER] == "false"
    assert world.stack_parameters[config.SUBSCRIBERS_STACK][config.SIGNUPS_PARAMETER] == "true"


@pytest.mark.parametrize(
    "break_it",
    [
        pytest.param("waf", id="the ACL does not come back"),
        pytest.param("secret", id="a secret is scheduled for deletion"),
        pytest.param("image", id="the image version is not ACTIVE"),
        pytest.param("webhook", id="the webhook endpoint is disabled"),
    ],
)
def test_no_failing_check_can_leave_the_public_signup_form_open(break_it):
    """The sign-up trap of PRD §1 — whatever fails, a would-be subscriber must not be able
    to sign up into a pipeline that is still paused."""
    world = _suspended_world()
    http = FakeHttpClient(paused=True)
    if break_it == "waf":
        world.waf_recreate_works = False
    elif break_it == "secret":
        world.secretsmanager.responses["describe_secret"] = lambda SecretId: {
            "Name": SecretId,
            "DeletedDate": "2026-12-30T00:00:00Z",
        }
    elif break_it == "image":
        world.image_versions = [{"imageVersion": "13.0", "status": "INACTIVE"}]
    elif break_it == "webhook":
        http.webhook_state = "disabled"

    with pytest.raises(commands.ResumeRefused):
        _resume(world, http)

    assert world.stack_parameters[config.SUBSCRIBERS_STACK][config.SIGNUPS_PARAMETER] == "true"
    assert "/unpause" not in "".join(http.posts)


def test_the_refusal_message_says_signups_stayed_closed():
    world = _suspended_world()
    world.waf_recreate_works = False
    with pytest.raises(commands.ResumeRefused, match="sign-ups stay closed"):
        _resume(world, FakeHttpClient(paused=True))


# --- B3: the WAF check is retried --------------------------------------------------


def test_the_waf_check_retries_until_the_acl_becomes_visible():
    """WAFv2 is eventually consistent on a name that was just deleted and recreated
    (ADR-0019 D2), so one miss must not refuse the resume."""
    world = _suspended_world()
    world.web_acl_present = True  # the recreate in step 1 has happened...
    attempts = {"n": 0}
    original_list = world.wafv2.responses["list_web_acls"]  # ...but WAFv2 lags behind

    def _slow_to_appear(**kwargs):
        attempts["n"] += 1
        if attempts["n"] < 3:
            return {"WebACLs": []}
        return original_list(**kwargs)

    world.wafv2.responses["list_web_acls"] = _slow_to_appear
    slept: list[float] = []

    plan = Plan(execute=True, out=io.StringIO())
    aws = make_aws(plan, world)
    result = commands.waf_check_with_retries(plan, aws, sleep_fn=slept.append)

    assert result.outcome == checks.PASS
    assert attempts["n"] == 3
    assert slept == [commands.WAF_CHECK_INTERVAL_SECONDS] * 2


def test_the_waf_check_eventually_gives_up_and_fails():
    world = _suspended_world()
    world.wafv2.responses["list_web_acls"] = lambda **_: {"WebACLs": []}
    slept: list[float] = []

    plan = Plan(execute=True, out=io.StringIO())
    result = commands.waf_check_with_retries(plan, make_aws(plan, world), attempts=3, sleep_fn=slept.append)

    assert result.outcome == checks.FAIL
    assert len(slept) == 2, "it must not sleep after the last attempt"


def test_an_unassociated_acl_is_also_retried_then_failed():
    world = _suspended_world()
    world.web_acl_present = True
    world.wafv2.responses["list_resources_for_web_acl"] = lambda **_: {"ResourceArns": []}
    plan = Plan(execute=True, out=io.StringIO())
    result = commands.waf_check_with_retries(plan, make_aws(plan, world), attempts=2, sleep_fn=lambda _s: None)
    assert result.outcome == checks.FAIL
    assert "associated with no API Gateway stage" in result.detail


# --- H2: what counts as a successful test run -------------------------------------

_ALL_FOUR = [
    "/workspace/AI Brief - 2026-12-13.md",
    "/workspace/listening-script.txt",
    "/workspace/candidates.json",
    "/workspace/source-usage.json",
]


def test_all_four_artifacts_plus_a_clean_end_turn_is_proof():
    result = checks.test_run_produced_a_brief(
        stop_reason="end_turn", declined_requests=0, files_written=_ALL_FOUR, session_id="sesn_X"
    )
    assert result.outcome == checks.PASS
    assert not result.blocks_resume


@pytest.mark.parametrize("missing", _ALL_FOUR)
def test_any_missing_artifact_blocks(missing):
    files = [path for path in _ALL_FOUR if path != missing]
    result = checks.test_run_produced_a_brief(
        stop_reason="end_turn", declined_requests=0, files_written=files, session_id="sesn_X"
    )
    assert result.outcome == checks.FAIL
    assert result.blocks_resume


def test_a_declined_request_blocks_even_with_all_four_files():
    result = checks.test_run_produced_a_brief(
        stop_reason="end_turn", declined_requests=1, files_written=_ALL_FOUR, session_id="sesn_X"
    )
    assert result.outcome == checks.FAIL
    assert "declined" in result.detail


def test_a_wrong_stop_reason_blocks_even_with_all_four_files():
    result = checks.test_run_produced_a_brief(
        stop_reason="requires_action", declined_requests=0, files_written=_ALL_FOUR, session_id="sesn_X"
    )
    assert result.outcome == checks.FAIL
    assert "stop reason" in result.detail


def test_a_failed_test_run_does_not_prove_the_webhook_either():
    """The webhook check used to accept a bad test run as proof; it must not."""
    world = _suspended_world()
    http = FakeHttpClient(paused=True, webhook_state="disabled")
    plan = Plan(execute=True, out=io.StringIO())
    aws = make_aws(plan, world)
    platform = make_platform(plan, http)
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)
    platform.run_no_delivery_test = lambda **_: _TestRunResult(  # type: ignore[method-assign]
        deployment_id="depl_TEMP",
        session_id="sesn_TEST",
        final_stop_reason="end_turn",
        files_written=[],
        final_message="I could not find any sources today.",
    )

    results = commands.run_resume_checks(
        plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, confirm_webhook=False, test_run=True,
        sleep_fn=lambda _s: None,
    )
    by_name = {result.name: result for result in results}

    assert by_name["Test run"].blocks_resume
    assert by_name["Webhook endpoint"].outcome == checks.FAIL


def test_the_agents_final_message_is_printed():
    world = _suspended_world()
    out = io.StringIO()
    plan = Plan(execute=True, out=out)
    aws = make_aws(plan, world)
    platform = make_platform(plan, FakeHttpClient(paused=True))
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)
    platform.run_no_delivery_test = lambda **_: _TestRunResult(  # type: ignore[method-assign]
        deployment_id="depl_TEMP",
        session_id="sesn_TEST",
        final_stop_reason="end_turn",
        files_written=_ALL_FOUR,
        successful_fetches=23,
        final_message="Wrote all four outputs.\n23 successful fetches, 0 rejected.",
    )

    commands.run_resume_checks(
        plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, confirm_webhook=False, test_run=True,
        sleep_fn=lambda _s: None,
    )

    printed = out.getvalue()
    assert "The agent's final message:" in printed
    assert "| Wrote all four outputs." in printed
    assert "| 23 successful fetches, 0 rejected." in printed
