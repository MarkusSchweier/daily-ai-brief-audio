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
| Sign-ups | `BriefSubscribersStack` parameter `SignupsPaused` | `"true"` | `POST /subscribe` answers 503 with a paused page, storing nothing and emailing nobody. Confirm, unsubscribe and feedback keep working. **The site itself is unchanged**: `briefing.mschweier.com` still shows the normal form, and the "paused" text appears only once a visitor submits it (the page is static; nothing tells it the state in advance) |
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

**How long each verb takes**, so you know whether it has hung:

| Command | Typical | What dominates it |
|---|---|---|
| `status` | 5–15 s | ~15 read calls across CloudFormation, S3, WAFv2, Secrets Manager, DynamoDB, `lambda-microvms` and four Platform GETs |
| any dry run | 5–20 s | the same reads; no waiters |
| `suspend --execute` | **3–8 min** | two CloudFormation stack updates, serialised; the WAF delete is the slow one (a web ACL and its association, ~2–5 min). The Platform pause and the S3 PUT are seconds |
| `resume --execute` | **3–8 min** | the same two updates, recreating the ACL; plus up to 60 s of WAF-visibility retries |
| `resume --execute --test-run` | **+6–12 min** | one real agent run (production runs take ~5–7 min of active time), then the checks |
| `prune-images --execute` | 1–2 min | one delete call per version |

A stack update that takes much longer than ten minutes is worth looking at in the console — the tool
is waiting on CloudFormation's own waiter (10 s × up to 90 attempts, i.e. it gives up after 15 min).

### Each CDK app has its own venv

The stack deploys in "Suspending" below are run from each CDK app's own directory, each with its own
virtualenv and its own `cdk.json` — they are separate dependency sets, and `cdk` resolves context
from the current directory:

```bash
cd deploy/managed-agent/cdk && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
source .venv/bin/activate && cdk diff ManagedAgentSandboxStack    # then `deactivate`

cd deploy/subscribers && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
source .venv/bin/activate && cdk diff BriefSubscribersStack       # then `deactivate`
```

`cdk` itself comes from Node (`npm install -g aws-cdk`); the venv provides `aws-cdk-lib` for the
Python app that `cdk` executes. `deploy/lifecycle`'s own venv is unrelated to both and needs no
Node — that is the whole point of the parameter design.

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

Note what a visitor sees: the site still presents the normal sign-up form, and the paused message
appears **after** they submit it (503 → `site/app.js`'s paused branch). The form is a static page
with no knowledge of the parameter. Changing that would mean either a status endpoint or a site
redeploy at toggle time, and a site redeploy at toggle time is exactly what the parameter design
avoids — so this is deliberate, not an oversight. If a banner-before-submitting is wanted later, it
is a separate, deployed-in-advance change (and `briefing.mschweier.com` could carry it as static copy
only while actually paused).

## Resuming

```bash
cd deploy/lifecycle
.venv/bin/python brief.py resume                              # DRY RUN first
.venv/bin/python brief.py resume --execute --test-run         # recommended
```

Order: deployment identity → WAF back → (archive expiry deliberately left **disabled**) → **every
check** → unpause → sign-ups re-opened **last**, once the deployment reports `active`. Whatever fails
on the way, the sign-up form is still closed.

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
including on failure (and any leftover `lifecycle-resume-no-delivery-*` deployment from an
interrupted earlier run is archived before a new one starts). It reports the outputs written, the
successful and rejected fetch counts, any declined request, and the agent's own final message
verbatim; expect ~6 minutes and ~$0.50. **It passes only if the run wrote all four outputs** —
today's dated brief plus `listening-script.txt`, `candidates.json` and `source-usage.json` — ended
with stop reason `end_turn`, and had no declined request.

**What "guarded" means here, and what the worst case is.** The guard is at the **prompt level**:
the delivery step is removed from the prompt and `guard_no_delivery()` refuses to run any prompt
that still contains `ENABLE_SUBSCRIBER_FANOUT=1`, `DELIVERY_BEARER_SECRET_ARN` or
`delivery-bearer-secret`, aborting before the temporary deployment is created. That is an
instruction to the agent, not an IAM boundary: the microVM role can still read the delivery bearer
(ADR-0015 D6 grants it unconditionally), so an agent that decided on its own to run
`delivery_client.py` in delivery mode **could** reach `POST /deliver`. The realistic worst case is
therefore **one extra brief delivered to the owner and the four confirmed subscribers** — the same
content the pipeline sends every weekday, a day early, costing a few cents of Polly and SES. Nothing
is deleted, no subscriber row changes, and the fan-out is capped at the confirmed list. If even that
is unacceptable on the day, skip `--test-run` and use `--confirm-webhook` after checking the Console
by hand. (Observed behaviour: the 2026-10-17 no-delivery validation run and the two before it
followed the instruction and delivered nothing.)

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
| **Pinned Lambda dependencies** | `deploy/managed-agent/microvm/launcher/requirements.txt` and `deploy/delivery/functions/deliver/requirements.txt` are fully pinned; a redeploy ships exactly those | Nothing is needed to *resume*. But see the re-audit step below — pinning freezes the versions, which is the point, and also freezes any vulnerability they have |
| **CDK bootstrap v32** | `aws cloudformation describe-stacks --stack-name CDKToolkit --query "Stacks[0].Parameters"` | Only matters if a resume needs a real `cdk deploy`; re-bootstrap first (`cdk bootstrap`) |
| **ACM certificates** for `briefing.`/`feedback.mschweier.com` | `aws acm list-certificates --query "CertificateSummaryList[].{D:DomainName,S:Status}"` | They renew automatically **only** while their DNS validation records and the domain registration survive. **Domain or DNS lapse is the one failure this design cannot absorb** — keep the registration alive |
| **microVM image 13.0** | `resume`'s check | Rebuild it — the verified source is in the artifact bucket and in the repo, but its pip/npm dependencies are unpinned, so you get a functionally equivalent new version, not 13.0 back. See "Rebuilding the microVM image" below |
| **SES** | `aws sesv2 get-account --query ProductionAccessEnabled` (true, 50,000/day as of 2026-12-13) | Nothing — a pause does not affect it |

### Re-audit the dependencies before the first real send after a long pause

Pinning is what makes a restart safe; it also means the code comes back **exactly as old as the day
it was frozen**. Nothing in `resume` checks for advisories, so do this once, by hand, before the
first brief actually goes out (not as a blocker on `resume` itself — a paused pipeline with a
vulnerable library is not reachable by anyone):

```bash
cd deploy/lifecycle && .venv/bin/pip install -q pip-audit
.venv/bin/pip-audit -r ../managed-agent/microvm/launcher/requirements.txt
.venv/bin/pip-audit -r ../delivery/functions/deliver/requirements.txt
```

Bump only what an advisory names, keep every other pin, re-resolve under the platform lock
(`--platform manylinux2014_aarch64 --implementation cp --python-version 3.13 --abi cp313
--only-binary=:all:`) to prove nothing else moves, then `cdk deploy` the affected stack and validate
with `--test-run`. Three pins were bumped exactly this way on 2026-12-13 (certifi, anyio, urllib3).
Also check at the same time whether the python3.13 Lambda runtime is still supported (see the table
above) and whether `npm audit` has anything to say about the image's two Node dependencies — the
image's deps are NOT pinned, so a rebuild is the only way to move them.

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
2. Rebuild the microVM image — see **"Rebuilding the microVM image"** below for the verified source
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
cd deploy/lifecycle && .venv/bin/python -m pytest -q
```

Hand-written fakes, not moto: there is no moto coverage for `lambda-microvms`, and the property that
matters most — "a dry run makes **zero** mutating calls" — is only provable against clients that
record every call and raise if asked to mutate. **Every fake call is validated against the real
service model with botocore's own `ParamValidator`** (no credentials, no network), which is what
turns "the fake accepted it" into "the real client would accept it" — a review found a request-shape
bug that the un-validating fakes had happily passed.

Covered: dry run, ordering, idempotence, a failure in the middle, every refusal and its exit code,
the lifecycle document's preservation (including the top-level
`TransitionDefaultMinimumObjectSize`), the state record's no-secrets/no-personal-data guard and its
survival of a re-run, the deployment-identity preflight, the test-run prompt surgery and its guard,
and that the temporary deployment is archived even on error.

## Naming caution

The microVM image's own lifecycle hooks are literally named `suspend` and `resume`
(`deploy/managed-agent/microvm/Dockerfile`). "Suspend/resume" here always means the pipeline-level
hibernation above, never those hooks.
