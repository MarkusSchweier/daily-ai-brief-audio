#!/usr/bin/env python3
"""Suspend, resume and inspect the Daily AI Brief pipeline (ADR-0019, PRD
docs/prd/suspend-resume.md).

    python3 brief.py status
    python3 brief.py suspend                 # dry run — prints every call it would make
    python3 brief.py suspend --execute
    python3 brief.py resume                  # dry run
    python3 brief.py resume --execute [--test-run | --confirm-webhook]
    python3 brief.py prune-images             # dry run; keeps 13.0 only; needs --execute AND --confirm

DRY RUN IS THE DEFAULT. Without `--execute` nothing is called that could change
anything, anywhere -- not on AWS, not on the Anthropic Platform.

Hibernation state lives in CloudFormation parameters (`WebhookWafEnabled`,
`SignupsPaused`), the Platform's own pause switch, and the pipeline bucket's lifecycle
configuration. See deploy/lifecycle/README.md for the runbook, what can age out during a
long suspension, and the least-privilege IAM policy this should be run under.

Credentials: ambient. Inherited static AWS keys are stripped from the environment and
the profile (`$AWS_PROFILE`, else `default`) is used, matching this repo's
`env -u AWS_ACCESS_KEY_ID ... AWS_PROFILE=default aws ...` convention. The Anthropic key
comes from `$ANTHROPIC_API_KEY` or `~/.anthropic-managed-agents/ant-api-key.txt`.
No secret VALUE is ever read (`describe-secret` only) or printed.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx  # noqa: E402
from botocore.exceptions import BotoCoreError, ClientError, ParamValidationError, WaiterError  # noqa: E402

from brief_lifecycle import commands, config  # noqa: E402
from brief_lifecycle.aws import (  # noqa: E402
    AccountMismatchError,
    AwsOps,
    MissingStackParameterError,
    build_session,
    strip_inherited_aws_credentials,
)
from brief_lifecycle.plan import Plan  # noqa: E402
from brief_lifecycle.platform_api import PlatformOps, PromptSurgeryError  # noqa: E402
from brief_lifecycle.state import StateRecordError  # noqa: E402

#: Where to look when CloudFormation is the thing that failed.
_STACK_EVENTS_HINT = (
    "aws cloudformation describe-stack-events --region {region} --stack-name {stack} "
    '--max-items 25 --query "StackEvents[].{{T:Timestamp,S:ResourceStatus,R:LogicalResourceId,Reason:ResourceStatusReason}}" '
    "--output table"
)


def _stack_events_hint() -> str:
    """Print the command for both stacks — whichever update failed, this is what shows
    the actual CloudFormation reason, which the API error itself usually does not."""
    return "\n".join(
        "  " + _STACK_EVENTS_HINT.format(region=config.AWS_REGION, stack=stack)
        for stack in (config.MANAGED_AGENT_STACK, config.SUBSCRIBERS_STACK)
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brief.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    def add_common(sub: argparse.ArgumentParser, *, mutating: bool) -> None:
        sub.add_argument("--profile", default=None, help="AWS profile to use (default: $AWS_PROFILE, else 'default')")
        if mutating:
            sub.add_argument(
                "--execute",
                action="store_true",
                help="actually perform the actions (without this flag nothing is changed)",
            )

    status_parser = subparsers.add_parser("status", help="report the live state in plain words, plus the idle cost")
    add_common(status_parser, mutating=False)

    suspend_parser = subparsers.add_parser("suspend", help="hibernate the pipeline (idempotent)")
    add_common(suspend_parser, mutating=True)

    resume_parser = subparsers.add_parser("resume", help="verify, then bring the pipeline back (idempotent)")
    add_common(resume_parser, mutating=True)
    resume_parser.add_argument(
        "--test-run",
        action="store_true",
        help=(
            "run ONE no-delivery validation run on the production self-hosted environment first, via a "
            "temporary unscheduled deployment that is always archived again. Proves webhook, launcher, "
            "image, environment key and agent in a single pass. Nothing is delivered."
        ),
    )
    resume_parser.add_argument(
        "--confirm-webhook",
        action="store_true",
        help=(
            "assert that you have checked the Anthropic webhook endpoint is still enabled. Only needed if "
            "the endpoint listing is unavailable; --test-run proves it instead."
        ),
    )
    resume_parser.add_argument(
        "--reenable-brief-expiry",
        action="store_true",
        help=(
            "ALSO re-enable the briefs/ 90-day expiry rule. WARNING: this immediately purges every archived "
            "edition older than 90 days — after a long suspension, the entire archive."
        ),
    )

    prune_parser = subparsers.add_parser(
        "prune-images", help="delete superseded microVM image versions (IRREVERSIBLE, never run by suspend)"
    )
    add_common(prune_parser, mutating=True)
    prune_parser.add_argument(
        "--keep",
        type=int,
        default=commands.DEFAULT_IMAGE_VERSIONS_TO_KEEP,
        help=(
            f"how many newest ACTIVE versions to keep (default "
            f"{commands.DEFAULT_IMAGE_VERSIONS_TO_KEEP} — the latest active version only, per the "
            "owner's 2026-12-13 decision). The latest active version is never deleted."
        ),
    )
    prune_parser.add_argument(
        "--confirm",
        default=None,
        metavar="PHRASE",
        help=f"type {commands.PRUNE_CONFIRMATION_PHRASE!r} to confirm deletion",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    execute = bool(getattr(args, "execute", False))
    plan = Plan(execute=execute)

    removed = strip_inherited_aws_credentials()
    if removed:
        plan.say(f"(ignoring inherited AWS credential environment variables: {', '.join(removed)})")
    if not execute and args.command != "status":
        plan.say("DRY RUN — nothing will be changed. Re-run with --execute to apply.\n")

    session = build_session(profile=args.profile)
    aws = AwsOps(plan, session=session)
    platform = PlatformOps(plan)

    try:
        if args.command == "prune-images":
            commands.prune_images(plan, aws, keep=args.keep, confirmation=args.confirm)
            return 0

        deployment_id = config.live_deployment_id()
        live = commands.gather(aws, platform, deployment_id=deployment_id)

        if args.command == "status":
            commands.status(plan, live)
        elif args.command == "suspend":
            commands.suspend(plan, aws, platform, live, deployment_id=deployment_id)
        elif args.command == "resume":
            commands.resume(
                plan,
                aws,
                platform,
                live,
                deployment_id=deployment_id,
                confirm_webhook=args.confirm_webhook,
                test_run=args.test_run,
                reenable_brief_expiry=args.reenable_brief_expiry,
            )
        return 0
    except AccountMismatchError as exc:
        print(f"\nREFUSED: {exc}", file=sys.stderr)
        return 2
    except MissingStackParameterError as exc:
        print(f"\nREFUSED: {exc}", file=sys.stderr)
        return 2
    except commands.ResumeRefused as exc:
        print(f"\nREFUSED: {exc}", file=sys.stderr)
        return 3
    except commands.SuspendAborted as exc:
        print(f"\nSTOPPED: {exc}", file=sys.stderr)
        return 4
    except (WaiterError, ClientError, ParamValidationError, BotoCoreError) as exc:
        # An AWS call failed. The steps BEFORE it have happened; the steps after it have
        # not. Re-running the same verb continues from here (every step inspects before
        # acting), which is the property the operator needs to be told about.
        print(f"\nSTOPPED: AWS call failed — {commands.describe_error(exc)}", file=sys.stderr)
        print(f"Nothing after this step ran; re-run `{args.command}` when fixed.", file=sys.stderr)
        print("\nWhat CloudFormation itself says, if a stack update was the failing step:", file=sys.stderr)
        print(_stack_events_hint(), file=sys.stderr)
        return 5
    except (httpx.HTTPError, TimeoutError) as exc:
        print(f"\nSTOPPED: Anthropic Platform call failed — {commands.describe_error(exc)}", file=sys.stderr)
        print(f"Nothing after this step ran; re-run `{args.command}` when fixed.", file=sys.stderr)
        return 6
    except (StateRecordError, PromptSurgeryError) as exc:
        # Both are refusals to proceed with something unsafe (a record that would carry
        # personal data; a "no-delivery" prompt that could still deliver).
        print(f"\nREFUSED: {exc}", file=sys.stderr)
        print(f"Nothing after this step ran; re-run `{args.command}` when fixed.", file=sys.stderr)
        return 7
    except commands.PruneConfirmationError as exc:
        print(f"\nREFUSED: {exc}", file=sys.stderr)
        return 8
    except ValueError as exc:
        print(f"\nREFUSED: {exc}", file=sys.stderr)
        return 8


if __name__ == "__main__":
    raise SystemExit(main())
