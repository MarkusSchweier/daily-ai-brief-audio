"""`status`, `suspend`, `resume` and `prune-images` (ADR-0019 D4-D10).

Ordering is the safety property (D5): suspend turns the scheduled run OFF before it
removes any protection; resume turns it back ON only after everything it depends on has
been verified. Every step inspects before acting and says `already in state` instead of
re-issuing, so a half-finished run is finished by re-running the same command.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx
from botocore.exceptions import ClientError, WaiterError

from . import checks, config, state
from .aws import AwsOps, StackState
from .plan import Plan
from .platform_api import TEST_RUN_DEPLOYMENT_PREFIX, PlatformOps, build_no_delivery_prompt

#: How recent a session has to be for "is anything in flight?" to bother looking at its
#: event stream. A production run takes ~6 minutes; two hours is a wide margin.
SESSION_RECENCY_SECONDS = 2 * 60 * 60


class SuspendAborted(RuntimeError):
    """A suspend step could not complete. Re-running continues where it stopped."""


class ResumeRefused(RuntimeError):
    """A resume preflight check failed, so nothing was unpaused (AC-9)."""


class PruneConfirmationError(RuntimeError):
    """`prune-images --execute` without the typed confirmation phrase (AC-13).

    Its own type, so the CLI can report it as a refusal with its own exit code instead of
    lumping it in with unexpected runtime errors."""


@dataclass
class LiveState:
    caller_arn: str
    stacks: dict[str, StackState]
    lifecycle_document: dict[str, Any]
    web_acl: dict[str, Any] | None
    web_acl_resources: list[str]
    image_summary: dict[str, Any]
    image_versions: list[dict[str, Any]]
    secrets: list[dict[str, Any]]
    subscriber_counts: dict[str, int]
    deployment: dict[str, Any]
    agent: dict[str, Any]
    environment: dict[str, Any]
    model: dict[str, Any] | None = None
    model_error: str | None = None
    archive_keys: list[str] | None = None
    archive_total: int = 0
    archive_error: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)

    # -- derived -------------------------------------------------------------------
    @property
    def waf_parameter(self) -> str:
        return self.stacks[config.MANAGED_AGENT_STACK].parameters.get(config.WAF_PARAMETER, "<absent>")

    @property
    def signups_parameter(self) -> str:
        return self.stacks[config.SUBSCRIBERS_STACK].parameters.get(config.SIGNUPS_PARAMETER, "<absent>")

    @property
    def briefs_rule_status(self) -> str | None:
        return AwsOps.briefs_rule_status(self.lifecycle_document)

    @property
    def deployment_paused(self) -> bool:
        return (self.deployment.get("status") or "").lower() == "paused"

    @property
    def webhook_url(self) -> str:
        return self.stacks[config.MANAGED_AGENT_STACK].outputs.get("WebhookUrl", "")

    @property
    def active_image_versions(self) -> list[str]:
        return [v.get("imageVersion", "?") for v in self.image_versions if v.get("status") == "ACTIVE"]

    def as_record_input(self) -> dict[str, Any]:
        return {
            "microvmImage": {"latestActiveImageVersion": self.image_summary.get("latestActiveImageVersion")},
            "platform": {
                "agentVersion": (self.deployment.get("agent") or {}).get("version"),
                "agentModelId": (self.agent.get("model") or {}).get("id"),
                "schedule": {
                    "expression": (self.deployment.get("schedule") or {}).get("expression"),
                    "timezone": (self.deployment.get("schedule") or {}).get("timezone"),
                },
            },
            "s3Lifecycle": {"configuration": self.lifecycle_document},
            "secrets": self.secrets,
        }

    def hibernation_summary(self) -> str:
        """active / suspended / mixed, in one word plus the reason."""
        suspended_signals = {
            "deployment paused": self.deployment_paused,
            "WAF removed": self.waf_parameter == "false",
            "sign-ups paused": self.signups_parameter == "true",
            "briefs expiry disabled": self.briefs_rule_status == "Disabled",
        }
        if all(suspended_signals.values()):
            return "SUSPENDED"
        if not any(suspended_signals.values()):
            return "ACTIVE"
        on = [name for name, value in suspended_signals.items() if value]
        return "MIXED (" + ", ".join(on) + ")"


# --- gathering --------------------------------------------------------------------


def gather(aws: AwsOps, platform: PlatformOps, *, deployment_id: str, with_model: bool = True) -> LiveState:
    """Every read the tool needs, in one place, with the account check first (D5)."""
    caller_arn = aws.require_expected_account()

    stacks = {name: aws.stack_state(name) for name in (config.MANAGED_AGENT_STACK, config.SUBSCRIBERS_STACK)}
    lifecycle_document = aws.lifecycle_configuration()
    web_acl = aws.web_acl()
    web_acl_resources = aws.web_acl_resources(web_acl["ARN"]) if web_acl else []
    image_summary = aws.image_summary()
    image_versions = aws.image_versions()
    secrets = aws.secret_metadata()
    subscriber_counts = aws.subscriber_counts()

    deployment = platform.deployment(deployment_id)
    agent_id = (deployment.get("agent") or {}).get("id")
    agent = platform.agent(agent_id) if agent_id else {}
    environment = platform.environment(deployment.get("environment_id", "")) if deployment.get("environment_id") else {}

    live = LiveState(
        caller_arn=caller_arn,
        stacks=stacks,
        lifecycle_document=lifecycle_document,
        web_acl=web_acl,
        web_acl_resources=web_acl_resources,
        image_summary=image_summary,
        image_versions=image_versions,
        secrets=secrets,
        subscriber_counts=subscriber_counts,
        deployment=deployment,
        agent=agent,
        environment=environment,
    )

    if with_model:
        model_id = (agent.get("model") or {}).get("id")
        if model_id:
            try:
                live.model = platform.model(model_id)
            except Exception as exc:  # noqa: BLE001 - reported as a check, never fatal here
                live.model_error = f"{type(exc).__name__}: {exc}"

    try:
        live.archive_keys, live.archive_total = recent_archive_keys(aws)
    except Exception as exc:  # noqa: BLE001
        live.archive_error = f"{type(exc).__name__}: {exc}"

    return live


def recent_archive_keys(aws: AwsOps, *, limit: int = 5) -> tuple[list[str], int]:
    """The most recent archived editions under `briefs/`, and how many there are in total
    -- proof the archive survived the suspension (FR-9 "archive reachable").

    Paginated: one `briefs/<date>/` prefix per edition means the 1,000-key page is reached
    after about four years of weekdays, and after a long suspension "how much archive is
    left" is exactly the question being asked. Returns (the newest `limit` prefixes, the
    total count)."""
    s3 = aws.client("s3")
    prefixes: list[str] = []
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {
            "Bucket": config.PIPELINE_BUCKET,
            "Prefix": "briefs/",
            "Delimiter": "/",
            "MaxKeys": 1000,
        }
        if token:
            kwargs["ContinuationToken"] = token
        response = s3.list_objects_v2(**kwargs)
        prefixes.extend(item["Prefix"] for item in response.get("CommonPrefixes", []))
        token = response.get("NextContinuationToken") if response.get("IsTruncated") else None
        if not token:
            break
    ordered = sorted(prefixes)
    return ordered[-limit:], len(ordered)


def sessions_in_flight(platform: PlatformOps, deployment_id: str, *, now: datetime | None = None) -> list[str]:
    """Session ids of this deployment's runs that have not finished their turn.

    A self-hosted session sits at `idle`/`requires_action` for most of a run, so status
    alone cannot answer this; for any recent, non-terminal-looking session the event
    stream's last stop reason decides (see platform_api.last_stop_reason)."""
    from .platform_api import REQUIRES_ACTION, last_stop_reason

    reference = now or datetime.now(timezone.utc)
    in_flight: list[str] = []
    for session in platform.sessions(limit=20):
        if session.get("deployment_id") != deployment_id:
            continue
        updated_at = _parse_iso(session.get("updated_at") or session.get("created_at") or "")
        if updated_at is not None and (reference - updated_at).total_seconds() > SESSION_RECENCY_SECONDS:
            continue
        status = (session.get("status") or "").lower()
        if status == "running":
            in_flight.append(session["id"])
            continue
        if status == "idle":
            stop_reason = last_stop_reason(platform.session_events(session["id"]))
            if stop_reason == REQUIRES_ACTION:
                in_flight.append(session["id"])
    return in_flight


def _parse_iso(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# --- cost ---------------------------------------------------------------------------


def estimated_monthly_cost(live: LiveState) -> tuple[float, list[str]]:
    """A rough monthly figure for THIS project, with its lines spelled out.

    Cost Explorer remains the authority; this exists so `status` can say "and this is
    what it costs you to leave it like this"."""
    lines: list[str] = []
    total = 0.0

    secrets_present = sum(1 for secret in live.secrets if secret.get("exists"))
    secrets_cost = secrets_present * config.SECRET_MONTHLY_USD
    total += secrets_cost
    lines.append(f"${secrets_cost:5.2f}  Secrets Manager — {secrets_present} secret(s) (the accepted residual)")

    images = len(live.active_image_versions)
    image_cost = images * config.IMAGE_VERSION_SNAPSHOT_MONTHLY_USD
    total += image_cost
    lines.append(f"${image_cost:5.2f}  microVM snapshot storage — {images} ACTIVE image version(s)")

    if live.web_acl is not None:
        rules = 5
        waf_cost = config.WEB_ACL_BASE_MONTHLY_USD + rules * config.WEB_ACL_RULE_MONTHLY_USD
        total += waf_cost
        lines.append(f"${waf_cost:5.2f}  WAF — one web ACL + {rules} rules")
    else:
        lines.append("$ 0.00  WAF — no web ACL (hibernating)")

    if not live.deployment_paused:
        platform_cost = config.PLATFORM_COST_PER_RUN_USD * config.WEEKDAY_RUNS_PER_MONTH
        total += platform_cost
        lines.append(
            f"${platform_cost:5.2f}  Claude Platform — ~${config.PLATFORM_COST_PER_RUN_USD:.2f}/run × "
            f"{config.WEEKDAY_RUNS_PER_MONTH:.1f} weekday runs"
        )
    else:
        lines.append("$ 0.00  Claude Platform — deployment paused, no scheduled runs")

    lines.append("        (Lambda, API Gateway, CloudFront, DynamoDB, S3 and SES are effectively $0 when idle)")
    return total, lines


# --- status -------------------------------------------------------------------------


def _parameter_line(stack_name: str, parameter: str, value: str) -> str:
    if value == "<absent>":
        return (
            f"{stack_name}.{parameter} is NOT DEPLOYED YET — deploy the parameterized stack once "
            "(its defaults equal today's live state); suspend/resume refuse until then"
        )
    return f"{stack_name}.{parameter} = {value!r}"


def status(plan: Plan, live: LiveState) -> None:
    plan.say("DAILY AI BRIEF — LIFECYCLE STATUS")
    plan.say("=" * 72)
    # Redacted the same way the committed record is: an SSO caller ARN ends in the
    # operator's email, and `status` output gets pasted into notes and tickets.
    plan.say(f"Account {config.AWS_ACCOUNT_ID} ({config.AWS_REGION}), as {state.redact_identity(live.caller_arn)}")
    plan.say("")
    plan.say(f"Overall:            {live.hibernation_summary()}")

    schedule = live.deployment.get("schedule") or {}
    upcoming = list(schedule.get("upcoming_runs_at") or [])
    if live.deployment_paused:
        reason = live.deployment.get("paused_reason") or {}
        plan.say(f"Scheduled run:      PAUSED ({reason.get('type', 'unknown reason')}) — no upcoming run")
        plan.say(
            f"                    schedule kept: {schedule.get('expression')} {schedule.get('timezone')}; "
            "missed weekdays are NOT backfilled"
        )
    else:
        plan.say(
            f"Scheduled run:      ACTIVE — {schedule.get('expression')} {schedule.get('timezone')}, "
            f"next {upcoming[0] if upcoming else 'unknown'} (UTC)"
        )
    plan.say(
        f"Deployment:         {live.deployment.get('id')} → agent "
        f"{(live.deployment.get('agent') or {}).get('id')} v{(live.deployment.get('agent') or {}).get('version')} "
        f"({(live.agent.get('model') or {}).get('id', '?')}), environment {live.deployment.get('environment_id')} "
        f"({(live.environment.get('config') or {}).get('type', '?')})"
    )

    if live.web_acl is None:
        plan.say(f"WAF:                ABSENT — no web ACL named {config.WEB_ACL_NAME}")
    else:
        plan.say(
            f"WAF:                PRESENT — {config.WEB_ACL_NAME}, associated with "
            f"{len(live.web_acl_resources)} stage(s) {live.web_acl_resources}"
        )
    plan.say(f"                    {_parameter_line(config.MANAGED_AGENT_STACK, config.WAF_PARAMETER, live.waf_parameter)}")

    signups = live.signups_parameter
    plan.say(
        "Sign-ups:           "
        + ("PAUSED — /subscribe answers 503, stores nothing, emails nobody" if signups == "true" else "OPEN — /subscribe accepts new sign-ups")
    )
    plan.say(f"                    {_parameter_line(config.SUBSCRIBERS_STACK, config.SIGNUPS_PARAMETER, signups)}")

    plan.say("Bucket lifecycle:   " + f"s3://{config.PIPELINE_BUCKET}")
    for rule in live.lifecycle_document.get("Rules", []):
        prefix = (rule.get("Filter") or {}).get("Prefix", "<all>")
        days = (rule.get("Expiration") or {}).get("Days", "?")
        marker = "  <- the archive" if rule.get("ID") == config.BRIEFS_EXPIRY_RULE_ID else ""
        plan.say(f"                    {rule.get('ID')}: {rule.get('Status')}, {prefix} expires after {days}d{marker}")
    if live.briefs_rule_status != "Enabled":
        plan.say("                    NOTE: archive expiry is OFF — nothing in briefs/ is being deleted")
    elif live.deployment_paused:
        # The combination that quietly destroys the archive: nothing is being produced,
        # and the 90-day expiry keeps deleting what is there. After 90 days of this the
        # archive is empty and `GET /recent-briefs` has no priors to serve.
        plan.say(
            "                    *** WARNING: the deployment is PAUSED while the briefs/ expiry is still "
            "ENABLED —"
        )
        plan.say(
            "                    nothing is being written and everything older than 90 days is still being "
            "deleted."
        )
        plan.say(
            "                    Run `brief.py suspend --execute` to stop the expiry (step 5), or re-enable "
            "the schedule."
        )
    else:
        plan.say("                    NOTE: the archive is expiring on schedule (normal while active)")

    if live.archive_error:
        plan.say(f"Archive:            could not be listed ({live.archive_error})")
    else:
        keys = live.archive_keys or []
        plan.say(
            f"Archive:            {live.archive_total} archived edition(s) under briefs/, "
            f"most recent {keys[-1] if keys else 'none'}"
        )

    plan.say(
        f"microVM image:      {config.MICROVM_IMAGE_NAME} — latest active "
        f"{live.image_summary.get('latestActiveImageVersion')}, {len(live.active_image_versions)} ACTIVE version(s): "
        f"{', '.join(live.active_image_versions)}"
    )

    present = [secret["name"] for secret in live.secrets if secret.get("exists")]
    absent = [secret["name"] for secret in live.secrets if not secret.get("exists")]
    plan.say(f"Secrets:            {len(present)}/{len(live.secrets)} present (metadata only — no value is ever read)")
    for name in absent:
        plan.say(f"                    MISSING: {name}")

    counts = live.subscriber_counts
    plan.say(
        "Subscribers:        "
        + ", ".join(f"{count} {status_name}" for status_name, count in counts.items())
        + "  (counts only)"
    )

    total, lines = estimated_monthly_cost(live)
    plan.say("")
    plan.say(f"Estimated cost in this state: ~${total:.2f}/month before tax")
    for line in lines:
        plan.say(f"  {line}")

    record = state.read_record()
    plan.say("")
    if record is None:
        plan.say("No suspend record on file (deploy/lifecycle/state/last-suspend.json).")
    else:
        plan.say(f"Suspend record on file from {record.captured_at}.")
        differences = state.compare(record, live.as_record_input())
        if differences:
            plan.say("Differences from that record:")
            for difference in differences:
                plan.say(f"  - {difference}")
        else:
            plan.say("It matches the current state in every compared field.")


# --- the deployment identity (H1) --------------------------------------------------


def verify_live_deployment_identity(
    plan: Plan, platform: PlatformOps, live: LiveState, *, deployment_id: str
) -> None:
    """Prove that `_live_deployment_id` really is the production schedule (H1).

    The whole tool acts on one id read from `deployment.json`. If that id is stale — a
    cut-over that forgot to update the file, an archived predecessor — then `suspend`
    would pause something harmless, report success, and the real schedule would fire the
    next weekday into a pipeline whose WAF had just been removed and whose sign-ups were
    paused. So: the id must name a deployment that is active, not archived, carries a
    cron schedule, and is the ONLY live deployment with upcoming runs.

    `GET /v1/deployments` lists only live (non-archived) deployments — verified against
    the live API, which returns exactly one.
    """
    plan.step("Preflight: the deployment id really is the production schedule")
    deployment = live.deployment
    schedule = deployment.get("schedule") or {}
    upcoming = list(schedule.get("upcoming_runs_at") or [])

    if deployment.get("archived_at"):
        raise SuspendAborted(
            f"deployment {deployment_id} (from deployment.json's `_live_deployment_id`) was archived at "
            f"{deployment['archived_at']} — it is not the live schedule. Update `_live_deployment_id` to the "
            "current scheduled deployment and re-run."
        )
    if not schedule or schedule.get("type") not in (None, "cron") or not schedule.get("expression"):
        raise SuspendAborted(
            f"deployment {deployment_id} (from deployment.json's `_live_deployment_id`) has no cron schedule "
            f"({schedule or 'none'}) — it is not the production schedule. Update `_live_deployment_id`."
        )

    others = [
        other
        for other in platform.live_deployments()
        if other.get("id") != deployment_id
        and not other.get("archived_at")
        and ((other.get("schedule") or {}).get("upcoming_runs_at") or [])
    ]
    if others:
        names = ", ".join(f"{o.get('id')} ({o.get('name')})" for o in others)
        raise SuspendAborted(
            f"another scheduled deployment with upcoming runs exists besides {deployment_id}: {names}. "
            "Acting on the wrong one would leave the other firing. Archive it, or point deployment.json's `_live_deployment_id` "
            "at the right one, and re-run."
        )

    already_paused = (deployment.get("status") or "").lower() == "paused"
    if not upcoming and not already_paused:
        raise SuspendAborted(
            f"deployment {deployment_id} is {deployment.get('status')!r} but reports no upcoming runs — "
            "it is not firing, so `_live_deployment_id` may be stale. Verify it first."
        )
    plan.note(
        f"{deployment_id} is the only live deployment with upcoming runs "
        f"(status {deployment.get('status')}, schedule {schedule.get('expression')} {schedule.get('timezone')}"
        + (f", next {upcoming[0]}" if upcoming else ", already paused")
        + ")"
    )


# --- suspend ---------------------------------------------------------------------


def suspend(
    plan: Plan,
    aws: AwsOps,
    platform: PlatformOps,
    live: LiveState,
    *,
    deployment_id: str,
    state_path=None,
) -> None:
    """Preflight everything, then: pause → confirm no session in flight → sign-ups →
    archive expiry → WAF last (D5)."""
    plan.say("SUSPEND — the scheduled run goes off first, protection comes off last")
    plan.say("=" * 72)
    plan.say(f"Starting state: {live.hibernation_summary()}")

    plan.step("Preflight (before anything is changed)")
    parameters_present = all(
        [
            aws.check_parameter_present(live.stacks[config.MANAGED_AGENT_STACK], config.WAF_PARAMETER),
            aws.check_parameter_present(live.stacks[config.SUBSCRIBERS_STACK], config.SIGNUPS_PARAMETER),
        ]
    )
    if parameters_present:
        plan.note("both stacks carry their hibernation parameter")
    for stack in live.stacks.values():
        if not stack.status.endswith("_COMPLETE"):
            raise SuspendAborted(f"{stack.name} is {stack.status}; wait for CloudFormation to settle and re-run")
    plan.note("both stacks are in a *_COMPLETE state")
    if AwsOps.briefs_rule_status(live.lifecycle_document) is None:
        raise SuspendAborted(
            f"the `{config.BRIEFS_EXPIRY_RULE_ID}` lifecycle rule is missing — refusing to rewrite the "
            "bucket's lifecycle configuration without knowing its shape"
        )
    plan.note(f"the `{config.BRIEFS_EXPIRY_RULE_ID}` rule is present and can be disabled in place")

    verify_live_deployment_identity(plan, platform, live, deployment_id=deployment_id)

    plan.step("1. Record the pre-suspension state (so resume restores from a record)")
    existing = state.read_record(state_path)
    currently_active = live.hibernation_summary() == "ACTIVE"
    if existing is not None and not currently_active:
        # B2: a second `suspend --execute` is the DOCUMENTED way to finish a half-finished
        # suspend. Rewriting the record then would replace the pre-suspension values with
        # already-suspended ones -- destroying the prior lifecycle document, the prior
        # parameter values and the prior WAF state that FR-7 exists to preserve, i.e. the
        # only copy of what `resume` has to restore.
        plan.note(
            f"keeping the existing record from {existing.captured_at} — the system is "
            f"{live.hibernation_summary()}, so overwriting it now would replace the pre-suspension state "
            "with already-suspended values"
        )
    elif plan.execute:
        record = state.build_record(
            caller_arn=live.caller_arn,
            deployment=live.deployment,
            agent=live.agent,
            environment=live.environment,
            stack_parameters={name: {"status": s.status, "parameters": s.parameters} for name, s in live.stacks.items()},
            lifecycle_document=live.lifecycle_document,
            web_acl=live.web_acl,
            web_acl_resources=live.web_acl_resources,
            image_summary=live.image_summary,
            image_versions=live.image_versions,
            secrets=live.secrets,
            subscriber_counts=live.subscriber_counts,
        )
        written = state.write_record(record, state_path)
        plan.note(f"wrote {written}")
    else:
        target = state_path or config.STATE_FILE
        plan.note(
            f"WOULD write {target} (ids, parameters, lifecycle document, versions)"
            if existing is None
            else f"WOULD overwrite {target} (the system is ACTIVE, so the record is re-taken)"
        )

    plan.step("2. Pause the scheduled deployment (Platform)")
    if live.deployment_paused:
        plan.note(f"deployment {deployment_id} is already paused — nothing to do")
    else:
        platform.pause(deployment_id)
        if plan.execute:
            # H1: prove the pause took, rather than trusting a 200. A schedule that is
            # still live is the one failure mode that makes everything after this step
            # dangerous (protection comes off while a run can still fire).
            after = platform.deployment(deployment_id)
            upcoming = list((after.get("schedule") or {}).get("upcoming_runs_at") or [])
            if (after.get("status") or "").lower() != "paused" or upcoming:
                raise SuspendAborted(
                    f"deployment {deployment_id} still reports status "
                    f"{after.get('status')!r} with {len(upcoming)} upcoming run(s) after the pause call "
                    f"{('(next ' + upcoming[0] + ')') if upcoming else ''} — refusing to remove any "
                    "protection while a scheduled run can still fire. Check the Console and re-run."
                )
            plan.note(f"confirmed paused, no upcoming runs (paused_reason {after.get('paused_reason')})")

    plan.step("3. Confirm no session is in flight")
    if plan.execute:
        in_flight = sessions_in_flight(platform, deployment_id)
        result = checks.no_session_in_flight(in_flight)
        plan.note(f"{result.outcome}: {result.detail}")
        if result.blocks_resume:
            raise SuspendAborted(
                "a session is still running — it will finish on its own (the pause above stops any FUTURE "
                "run). Re-run `suspend --execute` once it is done; the remaining steps will continue from here."
            )
    else:
        plan.note("WOULD list recent sessions and check each one's last stop reason")

    plan.step("4. Pause sign-ups")
    aws.set_stack_parameter(live.stacks[config.SUBSCRIBERS_STACK], config.SIGNUPS_PARAMETER, "true")

    plan.step(f"5. Stop the `{config.BRIEFS_EXPIRY_RULE_ID}` archive expiry (keep `{config.AUDIO_EXPIRY_RULE_ID}`)")
    aws.set_briefs_expiry_status(live.lifecycle_document, "Disabled")

    plan.step("6. Remove the WAF (last — protection comes off only once nothing will run)")
    aws.set_stack_parameter(live.stacks[config.MANAGED_AGENT_STACK], config.WAF_PARAMETER, "false")

    plan.say("")
    plan.say(plan.summary())
    if plan.execute:
        plan.say(
            "\nThe webhook endpoint stays public with no WAF: the launcher's fail-closed HMAC check and the "
            "DynamoDB idempotency guard are unchanged, and the stage throttle bounds a flood's bill."
        )


# --- resume ------------------------------------------------------------------------


def resume(
    plan: Plan,
    aws: AwsOps,
    platform: PlatformOps,
    live: LiveState,
    *,
    deployment_id: str,
    confirm_webhook: bool = False,
    test_run: bool = False,
    reenable_brief_expiry: bool = False,
    state_path=None,
    sleep_fn=time.sleep,
) -> None:
    """WAF back → (archive expiry, deliberately left alone) → **every check** → unpause →
    sign-ups (D5/D6).

    **Sign-ups are re-opened only after the gate** (reviewer finding B3). They used to be
    step 2, before the checks: any failing check -- including a WAFv2 eventual-consistency
    miss on the just-recreated ACL, which ADR-0019 D2 calls out as likely -- then left
    `SignupsPaused=false` while the deployment stayed paused. A new subscriber would
    confirm, receive a months-old welcome edition and never hear from the brief again:
    exactly the sign-up trap PRD §1 trap 3 / FR-6 / AC-6 exists to close. The WAF stays
    *before* the gate, because one of the checks is "the ACL is back and associated".

    Sign-ups come last, after the unpause is proven: if any step fails, the form is still
    closed, and a running brief with a closed form harms nobody."""
    plan.say("RESUME — everything is verified before the schedule goes back on")
    plan.say("=" * 72)
    plan.say(f"Starting state: {live.hibernation_summary()}")

    record = state.read_record(state_path)
    plan.step("0. Compare with the suspend record")
    if record is None:
        plan.note("no record on file — continuing, but nothing can be compared (was this ever suspended by this tool?)")
    else:
        plan.note(f"record captured {record.captured_at}")
        differences = state.compare(record, live.as_record_input())
        for difference in differences or ["no differences in the compared fields"]:
            plan.note(difference)

    # The same identity proof `suspend` uses: a stale `_live_deployment_id` must not
    # unpause a superseded deployment next to the real one.
    try:
        verify_live_deployment_identity(plan, platform, live, deployment_id=deployment_id)
    except SuspendAborted as exc:
        raise ResumeRefused(f"nothing was changed: {exc}") from exc

    plan.step("1. Bring the WAF back (recreated under the same name, new Id/ARN)")
    aws.set_stack_parameter(live.stacks[config.MANAGED_AGENT_STACK], config.WAF_PARAMETER, "true")

    plan.step(f"2. The `{config.BRIEFS_EXPIRY_RULE_ID}` archive expiry")
    if reenable_brief_expiry:
        plan.say(
            "  ! --reenable-brief-expiry given: re-enabling this rule PURGES every object under briefs/ "
            "older than 90 days, which after a long suspension is the whole archive — including the priors "
            "the first resumed runs need for their dedup check."
        )
        aws.set_briefs_expiry_status(live.lifecycle_document, "Enabled")
    else:
        plan.note(
            f"left {AwsOps.briefs_rule_status(live.lifecycle_document)} on purpose (D4). Re-enable it with "
            "`--reenable-brief-expiry` once a few fresh briefs have accumulated."
        )

    plan.step("3. Preflight checks (sign-ups stay closed and the schedule stays off until every one passes)")
    results = run_resume_checks(
        plan,
        aws,
        platform,
        live,
        deployment_id=deployment_id,
        confirm_webhook=confirm_webhook,
        test_run=test_run,
        sleep_fn=sleep_fn,
    )
    for result in results:
        plan.say(f"  [{result.outcome:6}] {result.name}: {result.detail}")

    blocking = [result for result in results if result.blocks_resume]
    if blocking:
        plan.say("")
        plan.say(plan.summary())
        raise ResumeRefused(
            ("NOT unpausing, and sign-ups stay closed" if plan.execute else "would NOT unpause (dry run)")
            + ". Failing check(s): "
            + "; ".join(f"{result.name} ({result.outcome})" for result in blocking)
        )

    plan.step("4. Unpause the scheduled deployment (only now that every check has passed)")
    if not live.deployment_paused:
        plan.note(f"deployment {deployment_id} is already active — nothing to do")
    else:
        platform.unpause(deployment_id)

    if plan.execute:
        refreshed = platform.deployment(deployment_id)
        upcoming = list((refreshed.get("schedule") or {}).get("upcoming_runs_at") or [])
        plan.say("")
        plan.say(f"Deployment status now: {refreshed.get('status')}")
        plan.say(f"Next runs (UTC): {', '.join(upcoming[:3]) if upcoming else 'none reported yet'}")
        if (refreshed.get("status") or "").lower() != "active":
            raise ResumeRefused(
                f"deployment {deployment_id} still reports status {refreshed.get('status')!r} after the unpause "
                "call, so no brief would go out. Sign-ups stay closed. Check the Console and re-run."
            )
        plan.say("Confirm that next run time is what you expect. Missed weekdays are not backfilled.")

    plan.step("5. Re-open sign-ups (last, once the schedule is proven active)")
    aws.set_stack_parameter(live.stacks[config.SUBSCRIBERS_STACK], config.SIGNUPS_PARAMETER, "false")

    plan.say("")
    plan.say(plan.summary())


#: Bounded retries for the WAF check (reviewer finding B3). CloudFormation returns from
#: the update before WAFv2 is necessarily consistent about an ACL recreated under a name
#: that was just deleted -- ADR-0019 D2 names this as a real possibility. Retrying a
#: read is safe; the alternative is refusing a resume over a timing artefact.
WAF_CHECK_ATTEMPTS = 6
WAF_CHECK_INTERVAL_SECONDS = 10.0


def waf_check_with_retries(
    plan: Plan,
    aws: AwsOps,
    *,
    attempts: int = WAF_CHECK_ATTEMPTS,
    interval_seconds: float = WAF_CHECK_INTERVAL_SECONDS,
    sleep_fn=time.sleep,
) -> checks.CheckResult:
    """The ACL must exist AND be associated with the webhook stage; retried, because the
    recreate in step 1 may not be visible yet."""
    result = checks.waf_in_place(None, [])
    for attempt in range(attempts):
        web_acl = aws.web_acl()
        resources = aws.web_acl_resources(web_acl["ARN"]) if web_acl else []
        result = checks.waf_in_place(web_acl, resources)
        if result.outcome == checks.PASS:
            if attempt:
                plan.note(f"the web ACL became visible on attempt {attempt + 1}")
            return result
        if attempt < attempts - 1:
            plan.note(
                f"{result.detail} — retrying in {interval_seconds:.0f}s "
                f"(attempt {attempt + 1}/{attempts}; WAFv2 is eventually consistent on a reused name)"
            )
            sleep_fn(interval_seconds)
    return result


def run_resume_checks(
    plan: Plan,
    aws: AwsOps,
    platform: PlatformOps,
    live: LiveState,
    *,
    deployment_id: str,
    confirm_webhook: bool,
    test_run: bool,
    sleep_fn=time.sleep,
) -> list[checks.CheckResult]:
    """D6's gate. Re-reads the two things the steps above just changed, so the checks
    describe the state after those steps rather than the state before them.

    In a DRY RUN those steps did not happen, so the two state-dependent checks are
    reported against the state the plan would produce -- otherwise a dry run of `resume`
    on a genuinely suspended system would always "refuse" on the WAF it was about to
    recreate, which tells the operator nothing."""
    results: list[checks.CheckResult] = []

    if plan.execute:
        stacks = {name: aws.stack_state(name) for name in live.stacks}
        results += checks.stacks_ready(stacks)
        results.append(waf_check_with_retries(plan, aws, sleep_fn=sleep_fn))
    else:
        results += checks.stacks_ready(live.stacks)
        if live.web_acl is None:
            results.append(
                checks.CheckResult(
                    "WAF web ACL",
                    checks.PASS,
                    "absent now; this plan recreates it (step 1) before this check runs for real",
                )
            )
        else:
            results.append(checks.waf_in_place(live.web_acl, live.web_acl_resources))
    results.append(checks.image_active(live.image_summary, live.image_versions))
    results.append(checks.secrets_readable(live.secrets))
    results += checks.deployment_ready(live.deployment, live.environment)
    results += checks.agent_and_model(live.agent, live.model, live.model_error)
    results.append(checks.archive_reachable(live.archive_keys, live.archive_error, total=live.archive_total))

    proven_by_test_run = False
    if test_run:
        plan.say("")
        plan.say("  Running one no-delivery validation run on the production self-hosted environment.")
        plan.say("  This creates a TEMPORARY unscheduled deployment (never `/run` on the production one,")
        plan.say("  which would deliver to subscribers), and archives it again afterwards.")
        result = platform.run_no_delivery_test(
            agent_id=(live.deployment.get("agent") or {}).get("id", config.production_agent_id()),
            agent_version=(live.deployment.get("agent") or {}).get("version"),
            environment_id=live.deployment.get("environment_id", ""),
            task_prompt=build_no_delivery_prompt(config.production_initial_prompt()),
            deployment_name=f"{TEST_RUN_DEPLOYMENT_PREFIX}{datetime.now(timezone.utc):%Y%m%d-%H%M%S}",
        )
        if result is not None:
            plan.say(
                f"  Test run {result.session_id}: ended with stop reason {result.final_stop_reason!r}; "
                f"{len(result.files_written)} file(s) written "
                f"({', '.join(result.files_written) or 'none recorded'}); "
                f"{result.successful_fetches} successful fetch(es), {result.rejected_fetches} rejected, "
                f"{result.declined_requests} declined request(s)."
            )
            if result.final_message:
                plan.say("  The agent's final message:")
                for line in result.final_message.strip().splitlines():
                    plan.say(f"    | {line}")
            test_result = checks.test_run_produced_a_brief(
                stop_reason=result.final_stop_reason,
                declined_requests=result.declined_requests,
                files_written=result.files_written,
                session_id=result.session_id,
            )
            proven_by_test_run = test_result.outcome == checks.PASS
            results.append(test_result)

    endpoints: list[dict[str, Any]] | None
    lookup_error: str | None = None
    try:
        endpoints = platform.webhook_endpoints()
    except Exception as exc:  # noqa: BLE001 - an undocumented endpoint may change/vanish
        endpoints, lookup_error = None, f"{type(exc).__name__}: {exc}"
    results.append(
        checks.webhook_endpoint_state(
            endpoints,
            live.webhook_url,
            lookup_error=lookup_error,
            confirmed_by_operator=confirm_webhook,
            proven_by_test_run=proven_by_test_run,
        )
    )

    if plan.execute:
        results.append(checks.no_session_in_flight(sessions_in_flight(platform, deployment_id)))

    return results


# --- prune-images ------------------------------------------------------------------

PRUNE_CONFIRMATION_PHRASE = "delete image versions"


#: Owner decision 2026-12-13 (PRD D1): the 12 superseded versions do not need to be kept,
#: so the default is 1 -- the latest active version only, which is the one `resume`
#: depends on. It was 2 (one predecessor as a rollback target) in ADR-0019 D8 as written.
DEFAULT_IMAGE_VERSIONS_TO_KEEP = 1


def prune_images(
    plan: Plan,
    aws: AwsOps,
    *,
    keep: int = DEFAULT_IMAGE_VERSIONS_TO_KEEP,
    confirmation: str | None = None,
) -> None:
    """Delete superseded microVM image versions (D8).

    Never called by `suspend`. Never deletes `latestActiveImageVersion`. Requires its own
    typed confirmation IN ADDITION to `--execute`, because this is the one step in the
    whole design with no rollback: the image cannot be rebuilt without Docker and the
    build role, and its pip/npm dependencies are not pinned, so a rebuild resolves
    whatever is current rather than reproducing the deleted version."""
    aws.require_expected_account()
    summary = aws.image_summary()
    latest = summary.get("latestActiveImageVersion")
    versions = [v for v in aws.image_versions() if v.get("status") == "ACTIVE"]
    ordered = sorted(versions, key=lambda item: state.version_key(item.get("imageVersion", "")), reverse=True)

    plan.say("PRUNE IMAGE VERSIONS — IRREVERSIBLE")
    plan.say("=" * 72)
    plan.say(f"Image {config.MICROVM_IMAGE_NAME}: {len(ordered)} ACTIVE version(s), latest active {latest}")
    plan.say(
        f"Each version costs about ${config.IMAGE_VERSION_SNAPSHOT_MONTHLY_USD:.2f}/month of snapshot storage. "
        "Deleting them destroys every rollback target. The image CAN be rebuilt from the verified source "
        "(the artifact bucket's app.zip and the repo are byte-identical), but it needs Docker and the build "
        "role, and its pip/npm dependencies are unpinned — so a rebuild gives a functionally equivalent NEW "
        "version that must be validated with --test-run, not the deleted one back. See "
        "deploy/lifecycle/README.md -> 'Rebuilding the microVM image'."
    )

    if keep < 1:
        raise ValueError("--keep must be at least 1; the latest active version is never deleted")

    kept = ordered[:keep]
    doomed = [v for v in ordered[keep:] if v.get("imageVersion") != latest]
    protected = [v for v in ordered[keep:] if v.get("imageVersion") == latest]

    plan.say("")
    plan.say(f"Keeping ({len(kept)}): {', '.join(v.get('imageVersion', '?') for v in kept) or 'none'}")
    if protected:
        plan.say(
            f"Protected regardless of --keep: {', '.join(v.get('imageVersion', '?') for v in protected)} "
            "(latest active version)"
        )
    plan.say(f"Deleting ({len(doomed)}): {', '.join(v.get('imageVersion', '?') for v in doomed) or 'none'}")

    if not doomed:
        plan.say("\nNothing to delete.")
        return

    if plan.execute and confirmation != PRUNE_CONFIRMATION_PHRASE:
        raise PruneConfirmationError(
            f"refusing to delete anything: pass --confirm {PRUNE_CONFIRMATION_PHRASE!r} in addition to "
            "--execute. This cannot be undone."
        )

    for version in doomed:
        aws.delete_image_version(version["imageVersion"])

    plan.say("")
    plan.say(plan.summary())


def describe_error(exc: BaseException) -> str:
    """A short, operator-readable one-liner for an AWS or HTTP failure.

    Botocore's `str(ClientError)` is long and starts with the operation name; the bit that
    matters is the code and the message, which is what a runbook reader needs in order to
    decide whether to fix IAM, wait, or call it a day."""
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        operation = exc.operation_name or "an AWS call"
        return f"{operation}: {error.get('Code', 'ClientError')}: {error.get('Message', str(exc))}"
    if isinstance(exc, WaiterError):
        return f"waiter {exc.name}: {exc.reason or exc}"
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        return f"{exc.request.method} {exc.request.url.path} -> HTTP {exc.response.status_code}"
    return f"{type(exc).__name__}: {exc}"
