"""`suspend` — dry run, order, idempotence, failure in the middle, refusals
(ADR-0019 D4/D5/D10; PRD suspend-resume.md FR-3/FR-5/FR-7/FR-8, AC-1/AC-2/AC-5)."""

from __future__ import annotations

import copy

import pytest
from conftest import DEPLOYMENT_ID, FakeAwsWorld, FakeHttpClient, make_aws, make_platform

from brief_lifecycle import commands, config, state
from brief_lifecycle.aws import AccountMismatchError, MissingStackParameterError
from brief_lifecycle.plan import Plan


def _run_suspend(plan: Plan, world: FakeAwsWorld, http: FakeHttpClient, **kwargs):
    aws = make_aws(plan, world)
    platform = make_platform(plan, http)
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)
    commands.suspend(plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, **kwargs)
    return live


# --- AC-1: the dry run changes nothing ---------------------------------------------


def test_dry_run_makes_zero_mutating_calls(world, tmp_path):
    http = FakeHttpClient()
    plan = Plan(execute=False)
    world.forbid_mutations()  # any mutating call now raises, rather than being counted later

    _run_suspend(plan, world, http, state_path=tmp_path / "last-suspend.json")

    assert world.all_mutating_calls == []
    assert http.posts == []
    assert not (tmp_path / "last-suspend.json").exists()
    # It still described every action it would take.
    assert len(plan.actions) == 4
    assert all(not action.executed for action in plan.actions)


def test_dry_run_prints_the_exact_api_calls(world, capsys):
    plan = Plan(execute=False)
    _run_suspend(plan, world, FakeHttpClient())
    printed = capsys.readouterr().out
    assert f"POST /v1/deployments/{DEPLOYMENT_ID}/pause" in printed
    assert "put-bucket-lifecycle-configuration" in printed
    assert f"{config.WAF_PARAMETER}=false" in printed
    assert f"{config.SIGNUPS_PARAMETER}=true" in printed


# --- order (D5) ----------------------------------------------------------------------


def test_actions_run_in_the_documented_order(world, tmp_path):
    plan = Plan(execute=True)
    http = FakeHttpClient()
    _run_suspend(plan, world, http, state_path=tmp_path / "last-suspend.json")

    descriptions = [action.description for action in plan.actions]
    assert "pause" in descriptions[0]
    assert f"{config.SIGNUPS_PARAMETER}=true" in descriptions[1]
    assert config.BRIEFS_EXPIRY_RULE_ID in descriptions[2]
    assert f"{config.WAF_PARAMETER}=false" in descriptions[3]
    # The state record exists BEFORE the first change.
    assert (tmp_path / "last-suspend.json").is_file()


def test_the_scheduled_run_is_off_before_the_waf_comes_off(world, tmp_path):
    """The invariant the ordering exists for: no window in which the webhook is
    unprotected while a run can still fire."""
    plan = Plan(execute=True)
    _run_suspend(plan, world, FakeHttpClient(), state_path=tmp_path / "s.json")
    order = [action.description for action in plan.actions]
    assert next(i for i, d in enumerate(order) if "pause" in d) < next(
        i for i, d in enumerate(order) if config.WAF_PARAMETER in d
    )


# --- AC-5 / FR-5: the lifecycle document is preserved --------------------------------


def test_only_the_briefs_rule_status_changes(world, tmp_path):
    before = copy.deepcopy(world.lifecycle)
    plan = Plan(execute=True)
    _run_suspend(plan, world, FakeHttpClient(), state_path=tmp_path / "s.json")
    after = world.lifecycle

    assert after["TransitionDefaultMinimumObjectSize"] == before["TransitionDefaultMinimumObjectSize"]
    assert len(after["Rules"]) == len(before["Rules"])
    audio_before = next(r for r in before["Rules"] if r["ID"] == config.AUDIO_EXPIRY_RULE_ID)
    audio_after = next(r for r in after["Rules"] if r["ID"] == config.AUDIO_EXPIRY_RULE_ID)
    assert audio_after == audio_before, "the audio rule must survive the replace-semantics PUT untouched"

    briefs_before = next(r for r in before["Rules"] if r["ID"] == config.BRIEFS_EXPIRY_RULE_ID)
    briefs_after = next(r for r in after["Rules"] if r["ID"] == config.BRIEFS_EXPIRY_RULE_ID)
    assert briefs_after["Status"] == "Disabled"
    assert {k: v for k, v in briefs_after.items() if k != "Status"} == {
        k: v for k, v in briefs_before.items() if k != "Status"
    }


def test_the_put_call_carries_every_rule_and_the_top_level_field(world, tmp_path):
    """Reviewer finding B1: `LifecycleConfiguration` takes ONLY `Rules`;
    `TransitionDefaultMinimumObjectSize` is a top-level parameter of the Put operation.
    Both have to be on the request, in the right place."""
    plan = Plan(execute=True)
    _run_suspend(plan, world, FakeHttpClient(), state_path=tmp_path / "s.json")
    (_, kwargs), = [call for call in world.s3.calls if call[0] == "put_bucket_lifecycle_configuration"]

    assert set(kwargs["LifecycleConfiguration"]) == {"Rules"}
    assert kwargs["TransitionDefaultMinimumObjectSize"] == "all_storage_classes_128K"
    assert {rule["ID"] for rule in kwargs["LifecycleConfiguration"]["Rules"]} == {
        config.AUDIO_EXPIRY_RULE_ID,
        config.BRIEFS_EXPIRY_RULE_ID,
    }


def test_a_missing_briefs_rule_aborts_before_anything_is_written(world, tmp_path):
    world.lifecycle = {"Rules": [r for r in world.lifecycle["Rules"] if r["ID"] != config.BRIEFS_EXPIRY_RULE_ID]}
    plan = Plan(execute=True)
    with pytest.raises(commands.SuspendAborted, match=config.BRIEFS_EXPIRY_RULE_ID):
        _run_suspend(plan, world, FakeHttpClient(), state_path=tmp_path / "s.json")
    assert world.s3.mutating_calls == []
    assert plan.actions == []


# --- AC-2: idempotence ---------------------------------------------------------------


def test_second_run_on_an_already_suspended_system_changes_nothing(tmp_path, capsys):
    world = FakeAwsWorld(waf_parameter="false", signups_parameter="true")
    world.lifecycle["Rules"][1]["Status"] = "Disabled"
    world.forbid_mutations()
    plan = Plan(execute=True)
    http = FakeHttpClient(paused=True)

    _run_suspend(plan, world, http, state_path=tmp_path / "s.json")

    assert plan.actions == []
    assert world.all_mutating_calls == []
    assert http.posts == []
    printed = capsys.readouterr().out
    assert "already paused" in printed
    assert "already Disabled" in printed
    assert "Nothing to do" in printed


def test_a_half_finished_suspend_is_finished_by_re_running(tmp_path):
    """Only the WAF left to remove: exactly one action, and it is the WAF."""
    world = FakeAwsWorld(waf_parameter="true", signups_parameter="true")
    world.lifecycle["Rules"][1]["Status"] = "Disabled"
    plan = Plan(execute=True)

    _run_suspend(plan, world, FakeHttpClient(paused=True), state_path=tmp_path / "s.json")

    assert [a.description for a in plan.actions] == [
        d for d in [a.description for a in plan.actions] if config.WAF_PARAMETER in d
    ]
    assert len(plan.actions) == 1


# --- failure in the middle -----------------------------------------------------------


def test_a_failing_stack_update_stops_and_leaves_the_rest_undone(world, tmp_path):
    world.cloudformation.failures["update_stack"] = RuntimeError("AccessDenied")
    plan = Plan(execute=True)
    with pytest.raises(RuntimeError, match="AccessDenied"):
        _run_suspend(plan, world, FakeHttpClient(), state_path=tmp_path / "s.json")

    # The sign-ups update was attempted; the lifecycle and WAF steps never ran.
    assert world.s3.mutating_calls == []
    assert [call for call in world.cloudformation.calls if call[0] == "update_stack"]


def test_a_session_in_flight_stops_the_suspend_after_the_pause(world, tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "sessions_in_flight", lambda *a, **k: ["sesn_RUNNING"])
    plan = Plan(execute=True)
    with pytest.raises(commands.SuspendAborted, match="still running"):
        _run_suspend(plan, world, FakeHttpClient(), state_path=tmp_path / "s.json")

    # The pause happened (that is what stops the NEXT run); nothing else did.
    assert [a.description for a in plan.actions] == [a.description for a in plan.actions if "pause" in a.description]
    assert world.all_mutating_calls == []


def test_a_stack_mid_update_refuses_before_any_change(world, tmp_path):
    world.stack_status[config.SUBSCRIBERS_STACK] = "UPDATE_IN_PROGRESS"
    plan = Plan(execute=True)
    with pytest.raises(commands.SuspendAborted, match="UPDATE_IN_PROGRESS"):
        _run_suspend(plan, world, FakeHttpClient(), state_path=tmp_path / "s.json")
    assert plan.actions == []
    assert world.all_mutating_calls == []


# --- refusals -------------------------------------------------------------------------


def test_wrong_account_refuses_before_reading_anything_else(world):
    world.sts.responses["get_caller_identity"] = {"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:root"}
    aws = make_aws(Plan(execute=True), world)
    with pytest.raises(AccountMismatchError, match="111122223333"):
        aws.require_expected_account()
    assert world.cloudformation.calls == []


def test_a_stack_without_the_parameter_refuses_with_execute(world, tmp_path):
    del world.stack_parameters[config.MANAGED_AGENT_STACK][config.WAF_PARAMETER]
    plan = Plan(execute=True)
    with pytest.raises(MissingStackParameterError, match="Deploy the parameterized"):
        _run_suspend(plan, world, FakeHttpClient(), state_path=tmp_path / "s.json")
    assert world.all_mutating_calls == []
    assert plan.actions == []


def test_a_stack_without_the_parameter_still_prints_the_plan_in_a_dry_run(world, capsys):
    del world.stack_parameters[config.SUBSCRIBERS_STACK][config.SIGNUPS_PARAMETER]
    plan = Plan(execute=False)
    _run_suspend(plan, world, FakeHttpClient())
    printed = capsys.readouterr().out
    assert "WOULD REFUSE" in printed
    assert "pause" in printed  # the rest of the plan is still shown


# --- the state record (FR-7) -----------------------------------------------------------


def test_the_record_captures_what_resume_needs(world, tmp_path):
    path = tmp_path / "last-suspend.json"
    _run_suspend(Plan(execute=True), world, FakeHttpClient(), state_path=path)

    record = state.read_record(path)
    assert record is not None
    assert record.get("platform", "deploymentId") == DEPLOYMENT_ID
    assert record.get("platform", "agentVersion") == 4
    assert record.get("microvmImage", "latestActiveImageVersion") == "13.0"
    assert record.get("waf", "present") is True
    # The prior lifecycle document, as it was BEFORE the suspend disabled the rule.
    rules = {r["ID"]: r["Status"] for r in record.get("s3Lifecycle", "configuration")["Rules"]}
    assert rules[config.BRIEFS_EXPIRY_RULE_ID] == "Enabled"
    assert record.get("s3Lifecycle", "configuration")["TransitionDefaultMinimumObjectSize"]
    assert record.get("subscriberCounts") == {"confirmed": 4, "pending": 0, "unsubscribed": 0}


def test_the_record_holds_no_secret_value_and_no_personal_data(world, tmp_path):
    path = tmp_path / "last-suspend.json"
    _run_suspend(Plan(execute=True), world, FakeHttpClient(), state_path=path)
    text = path.read_text(encoding="utf-8")
    assert "@" not in text
    assert "SecretString" not in text
    assert "secret:" not in text.lower() or "secretstring" not in text.lower()
    # Secret NAMES are fine and useful; values and ARotation of values are not present.
    assert config.SECRET_NAMES[0] in text


def test_no_secret_value_is_ever_requested(world, tmp_path):
    _run_suspend(Plan(execute=True), world, FakeHttpClient(), state_path=tmp_path / "s.json")
    assert "get_secret_value" not in world.secretsmanager.method_names()
    assert set(world.secretsmanager.method_names()) == {"describe_secret"}


def test_subscriber_reads_are_counts_only(world, tmp_path):
    _run_suspend(Plan(execute=True), world, FakeHttpClient(), state_path=tmp_path / "s.json")
    queries = [kwargs for method, kwargs in world.dynamodb.calls if method == "query"]
    assert queries, "the subscriber counts were never read"
    assert all(kwargs["Select"] == "COUNT" for kwargs in queries)
    assert "scan" not in world.dynamodb.method_names()
