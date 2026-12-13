"""Request shapes, pagination and environment hygiene in `brief_lifecycle.aws`.

Everything here exists because of a reviewer finding:
  * B1 — the lifecycle PUT's top-level `TransitionDefaultMinimumObjectSize`, the
    round-trip diff that has to notice it going missing, and the refusal to rewrite a
    document carrying a field this tool does not know how to re-send;
  * the paginated calls (`ListWebACLs` echoes a `NextMarker` even for one ACL, a
    `Select=COUNT` Query stops at 1 MB examined, `ListObjectsV2` caps at 1,000 keys);
  * the inherited environment variables that redirect calls rather than authenticate them.
"""

from __future__ import annotations

import copy
import io

import pytest
from conftest import LIVE_LIFECYCLE, FakeAwsWorld, FakeClient, make_aws, validate_call

from brief_lifecycle import commands, config
from brief_lifecycle.aws import (
    INHERITED_CREDENTIAL_ENV_VARS,
    INHERITED_ENV_VAR_PREFIXES,
    AwsOps,
    strip_inherited_aws_credentials,
)
from brief_lifecycle.plan import Plan


def _plan() -> Plan:
    return Plan(execute=True, out=io.StringIO())


# --- B1: the request shape ---------------------------------------------------------


def test_the_fakes_would_reject_the_old_broken_put_shape():
    """The regression guard for the guard: passing the GET document as
    `LifecycleConfiguration` must be refused by the validating fake, exactly as the real
    client refuses it."""
    with pytest.raises(AssertionError, match="refuse s3.put_bucket_lifecycle_configuration"):
        validate_call(
            "s3",
            "put_bucket_lifecycle_configuration",
            {"Bucket": config.PIPELINE_BUCKET, "LifecycleConfiguration": copy.deepcopy(LIVE_LIFECYCLE)},
        )


def test_every_mutating_call_this_tool_makes_is_shape_valid():
    """Each mutating request, checked against the real service model (reviewer: "check
    every other mutating call against the real service model")."""
    validate_call(
        "cloudformation",
        "update_stack",
        {
            "StackName": config.MANAGED_AGENT_STACK,
            "UsePreviousTemplate": True,
            "Parameters": [
                {"ParameterKey": config.WAF_PARAMETER, "ParameterValue": "false"},
                {"ParameterKey": "BootstrapVersion", "UsePreviousValue": True},
            ],
            "Capabilities": ["CAPABILITY_IAM", "CAPABILITY_NAMED_IAM", "CAPABILITY_AUTO_EXPAND"],
            "RoleARN": "arn:aws:iam::740353583786:role/cdk-hnb659fds-cfn-exec-role",
        },
    )
    validate_call(
        "s3",
        "put_bucket_lifecycle_configuration",
        {
            "Bucket": config.PIPELINE_BUCKET,
            "LifecycleConfiguration": {"Rules": copy.deepcopy(LIVE_LIFECYCLE["Rules"])},
            "TransitionDefaultMinimumObjectSize": "all_storage_classes_128K",
        },
    )
    validate_call(
        "lambda-microvms",
        "delete_microvm_image_version",
        {"imageIdentifier": config.MICROVM_IMAGE_ARN, "imageVersion": "1.0"},
    )


def test_a_document_with_an_unknown_top_level_field_is_refused_not_silently_dropped(world):
    """If AWS adds a field to the GET response, rewriting the document would drop it.
    Refuse instead -- silently losing a bucket-wide setting is the same class of damage as
    losing the archive."""
    world.lifecycle["SomeFutureBucketWideSetting"] = {"Mode": "whatever"}
    aws = make_aws(_plan(), world)
    with pytest.raises(RuntimeError, match="SomeFutureBucketWideSetting"):
        aws.set_briefs_expiry_status(aws.lifecycle_configuration(), "Disabled")
    assert world.s3.mutating_calls == []


def test_the_round_trip_diff_catches_a_dropped_top_level_field(world):
    """The fingerprint now covers the top-level fields, so an S3 that failed to persist
    `TransitionDefaultMinimumObjectSize` is reported rather than accepted."""

    def _forgetful_put(*, Bucket, LifecycleConfiguration, **_top_level):  # noqa: N803
        world.lifecycle = {"Rules": copy.deepcopy(LifecycleConfiguration["Rules"])}
        return {}

    world.s3.responses["put_bucket_lifecycle_configuration"] = _forgetful_put
    aws = make_aws(_plan(), world)
    with pytest.raises(RuntimeError, match="changed more than the one rule's Status"):
        aws.set_briefs_expiry_status(aws.lifecycle_configuration(), "Disabled")


def test_the_audio_rule_and_the_top_level_field_survive_the_real_replace_semantics(world):
    aws = make_aws(_plan(), world)
    aws.set_briefs_expiry_status(aws.lifecycle_configuration(), "Disabled")

    assert world.lifecycle["TransitionDefaultMinimumObjectSize"] == "all_storage_classes_128K"
    statuses = {rule["ID"]: rule["Status"] for rule in world.lifecycle["Rules"]}
    assert statuses == {config.AUDIO_EXPIRY_RULE_ID: "Enabled", config.BRIEFS_EXPIRY_RULE_ID: "Disabled"}


# --- pagination -----------------------------------------------------------------


def test_the_web_acl_is_found_on_a_later_page():
    """WAFv2 echoes a `NextMarker` even when one page covered everything (verified live),
    so "absent" has to mean "absent from every page" -- otherwise `resume` could refuse
    over a WAF that is actually there."""
    pages = [
        {"WebACLs": [{"Name": "something-else", "Id": "x", "ARN": "arn:x"}], "NextMarker": "something-else"},
        {"WebACLs": [{"Name": config.WEB_ACL_NAME, "Id": "abc", "ARN": "arn:ours"}], "NextMarker": config.WEB_ACL_NAME},
    ]
    calls: list[dict] = []

    def _list(**kwargs):
        calls.append(kwargs)
        return pages[min(len(calls) - 1, len(pages) - 1)]

    client = FakeClient("wafv2", (), {"list_web_acls": _list})
    aws = AwsOps(_plan(), clients={"wafv2": client})

    acl = aws.web_acl()

    assert acl is not None and acl["ARN"] == "arn:ours"
    assert len(calls) == 2
    assert calls[1]["NextMarker"] == "something-else"


def test_web_acl_lookup_stops_on_an_empty_page():
    """A marker that keeps being echoed with no results must not loop forever."""
    client = FakeClient("wafv2", (), {"list_web_acls": lambda **_: {"WebACLs": [], "NextMarker": "stuck"}})
    assert AwsOps(_plan(), clients={"wafv2": client}).web_acl() is None


def test_subscriber_counts_add_up_across_pages():
    pages = [
        {"Count": 2, "LastEvaluatedKey": {"email": {"S": "x"}}},
        {"Count": 3},
    ]
    seen: list[dict] = []

    def _query(**kwargs):
        seen.append(kwargs)
        status_pages = [p for p in pages]
        return status_pages[min(len([s for s in seen if s["ExpressionAttributeValues"] == kwargs["ExpressionAttributeValues"]]) - 1, 1)]

    client = FakeClient("dynamodb", (), {"query": _query})
    counts = AwsOps(_plan(), clients={"dynamodb": client}).subscriber_counts()

    assert counts == {"confirmed": 5, "pending": 5, "unsubscribed": 5}
    assert all(call["Select"] == "COUNT" for call in seen)
    assert any("ExclusiveStartKey" in call for call in seen)


def test_the_archive_listing_follows_the_continuation_token(world):
    pages = [
        {
            "CommonPrefixes": [{"Prefix": f"briefs/2026-01-{day:02d}/"} for day in range(1, 11)],
            "IsTruncated": True,
            "NextContinuationToken": "page2",
        },
        {"CommonPrefixes": [{"Prefix": "briefs/2026-02-01/"}], "IsTruncated": False},
    ]
    calls: list[dict] = []

    def _list(**kwargs):
        calls.append(kwargs)
        return pages[min(len(calls) - 1, 1)]

    world.s3.responses["list_objects_v2"] = _list
    keys, total = commands.recent_archive_keys(make_aws(_plan(), world))

    assert total == 11
    assert keys[-1] == "briefs/2026-02-01/"
    assert len(calls) == 2 and calls[1]["ContinuationToken"] == "page2"


# --- environment hygiene (D9) --------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_SECURITY_TOKEN",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_ENDPOINT_URL",
        "AWS_ENDPOINT_URL_S3",
        "AWS_ENDPOINT_URL_CLOUDFORMATION",
        "AWS_CA_BUNDLE",
        "AWS_CONFIG_FILE",
    ],
)
def test_every_redirecting_or_authenticating_variable_is_stripped(name):
    """An inherited endpoint override is the nastiest of these: every call would go to a
    local mock and `suspend` would report success having changed nothing in the account."""
    environ = {name: "value", "AWS_PROFILE": "default", "PATH": "/usr/bin"}
    removed = strip_inherited_aws_credentials(environ)
    assert removed == [name]
    assert name not in environ
    assert environ["AWS_PROFILE"] == "default"


def test_the_profile_and_region_selection_survive():
    environ = {"AWS_PROFILE": "default", "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1"}
    assert strip_inherited_aws_credentials(environ) == []
    assert environ == {"AWS_PROFILE": "default", "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1"}


def test_the_prefix_list_covers_per_service_endpoint_overrides():
    assert "AWS_ENDPOINT_URL_" in INHERITED_ENV_VAR_PREFIXES
    assert {"AWS_ENDPOINT_URL", "AWS_CA_BUNDLE", "AWS_CONFIG_FILE"} <= set(INHERITED_CREDENTIAL_ENV_VARS)
