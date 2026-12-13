# `deploy/lifecycle/` — suspend & resume the pipeline (hibernation runbook)

One operator tool, `brief.py`, that hibernates the Daily AI Brief and brings it back.
PRD [`docs/prd/suspend-resume.md`](../../docs/prd/suspend-resume.md), decisions in
[`docs/adr/0019-suspend-resume-hibernation.md`](../../docs/adr/0019-suspend-resume-hibernation.md).

> **Status: built, not executed.** The mechanism is deployable; **running `suspend --execute`
> against the live pipeline needs the owner's explicit go** (PRD §8 step 4). `status` and the dry
> runs are safe at any time and change nothing.

**Hibernate, do not tear down.** Nothing is deleted except the WAF web ACL (recreated on resume)
and, as a separate explicitly confirmed step, superseded microVM image versions. Every table,
bucket, secret, domain, certificate, DNS record, URL and ARN survives — because the webhook URL,
the delivery API URL, the CloudFront DNS targets and two suffixed secret ARNs are hard-coded in the
production prompt, the eval harness config and IAM policies. A teardown would turn a restart into a
migration.

## What hibernation actually is

| State | Where it lives | Suspended value | Effect |
|---|---|---|---|
| Scheduled run | Anthropic Platform, `POST /v1/deployments/{id}/pause` | paused | no run fires; schedule, agent v4 and environment all survive; **missed weekdays are not backfilled**; manual `/run` still works |
| WAF | `ManagedAgentSandboxStack` parameter `WebhookWafEnabled` | `"false"` | the web ACL **and** its stage association are deleted (one shared condition — they reference each other) |
| Sign-ups | `BriefSubscribersStack` parameter `SignupsPaused` | `"true"` | `POST /subscribe` answers 503 with a paused page, storing nothing and emailing nobody. Confirm, unsubscribe and feedback keep working |
| Archive expiry | the pipeline bucket's lifecycle configuration (not CDK) | `expire-briefs-90-days` = `Disabled` | the `briefs/` archive stops being deleted. `expire-audio-7-days` stays **Enabled** — MP3s are regenerable and cost money |

Cost in the account today is ~$26/month of which ~$13 is idle: WAF $10.00, five secrets $2.00,
13 microVM image snapshots $0.96. Suspended, that becomes **$2.96** (or ~$2.07 after pruning).
Lambda, API Gateway, CloudFront, DynamoDB, S3 and SES are effectively $0 when nothing runs.

## Why parameters, and the one non-obvious property the scheme rests on

The toggles are **CloudFormation parameters**, not CDK context, so:

- flipping one is `aws cloudformation update-stack --use-previous-template` — **no asset is built,
  nothing is uploaded, and neither Node nor pip is needed**. That is what makes a restart a year
  from now plausible rather than a project.
- the state is **auditable from the account** (`describe-stacks`), not from a local file.

**A later `cdk deploy` does not silently flip the state back.** The CDK CLI's
`--previous-parameters` defaults to `true` and emits `UsePreviousValue: true` for any parameter
already on the stack, so an unrelated deploy preserves `WebhookWafEnabled=false`. The two ways to
lose that are `--no-previous-parameters` (which then demands every parameter explicitly) and passing
the parameter yourself — both deliberate acts. **If you deploy a stack while suspended, do not pass
either.**

## Setup

```bash
cd deploy/lifecycle
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt     # boto3 + httpx + pytest
.venv/bin/python -c "import boto3; boto3.client('lambda-microvms', region_name='us-east-1')"  # must not raise
```

Credentials are ambient: inherited static `AWS_*` keys are stripped in-process and the profile
(`$AWS_PROFILE`, else `default`) is used, matching this repo's `env -u AWS_ACCESS_KEY_ID ...
AWS_PROFILE=default aws ...` convention. The Anthropic key comes from `$ANTHROPIC_API_KEY` or
`~/.anthropic-managed-agents/ant-api-key.txt`. **No secret value is ever read** (`describe-secret`
only) or printed.

```bash
export ANTHROPIC_API_KEY=$(cat ~/.anthropic-managed-agents/ant-api-key.txt)
.venv/bin/python brief.py status
```

## The four commands

```bash
.venv/bin/python brief.py status                 # read-only; always safe
.venv/bin/python brief.py suspend                # DRY RUN — prints every call it would make
.venv/bin/python brief.py suspend --execute
.venv/bin/python brief.py resume                 # DRY RUN
.venv/bin/python brief.py resume --execute --test-run
.venv/bin/python brief.py prune-images            # DRY RUN; keeps 13.0 only; needs --execute AND --confirm
```

**Dry run is the default.** Without `--execute` nothing is called that could change anything, on
AWS or on the Platform. Both verbs are idempotent: a second run reports "already in state" and
changes nothing, and a run that stopped halfway is finished by re-running the same command.

`status` reports, in plain words: active / suspended / mixed, the next run time, the WAF, the
sign-up state, the bucket's lifecycle rules, the archive, image versions, which secrets are present,
subscriber **counts** (never an address), and the estimated monthly cost of being in exactly this
state.

## Suspending

**Prerequisite: both parameterized stacks must have been deployed once**, with their defaults
(which equal today's live state — introducing them is a no-op deployment). Until then, `suspend
--execute` refuses before changing anything, and the dry run says `WOULD REFUSE`.

```bash
cd deploy/managed-agent/cdk && cdk deploy ManagedAgentSandboxStack   # defaults: WebhookWafEnabled=true
cd ../../subscribers         && cdk deploy BriefSubscribersStack     # defaults: SignupsPaused=false
```

Then:

```bash
cd deploy/lifecycle
.venv/bin/python brief.py status | tee /tmp/pre-suspension-status.txt   # keep this
.venv/bin/python brief.py suspend                                       # review line by line
.venv/bin/python brief.py suspend --execute
git add state/last-suspend.json && git commit -m "chore(lifecycle): record the pre-suspension state"
```

Order, and why: **the scheduled run goes off first and the protection comes off last.**

1. write `state/last-suspend.json` (before any change)
2. `POST /v1/deployments/{id}/pause`
3. confirm no session is in flight
4. `SignupsPaused=true`
5. `expire-briefs-90-days` → `Disabled`
6. `WebhookWafEnabled=false`

If a step fails, the tool stops and says which one; re-running continues from there. If step 3 finds
a run in flight, the pause in step 2 has already stopped the *next* one — wait for the current run to
finish and re-run.

Afterwards, verify: no run fires at the next weekday 06:07 Europe/Berlin; `aws wafv2 list-web-acls
--scope REGIONAL` shows none for this project; the lifecycle configuration has `briefs/` disabled and
`audio/` unchanged; a sign-up attempt gets the paused page and writes no row; and an unsubscribe link
plus a feedback link from an already-sent brief still work.

## Resuming

```bash
cd deploy/lifecycle
.venv/bin/python brief.py resume                              # DRY RUN first
.venv/bin/python brief.py resume --execute --test-run         # recommended
```

Order: WAF back → sign-ups re-opened → (archive expiry deliberately left **disabled**) → **every
check** → unpause **last**.

`resume` refuses to unpause — and says which check failed — unless all of these pass:

| Check | What makes it fail |
|---|---|
| Both stacks | not `*_COMPLETE`, or the hibernation parameter missing |
| WAF | the ACL does not exist, **or** exists but is associated with no API Gateway stage (an unassociated ACL protects nothing) |
| microVM image | version 13.0 not `ACTIVE` |
| Secrets | any of the five unreadable or scheduled for deletion |
| Deployment / environment | archived, or the environment not `active` |
| Agent / model | agent archived; the pinned model not retrievable (a retirement **date** is a warning, not a block) |
| Brief archive | unreachable (empty is a warning: the first resumed run then has no priors) |
| Webhook endpoint | see below |
| Sessions | one still in flight |

**The webhook endpoint check, and why it is shaped this way.** A registration auto-disables after
sustained delivery failures, a redirect or a non-public address — none of which a pause causes, but a
year is a long time, and a disabled endpoint means the schedule fires and *nothing runs*. There is no
**documented** Managed Agents API for this, so the tool probes `GET /v1/webhooks`, which was verified
live on 2026-12-13 to return every endpoint's `url`, `state` and `disabled_reason` (this pipeline's
`.../prod/webhook` is `enabled`; an older malformed registration for the same URL is `disabled`).
Because that endpoint is undocumented, the check **degrades instead of trusting it**:

- found and enabled → **PASS**
- found and every registration disabled → **FAIL** (re-enable it in the Console first)
- listing unavailable or no match → **MANUAL**, which blocks the resume until either
  `--confirm-webhook` (you checked the Console yourself) or `--test-run`.

**`--test-run` is the stronger proof and the recommended path.** One run exercises the webhook
endpoint, the launcher Lambda, the signing secret, the environment key, the microVM image and the
agent in a single pass. It does **not** use `POST /v1/deployments/{production}/run`: the production
prompt's step 4 exports the subscriber fan-out and would email every confirmed subscriber. Instead it
creates a **temporary, unscheduled** deployment whose prompt has the delivery step replaced by a
do-not-deliver instruction, runs that once, and archives the temporary deployment again — always,
including on failure. A guard refuses outright to run any "no-delivery" prompt that still mentions a
delivery bearer or the fan-out variable. It reports the outputs written, the successful and rejected
fetch counts and any declined request; expect ~6 minutes and ~$0.50.

**The archive expiry stays disabled.** Re-enabling it on day one would immediately expire everything
older than 90 days — after a long suspension, the whole archive, including the priors the first
resumed run needs for its dedup check. Re-enable it deliberately, later:

```bash
.venv/bin/python brief.py resume --execute --reenable-brief-expiry   # warns what it purges
```

Finally, compare `status` against the pre-suspension output you kept, and confirm the next run time.

## What can age out during a long suspension

Checked automatically by `resume` unless stated otherwise.

| Thing | How to check | If it has aged out |
|---|---|---|
| **Pinned model** `claude-haiku-5-5` | `resume` warns on a retirement date; `GET /v1/models/claude-haiku-5-5` shows `deprecated_at`/`retires_at` (both `null` as of 2026-12-13; retirement not sooner than 2027-10-07) | A new agent version pinning a different model — an **owner decision**, not a resume step. ADR-0018's eval harness is how that gets decided |
| **Webhook endpoint registration** | `resume`'s check, or the Console → Webhooks | Re-enable/re-register it for the stack's `WebhookUrl` output, subscribed to `session.status_run_started` |
| **Environment key / signing secret** | `resume` checks they are readable; validity is only provable by a real run | Rotate per `deploy/managed-agent/README.md` and re-run `--test-run` |
| **Lambda runtime python3.13** | `aws lambda get-function-configuration --function-name daily-brief-agent-launcher --query Runtime` against AWS's deprecation schedule | Bump the runtime in the CDK and redeploy — a code change, outside this tool |
| **Pinned Lambda dependencies** | `deploy/managed-agent/microvm/launcher/requirements.txt` and `deploy/delivery/functions/deliver/requirements.txt` are fully pinned to the deployed versions; a redeploy ships exactly those | Nothing to do to resume. Updating them is a normal reviewed change with its own test run |
| **CDK bootstrap v32** | `aws cloudformation describe-stacks --stack-name CDKToolkit --query "Stacks[0].Parameters"` | Only matters if a resume needs a real `cdk deploy`; re-bootstrap first (`cdk bootstrap`) |
| **ACM certificates** for `briefing.`/`feedback.mschweier.com` | `aws acm list-certificates --query "CertificateSummaryList[].{D:DomainName,S:Status}"` | They renew automatically **only** while their DNS validation records and the domain registration survive. **Domain or DNS lapse is the one failure this design cannot absorb** — keep the registration alive |
| **microVM image 13.0** | `resume`'s check | Rebuild it — the verified source is in the artifact bucket and in the repo, but its pip/npm dependencies are unpinned, so you get a functionally equivalent new version, not 13.0 back. See "Rebuilding the microVM image" below |
| **SES** | `aws sesv2 get-account --query ProductionAccessEnabled` (true, 50,000/day as of 2026-12-13) | Nothing — a pause does not affect it |

## Rollback, step by step

| Step | Inverse | Caveat |
|---|---|---|
| Platform pause | `POST /v1/deployments/{id}/unpause` (`resume`) | resumes from the **next** occurrence; missed weekdays are not backfilled |
| `WebhookWafEnabled=false` | the opposite `update-stack` (`resume`) | the ACL comes back under the same name with a **new Id/ARN**; its CloudWatch metric history and sampled requests do not carry over, and a suspend immediately followed by a resume can hit WAFv2's eventual consistency on the reused name |
| `SignupsPaused=true` | the opposite `update-stack` (`resume`) | none — no row was ever touched |
| `expire-briefs-90-days` disabled | `resume --reenable-brief-expiry` | **purges everything older than 90 days immediately** |
| Pinned dependencies / `cdk.json` flag | ordinary `git revert` | the first deploy after pinning does update the launcher and deliver function code (same library versions, dev artifacts removed) |
| `prune-images` | **none** | irreversible; that is why it needs its own typed confirmation |

## Full-rebuild fallback (if a restart is not possible as-is)

Only if the image or an identity is genuinely gone. In order:

1. **Do not delete the RETAINed resources.** The tables, secrets and site buckets survive a stack
   delete and a later `cdk deploy` would collide with them.
2. Rebuild the microVM image — see **"Rebuilding the microVM image"** above for the verified source
   (the artifact bucket's `app.zip` and the repo are byte-identical), the procedure, and why the
   result is a functionally equivalent new version rather than a restored 13.0. The unpinned
   pip/npm dependencies are a known, accepted gap: pinning them would require a rebuild, which
   FR-10 keeps out of suspend/resume.
3. Re-register the webhook URL and repopulate the two Anthropic secrets (README step 2/4).
4. Create a new scheduled deployment from `deploy/managed-agent/deployment.json` (deployments are
   immutable: POST a new one, archive the old) and update `_live_deployment_id`.
5. Validate with `brief.py resume --execute --test-run` before the first real send.

## IAM — run this under a scoped principal (recommendation, not created here)

`update-stack` on these stacks executes as the CDK **cfn-exec role**, which is effectively
administrative: anyone who can run `suspend` can, through that role, change anything in the stacks.
**This is an owner-only tool.** The credentials used to verify ADR-0019 and this tool were the
account **root** identity (what `AWS_PROFILE=default` resolves to here); prefer a dedicated IAM
principal with the following policy. This tool deliberately creates no IAM principal.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Sid": "Identity", "Effect": "Allow", "Action": "sts:GetCallerIdentity", "Resource": "*"},
    {"Sid": "Stacks", "Effect": "Allow",
     "Action": ["cloudformation:DescribeStacks", "cloudformation:UpdateStack", "cloudformation:GetTemplateSummary"],
     "Resource": ["arn:aws:cloudformation:us-east-1:740353583786:stack/ManagedAgentSandboxStack/*",
                  "arn:aws:cloudformation:us-east-1:740353583786:stack/BriefSubscribersStack/*"]},
    {"Sid": "PassCfnExecRole", "Effect": "Allow", "Action": "iam:PassRole",
     "Resource": "arn:aws:iam::740353583786:role/cdk-hnb659fds-cfn-exec-role-740353583786-us-east-1"},
    {"Sid": "BucketLifecycle", "Effect": "Allow",
     "Action": ["s3:GetLifecycleConfiguration", "s3:PutLifecycleConfiguration", "s3:ListBucket"],
     "Resource": "arn:aws:s3:::cowork-polly-tts-740353583786"},
    {"Sid": "WafRead", "Effect": "Allow",
     "Action": ["wafv2:ListWebACLs", "wafv2:GetWebACL", "wafv2:ListResourcesForWebACL"], "Resource": "*"},
    {"Sid": "SecretMetadataOnly", "Effect": "Allow", "Action": "secretsmanager:DescribeSecret",
     "Resource": ["arn:aws:secretsmanager:us-east-1:740353583786:secret:daily-brief-agent/*",
                  "arn:aws:secretsmanager:us-east-1:740353583786:secret:daily-ai-brief/*"]},
    {"Sid": "SubscriberCounts", "Effect": "Allow", "Action": "dynamodb:Query",
     "Resource": "arn:aws:dynamodb:us-east-1:740353583786:table/brief-subscribers/index/status-index"},
    {"Sid": "ImageVersions", "Effect": "Allow",
     "Action": ["lambda:GetMicrovmImage", "lambda:ListMicrovmImageVersions"], "Resource": "*"},
    {"Sid": "PruneImagesOnly", "Effect": "Allow", "Action": "lambda:DeleteMicrovmImageVersion",
     "Resource": "arn:aws:lambda:us-east-1:740353583786:microvm-image:claude-daily-brief-worker"}
  ]
}
```

Notes: **`secretsmanager:GetSecretValue` is deliberately absent** — the tool reads metadata only.
Drop `PruneImagesOnly` unless you are pruning. The `lambda:*Microvm*` action names follow the
reference implementation's casing convention and are the actions behind
`aws lambda-microvms get-microvm-image` / `list-microvm-image-versions`; if a call is denied,
check the exact action name in the denial message rather than broadening the policy.

## `prune-images` (irreversible, never part of suspend)

All 13 ACTIVE versions cost ~$0.96/month together; pruning to one saves ~$0.89/month — about 7% of
the idle bill.

**Owner decision, 2026-12-13 (PRD D1): the 12 superseded versions (1.0–12.0) are not kept.**
`--keep` therefore defaults to **1** — version 13.0, the one `resume` depends on. The latest active
version is never deleted under any flag, the typed confirmation is still required on top of
`--execute`, and `suspend` never calls this: it is its own step, run deliberately at suspension time.

```bash
.venv/bin/python brief.py prune-images                                    # dry run, keeps 13.0 only
.venv/bin/python brief.py prune-images --execute --confirm "delete image versions"
```

After pruning there is **no older image version to roll back to**. That is acceptable because the
image can be rebuilt from source — see the next section for exactly what that takes and what it does
*not* guarantee. Rebuilding is not something `resume` does, so after pruning, a corrupted or deleted
13.0 turns a restart into the full-rebuild path below, not a one-command rollback.

## Rebuilding the microVM image (after pruning, this is the only fallback)

**Is the image source still available? Yes, twice over, and they agree.**

- `s3://daily-brief-agent-image-artifacts-740353583786-us-east-1/app.zip` — 46,324 bytes, last
  modified **2026-07-07 06:23:14 UTC** (08:23 Berlin), which matches image version **13.0**'s
  `createdAt` of 08:23:15+02:00 to the second: this object **is** the input of the v13 build. The
  bucket is versioned, so every earlier build's zip is still there too (13 versions, one per image
  build).
- The repo. Verified 2026-12-13 by downloading that object and hashing it: **all 11 files in it are
  byte-identical to the current repo sources** — `microvm/Dockerfile`, `microvm/worker/package.json`,
  `microvm/worker/worker.mjs`, the six `pipeline/*.py` files, and
  `skills/daily-ai-brief/{SKILL.md,sources.md}`.

So a rebuild has a correct, verified input. What it does **not** have is a reproducible build:

- `Dockerfile` installs the pipeline's Python dependency with a bare `pip install boto3`, and the
  worker with `npm install --omit=dev` against `@anthropic-ai/sdk ^0.104.1` and
  `@aws-sdk/client-secrets-manager ^3.600.0`. **Those are unpinned**, and the versions actually
  inside image 13.0 cannot be read without a shell into the image (a mutating action). A rebuild
  therefore resolves whatever is current and produces a **functionally equivalent, not identical**
  image — a new version number (14.0), not a restored 13.0.
- It needs Docker, the build role (`daily-brief-agent-build-role`) and the artifact bucket, i.e. the
  one thing the hibernation design otherwise never requires.

**Procedure** (full detail in `deploy/managed-agent/README.md` step 5): stage `Dockerfile` +
`worker/` + `skills/` + `pipeline/` into one directory, zip it, upload as `app.zip`, run
`aws lambda-microvms create-microvm-image` with `--base-image-arn
arn:aws:lambda:us-east-1:aws:microvm-image:al2023-1` and `--execution-role-arn` the build role, poll
`get-microvm-image` until the new version is ACTIVE, then **validate with
`brief.py resume --execute --test-run` before the schedule goes back on** — that run is what proves
the freshly resolved dependencies actually work.

## Tests

```bash
cd deploy/lifecycle && .venv/bin/python -m pytest -q      # 86 tests
```

Hand-written fakes, not moto: there is no moto coverage for `lambda-microvms`, and the property that
matters most — "a dry run makes **zero** mutating calls" — is only provable against clients that
record every call and raise if asked to mutate. Covered: dry run, ordering, idempotence, a failure in
the middle, every refusal, the lifecycle document's preservation (including
`TransitionDefaultMinimumObjectSize`), the state record's no-secrets/no-personal-data guard, the
test-run prompt surgery and its guard, and that the temporary deployment is archived even on error.

## Naming caution

The microVM image's own lifecycle hooks are literally named `suspend` and `resume`
(`deploy/managed-agent/microvm/Dockerfile`). "Suspend/resume" here always means the pipeline-level
hibernation above, never those hooks.
