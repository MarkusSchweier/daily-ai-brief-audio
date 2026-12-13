"""Fixed identifiers of the live system this tool operates on (ADR-0019 D5).

Deliberately constants, not flags: "nothing is typed at the prompt that could be typed
wrong". The ONE value read from a file is the live deployment id, which
`deploy/managed-agent/deployment.json` already owns as the repo's source of truth and
which every cut-over updates.
"""

from __future__ import annotations

import json
from pathlib import Path

# --- AWS -------------------------------------------------------------------------
AWS_ACCOUNT_ID = "740353583786"
AWS_REGION = "us-east-1"
DEFAULT_AWS_PROFILE = "default"

MANAGED_AGENT_STACK = "ManagedAgentSandboxStack"
SUBSCRIBERS_STACK = "BriefSubscribersStack"

WAF_PARAMETER = "WebhookWafEnabled"
SIGNUPS_PARAMETER = "SignupsPaused"

# Which parameter value means "hibernating" for each stack.
SUSPENDED_PARAMETER_VALUES = {WAF_PARAMETER: "false", SIGNUPS_PARAMETER: "true"}
ACTIVE_PARAMETER_VALUES = {WAF_PARAMETER: "true", SIGNUPS_PARAMETER: "false"}

PIPELINE_BUCKET = "cowork-polly-tts-740353583786"
BRIEFS_EXPIRY_RULE_ID = "expire-briefs-90-days"
AUDIO_EXPIRY_RULE_ID = "expire-audio-7-days"

WEB_ACL_NAME = "daily-brief-agent-webhook-web-acl"
WEB_ACL_SCOPE = "REGIONAL"

MICROVM_IMAGE_NAME = "claude-daily-brief-worker"
MICROVM_IMAGE_ARN = f"arn:aws:lambda:{AWS_REGION}:{AWS_ACCOUNT_ID}:microvm-image:{MICROVM_IMAGE_NAME}"

SUBSCRIBERS_TABLE = "brief-subscribers"
SUBSCRIBERS_STATUS_INDEX = "status-index"
SUBSCRIBER_STATUSES = ("confirmed", "pending", "unsubscribed")

# The five Secrets Manager secrets whose $2.00/month is the accepted idle residual
# (PRD §2). Checked by `describe-secret` METADATA only -- this tool never calls
# GetSecretValue (D9).
SECRET_NAMES = (
    "daily-brief-agent/anthropic-environment-key",
    "daily-brief-agent/anthropic-webhook-signing-secret",
    "daily-ai-brief/delivery-bearer-secret",
    "daily-ai-brief/recent-briefs-read-bearer-secret",
    "daily-ai-brief/feedback-token-signing-secret",
)

# --- Repo paths --------------------------------------------------------------------
LIFECYCLE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = LIFECYCLE_DIR.parent.parent
DEPLOYMENT_JSON = REPO_ROOT / "deploy" / "managed-agent" / "deployment.json"
STATE_DIR = LIFECYCLE_DIR / "state"
STATE_FILE = STATE_DIR / "last-suspend.json"

# --- Cost model (ADR-0019 Context, fact 1; PRD §1) ----------------------------------
# Verified against the November 2026 bill. Used only to print an estimate in `status`;
# the authoritative figure is always Cost Explorer.
SECRET_MONTHLY_USD = 0.40
WEB_ACL_BASE_MONTHLY_USD = 5.00
WEB_ACL_RULE_MONTHLY_USD = 1.00
IMAGE_VERSION_SNAPSHOT_MONTHLY_USD = 0.0738  # $0.96/month across 13 ACTIVE versions
PLATFORM_COST_PER_RUN_USD = 0.63
WEEKDAY_RUNS_PER_MONTH = 21.7


def live_deployment_id(deployment_json: Path | None = None) -> str:
    """The production scheduled deployment's id, from `deployment.json`'s
    `_live_deployment_id` (D5: live ids come from the repo, not from flags)."""
    path = deployment_json or DEPLOYMENT_JSON
    data = json.loads(path.read_text(encoding="utf-8"))
    deployment_id = data.get("_live_deployment_id")
    if not deployment_id:
        raise RuntimeError(f"{path} has no `_live_deployment_id` -- cannot act on the Platform deployment")
    return deployment_id


def production_initial_prompt(deployment_json: Path | None = None) -> str:
    """The production scheduled deployment's `initial_prompt` as committed."""
    path = deployment_json or DEPLOYMENT_JSON
    data = json.loads(path.read_text(encoding="utf-8"))
    prompt = (data.get("agent") or {}).get("initial_prompt")
    if not prompt:
        raise RuntimeError(f"{path} has no `agent.initial_prompt`")
    return prompt


def production_agent_id(deployment_json: Path | None = None) -> str:
    path = deployment_json or DEPLOYMENT_JSON
    data = json.loads(path.read_text(encoding="utf-8"))
    agent_id = (data.get("agent") or {}).get("agent_id")
    if not agent_id:
        raise RuntimeError(f"{path} has no `agent.agent_id`")
    return agent_id
