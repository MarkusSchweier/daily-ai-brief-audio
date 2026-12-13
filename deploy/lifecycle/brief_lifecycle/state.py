"""The suspend state record (ADR-0019 D5, PRD suspend-resume.md FR-7/AC-8).

`suspend` writes `deploy/lifecycle/state/last-suspend.json` BEFORE it changes anything,
so `resume` restores from a record rather than from memory -- most importantly the
pipeline bucket's exact prior lifecycle configuration, which is the one piece of
hibernation state CloudFormation does not hold (D4).

What goes in: ids, parameter values, the lifecycle document, image and agent versions,
secret metadata, subscriber COUNTS, timestamps. What never goes in: a secret value, an
API key, a subscriber's address or name, or anything else personal -- the file is
committed to git.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config

SCHEMA_VERSION = 1

#: Keys that must never appear anywhere in a written record. Asserted on write, so a
#: future field addition cannot quietly leak one.
FORBIDDEN_KEYS = ("SecretString", "secretString", "email", "emails", "firstName", "lastName", "apiKey", "x-api-key")


class StateRecordError(RuntimeError):
    pass


@dataclass
class StateRecord:
    data: dict[str, Any]

    @property
    def captured_at(self) -> str:
        return self.data.get("capturedAt", "<unknown>")

    def get(self, *path: str, default: Any = None) -> Any:
        node: Any = self.data
        for key in path:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        return node


def version_key(version: str) -> tuple[int, ...]:
    """Compare dotted image versions component-by-component, not as floats.

    "13.0" vs "9.0" is the case that matters today (a string compare calls 9.0 the newer
    one and `float()` only works while there is exactly one dot)."""
    return tuple(int(part) if part.isdigit() else 0 for part in str(version).split("."))


def redact_identity(arn: str) -> str:
    """Drop the session-name part of a caller ARN if it looks like an address.

    An SSO/assumed-role ARN often ends in the operator's email
    (`.../AWSReservedSSO_.../markus@example.com`). The record is committed, so the
    session name is replaced rather than written -- the role path, which is what makes
    the record useful, is kept."""
    if "@" not in arn:
        return arn
    head, _, _ = arn.rpartition("/")
    return f"{head}/<redacted>" if head else "<redacted>"


def build_record(
    *,
    caller_arn: str,
    deployment: dict[str, Any],
    agent: dict[str, Any],
    environment: dict[str, Any],
    stack_parameters: dict[str, dict[str, str]],
    lifecycle_document: dict[str, Any],
    web_acl: dict[str, Any] | None,
    web_acl_resources: list[str],
    image_summary: dict[str, Any],
    image_versions: list[dict[str, Any]],
    secrets: list[dict[str, Any]],
    subscriber_counts: dict[str, int],
    now: datetime | None = None,
) -> dict[str, Any]:
    captured_at = (now or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z")
    schedule = deployment.get("schedule") or {}
    return {
        "schemaVersion": SCHEMA_VERSION,
        "capturedAt": captured_at,
        "capturedBy": "deploy/lifecycle/brief.py suspend",
        "note": (
            "Pre-suspension state of the Daily AI Brief pipeline. `resume` compares against this. "
            "Contains ids, parameter values, the bucket lifecycle document and version numbers only — "
            "no secret values and no personal data."
        ),
        "aws": {
            "account": config.AWS_ACCOUNT_ID,
            "region": config.AWS_REGION,
            "callerArn": redact_identity(caller_arn),
        },
        "platform": {
            "deploymentId": deployment.get("id"),
            "deploymentName": deployment.get("name"),
            "status": deployment.get("status"),
            "pausedReason": deployment.get("paused_reason"),
            "environmentId": deployment.get("environment_id"),
            "environmentType": (environment.get("config") or {}).get("type"),
            "environmentState": environment.get("state"),
            "agentId": (deployment.get("agent") or {}).get("id"),
            "agentVersion": (deployment.get("agent") or {}).get("version"),
            "agentModelId": (agent.get("model") or {}).get("id"),
            "schedule": {
                "expression": schedule.get("expression"),
                "timezone": schedule.get("timezone"),
            },
            "upcomingRunsAt": list(schedule.get("upcoming_runs_at") or [])[:3],
            "lastRunAt": schedule.get("last_run_at"),
        },
        "stacks": stack_parameters,
        "s3Lifecycle": {
            "bucket": config.PIPELINE_BUCKET,
            "configuration": lifecycle_document,
        },
        "waf": {
            "name": config.WEB_ACL_NAME,
            "present": web_acl is not None,
            "id": (web_acl or {}).get("Id"),
            "arn": (web_acl or {}).get("ARN"),
            "associatedResources": web_acl_resources,
        },
        "microvmImage": {
            "name": config.MICROVM_IMAGE_NAME,
            "latestActiveImageVersion": image_summary.get("latestActiveImageVersion"),
            "activeVersions": [
                version.get("imageVersion")
                for version in image_versions
                if version.get("status") == "ACTIVE"
            ],
        },
        "secrets": secrets,
        "subscriberCounts": subscriber_counts,
    }


def _assert_no_sensitive_fields(record: dict[str, Any]) -> None:
    serialized = json.dumps(record)
    for key in FORBIDDEN_KEYS:
        if f'"{key}"' in serialized:
            raise StateRecordError(
                f"refusing to write the state record: it contains a {key!r} field. The record is "
                "committed to git and must hold no secret values and no personal data."
            )
    if "@" in serialized:
        # Belt and braces against an address sneaking in via a free-text field. The
        # legitimate content (ARNs, URLs, cron expressions) contains no "@".
        offenders = [fragment for fragment in serialized.split('"') if "@" in fragment]
        raise StateRecordError(
            f"refusing to write the state record: it contains '@' ({offenders[:3]}), which may be an "
            "email address."
        )


def write_record(record: dict[str, Any], path: Path | None = None) -> Path:
    target = path or config.STATE_FILE
    _assert_no_sensitive_fields(record)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(record, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    return target


def read_record(path: Path | None = None) -> StateRecord | None:
    target = path or config.STATE_FILE
    if not target.is_file():
        return None
    return StateRecord(json.loads(target.read_text(encoding="utf-8")))


def compare(record: StateRecord, current: dict[str, Any]) -> list[str]:
    """Differences between the recorded pre-suspension state and what is live now.

    Reported, never fatal on its own: a changed image version or agent version during a
    suspension is informative, but only the D6 checks decide whether to unpause."""
    differences: list[str] = []

    recorded_image = record.get("microvmImage", "latestActiveImageVersion")
    current_image = (current.get("microvmImage") or {}).get("latestActiveImageVersion")
    if recorded_image and current_image and version_key(recorded_image) != version_key(current_image):
        direction = "NEWER" if version_key(current_image) > version_key(recorded_image) else "OLDER"
        differences.append(
            f"microVM image latest active version: recorded {recorded_image}, now {current_image} ({direction} — "
            + (
                "an image was rebuilt during the suspension; validate it with --test-run"
                if direction == "NEWER"
                else "the recorded version is GONE, e.g. pruned; resume depends on the latest active one"
            )
            + ")"
        )
    elif recorded_image and not current_image:
        differences.append(f"microVM image latest active version: recorded {recorded_image}, now unknown")

    recorded_agent = record.get("platform", "agentVersion")
    current_agent = (current.get("platform") or {}).get("agentVersion")
    if recorded_agent and recorded_agent != current_agent:
        differences.append(f"agent version: recorded v{recorded_agent}, now v{current_agent}")

    recorded_model = record.get("platform", "agentModelId")
    current_model = (current.get("platform") or {}).get("agentModelId")
    if recorded_model and recorded_model != current_model:
        differences.append(f"agent model: recorded {recorded_model}, now {current_model}")

    recorded_schedule = record.get("platform", "schedule", default={})
    current_schedule = (current.get("platform") or {}).get("schedule") or {}
    if recorded_schedule and current_schedule and recorded_schedule != current_schedule:
        differences.append(f"schedule: recorded {recorded_schedule}, now {current_schedule}")

    recorded_rules = {
        rule.get("ID"): rule.get("Status")
        for rule in (record.get("s3Lifecycle", "configuration", default={}) or {}).get("Rules", [])
    }
    current_rules = {
        rule.get("ID"): rule.get("Status")
        for rule in ((current.get("s3Lifecycle") or {}).get("configuration") or {}).get("Rules", [])
    }
    for rule_id in sorted(set(recorded_rules) | set(current_rules)):
        if rule_id not in current_rules:
            differences.append(f"lifecycle rule {rule_id} is GONE (recorded {recorded_rules[rule_id]})")
        elif rule_id not in recorded_rules:
            differences.append(f"lifecycle rule {rule_id} is NEW ({current_rules[rule_id]})")

    recorded_secrets = {secret["name"] for secret in record.get("secrets", default=[]) or [] if secret.get("exists")}
    current_secrets = {secret["name"] for secret in current.get("secrets") or [] if secret.get("exists")}
    for name in sorted(recorded_secrets - current_secrets):
        differences.append(f"secret {name} no longer readable")

    return differences
