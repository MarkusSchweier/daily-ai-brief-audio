"""Fakes for every AWS client and the Anthropic HTTP client the lifecycle tool touches.

Deliberately hand-written rather than moto-based: there is no moto coverage for
`lambda-microvms`, and the property that matters most here is "a dry run makes ZERO
mutating calls", which is only provable against a client that records every call and
knows which of its own methods mutate.
"""

from __future__ import annotations

import copy
import json
import sys
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import pytest
from botocore import xform_name
from botocore.session import get_session
from botocore.validate import ParamValidator

LIFECYCLE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(LIFECYCLE_DIR))

from brief_lifecycle import config  # noqa: E402
from brief_lifecycle.aws import AwsOps  # noqa: E402
from brief_lifecycle.plan import Plan  # noqa: E402
from brief_lifecycle.platform_api import PlatformOps  # noqa: E402

ACCOUNT = config.AWS_ACCOUNT_ID
DEPLOYMENT_ID = "depl_TEST"
AGENT_ID = "agent_TEST"
ENVIRONMENT_ID = "env_TEST"
WEBHOOK_URL = "https://example.execute-api.us-east-1.amazonaws.com/prod/webhook"
WEB_ACL_ARN = f"arn:aws:wafv2:us-east-1:{ACCOUNT}:regional/webacl/{config.WEB_ACL_NAME}/abc"
STAGE_ARN = "arn:aws:apigateway:us-east-1::/restapis/bz4yv27wjf/stages/prod"

#: The live lifecycle document, verified 2026-12-13. The top-level
#: `TransitionDefaultMinimumObjectSize` is the field `PutBucketLifecycleConfiguration`
#: silently resets if the caller forgets it (ADR-0019 D4) — which is why it is here.
LIVE_LIFECYCLE = {
    "TransitionDefaultMinimumObjectSize": "all_storage_classes_128K",
    "Rules": [
        {
            "Expiration": {"Days": 7},
            "ID": config.AUDIO_EXPIRY_RULE_ID,
            "Filter": {"Prefix": "audio/"},
            "Status": "Enabled",
        },
        {
            "Expiration": {"Days": 90},
            "ID": config.BRIEFS_EXPIRY_RULE_ID,
            "Filter": {"Prefix": "briefs/"},
            "Status": "Enabled",
        },
    ],
}


class MutatingCallInDryRunError(AssertionError):
    """A fake client was asked to mutate something while the plan was a dry run."""


class FakeParameterValidationError(AssertionError):
    """The fake was called with parameters the REAL boto3 client would reject.

    Reviewer finding B1 was exactly this and the hand-written fakes could not see it: they
    accepted any keyword argument. Every fake call now goes through botocore's own
    `ParamValidator` against the real service model first -- no credentials, no network,
    the same check the real client runs before signing."""


@lru_cache(maxsize=None)
def _service_model(service: str):
    return get_session().get_service_model(service)


@lru_cache(maxsize=None)
def _operation_by_method(service: str) -> dict[str, str]:
    """`{python_method_name: OperationName}` for a service, e.g.
    `{"put_bucket_lifecycle_configuration": "PutBucketLifecycleConfiguration"}`."""
    model = _service_model(service)
    return {xform_name(name): name for name in model.operation_names}


def validate_call(service: str, method: str, kwargs: dict) -> None:
    """Raise if the real client would reject this call's parameters."""
    operation_name = _operation_by_method(service).get(method)
    if operation_name is None:
        raise FakeParameterValidationError(
            f"{service} has no operation named `{method}` — the real boto3 client would raise "
            f"AttributeError. Known: {sorted(_operation_by_method(service))[:8]}…"
        )
    input_shape = _service_model(service).operation_model(operation_name).input_shape
    if input_shape is None:
        if kwargs:
            raise FakeParameterValidationError(f"{service}.{method} takes no parameters, got {sorted(kwargs)}")
        return
    report = ParamValidator().validate(kwargs, input_shape)
    if report.has_errors():
        raise FakeParameterValidationError(
            f"the real boto3 client would refuse {service}.{method}:\n{report.generate_report()}"
        )


@dataclass
class FakeClient:
    """Records every call; validates its parameters against the real service model; and
    refuses mutating calls when `allow_mutations` is False."""

    service: str
    mutating_methods: tuple[str, ...]
    responses: dict[str, Any] = field(default_factory=dict)
    calls: list[tuple[str, dict]] = field(default_factory=list)
    allow_mutations: bool = True
    failures: dict[str, Exception] = field(default_factory=dict)
    #: Service name for the model lookup, when it differs from `service` (it never does
    #: today; kept explicit so a future fake cannot silently skip validation).
    model_service: str | None = None

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def _call(**kwargs):
            validate_call(self.model_service or self.service, name, kwargs)
            if name in self.mutating_methods and not self.allow_mutations:
                raise MutatingCallInDryRunError(f"{self.service}.{name} called with {kwargs!r}")
            self.calls.append((name, kwargs))
            if name in self.failures:
                raise self.failures[name]
            value = self.responses.get(name)
            if callable(value):
                return value(**kwargs)
            return copy.deepcopy(value) if value is not None else {}

        return _call

    @property
    def mutating_calls(self) -> list[tuple[str, dict]]:
        return [call for call in self.calls if call[0] in self.mutating_methods]

    def method_names(self) -> list[str]:
        return [name for name, _ in self.calls]


class FakeCloudFormation(FakeClient):
    pass


def _stack(name: str, parameters: dict[str, str], *, status: str = "UPDATE_COMPLETE", outputs=None) -> dict:
    return {
        "StackName": name,
        "StackStatus": status,
        "Parameters": [{"ParameterKey": k, "ParameterValue": v} for k, v in parameters.items()],
        "Capabilities": ["CAPABILITY_IAM", "CAPABILITY_NAMED_IAM", "CAPABILITY_AUTO_EXPAND"],
        "RoleARN": f"arn:aws:iam::{ACCOUNT}:role/cdk-hnb659fds-cfn-exec-role",
        "Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in (outputs or {}).items()],
    }


@dataclass
class FakeWaiter:
    waits: list[dict] = field(default_factory=list)
    error: Exception | None = None

    def wait(self, **kwargs):
        self.waits.append(kwargs)
        if self.error:
            raise self.error


class FakeAwsWorld:
    """All six fake clients plus the knobs the tests turn."""

    def __init__(self, *, waf_parameter: str = "true", signups_parameter: str = "false", paused: bool = False):
        self.lifecycle = copy.deepcopy(LIVE_LIFECYCLE)
        self.waiter = FakeWaiter()
        self.stack_parameters = {
            config.MANAGED_AGENT_STACK: {"BootstrapVersion": "/cdk-bootstrap/hnb659fds/version", config.WAF_PARAMETER: waf_parameter},
            config.SUBSCRIBERS_STACK: {"BootstrapVersion": "/cdk-bootstrap/hnb659fds/version", config.SIGNUPS_PARAMETER: signups_parameter},
        }
        self.stack_status = {config.MANAGED_AGENT_STACK: "UPDATE_COMPLETE", config.SUBSCRIBERS_STACK: "UPDATE_COMPLETE"}
        self.web_acl_present = waf_parameter == "true"
        #: Set False to model "the parameter flipped but the ACL did not come back".
        self.waf_recreate_works = True

        self.sts = FakeClient("sts", (), {"get_caller_identity": {"Account": ACCOUNT, "Arn": f"arn:aws:iam::{ACCOUNT}:root"}})
        self.cloudformation = FakeClient(
            "cloudformation",
            ("update_stack", "create_change_set", "execute_change_set"),
            {
                "describe_stacks": lambda StackName: {
                    "Stacks": [
                        _stack(
                            StackName,
                            self.stack_parameters[StackName],
                            status=self.stack_status[StackName],
                            outputs={"WebhookUrl": WEBHOOK_URL} if StackName == config.MANAGED_AGENT_STACK else None,
                        )
                    ]
                },
                "get_waiter": lambda **_: self.waiter,
                "update_stack": self._update_stack,
            },
        )
        # get_waiter is not a mutation and takes a positional arg in real boto3; the
        # fake accepts it via a small shim below.
        self.cloudformation.get_waiter = lambda name: self.waiter  # type: ignore[assignment]
        self.s3 = FakeClient(
            "s3",
            ("put_bucket_lifecycle_configuration", "delete_object", "put_object"),
            {
                "get_bucket_lifecycle_configuration": lambda Bucket: {**copy.deepcopy(self.lifecycle), "ResponseMetadata": {}},
                "put_bucket_lifecycle_configuration": self._put_lifecycle,
                "list_objects_v2": {
                    "CommonPrefixes": [
                        {"Prefix": "briefs/2026-12-09/"},
                        {"Prefix": "briefs/2026-12-10/"},
                        {"Prefix": "briefs/2026-12-11/"},
                    ]
                },
            },
        )
        self.wafv2 = FakeClient(
            "wafv2",
            ("delete_web_acl", "update_web_acl", "associate_web_acl", "disassociate_web_acl"),
            {
                "list_web_acls": lambda **_: {
                    "WebACLs": [{"Name": config.WEB_ACL_NAME, "Id": "abc", "ARN": WEB_ACL_ARN}]
                    if self.web_acl_present
                    else []
                },
                "list_resources_for_web_acl": lambda **_: {"ResourceArns": [STAGE_ARN] if self.web_acl_present else []},
            },
        )
        self.secretsmanager = FakeClient(
            "secretsmanager",
            ("put_secret_value", "delete_secret", "update_secret", "get_secret_value"),
            {"describe_secret": lambda SecretId: {"Name": SecretId, "LastChangedDate": None}},
        )
        self.dynamodb = FakeClient(
            "dynamodb",
            ("put_item", "update_item", "delete_item"),
            {"query": lambda **kwargs: {"Count": 4 if kwargs["ExpressionAttributeValues"][":v"]["S"] == "confirmed" else 0}},
        )
        self.image_versions = [
            {"imageVersion": f"{n}.0", "status": "ACTIVE", "state": "SUCCESSFUL"} for n in range(1, 14)
        ]
        self.microvms = FakeClient(
            "lambda-microvms",
            ("delete_microvm_image_version", "delete_microvm_image", "run_microvm"),
            {
                "get_microvm_image": {"name": config.MICROVM_IMAGE_NAME, "latestActiveImageVersion": "13.0"},
                "list_microvm_image_versions": lambda **_: {"items": copy.deepcopy(self.image_versions)},
                "delete_microvm_image_version": self._delete_version,
            },
        )

    def _update_stack(self, **kwargs):
        """Model what CloudFormation actually does with the parameter: store the new
        value and, for `WebhookWafEnabled`, create or delete the conditioned web ACL --
        otherwise a resume test could never observe the WAF coming back."""
        stack_name = kwargs["StackName"]
        for parameter in kwargs.get("Parameters", []):
            if parameter.get("UsePreviousValue"):
                continue
            key, value = parameter["ParameterKey"], parameter["ParameterValue"]
            self.stack_parameters[stack_name][key] = value
            if key == config.WAF_PARAMETER and self.waf_recreate_works:
                self.web_acl_present = value == "true"
        return {"StackId": stack_name}

    def _put_lifecycle(self, *, Bucket, LifecycleConfiguration, **top_level):  # noqa: N803 - boto3 casing
        """Model the REAL replace semantics: the stored document is whatever the request
        carried -- `Rules` from `LifecycleConfiguration` plus the top-level parameters.
        Anything the caller forgot to re-send is GONE, which is the data-loss mode
        FR-5/AC-5 is about (and `TransitionDefaultMinimumObjectSize` is a top-level
        parameter, not a member of `LifecycleConfiguration`: reviewer finding B1)."""
        document: dict[str, Any] = {"Rules": copy.deepcopy(LifecycleConfiguration["Rules"])}
        for key, value in top_level.items():
            if key in ("ChecksumAlgorithm", "ExpectedBucketOwner"):
                continue  # request-only parameters, never echoed by the GET
            document[key] = value
        self.lifecycle = document
        return {}

    def _delete_version(self, *, imageIdentifier, imageVersion):  # noqa: N803 - service casing
        self.image_versions = [v for v in self.image_versions if v["imageVersion"] != imageVersion]
        return {}

    @property
    def clients(self) -> dict[str, Any]:
        return {
            "sts": self.sts,
            "cloudformation": self.cloudformation,
            "s3": self.s3,
            "wafv2": self.wafv2,
            "secretsmanager": self.secretsmanager,
            "dynamodb": self.dynamodb,
            "lambda-microvms": self.microvms,
        }

    @property
    def all_mutating_calls(self) -> list[tuple[str, str, dict]]:
        return [
            (name, method, kwargs)
            for name, client in self.clients.items()
            for method, kwargs in getattr(client, "mutating_calls", [])
        ]

    def forbid_mutations(self) -> None:
        for client in self.clients.values():
            client.allow_mutations = False


# --- the Anthropic HTTP side --------------------------------------------------------


class FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code
        self.request = None

    def json(self) -> Any:
        return copy.deepcopy(self._payload)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    @property
    def text(self) -> str:
        return json.dumps(self._payload)


def _deployment(paused: bool = False) -> dict:
    return {
        "id": DEPLOYMENT_ID,
        "name": "daily-ai-brief-scheduled",
        "status": "paused" if paused else "active",
        "paused_reason": {"type": "manual"} if paused else None,
        "archived_at": None,
        "environment_id": ENVIRONMENT_ID,
        "agent": {"id": AGENT_ID, "version": 4},
        "schedule": {
            "expression": "7 6 * * 1-5",
            "timezone": "Europe/Berlin",
            "upcoming_runs_at": [] if paused else ["2026-12-14T05:07:00Z"],
            "last_run_at": "2026-12-11T05:12:25Z",
        },
    }


class FakeHttpClient:
    """Minimal stand-in for `httpx.Client` with a routing table and a call log."""

    def __init__(self, *, paused: bool = False, webhook_state: str = "enabled", routes: dict | None = None):
        self.paused = paused
        self.webhook_state = webhook_state
        self.calls: list[tuple[str, str]] = []
        self.routes = routes or {}
        self.created_deployments: list[dict] = []
        #: What `GET /v1/deployments` returns; defaults to just the production one.
        self.live_deployments: list[dict] = []
        #: Set False to model "the API accepted the pause but the schedule stayed live".
        self.pause_actually_works = True
        self.session_events: list[dict] = []
        self.session_status_sequence: list[str] = ["idle"]
        self.fail_on: dict[str, Exception] = {}

    def request(self, method: str, url: str, **kwargs) -> FakeResponse:
        self.calls.append((method, url))
        key = f"{method} {url}"
        if key in self.fail_on:
            raise self.fail_on[key]
        if key in self.routes:
            value = self.routes[key]
            return value(**kwargs) if callable(value) else FakeResponse(value)

        if method == "GET" and url == f"/v1/deployments/{DEPLOYMENT_ID}":
            return FakeResponse(_deployment(self.paused))
        if method == "GET" and url == "/v1/deployments":
            return FakeResponse({"data": self.live_deployments or [_deployment(self.paused)]})
        if method == "GET" and url.startswith("/v1/agents/"):
            return FakeResponse({"id": AGENT_ID, "version": 4, "archived_at": None, "model": {"id": "claude-haiku-5-5"}})
        if method == "GET" and url.startswith("/v1/environments/"):
            return FakeResponse({"id": ENVIRONMENT_ID, "state": "active", "archived_at": None, "config": {"type": "self_hosted"}})
        if method == "GET" and url.startswith("/v1/models/"):
            return FakeResponse({"id": "claude-haiku-5-5", "deprecated_at": None, "retires_at": None})
        if method == "GET" and url == "/v1/webhooks":
            return FakeResponse({"data": [{"id": "wep_1", "url": WEBHOOK_URL, "state": self.webhook_state, "disabled_reason": ""}]})
        if method == "GET" and url == "/v1/sessions":
            return FakeResponse({"data": []})
        if method == "GET" and url.endswith("/events"):
            return FakeResponse({"data": self.session_events, "next_page": None})
        if method == "GET" and url.startswith("/v1/sessions/"):
            status = self.session_status_sequence[0]
            if len(self.session_status_sequence) > 1:
                self.session_status_sequence.pop(0)
            return FakeResponse({"id": "sesn_TEST", "status": status})
        if method == "POST" and url == "/v1/deployments":
            self.created_deployments.append(kwargs.get("json", {}))
            return FakeResponse({"id": "depl_TEMP"})
        if method == "POST" and url.endswith("/run"):
            return FakeResponse({"session_id": "sesn_TEST"})
        if method == "POST" and url == f"/v1/deployments/{DEPLOYMENT_ID}/pause":
            # Model the effect, so the post-pause verification (H1) is exercised rather
            # than mocked away: a paused deployment reports `paused` with no upcoming run.
            if not self.pause_actually_works:
                return FakeResponse({})
            self.paused = True
            return FakeResponse(_deployment(True))
        if method == "POST" and url == f"/v1/deployments/{DEPLOYMENT_ID}/unpause":
            self.paused = False
            return FakeResponse(_deployment(False))
        if method == "POST":
            return FakeResponse({})
        raise AssertionError(f"unexpected request {key}")

    @property
    def posts(self) -> list[str]:
        return [url for method, url in self.calls if method == "POST"]


# --- pytest fixtures -----------------------------------------------------------------


@pytest.fixture(autouse=True)
def _never_touch_the_real_state_file(tmp_path, monkeypatch):
    """Point `config.STATE_FILE` at a temp path for EVERY test.

    A test that called `suspend(..., execute=True)` without an explicit `state_path`
    silently wrote the repo's committed `state/last-suspend.json` with fake data (`depl_TEST`)
    -- and it got committed. The record is operational state the owner relies on, so no
    test may be able to write it, whether or not it remembers to pass a path."""
    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "state" / "last-suspend.json")


@pytest.fixture
def plan_dry(capsys) -> Plan:
    return Plan(execute=False)


@pytest.fixture
def plan_exec() -> Plan:
    return Plan(execute=True)


@pytest.fixture
def world() -> FakeAwsWorld:
    return FakeAwsWorld()


def make_aws(plan: Plan, world: FakeAwsWorld) -> AwsOps:
    return AwsOps(plan, clients=world.clients)


def make_platform(plan: Plan, http: FakeHttpClient, *, sleep_calls: list[float] | None = None) -> PlatformOps:
    ticks = {"t": 0.0}

    def _sleep(seconds: float) -> None:
        if sleep_calls is not None:
            sleep_calls.append(seconds)
        ticks["t"] += seconds

    return PlatformOps(plan, client=http, sleep_fn=_sleep, now_fn=lambda: ticks["t"])
