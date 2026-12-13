"""The smaller review items: non-idempotent POSTs, leftover test deployments, the CLI's
error mapping and exit codes, the paused-plus-expiring warning, ARN redaction in `status`,
and numeric version comparison."""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

import httpx
import pytest
from botocore.exceptions import ClientError, ParamValidationError
from conftest import DEPLOYMENT_ID, FakeAwsWorld, FakeHttpClient, make_aws, make_platform

from brief_lifecycle import commands, config, state
from brief_lifecycle.plan import Plan
from brief_lifecycle.platform_api import TEST_RUN_DEPLOYMENT_PREFIX, build_no_delivery_prompt

_BRIEF_PY = Path(__file__).resolve().parent.parent / "brief.py"


def _load_cli():
    spec = importlib.util.spec_from_file_location("brief_cli_also_fix", _BRIEF_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_cli(monkeypatch, argv, *, world, http) -> int:
    cli = _load_cli()
    monkeypatch.setattr(cli, "build_session", lambda profile=None: None)
    monkeypatch.setattr(cli, "AwsOps", lambda plan, session=None: make_aws(plan, world))
    monkeypatch.setattr(cli, "PlatformOps", lambda plan: make_platform(plan, http))
    monkeypatch.setattr(cli.config, "live_deployment_id", lambda: DEPLOYMENT_ID)
    return cli.main(argv)


# --- non-idempotent POSTs are not retried ------------------------------------------


@pytest.mark.parametrize(
    "url",
    ["/v1/deployments", f"/v1/deployments/{DEPLOYMENT_ID}/run"],
)
def test_creating_a_deployment_or_starting_a_run_is_never_retried(url):
    """A reset after the server already handled the request would otherwise leak a second
    temporary deployment, or start a second concurrent agent run."""
    attempts = {"n": 0}

    class ResettingClient(FakeHttpClient):
        def request(self, method, url_, **kwargs):
            if method == "POST" and url_ == url:
                attempts["n"] += 1
                raise httpx.ConnectError("connection reset")
            return super().request(method, url_, **kwargs)

    platform = make_platform(Plan(execute=True, out=io.StringIO()), ResettingClient(), sleep_calls=[])
    with pytest.raises(httpx.ConnectError):
        platform._request("POST", url)
    assert attempts["n"] == 1


@pytest.mark.parametrize("suffix", ["pause", "unpause", "archive"])
def test_idempotent_state_calls_are_still_retried(suffix):
    attempts = {"n": 0}

    class FlakyOnce(FakeHttpClient):
        def request(self, method, url_, **kwargs):
            if method == "POST" and url_.endswith(suffix):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise httpx.ConnectError("connection reset")
            return super().request(method, url_, **kwargs)

    platform = make_platform(Plan(execute=True, out=io.StringIO()), FlakyOnce(), sleep_calls=[])
    platform._request("POST", f"/v1/deployments/{DEPLOYMENT_ID}/{suffix}")
    assert attempts["n"] == 2


# --- leftover temporary deployments -------------------------------------------------


def test_a_leftover_test_deployment_is_archived_before_a_new_run():
    http = FakeHttpClient()
    http.live_deployments = [
        {"id": DEPLOYMENT_ID, "name": "daily-ai-brief-scheduled", "archived_at": None},
        {"id": "depl_LEFTOVER", "name": f"{TEST_RUN_DEPLOYMENT_PREFIX}20261212-091500", "archived_at": None},
    ]
    http.session_events = [
        {"type": "agent.tool_use", "id": "w1", "name": "write", "input": {"file_path": "/workspace/AI Brief - x.md"}},
        {"type": "session.status_idle", "stop_reason": {"type": "end_turn"}},
    ]
    platform = make_platform(Plan(execute=True, out=io.StringIO()), http)

    platform.run_no_delivery_test(
        agent_id="agent_TEST",
        agent_version=4,
        environment_id="env_TEST",
        task_prompt=build_no_delivery_prompt(config.production_initial_prompt()),
        deployment_name=f"{TEST_RUN_DEPLOYMENT_PREFIX}now",
    )

    assert "/v1/deployments/depl_LEFTOVER/archive" in http.posts
    assert "/v1/deployments/depl_TEMP/archive" in http.posts
    # The PRODUCTION deployment is never archived.
    assert f"/v1/deployments/{DEPLOYMENT_ID}/archive" not in http.posts


def test_the_production_deployment_is_never_mistaken_for_a_leftover():
    http = FakeHttpClient()
    http.live_deployments = [{"id": DEPLOYMENT_ID, "name": "daily-ai-brief-scheduled-haiku", "archived_at": None}]
    platform = make_platform(Plan(execute=True, out=io.StringIO()), http)
    assert platform.archive_leftover_test_deployments() == []
    assert http.posts == []


def test_a_dry_run_archives_nothing():
    http = FakeHttpClient()
    http.live_deployments = [
        {"id": "depl_LEFTOVER", "name": f"{TEST_RUN_DEPLOYMENT_PREFIX}old", "archived_at": None}
    ]
    platform = make_platform(Plan(execute=False, out=io.StringIO()), http)
    platform.run_no_delivery_test(
        agent_id="a",
        agent_version=None,
        environment_id="e",
        task_prompt=build_no_delivery_prompt(config.production_initial_prompt()),
        deployment_name="x",
    )
    assert http.posts == []


# --- the CLI's error mapping -------------------------------------------------------


def test_an_aws_client_error_is_reported_with_the_stack_events_command(monkeypatch, capsys):
    world = FakeAwsWorld()
    world.cloudformation.failures["update_stack"] = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "not authorized to perform: cloudformation:UpdateStack"}},
        "UpdateStack",
    )

    code = _run_cli(monkeypatch, ["suspend", "--execute"], world=world, http=FakeHttpClient())

    captured = capsys.readouterr().err
    assert code == 5
    assert "STOPPED: AWS call failed" in captured
    assert "AccessDenied" in captured
    assert "describe-stack-events" in captured
    assert config.MANAGED_AGENT_STACK in captured and config.SUBSCRIBERS_STACK in captured
    assert "re-run `suspend` when fixed" in captured


def test_a_parameter_validation_error_is_mapped_too(monkeypatch, capsys):
    world = FakeAwsWorld()
    world.s3.failures["put_bucket_lifecycle_configuration"] = ParamValidationError(report="bad shape")

    code = _run_cli(monkeypatch, ["suspend", "--execute"], world=world, http=FakeHttpClient())

    assert code == 5
    assert "STOPPED: AWS call failed" in capsys.readouterr().err


def test_a_platform_http_error_is_mapped(monkeypatch, capsys):
    world = FakeAwsWorld()
    http = FakeHttpClient()
    http.fail_on[f"POST /v1/deployments/{DEPLOYMENT_ID}/pause"] = httpx.ConnectError("no route to host")

    code = _run_cli(monkeypatch, ["suspend", "--execute"], world=world, http=http)

    captured = capsys.readouterr().err
    assert code == 6
    assert "Anthropic Platform call failed" in captured
    assert "nothing after this step ran".lower() in captured.lower()


def test_the_prune_confirmation_refusal_has_its_own_exit_code(monkeypatch, capsys):
    world = FakeAwsWorld()
    world.forbid_mutations()
    code = _run_cli(monkeypatch, ["prune-images", "--execute"], world=world, http=FakeHttpClient())
    assert code == 8
    assert "REFUSED" in capsys.readouterr().err
    assert world.all_mutating_calls == []


def test_keep_zero_is_a_refusal_not_a_traceback(monkeypatch, capsys):
    world = FakeAwsWorld()
    world.forbid_mutations()
    code = _run_cli(
        monkeypatch,
        ["prune-images", "--execute", "--keep", "0", "--confirm", commands.PRUNE_CONFIRMATION_PHRASE],
        world=world,
        http=FakeHttpClient(),
    )
    assert code == 8
    assert "at least 1" in capsys.readouterr().err


def test_describe_error_is_short_and_names_the_operation():
    message = commands.describe_error(
        ClientError({"Error": {"Code": "ValidationError", "Message": "No updates"}}, "UpdateStack")
    )
    assert message.startswith("UpdateStack: ValidationError")


# --- status: the dangerous combination, and the caller ARN -------------------------


def test_status_warns_when_paused_while_the_archive_is_still_expiring(capsys):
    """Paused + expiry enabled = the archive drains away with nothing replacing it."""
    world = FakeAwsWorld(waf_parameter="false", signups_parameter="true")  # rule left Enabled
    plan = Plan(execute=False)
    aws = make_aws(plan, world)
    platform = make_platform(plan, FakeHttpClient(paused=True))
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)

    commands.status(plan, live)

    out = capsys.readouterr().out
    assert "*** WARNING" in out
    assert "still being deleted" in out or "still" in out
    assert "normal while active" not in out


def test_status_does_not_warn_when_the_expiry_is_off(capsys):
    world = FakeAwsWorld(waf_parameter="false", signups_parameter="true")
    world.lifecycle["Rules"][1]["Status"] = "Disabled"
    plan = Plan(execute=False)
    aws = make_aws(plan, world)
    platform = make_platform(plan, FakeHttpClient(paused=True))
    commands.status(plan, commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID))
    out = capsys.readouterr().out
    assert "*** WARNING" not in out
    assert "archive expiry is OFF" in out


def test_status_redacts_an_sso_caller_arn(capsys):
    world = FakeAwsWorld()
    world.sts.responses["get_caller_identity"] = {
        "Account": config.AWS_ACCOUNT_ID,
        "Arn": f"arn:aws:sts::{config.AWS_ACCOUNT_ID}:assumed-role/AWSReservedSSO_Admin/person@example.com",
    }
    plan = Plan(execute=False)
    aws = make_aws(plan, world)
    platform = make_platform(plan, FakeHttpClient())
    commands.status(plan, commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID))

    out = capsys.readouterr().out
    assert "person@example.com" not in out
    assert "<redacted>" in out


# --- version comparison -------------------------------------------------------


def test_versions_compare_numerically_not_lexically_or_as_floats():
    assert state.version_key("13.0") > state.version_key("9.0")
    assert state.version_key("10.2") > state.version_key("10.1")
    assert state.version_key("1.2.3") > state.version_key("1.2.2")  # float() would raise
    assert state.version_key("2.0") == state.version_key("2.0")


def test_a_pruned_image_is_reported_as_older_in_the_comparison():
    record = state.StateRecord({"microvmImage": {"latestActiveImageVersion": "13.0"}})
    differences = state.compare(record, {"microvmImage": {"latestActiveImageVersion": "9.0"}})
    assert any("OLDER" in difference for difference in differences)


def test_a_rebuilt_image_is_reported_as_newer():
    record = state.StateRecord({"microvmImage": {"latestActiveImageVersion": "13.0"}})
    differences = state.compare(record, {"microvmImage": {"latestActiveImageVersion": "14.0"}})
    assert any("NEWER" in difference and "--test-run" in difference for difference in differences)


def test_image_versions_are_listed_newest_last(world):
    aws = make_aws(Plan(execute=False, out=io.StringIO()), world)
    versions = [item["imageVersion"] for item in aws.image_versions()]
    assert versions[-1] == "13.0"
    assert versions.index("9.0") < versions.index("10.0")


# --- test hygiene: the committed record is not writable from a test -----------------


def test_no_test_can_write_the_real_state_file(tmp_path):
    """Regression: a suspend test without an explicit `state_path` wrote the repo's
    committed `state/last-suspend.json` with fake data, and it got committed. The autouse
    fixture in conftest.py redirects `config.STATE_FILE` for every test; this asserts the
    redirect is actually in effect."""
    assert "pytest-of-" in str(config.STATE_FILE), str(config.STATE_FILE)
    assert "deploy/lifecycle/state/last-suspend.json" not in str(config.STATE_FILE)


def test_a_suspend_without_an_explicit_path_writes_only_the_redirected_file(monkeypatch):
    world = FakeAwsWorld()
    plan = Plan(execute=True, out=io.StringIO())
    aws = make_aws(plan, world)
    platform = make_platform(plan, FakeHttpClient())
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)

    commands.suspend(plan, aws, platform, live, deployment_id=DEPLOYMENT_ID)

    assert config.STATE_FILE.is_file()
    assert not (Path(__file__).resolve().parent.parent / "state" / "last-suspend.json").exists()
