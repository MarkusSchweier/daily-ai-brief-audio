"""Reviewer-added tests for the defects found reviewing ADR-0019 / PRD suspend-resume.

Each test was written as `xfail(strict=True)` -- the assertion the fix has to satisfy,
not a description of the behaviour at the time. **All four defects are now fixed and
every `xfail` marker has been removed**, so these are ordinary regression tests: each one
fails if its defect comes back. The fix is noted above each test, and the detail is in
the docstring of the function it covers.

  1. the `briefs/` expiry flip does not survive botocore's own parameter validation
     against the LIVE bucket's document shape (blocking: the data-loss step never runs)
  2. a second `suspend --execute` overwrites the pre-suspension record with
     already-suspended values (FR-7/AC-2)
  3. a REFUSED `resume` leaves sign-ups open while the pipeline stays paused
     (FR-6/AC-6 -- the sign-up trap the PRD exists to close)
  4. a `--test-run` that ends its turn without writing a brief still counts as proof
"""

from __future__ import annotations

import copy
import io
import json

import pytest
from botocore.session import get_session
from botocore.validate import ParamValidator
from conftest import (
    DEPLOYMENT_ID,
    LIVE_LIFECYCLE,
    FakeAwsWorld,
    FakeHttpClient,
    make_aws,
    make_platform,
)

from brief_lifecycle import commands, config
from brief_lifecycle.aws import AwsOps
from brief_lifecycle.plan import Plan
from brief_lifecycle.platform_api import TestRunResult as _TestRunResult

_S3_MODEL = get_session().get_service_model("s3")
_PUT_LIFECYCLE = _S3_MODEL.operation_model("PutBucketLifecycleConfiguration")


def _validate_put(**kwargs) -> str:
    """botocore's own client-side validation for PutBucketLifecycleConfiguration.

    No credentials, no network: the same validator the real client runs before signing,
    which is what the hand-written fake in conftest.py cannot do."""
    report = ParamValidator().validate(kwargs, _PUT_LIFECYCLE.input_shape)
    return report.generate_report() if report.has_errors() else ""


class _ValidatingS3:
    """An S3 fake that rejects what the real client would reject."""

    def __init__(self, document: dict):
        self.document = copy.deepcopy(document)
        self.puts: list[dict] = []

    def get_bucket_lifecycle_configuration(self, **_kwargs):
        return {**copy.deepcopy(self.document), "ResponseMetadata": {}}

    def put_bucket_lifecycle_configuration(self, **kwargs):
        errors = _validate_put(**kwargs)
        if errors:
            raise AssertionError(f"the real boto3 client would refuse this call:\n{errors}")
        self.puts.append(kwargs)
        rules = copy.deepcopy(kwargs["LifecycleConfiguration"]["Rules"])
        kept = kwargs.get("TransitionDefaultMinimumObjectSize")
        self.document = {"Rules": rules}
        if kept is not None:
            self.document["TransitionDefaultMinimumObjectSize"] = kept
        return {}


# --- 1. the lifecycle PUT (BLOCKING) ------------------------------------------------


# FIXED (B1): `TransitionDefaultMinimumObjectSize` is now sent as the top-level parameter
# it is, and the round-trip fingerprint covers it. The fakes in conftest.py validate every
# call against the real service model, so this class of defect cannot return silently.
def test_the_briefs_expiry_flip_passes_botocores_own_parameter_validation():
    s3 = _ValidatingS3(LIVE_LIFECYCLE)
    plan = Plan(execute=True, out=io.StringIO())
    aws = AwsOps(plan, clients={"s3": s3})

    aws.set_briefs_expiry_status(aws.lifecycle_configuration(), "Disabled")

    assert AwsOps.briefs_rule_status(s3.document) == "Disabled"
    # ... and the field the whole exercise exists to protect is still set, which only
    # works if it is sent as the top-level parameter.
    assert s3.document.get("TransitionDefaultMinimumObjectSize") == "all_storage_classes_128K"
    assert s3.puts[0].get("TransitionDefaultMinimumObjectSize") == "all_storage_classes_128K"


# FIXED (B1), exercised through the full `suspend --execute` path.
def test_suspend_reaches_the_end_against_a_parameter_validating_s3_client(tmp_path):
    world = FakeAwsWorld()
    clients = dict(world.clients)
    clients["s3"] = _ValidatingS3(LIVE_LIFECYCLE)
    plan = Plan(execute=True, out=io.StringIO())
    aws = AwsOps(plan, clients=clients)
    platform = make_platform(plan, FakeHttpClient())
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)

    commands.suspend(plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, state_path=tmp_path / "s.json")

    assert AwsOps.briefs_rule_status(clients["s3"].document) == "Disabled"


# --- 2. the state record must not be overwritten by a re-run ------------------------


# FIXED (B2): the record is written only when the system is ACTIVE or no record exists;
# otherwise the existing one is kept and `suspend` says so.
def test_a_second_suspend_does_not_overwrite_the_pre_suspension_record(tmp_path):
    path = tmp_path / "last-suspend.json"

    active = FakeAwsWorld()
    plan = Plan(execute=True, out=io.StringIO())
    aws = make_aws(plan, active)
    platform = make_platform(plan, FakeHttpClient())
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)
    commands.suspend(plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, state_path=path)
    first = json.loads(path.read_text(encoding="utf-8"))
    assert first["waf"]["present"] is True, "sanity: the first record is the ACTIVE state"

    suspended = FakeAwsWorld(waf_parameter="false", signups_parameter="true")
    suspended.lifecycle["Rules"][1]["Status"] = "Disabled"
    plan2 = Plan(execute=True, out=io.StringIO())
    aws2 = make_aws(plan2, suspended)
    platform2 = make_platform(plan2, FakeHttpClient(paused=True))
    live2 = commands.gather(aws2, platform2, deployment_id=DEPLOYMENT_ID)
    commands.suspend(plan2, aws2, platform2, live2, deployment_id=DEPLOYMENT_ID, state_path=path)

    second = json.loads(path.read_text(encoding="utf-8"))
    assert second["waf"]["present"] is True
    assert second["stacks"][config.MANAGED_AGENT_STACK]["parameters"][config.WAF_PARAMETER] == "true"
    assert [rule["Status"] for rule in second["s3Lifecycle"]["configuration"]["Rules"]] == ["Enabled", "Enabled"]


# --- 3. a refused resume must not leave sign-ups open -------------------------------


# FIXED (B3): sign-ups are re-opened only after the gate, directly before the unpause.
# The WAF still comes back before the gate (one of the checks is "the ACL is associated"),
# and that check now retries for WAFv2's eventual consistency on the reused name.
def test_a_refused_resume_leaves_signups_paused():
    world = FakeAwsWorld(waf_parameter="false", signups_parameter="true")
    world.lifecycle["Rules"][1]["Status"] = "Disabled"
    world.waf_recreate_works = False  # the ACL does not come back -> the gate FAILS
    plan = Plan(execute=True, out=io.StringIO())
    aws = make_aws(plan, world)
    http = FakeHttpClient(paused=True)
    platform = make_platform(plan, http)
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)

    with pytest.raises(commands.ResumeRefused):
        commands.resume(plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, sleep_fn=lambda _s: None)

    assert "/unpause" not in "".join(http.posts), "sanity: nothing was unpaused"
    assert world.stack_parameters[config.SUBSCRIBERS_STACK][config.SIGNUPS_PARAMETER] == "true", (
        "a resume that refused to start the pipeline must not have opened the public sign-up form"
    )


# --- 4. a test run that produced no brief must not count as proof -------------------


# FIXED (H2): the Test run check asserts the artifacts — today's dated brief plus
# listening-script.txt, candidates.json and source-usage.json — not just the stop reason.
def test_a_test_run_without_a_brief_file_blocks_the_resume(monkeypatch):
    world = FakeAwsWorld(waf_parameter="false", signups_parameter="true")
    world.lifecycle["Rules"][1]["Status"] = "Disabled"
    plan = Plan(execute=True, out=io.StringIO())
    aws = make_aws(plan, world)
    http = FakeHttpClient(paused=True, webhook_state="disabled")
    platform = make_platform(plan, http)
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)

    monkeypatch.setattr(
        platform,
        "run_no_delivery_test",
        lambda **_kwargs: _TestRunResult(
            deployment_id="depl_TEMP",
            session_id="sesn_TEST",
            final_stop_reason="end_turn",
            files_written=[],  # nothing was produced
            successful_fetches=0,
            rejected_fetches=0,
            declined_requests=0,
            archived=True,
        ),
    )

    results = commands.run_resume_checks(
        plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, confirm_webhook=False, test_run=True,
        sleep_fn=lambda _s: None,
    )
    by_name = {result.name: result for result in results}
    assert by_name["Test run"].blocks_resume, "a run that wrote no brief is not proof that the pipeline works"
