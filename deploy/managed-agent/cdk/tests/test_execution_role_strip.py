"""Tests for the `deliveryDecoupled` flag on MicroVmExecutionRole (ADR-0015 D1/D6,
hardened by ADR-0019 D7).

Flag ON = the D1 strip: delivery capability removed, leaving only env-key + logs + the
two ARN-scoped auth-token reads (FR-1 posture). Since ADR-0019 D7 #1 this is the
**default**, because `cdk.json` commits `"deliveryDecoupled": true` -- so a plain
`cdk deploy` with no flags can no longer silently re-grant Polly/S3/SES/DynamoDB.
Flag explicitly OFF (`-c deliveryDecoupled=false`) = the documented ADR-0015 rollback:
full in-VM delivery grants plus the two secret reads.

Run from `deploy/managed-agent/cdk/` with its own venv (`.venv/bin/python -m pytest`)."""

from __future__ import annotations

import json
from pathlib import Path

import aws_cdk as cdk

from managed_agent.stack import ManagedAgentSandboxStack

_CDK_JSON = Path(__file__).resolve().parent.parent / "cdk.json"

_LEGACY_DELIVERY_SIDS = {
    "PollySynthesis",
    "S3AudioReadWrite",
    "S3ListBriefsPrefix",
    "SesSendFromMschweier",
    "DynamoDBSubscribersQuery",
}
_NEW_SECRET_READ_SIDS = {"ReadDeliveryBearerSecret", "ReadRecentBriefsSigningSecret"}


def committed_context() -> dict:
    """The context a plain `cdk synth`/`cdk deploy` in this directory actually sees.

    `cdk.App(context=...)` does NOT read `cdk.json`, so a test that passes no context is
    testing something no operator can ever run. Reading the committed file is what makes
    "the DEFAULT synth is stripped" (ADR-0019 D7 #1 / PRD AC-11) a real assertion."""
    return dict(json.loads(_CDK_JSON.read_text(encoding="utf-8"))["context"])


def synth_template(context_overrides: dict | None = None) -> dict:
    context = committed_context()
    context.update(context_overrides or {})
    app = cdk.App(context=context)
    stack = ManagedAgentSandboxStack(
        app, "ManagedAgentSandboxStack", env=cdk.Environment(account="740353583786", region="us-east-1")
    )
    return app.synth().get_stack_by_name(stack.stack_name).template


def _execution_role_sids(template: dict) -> set[str]:
    sids: set[str] = set()
    for logical_id, resource in template["Resources"].items():
        if resource["Type"] == "AWS::IAM::Policy" and "MicroVmExecutionRole" in logical_id:
            for statement in resource["Properties"]["PolicyDocument"]["Statement"]:
                if statement.get("Sid"):
                    sids.add(statement["Sid"])
    return sids


def test_cdk_json_commits_delivery_decoupled_true():
    """ADR-0019 D7 #1: the flag lives in the committed configuration, not in operator
    memory. If this file ever loses the key, the deploy trap is back."""
    assert committed_context()["deliveryDecoupled"] is True


def test_default_synth_has_no_delivery_grants(capsys):
    """PRD AC-11: `cdk deploy ManagedAgentSandboxStack` with NO extra flags leaves the
    microVM execution role with zero AWS delivery permissions."""
    sids = _execution_role_sids(synth_template())
    assert not (_LEGACY_DELIVERY_SIDS & sids), f"delivery grants not stripped: {_LEGACY_DELIVERY_SIDS & sids}"
    assert "ReadFeedbackTokenSecret" not in sids
    assert _NEW_SECRET_READ_SIDS <= sids
    assert {"ReadEnvironmentKey", "RuntimeLogs"} <= sids


def test_default_synth_grants_no_polly_ses_or_subscriber_query_anywhere_on_the_role():
    """Belt-and-braces for AC-11, asserted on the ACTIONS rather than the Sids: a future
    edit that renames a Sid must not be able to smuggle delivery capability back in."""
    template = synth_template()
    statements = [
        statement
        for logical_id, resource in template["Resources"].items()
        if resource["Type"] == "AWS::IAM::Policy" and "MicroVmExecutionRole" in logical_id
        for statement in resource["Properties"]["PolicyDocument"]["Statement"]
    ]
    actions: set[str] = set()
    for statement in statements:
        raw = statement.get("Action", [])
        actions.update([raw] if isinstance(raw, str) else raw)
    assert not {a for a in actions if a.startswith(("polly:", "ses:", "dynamodb:"))}
    assert not {a for a in actions if a.startswith("s3:")}
    # And nothing on the role may reference the pipeline bucket at all.
    assert "cowork-polly-tts-740353583786" not in json.dumps(statements)


def test_explicit_cli_false_restores_the_documented_rollback_grants():
    """`-c deliveryDecoupled=false` arrives as the STRING "false" (and `bool("false")` is
    `True`) -- the stack must read it as OFF, or the ADR-0015 rollback silently does
    nothing."""
    sids = _execution_role_sids(synth_template({"deliveryDecoupled": "false"}))
    assert _LEGACY_DELIVERY_SIDS <= sids
    assert _NEW_SECRET_READ_SIDS <= sids
    assert "ReadEnvironmentKey" in sids
    # The optional feedback-secret read rides along with the rollback grants.
    assert "ReadFeedbackTokenSecret" in sids


def test_boolean_false_in_context_also_restores_the_rollback_grants():
    """The same rollback expressed as a real JSON/Python boolean, for a caller that sets
    context programmatically rather than on the command line."""
    assert _LEGACY_DELIVERY_SIDS <= _execution_role_sids(synth_template({"deliveryDecoupled": False}))


def test_new_secret_reads_are_arn_scoped_not_wildcard():
    """The two new grants must be scoped to exactly the two delivery secret names (with a
    `-*` for Secrets Manager's random ARN suffix), never a bare `*`."""
    template = synth_template()
    resources = "".join(
        str(r["Properties"]["PolicyDocument"]["Statement"])
        for lid, r in template["Resources"].items()
        if r["Type"] == "AWS::IAM::Policy" and "MicroVmExecutionRole" in lid
    )
    assert "daily-ai-brief/delivery-bearer-secret-*" in resources
    assert "daily-ai-brief/recent-briefs-read-bearer-secret-*" in resources
