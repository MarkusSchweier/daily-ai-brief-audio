"""The AWS half of the hibernation tool: CloudFormation parameters, the pipeline
bucket's lifecycle configuration, the WAF, the microVM image versions, secret metadata
and the subscriber counts (ADR-0019 D1/D2/D4/D5/D8/D9).

Everything that MUTATES goes through `Plan.act()` (see `plan.py`), so a dry run makes
zero mutating API calls -- not "a mutating call with a dry-run flag", none at all.

Credentials: ambient. The repo's standing convention is to strip inherited static keys
and use a named profile (`env -u AWS_ACCESS_KEY_ID ... AWS_PROFILE=default aws ...`);
`strip_inherited_aws_credentials()` does the same thing in-process, so the tool cannot
accidentally act as some other identity a parent shell happened to export.

This module NEVER calls `secretsmanager:GetSecretValue` (D9) and never prints a secret
value -- only names, ARNs and metadata.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import boto3
from botocore.exceptions import ClientError

from . import config
from .plan import Plan

#: Static-credential environment variables a parent shell may have exported. They would
#: silently override the profile, so they are removed before any client is built.
INHERITED_CREDENTIAL_ENV_VARS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
    "AWS_SHARED_CREDENTIALS_FILE",
)

_NO_UPDATES_MESSAGE = "No updates are to be performed"


class AccountMismatchError(RuntimeError):
    """The ambient credentials do not resolve to the expected account (D5)."""


class MissingStackParameterError(RuntimeError):
    """A stack has not been deployed with the hibernation parameter yet.

    Raised BEFORE anything is changed: `update-stack --use-previous-template` against a
    template that has no such parameter fails anyway, and doing it halfway through a
    suspend would leave a half-suspended system for no reason.
    """


def strip_inherited_aws_credentials(environ: dict[str, str] | None = None) -> list[str]:
    """Remove inherited static AWS credentials from the process environment.

    Returns the names actually removed, so the caller can say so out loud -- silently
    changing which identity a deploy tool runs as is exactly the kind of surprise this
    repo's `env -u ...` convention exists to prevent."""
    env = os.environ if environ is None else environ
    removed = [name for name in INHERITED_CREDENTIAL_ENV_VARS if env.get(name)]
    for name in removed:
        env.pop(name, None)
    return removed


def build_session(profile: str | None = None, region: str | None = None) -> boto3.Session:
    """A boto3 session on the operator's own credentials (D9).

    `AWS_PROFILE` wins if set; otherwise the repo's `default` profile. Note that
    `default` currently resolves to the account ROOT identity -- see the README for the
    scoped least-privilege policy this tool should be run under instead."""
    profile_name = profile or os.environ.get("AWS_PROFILE") or config.DEFAULT_AWS_PROFILE
    return boto3.Session(profile_name=profile_name, region_name=region or config.AWS_REGION)


@dataclass
class StackState:
    name: str
    status: str
    parameters: dict[str, str]
    capabilities: list[str] = field(default_factory=list)
    role_arn: str | None = None
    outputs: dict[str, str] = field(default_factory=dict)


class AwsOps:
    """Thin, explicit wrapper over the handful of AWS calls this tool makes.

    Clients are injectable so the tests can pass fakes that record every call and fail
    loudly on an unexpected one (there is no moto coverage for `lambda-microvms`)."""

    def __init__(self, plan: Plan, *, clients: dict[str, Any] | None = None, session: boto3.Session | None = None):
        self._plan = plan
        self._given = dict(clients or {})
        self._session = session
        self._cache: dict[str, Any] = {}

    # -- client plumbing ----------------------------------------------------------
    def client(self, name: str) -> Any:
        if name in self._given:
            return self._given[name]
        if name not in self._cache:
            if self._session is None:
                self._session = build_session()
            self._cache[name] = self._session.client(name)
        return self._cache[name]

    # -- identity ------------------------------------------------------------------
    def caller_identity(self) -> dict[str, str]:
        return self.client("sts").get_caller_identity()

    def require_expected_account(self) -> str:
        """D5: refuse to proceed unless the credentials resolve to the expected account,
        before any other read."""
        identity = self.caller_identity()
        account = identity.get("Account", "")
        if account != config.AWS_ACCOUNT_ID:
            raise AccountMismatchError(
                f"active AWS account is {account or '<unknown>'}, expected {config.AWS_ACCOUNT_ID}. "
                "Select the right profile (AWS_PROFILE) and re-run; nothing was read or changed."
            )
        return identity.get("Arn", "")

    # -- CloudFormation --------------------------------------------------------------
    def stack_state(self, stack_name: str) -> StackState:
        response = self.client("cloudformation").describe_stacks(StackName=stack_name)
        stack = response["Stacks"][0]
        return StackState(
            name=stack["StackName"],
            status=stack["StackStatus"],
            parameters={p["ParameterKey"]: p.get("ParameterValue", "") for p in stack.get("Parameters", [])},
            capabilities=list(stack.get("Capabilities", []) or []),
            role_arn=stack.get("RoleARN"),
            outputs={o["OutputKey"]: o.get("OutputValue", "") for o in stack.get("Outputs", []) or []},
        )

    @staticmethod
    def _missing_parameter_message(stack: StackState, parameter: str) -> str:
        return (
            f"stack {stack.name} has no `{parameter}` parameter yet. Deploy the parameterized "
            f"stack once first (`cdk deploy {stack.name}` from its own app directory, with the "
            "defaults, which equal today's live state), then re-run. Nothing was changed."
        )

    def require_parameter_present(self, stack: StackState, parameter: str) -> str:
        if parameter not in stack.parameters:
            raise MissingStackParameterError(self._missing_parameter_message(stack, parameter))
        return stack.parameters[parameter]

    def check_parameter_present(self, stack: StackState, parameter: str) -> bool:
        """Preflight form of `require_parameter_present`.

        With `--execute` a missing parameter is a hard refusal BEFORE anything changes.
        In a dry run it is reported as "would refuse" and the rest of the plan is still
        printed -- the whole point of the dry run is to review the plan, including
        before the parameterized stacks have been deployed for the first time."""
        if parameter in stack.parameters:
            return True
        if self._plan.execute:
            raise MissingStackParameterError(self._missing_parameter_message(stack, parameter))
        self._plan.say(f"  - WOULD REFUSE: {self._missing_parameter_message(stack, parameter)}")
        return False

    def set_stack_parameter(self, stack: StackState, parameter: str, value: str) -> bool:
        """Flip one parameter with `update-stack --use-previous-template` (D1).

        Every OTHER parameter is sent as `UsePreviousValue`, the template is the
        already-deployed one, and the stack's existing capabilities and execution role
        are reused -- so CloudFormation touches only the conditioned resources: no asset
        is built, nothing is uploaded, neither Node nor pip is needed.

        Returns True if a change was made, False if the parameter already had this value
        (idempotence, FR-8) or if CloudFormation reported nothing to do."""
        if not self.check_parameter_present(stack, parameter):
            return False
        current = stack.parameters[parameter]
        if current == value:
            self._plan.note(f"{stack.name}: {parameter} is already {value!r} — nothing to do")
            return False

        parameters = [
            {"ParameterKey": key, "ParameterValue": value}
            if key == parameter
            else {"ParameterKey": key, "UsePreviousValue": True}
            for key in stack.parameters
        ]
        request: dict[str, Any] = {
            "StackName": stack.name,
            "UsePreviousTemplate": True,
            "Parameters": parameters,
        }
        if stack.capabilities:
            request["Capabilities"] = stack.capabilities
        if stack.role_arn:
            request["RoleARN"] = stack.role_arn

        def _apply() -> None:
            cfn = self.client("cloudformation")
            try:
                cfn.update_stack(**request)
            except ClientError as exc:
                if _NO_UPDATES_MESSAGE in str(exc):
                    # Already in the requested state as far as CloudFormation is
                    # concerned -- success, not failure (FR-8/AC-2).
                    self._plan.note(f"{stack.name}: CloudFormation reported no updates to perform")
                    return
                raise
            waiter = cfn.get_waiter("stack_update_complete")
            waiter.wait(StackName=stack.name, WaiterConfig={"Delay": 10, "MaxAttempts": 90})

        self._plan.act(
            f"{stack.name}: set {parameter}={value} "
            f"(update-stack --use-previous-template, all other parameters UsePreviousValue"
            + (f", RoleARN={stack.role_arn}" if stack.role_arn else "")
            + ")",
            _apply,
        )
        return True

    # -- S3 lifecycle (D4) --------------------------------------------------------
    def lifecycle_configuration(self) -> dict[str, Any]:
        """The bucket's full lifecycle document, as the API returns it.

        `PutBucketLifecycleConfiguration` REPLACES the whole document, so the whole
        document is what gets read, edited and written back (FR-5)."""
        try:
            response = self.client("s3").get_bucket_lifecycle_configuration(Bucket=config.PIPELINE_BUCKET)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "NoSuchLifecycleConfiguration":
                return {"Rules": []}
            raise
        return {key: value for key, value in response.items() if key != "ResponseMetadata"}

    @staticmethod
    def briefs_rule_status(document: dict[str, Any]) -> str | None:
        for rule in document.get("Rules", []):
            if rule.get("ID") == config.BRIEFS_EXPIRY_RULE_ID:
                return rule.get("Status")
        return None

    def set_briefs_expiry_status(self, document: dict[str, Any], status: str) -> bool:
        """Set ONLY the `expire-briefs-90-days` rule's Status, preserving every other
        field of the document byte-for-byte -- including `expire-audio-7-days` and the
        top-level `TransitionDefaultMinimumObjectSize`, which the replace semantics would
        otherwise silently reset (D4, FR-5, AC-5)."""
        current = self.briefs_rule_status(document)
        if current is None:
            raise RuntimeError(
                f"bucket {config.PIPELINE_BUCKET} has no `{config.BRIEFS_EXPIRY_RULE_ID}` rule — refusing to "
                "guess at its shape. Inspect the lifecycle configuration by hand (see the README)."
            )
        if current == status:
            self._plan.note(f"s3://{config.PIPELINE_BUCKET}: {config.BRIEFS_EXPIRY_RULE_ID} is already {status}")
            return False

        new_document = {
            key: ([{**rule, "Status": status} if rule.get("ID") == config.BRIEFS_EXPIRY_RULE_ID else dict(rule)
                   for rule in value] if key == "Rules" else value)
            for key, value in document.items()
        }

        def _apply() -> None:
            s3 = self.client("s3")
            s3.put_bucket_lifecycle_configuration(
                Bucket=config.PIPELINE_BUCKET, LifecycleConfiguration=new_document
            )
            # Re-read and diff, so the round-trip is proven rather than assumed (D4).
            written = self.lifecycle_configuration()
            if self.briefs_rule_status(written) != status:
                raise RuntimeError(
                    f"lifecycle round-trip failed: {config.BRIEFS_EXPIRY_RULE_ID} is "
                    f"{self.briefs_rule_status(written)!r} after writing {status!r}"
                )
            if self._rule_fingerprint(written) != self._rule_fingerprint(new_document):
                raise RuntimeError(
                    "lifecycle round-trip changed more than the one rule's Status — compare "
                    f"the state record with `aws s3api get-bucket-lifecycle-configuration --bucket {config.PIPELINE_BUCKET}`"
                )

        self._plan.act(
            f"s3://{config.PIPELINE_BUCKET}: set {config.BRIEFS_EXPIRY_RULE_ID} to {status} "
            f"(put-bucket-lifecycle-configuration with {len(new_document.get('Rules', []))} rules, "
            f"{config.AUDIO_EXPIRY_RULE_ID} and TransitionDefaultMinimumObjectSize preserved)",
            _apply,
        )
        return True

    @staticmethod
    def _rule_fingerprint(document: dict[str, Any]) -> list[tuple]:
        return sorted(
            (rule.get("ID"), rule.get("Status"), str(rule.get("Filter")), str(rule.get("Expiration")))
            for rule in document.get("Rules", [])
        )

    # -- WAF -----------------------------------------------------------------------
    def web_acl(self) -> dict[str, Any] | None:
        response = self.client("wafv2").list_web_acls(Scope=config.WEB_ACL_SCOPE, Limit=100)
        for acl in response.get("WebACLs", []):
            if acl.get("Name") == config.WEB_ACL_NAME:
                return acl
        return None

    def web_acl_resources(self, web_acl_arn: str) -> list[str]:
        response = self.client("wafv2").list_resources_for_web_acl(
            WebACLArn=web_acl_arn, ResourceType="API_GATEWAY"
        )
        return list(response.get("ResourceArns", []))

    # -- microVM image versions (D8) -------------------------------------------------
    #
    # NOTE the lowerCamelCase parameter names (`imageIdentifier`, `imageVersion`): the
    # `lambda-microvms` service model does not follow the usual boto3 PascalCase
    # convention, and botocore rejects the PascalCase spelling outright. Confirmed
    # against the live service 2026-12-13.
    def image_summary(self) -> dict[str, Any]:
        return self.client("lambda-microvms").get_microvm_image(imageIdentifier=config.MICROVM_IMAGE_ARN)

    def image_versions(self) -> list[dict[str, Any]]:
        client = self.client("lambda-microvms")
        items: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {"imageIdentifier": config.MICROVM_IMAGE_ARN}
        while True:
            response = client.list_microvm_image_versions(**kwargs)
            items.extend(response.get("items", []))
            token = response.get("nextToken")
            if not token:
                break
            kwargs["nextToken"] = token
        return sorted(items, key=lambda item: float(item.get("imageVersion", 0)))

    def delete_image_version(self, version: str) -> None:
        self._plan.act(
            f"microVM image {config.MICROVM_IMAGE_NAME}: DELETE version {version} (IRREVERSIBLE)",
            lambda: self.client("lambda-microvms").delete_microvm_image_version(
                imageIdentifier=config.MICROVM_IMAGE_ARN, imageVersion=version
            ),
        )

    # -- secrets (metadata only, never a value) ----------------------------------------
    def secret_metadata(self) -> list[dict[str, Any]]:
        client = self.client("secretsmanager")
        results: list[dict[str, Any]] = []
        for name in config.SECRET_NAMES:
            try:
                described = client.describe_secret(SecretId=name)
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code")
                if code in ("ResourceNotFoundException", "AccessDeniedException"):
                    results.append({"name": name, "exists": False, "error": code})
                    continue
                raise
            results.append(
                {
                    "name": name,
                    "exists": True,
                    "scheduledDeletionAt": _iso(described.get("DeletedDate")),
                    "lastChangedAt": _iso(described.get("LastChangedDate")),
                    "rotationEnabled": bool(described.get("RotationEnabled", False)),
                }
            )
        return results

    # -- subscribers (COUNTS ONLY -- never an address) ------------------------------
    def subscriber_counts(self) -> dict[str, int]:
        client = self.client("dynamodb")
        counts: dict[str, int] = {}
        for status in config.SUBSCRIBER_STATUSES:
            response = client.query(
                TableName=config.SUBSCRIBERS_TABLE,
                IndexName=config.SUBSCRIBERS_STATUS_INDEX,
                KeyConditionExpression="#s = :v",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":v": {"S": status}},
                Select="COUNT",
            )
            counts[status] = int(response.get("Count", 0))
        return counts


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    isoformat = getattr(value, "isoformat", None)
    return isoformat() if callable(isoformat) else str(value)
