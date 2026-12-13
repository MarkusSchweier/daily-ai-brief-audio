"""The state-record guard (B2) and the deployment-identity preflight (H1)."""

from __future__ import annotations

import io
import json

import pytest
from conftest import DEPLOYMENT_ID, FakeAwsWorld, FakeHttpClient, make_aws, make_platform

from brief_lifecycle import commands, config, state
from brief_lifecycle.plan import Plan


def _suspend(world: FakeAwsWorld, http: FakeHttpClient, *, path=None, execute: bool = True) -> Plan:
    plan = Plan(execute=execute, out=io.StringIO())
    aws = make_aws(plan, world)
    platform = make_platform(plan, http)
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)
    commands.suspend(plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, state_path=path)
    return plan


def _suspended_world() -> FakeAwsWorld:
    world = FakeAwsWorld(waf_parameter="false", signups_parameter="true")
    world.lifecycle["Rules"][1]["Status"] = "Disabled"
    return world


# --- B2: the record ----------------------------------------------------------------


def test_a_half_finished_suspend_keeps_the_first_record(tmp_path, capsys):
    """The WAF step failed the first time; the re-run must finish it WITHOUT replacing the
    record, whose whole purpose is to hold the pre-suspension values."""
    path = tmp_path / "last-suspend.json"
    first_world = FakeAwsWorld()
    plan = Plan(execute=True, out=io.StringIO())
    aws = make_aws(plan, first_world)
    platform = make_platform(plan, FakeHttpClient())
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)
    # Let everything up to the WAF succeed, then fail that one call.
    original = first_world._update_stack

    def _fail_on_waf(**kwargs):
        for parameter in kwargs.get("Parameters", []):
            if parameter.get("ParameterKey") == config.WAF_PARAMETER and not parameter.get("UsePreviousValue"):
                raise RuntimeError("AccessDenied on the WAF parameter")
        return original(**kwargs)

    first_world.cloudformation.responses["update_stack"] = _fail_on_waf
    with pytest.raises(RuntimeError, match="AccessDenied"):
        commands.suspend(plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, state_path=path)

    first = json.loads(path.read_text(encoding="utf-8"))
    assert first["waf"]["present"] is True

    # Re-run against the now half-suspended world (sign-ups paused, rule disabled, WAF up).
    half = FakeAwsWorld(waf_parameter="true", signups_parameter="true")
    half.lifecycle["Rules"][1]["Status"] = "Disabled"
    _suspend(half, FakeHttpClient(paused=True), path=path)

    second = json.loads(path.read_text(encoding="utf-8"))
    assert second == first, "the re-run must not have touched the record"
    assert half.stack_parameters[config.MANAGED_AGENT_STACK][config.WAF_PARAMETER] == "false", (
        "the re-run must still have finished the outstanding WAF step"
    )


def test_the_kept_record_is_announced(tmp_path, capsys):
    path = tmp_path / "last-suspend.json"
    _suspend(FakeAwsWorld(), FakeHttpClient(), path=path)
    out = io.StringIO()
    plan = Plan(execute=True, out=out)
    world = _suspended_world()
    aws = make_aws(plan, world)
    platform = make_platform(plan, FakeHttpClient(paused=True))
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)
    commands.suspend(plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, state_path=path)

    printed = out.getvalue()
    assert "keeping the existing record" in printed
    assert "SUSPENDED" in printed


def test_an_active_system_re_takes_the_record(tmp_path):
    """With no suspension in effect, re-recording is right: it refreshes versions and
    parameter values that may have moved since the last capture."""
    path = tmp_path / "last-suspend.json"
    path.write_text(json.dumps({"capturedAt": "2020-01-01T00:00:00Z", "stale": True}), encoding="utf-8")

    _suspend(FakeAwsWorld(), FakeHttpClient(), path=path)

    record = json.loads(path.read_text(encoding="utf-8"))
    assert "stale" not in record
    assert record["platform"]["deploymentId"] == DEPLOYMENT_ID


def test_a_dry_run_never_writes_a_record(tmp_path):
    path = tmp_path / "last-suspend.json"
    _suspend(FakeAwsWorld(), FakeHttpClient(), path=path, execute=False)
    assert not path.exists()


# --- H1: the deployment identity ------------------------------------------------


def test_an_archived_deployment_id_aborts_before_anything_changes(tmp_path):
    world = FakeAwsWorld()
    world.forbid_mutations()
    http = FakeHttpClient(routes={f"GET /v1/deployments/{DEPLOYMENT_ID}": {
        "id": DEPLOYMENT_ID,
        "status": "archived",
        "archived_at": "2026-11-01T00:00:00Z",
        "environment_id": "env_TEST",
        "agent": {"id": "agent_TEST", "version": 4},
        "schedule": {"expression": "7 6 * * 1-5", "timezone": "Europe/Berlin", "upcoming_runs_at": []},
    }})
    with pytest.raises(commands.SuspendAborted, match="_live_deployment_id"):
        _suspend(world, http, path=tmp_path / "s.json")
    assert world.all_mutating_calls == []
    assert http.posts == []


def test_a_deployment_without_a_cron_schedule_aborts(tmp_path):
    world = FakeAwsWorld()
    world.forbid_mutations()
    http = FakeHttpClient(routes={f"GET /v1/deployments/{DEPLOYMENT_ID}": {
        "id": DEPLOYMENT_ID,
        "status": "active",
        "archived_at": None,
        "environment_id": "env_TEST",
        "agent": {"id": "agent_TEST", "version": 4},
        "schedule": None,
    }})
    with pytest.raises(commands.SuspendAborted, match="no cron schedule"):
        _suspend(world, http, path=tmp_path / "s.json")
    assert http.posts == []


def test_another_scheduled_deployment_with_upcoming_runs_aborts(tmp_path):
    """Pausing ours while a second one keeps firing would remove the WAF from a live
    pipeline — the worst outcome this tool could produce."""
    world = FakeAwsWorld()
    world.forbid_mutations()
    http = FakeHttpClient()
    http.live_deployments = [
        {
            "id": DEPLOYMENT_ID,
            "status": "active",
            "archived_at": None,
            "schedule": {"expression": "7 6 * * 1-5", "upcoming_runs_at": ["2026-12-14T05:07:00Z"]},
        },
        {
            "id": "depl_SHADOW",
            "name": "forgotten-cut-over",
            "status": "active",
            "archived_at": None,
            "schedule": {"expression": "7 6 * * 1-5", "upcoming_runs_at": ["2026-12-14T05:07:00Z"]},
        },
    ]
    with pytest.raises(commands.SuspendAborted, match="depl_SHADOW"):
        _suspend(world, http, path=tmp_path / "s.json")
    assert world.all_mutating_calls == []
    assert http.posts == []


def test_an_archived_sibling_with_no_upcoming_runs_is_fine(tmp_path):
    world = FakeAwsWorld()
    http = FakeHttpClient()
    http.live_deployments = [
        {
            "id": DEPLOYMENT_ID,
            "status": "active",
            "archived_at": None,
            "schedule": {"expression": "7 6 * * 1-5", "upcoming_runs_at": ["2026-12-14T05:07:00Z"]},
        },
        {"id": "depl_OLD", "status": "archived", "archived_at": "2026-10-17T00:00:00Z", "schedule": None},
    ]
    _suspend(world, http, path=tmp_path / "s.json")
    assert f"/v1/deployments/{DEPLOYMENT_ID}/pause" in http.posts


def test_an_active_deployment_with_no_upcoming_runs_aborts(tmp_path):
    """"Active but never fires" means the id is probably stale."""
    world = FakeAwsWorld()
    world.forbid_mutations()
    http = FakeHttpClient(routes={f"GET /v1/deployments/{DEPLOYMENT_ID}": {
        "id": DEPLOYMENT_ID,
        "status": "active",
        "archived_at": None,
        "environment_id": "env_TEST",
        "agent": {"id": "agent_TEST", "version": 4},
        "schedule": {"expression": "7 6 * * 1-5", "timezone": "Europe/Berlin", "upcoming_runs_at": []},
    }})
    with pytest.raises(commands.SuspendAborted, match="no upcoming runs"):
        _suspend(world, http, path=tmp_path / "s.json")


def test_an_already_paused_deployment_passes_the_identity_check(tmp_path):
    """Re-running a suspend must not trip over its own pause."""
    plan = _suspend(_suspended_world(), FakeHttpClient(paused=True), path=tmp_path / "s.json")
    assert plan.actions == []


# --- H1: the pause is verified, not assumed ---------------------------------------


def test_a_pause_that_does_not_take_stops_before_the_waf_comes_off(tmp_path):
    world = FakeAwsWorld()
    http = FakeHttpClient()
    http.pause_actually_works = False  # the API accepts it; the schedule stays live

    with pytest.raises(commands.SuspendAborted, match="still reports status"):
        _suspend(world, http, path=tmp_path / "s.json")

    assert f"/v1/deployments/{DEPLOYMENT_ID}/pause" in http.posts
    # Nothing after the pause ran: sign-ups still open, rule still enabled, WAF still on.
    assert world.stack_parameters[config.SUBSCRIBERS_STACK][config.SIGNUPS_PARAMETER] == "false"
    assert world.stack_parameters[config.MANAGED_AGENT_STACK][config.WAF_PARAMETER] == "true"
    assert world.s3.mutating_calls == []


def test_a_successful_pause_is_confirmed_by_a_re_read(tmp_path):
    world = FakeAwsWorld()
    http = FakeHttpClient()
    plan = _suspend(world, http, path=tmp_path / "s.json")

    assert http.calls.count(("GET", f"/v1/deployments/{DEPLOYMENT_ID}")) >= 2, "the pause was not re-read"
    assert len(plan.actions) == 4
