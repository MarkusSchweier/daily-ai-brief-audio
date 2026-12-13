"""The resume preflight (ADR-0019 D6, PRD suspend-resume.md FR-9/AC-9).

`resume` runs every check below, prints each one, and refuses to unpause if any FAILS.
A check can also be a WARNING (printed, does not block) or MANUAL (printed, blocks until
the operator confirms it or proves it with `--test-run`) -- the distinction matters,
because "I could not verify this" and "this is broken" are different answers and the
tool must not pretend otherwise.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import config

PASS = "PASS"
FAIL = "FAIL"
WARN = "WARN"
MANUAL = "MANUAL"


@dataclass
class CheckResult:
    name: str
    outcome: str
    detail: str

    @property
    def blocks_resume(self) -> bool:
        return self.outcome in (FAIL, MANUAL)


def stacks_ready(stack_states: dict[str, Any]) -> list[CheckResult]:
    """Both stacks in a `*_COMPLETE` state and carrying the hibernation parameter."""
    results = []
    for stack_name, parameter in (
        (config.MANAGED_AGENT_STACK, config.WAF_PARAMETER),
        (config.SUBSCRIBERS_STACK, config.SIGNUPS_PARAMETER),
    ):
        stack = stack_states[stack_name]
        if not stack.status.endswith("_COMPLETE"):
            results.append(
                CheckResult(f"{stack_name} state", FAIL, f"{stack.status} — wait for CloudFormation to settle")
            )
        elif parameter not in stack.parameters:
            results.append(
                CheckResult(
                    f"{stack_name} parameter",
                    FAIL,
                    f"no `{parameter}` parameter — deploy the parameterized stack once first",
                )
            )
        else:
            results.append(
                CheckResult(
                    f"{stack_name}",
                    PASS,
                    f"{stack.status}, {parameter}={stack.parameters[parameter]!r}",
                )
            )
    return results


def waf_in_place(web_acl: dict[str, Any] | None, associated: list[str]) -> CheckResult:
    """An ACL that exists but is unassociated protects nothing (D6)."""
    if web_acl is None:
        return CheckResult("WAF web ACL", FAIL, f"{config.WEB_ACL_NAME} does not exist")
    if not associated:
        return CheckResult(
            "WAF association",
            FAIL,
            f"{config.WEB_ACL_NAME} exists but is associated with no API Gateway stage",
        )
    return CheckResult("WAF web ACL", PASS, f"present and associated with {', '.join(associated)}")


def image_active(image_summary: dict[str, Any], image_versions: list[dict[str, Any]]) -> CheckResult:
    latest = image_summary.get("latestActiveImageVersion")
    active = {v.get("imageVersion") for v in image_versions if v.get("status") == "ACTIVE"}
    if not latest:
        return CheckResult("microVM image", FAIL, "no latestActiveImageVersion reported")
    if latest not in active:
        return CheckResult("microVM image", FAIL, f"version {latest} is not ACTIVE (states: {sorted(active)})")
    return CheckResult("microVM image", PASS, f"version {latest} ACTIVE ({len(active)} active version(s))")


def secrets_readable(secrets: list[dict[str, Any]]) -> CheckResult:
    missing = [s["name"] for s in secrets if not s.get("exists")]
    deleting = [s["name"] for s in secrets if s.get("scheduledDeletionAt")]
    if missing:
        return CheckResult("Secrets", FAIL, f"not readable: {', '.join(missing)}")
    if deleting:
        return CheckResult("Secrets", FAIL, f"scheduled for deletion: {', '.join(deleting)}")
    return CheckResult("Secrets", PASS, f"all {len(secrets)} readable (metadata only; no value was read)")


def deployment_ready(deployment: dict[str, Any], environment: dict[str, Any]) -> list[CheckResult]:
    results = []
    if deployment.get("archived_at"):
        results.append(CheckResult("Deployment", FAIL, f"archived at {deployment['archived_at']}"))
    else:
        results.append(
            CheckResult(
                "Deployment",
                PASS,
                f"{deployment.get('id')} status={deployment.get('status')}, "
                f"schedule={(deployment.get('schedule') or {}).get('expression')} "
                f"{(deployment.get('schedule') or {}).get('timezone')}",
            )
        )
    if environment.get("archived_at") or environment.get("state") != "active":
        results.append(
            CheckResult("Environment", FAIL, f"state={environment.get('state')} archived_at={environment.get('archived_at')}")
        )
    else:
        results.append(
            CheckResult(
                "Environment",
                PASS,
                f"{environment.get('id')} ({(environment.get('config') or {}).get('type')}) active",
            )
        )
    return results


def agent_and_model(agent: dict[str, Any], model: dict[str, Any] | None, model_error: str | None) -> list[CheckResult]:
    results = []
    if agent.get("archived_at"):
        results.append(CheckResult("Agent", FAIL, f"archived at {agent['archived_at']}"))
    else:
        results.append(CheckResult("Agent", PASS, f"{agent.get('id')} v{agent.get('version')} not archived"))

    model_id = (agent.get("model") or {}).get("id", "<unknown>")
    if model is None:
        results.append(
            CheckResult("Model", FAIL, f"{model_id} could not be retrieved ({model_error}) — it may be retired")
        )
        return results
    retires_at = model.get("retires_at")
    deprecated_at = model.get("deprecated_at")
    if retires_at:
        results.append(
            CheckResult(
                "Model",
                WARN,
                f"{model_id} is still served but retires at {retires_at} — a new agent version "
                "(owner decision) will be needed before then",
            )
        )
    elif deprecated_at:
        results.append(CheckResult("Model", WARN, f"{model_id} deprecated at {deprecated_at}, still served"))
    else:
        results.append(CheckResult("Model", PASS, f"{model_id} served, not deprecated, no retirement date"))
    return results


def webhook_endpoint_state(
    endpoints: list[dict[str, Any]] | None,
    webhook_url: str,
    *,
    lookup_error: str | None = None,
    confirmed_by_operator: bool = False,
    proven_by_test_run: bool = False,
) -> CheckResult:
    """Is the Anthropic webhook endpoint still enabled?

    `GET /v1/webhooks` answers this -- probed live on 2026-12-13 and it returns each
    endpoint's `url`, `state` and `disabled_reason`. It is NOT part of the documented
    Managed Agents surface, though, so this check degrades instead of trusting it
    blindly:

      * endpoint found and enabled               -> PASS
      * endpoint found and disabled              -> FAIL (resume would silently never fire)
      * endpoint missing / listing unavailable   -> MANUAL, unless the operator passed
                                                    `--confirm-webhook` or a `--test-run`
                                                    actually proved the path end to end.

    A successful test run is the strongest evidence available: one `/run` exercises the
    webhook endpoint, the launcher, the signing secret, the environment key, the image
    and the agent in a single pass -- which is why `--test-run` is accepted here in place
    of a human's word."""
    if proven_by_test_run:
        return CheckResult(
            "Webhook endpoint", PASS, "proven end to end by the no-delivery test run (webhook → launcher → microVM)"
        )
    if endpoints is None:
        detail = f"could not list webhook endpoints ({lookup_error or 'unknown error'})"
        if confirmed_by_operator:
            return CheckResult("Webhook endpoint", PASS, f"{detail}; confirmed manually with --confirm-webhook")
        return CheckResult(
            "Webhook endpoint",
            MANUAL,
            f"{detail}. Check it in the Console (Webhooks → the endpoint for {webhook_url} must be enabled), "
            "then re-run with --confirm-webhook, or prove it with --test-run",
        )

    matching = [endpoint for endpoint in endpoints if (endpoint.get("url") or "").strip() == webhook_url]
    enabled = [endpoint for endpoint in matching if (endpoint.get("state") or "").lower() == "enabled"]
    if enabled:
        return CheckResult(
            "Webhook endpoint",
            PASS,
            f"{enabled[0].get('id')} enabled for {webhook_url}"
            + (f" ({len(matching) - len(enabled)} other, disabled registration(s) for the same URL)" if len(matching) > len(enabled) else ""),
        )
    if matching:
        reasons = ", ".join(filter(None, (endpoint.get("disabled_reason") for endpoint in matching))) or "no reason given"
        return CheckResult(
            "Webhook endpoint",
            FAIL,
            f"every registration for {webhook_url} is disabled ({reasons}) — re-enable it in the Console "
            "before resuming, or the schedule will fire and nothing will run",
        )
    detail = f"no registered endpoint matches {webhook_url}"
    if confirmed_by_operator:
        return CheckResult("Webhook endpoint", PASS, f"{detail}; confirmed manually with --confirm-webhook")
    return CheckResult(
        "Webhook endpoint",
        MANUAL,
        f"{detail}. Register/verify it in the Console, then re-run with --confirm-webhook, or prove it "
        "with --test-run",
    )


def archive_reachable(
    recent_brief_keys: list[str] | None, error: str | None = None, *, total: int | None = None
) -> CheckResult:
    if error is not None:
        return CheckResult("Brief archive", WARN, f"could not list s3://{config.PIPELINE_BUCKET}/briefs/ ({error})")
    keys = recent_brief_keys or []
    count = total if total is not None else len(keys)
    if count == 0:
        return CheckResult(
            "Brief archive",
            WARN,
            f"s3://{config.PIPELINE_BUCKET}/briefs/ is empty — the first resumed run will have no priors "
            "for its dedup check",
        )
    return CheckResult("Brief archive", PASS, f"{count} archived edition(s) reachable, most recent {keys[-1]}")


#: What a complete no-delivery run must have written, per the production prompt's own
#: output contract (steps 2-3: today's dated brief plus these three).
REQUIRED_TEST_RUN_ARTIFACTS = ("listening-script.txt", "candidates.json", "source-usage.json")
BRIEF_FILENAME_MARKER = "AI Brief - "


def test_run_produced_a_brief(
    *, stop_reason: str, declined_requests: int, files_written: list[str], session_id: str
) -> CheckResult:
    """Did the `--test-run` actually prove the pipeline works? (reviewer finding H2)

    Stop reason and declined count are necessary but nowhere near sufficient: a run can
    end `end_turn` having written nothing at all -- research gave up, the skill is missing
    from a rebuilt image, the workspace was not writable -- and the earlier version of this
    check would have called that proof, then also used it to satisfy the webhook check and
    unpause a pipeline that cannot produce a brief. So the artifacts are what is asserted:
    today's dated brief file AND all three of the skill's other outputs."""
    problems: list[str] = []
    if stop_reason != "end_turn":
        problems.append(f"stop reason {stop_reason!r} (expected 'end_turn')")
    if declined_requests:
        problems.append(f"{declined_requests} declined request(s)")

    written = list(files_written or [])
    if not any(BRIEF_FILENAME_MARKER in path for path in written):
        problems.append("no `AI Brief - <date>.md` was written")
    missing = [name for name in REQUIRED_TEST_RUN_ARTIFACTS if not any(path.endswith(name) for path in written)]
    if missing:
        problems.append("missing " + ", ".join(missing))

    if problems:
        return CheckResult(
            "Test run",
            FAIL,
            f"session {session_id} is not proof the pipeline works: "
            + "; ".join(problems)
            + f". Files written: {', '.join(written) or 'none'}",
        )
    return CheckResult(
        "Test run",
        PASS,
        f"session {session_id} completed its turn and wrote all four outputs ({len(written)} file(s))",
    )


def no_session_in_flight(in_flight: list[str]) -> CheckResult:
    if in_flight:
        return CheckResult("Sessions", FAIL, f"session(s) still in flight: {', '.join(in_flight)}")
    return CheckResult("Sessions", PASS, "no session in flight")
