# 0019. Hibernate the pipeline with CloudFormation parameters and one operator tool

- Status: **Proposed** — the owner ratifies this when giving the go for the suspension. Nothing
  in it is applied before that; the pre-suspension hardening in D7 is safe to merge either way.
- Date: 2026-12-13
- Deciders: architect (Claude), owner (Markus)
- PRD: [`docs/prd/suspend-resume.md`](../prd/suspend-resume.md)
- Touches: `deploy/managed-agent/cdk/` (one parameter + condition, a stage throttle, `cdk.json`),
  `deploy/subscribers/` (one parameter, the subscribe handler, `site/app.js`), a new
  `deploy/lifecycle/`, and the pinned Lambda requirements.
- Unchanged by this decision: every resource name, URL, ARN, DNS record and secret value; the
  `daily-ai-brief` skill; the agent definition (v4); `deploy/delivery/`'s contract and code; the
  microVM image; `FeedbackStack` and `BriefDeliveryStack` templates.
- Related: ADR-0006 (the scheduled deployment this pauses), ADR-0010 (webhook idempotency, part of
  the gate that survives the WAF going away), ADR-0015 (`deliveryDecoupled`, hardened here in D7),
  ADR-0017 (the `audio/*` bucket policy owned by `BriefSubscribersStack`), ADR-0018 (the production
  prompt whose hard-coded URLs and ARNs rule teardown out).

## Context

The owner wants to stop the daily brief for an open-ended period at close to zero idle cost, keep
all code and data, and restart it with one action. The PRD sets the frame; three facts from the live
account set the design.

**1. The idle bill is small and concentrated.** Verified in the account today: the WAF web ACL
`daily-brief-agent-webhook-web-acl` costs **$10/month** ($5 per web ACL + $1 per rule × 5 rules —
four AWS managed rule groups and the per-IP rate limit on `/webhook`); the five Secrets Manager
secrets cost **$2.00/month**; the 13 ACTIVE microVM image versions cost **$0.96/month** of snapshot
storage. Everything else — Lambda, API Gateway, DynamoDB on-demand, Polly, SES, S3 — bills per use
and is genuinely zero when nothing runs. So ~**$13/month** idle, of which **$10 is one resource**.

**2. Tearing down and redeploying later is not an option.** The named DynamoDB tables, secrets and
site buckets carry `RETAIN`, so a later `cdk deploy` would collide with the surviving resources. And
the identities are load-bearing in places CloudFormation does not reach: `deployment.json`'s
production prompt hard-codes the delivery API base URL `https://6nbe4wsng6.execute-api...` **and two
secret ARNs including their random suffixes** (`...delivery-bearer-secret-AzvpYF`,
`...recent-briefs-read-bearer-secret-l8UJaq`); the same URL is hard-coded in
`deploy/eval-harness/harness/local_config.py`; the webhook URL is registered Anthropic-side; the
CloudFront distributions are the DNS targets for `briefing.` and `feedback.mschweier.com`. A
redeploy changes all of them and turns a restart into a migration.

**3. The toggle must not need a toolchain.** A restart may be a year out. The launcher's
requirements are open-ended (`anthropic>=0.116.0`, `boto3>=1.34.0`, `aws-lambda-powertools>=3.0`),
so any future `cdk deploy` that rebuilds the asset would ship untested majors into the one Lambda
that authenticates the webhook. `cdk diff` today already shows `ManagedAgentSandboxStack`,
`FeedbackStack` and `BriefDeliveryStack` differing **only** in Lambda asset hashes — i.e. a redeploy
would change code that nobody changed. Suspend and resume must therefore touch **no asset** and
require neither Node nor pip.

Two more constraints shaped the details. The Platform's `POST /v1/deployments/{id}/pause` resumes
from the **next occurrence with no backfill**, leaves `/run` working, and records
`paused_reason: {"type":"manual"}` — so the schedule itself needs no edit. And the pipeline bucket
`cowork-polly-tts-740353583786` is **not** CDK-managed: its lifecycle config (verified: two enabled
rules, `expire-audio-7-days` on `audio/` and `expire-briefs-90-days` on `briefs/`, plus
`TransitionDefaultMinimumObjectSize: all_storage_classes_128K`) is set imperatively, and
`PutBucketLifecycleConfiguration` **replaces the whole document**.

*(Naming caution: the microVM image's own hooks are literally named `suspend` and `resume`
(verified on every image version). "Suspend/resume" in this ADR always means the pipeline-level
hibernation below, never those hooks.)*

## Decision

### D1 — Hibernation state lives in CloudFormation **parameters**, toggled with `update-stack --use-previous-template`

We will add two `String` parameters with `AllowedValues: ["true", "false"]`:

| Parameter | Stack | Default | Effect when flipped |
|---|---|---|---|
| `WebhookWafEnabled` | `ManagedAgentSandboxStack` | `"true"` | `"false"` deletes the web ACL and its association (D2) |
| `SignupsPaused` | `BriefSubscribersStack` | `"false"` | `"true"` makes `/subscribe` answer 503 (D3) |

The defaults equal today's live state, so introducing them is a no-op deployment. Both stacks today
carry only `BootstrapVersion` and were deployed by CDK with the `cdk-hnb659fds-cfn-exec-role`
(verified), so adding parameters is additive.

Suspend and resume are then `aws cloudformation update-stack --use-previous-template --parameters
...` (or a change set when the operator wants to see the plan first). Because the template is the
already-deployed one and only a parameter changes, CloudFormation touches only the conditioned
resources: **no asset is built, nothing is uploaded, and neither Node nor pip is needed.**

**Verified: `cdk deploy` does not silently flip the state back.** The CLI's `--previous-parameters`
flag defaults to `true` (`usePreviousParameters: options.usePreviousParameters ?? true` in the
bundled CLI, v2.1129.0), and on that path `ParameterValues` checks `key in previousValues` **before**
the template `Default`, emitting `UsePreviousValue: true`. So a future `cdk deploy` of an unrelated
change preserves `WebhookWafEnabled=false`. The two ways to lose that are `--no-previous-parameters`
(which then demands every parameter explicitly) and passing the parameter yourself; both are
deliberate acts. `deploy/lifecycle/README.md` must state this, because it is the single
non-obvious property the whole scheme rests on.

Parameters also make the state **auditable from the account**: `describe-stacks` shows it. CDK
context would keep it only in a local file.

### D2 — One condition covers both the web ACL and its association; resume recreates, it does not restore

`WebhookWebACL` and `WebhookWebACLAssociation` are both L1 constructs in `_build_waf`, and the
association references `web_acl.attr_arn`, so they take the **same** `CfnCondition`
(`WebhookWafEnabledCondition`). A conditioned resource cannot be referenced by an unconditioned one,
so splitting them is not an option. `_build_waf`'s return value is discarded at the call site and no
`CfnOutput` exports the ACL, so nothing else needs the condition.

Resume **recreates** the ACL under the same name with a **new Id and ARN**. That is acceptable
because the only reference is in-stack, but it has two consequences: the WAF CloudWatch metrics and
sampled requests from before the suspension do not carry over, and a suspend immediately followed by
a resume can hit WAFv2's eventual consistency on the reused name. The tool therefore treats resume
as a recreate (D6 asserts the association exists afterwards) and does not pretend to restore.

### D3 — `SignupsPaused` reaches the subscribe Lambda as an environment variable; the 503 page is shipped in advance

The subscribe Lambda already gets env vars via `add_environment` (`API_BASE_URL`,
`SUBSCRIBERS_TABLE_NAME`), so `SIGNUPS_PAUSED` joins them with the parameter's `Ref` as its value.
When it is `"true"`, the handler returns **503** with a friendly `render_page()` body **before**
anything else: no `get_table()`, no `put_item`, no SES send, no honeypot branch, no token minted.
`confirm`, `unsubscribe` and the feedback form are untouched — anyone mid-flow with a live confirm
link can still complete or leave, and `brief-subscribers` keeps every row.

`site/app.js` must change too: its `.then()` today ignores `response.ok` and shows the success text
for **any** HTTP response, so a 503 would currently read as "check your inbox". It gains an explicit
`response.status === 503` branch showing the paused copy, with every other status keeping today's
deliberately neutral message (the enumeration-neutrality of PRD `public-subscriptions` AC-9 is
unaffected: a 503 is global, not per-address).

**Both the handler change and the site change ship before the suspension, in a normal reviewed
deploy.** That is what makes D1's "no asset build at toggle time" true: the paused behaviour is
already in the deployed code and the deployed site, waiting for the parameter.

### D4 — Suspend disables only `expire-briefs-90-days`; resume leaves it disabled

The `briefs/` archive is the brief history, and it is also what `GET /recent-briefs` serves as
priors. A 90-day expiry running through a long suspension would silently delete it.

Suspend reads the current lifecycle configuration, sets **only** the `expire-briefs-90-days` rule to
`Disabled`, and PUTs it back with every other field — including `expire-audio-7-days` and the
top-level `TransitionDefaultMinimumObjectSize`, which the replace-semantics of
`PutBucketLifecycleConfiguration` would otherwise reset — byte-identical. It then re-reads and
diffs to prove the round-trip. `expire-audio-7-days` stays **Enabled**: audio links already expire
in 7 days by design, and keeping stale MP3s costs money for nothing.

**Resume leaves the rule Disabled** and says so in its output. Re-enabling it on day one would
immediately expire every object older than 90 days — after a longer suspension, the entire archive,
including the priors the first resumed run needs for its dedup check. Re-enabling is an explicit,
separate `--reenable-brief-expiry`, to be run once a few fresh briefs have accumulated.

This is the one piece of hibernation state **not** in CloudFormation, so `status` must read it from
S3 rather than infer it.

### D5 — One idempotent operator tool, `deploy/lifecycle/brief.py`, dry-run by default

A new top-level deploy unit, because hibernation spans two CDK stacks, the Anthropic Platform and a
non-CDK bucket, and belongs to none of them. Commands: `status`, `suspend`, `resume`,
`prune-images`. Properties:

- **Account check first.** Refuse to proceed unless `sts:GetCallerIdentity` returns `740353583786`,
  before any read, matching the repo's standing AWS convention.
- **Dry run unless `--execute`.** Every mutation is printed as the exact API call it will make.
- **Idempotent.** Each step inspects before acting and reports `already-in-state` rather than
  re-issuing; a half-finished suspend is finished by re-running the same command.
- **Ordered so a partial failure is safe.** Suspend: account check → **pause the Platform deployment
  first** → confirm no session is in flight → `SignupsPaused=true` → disable the `briefs/` rule →
  `WebhookWafEnabled=false` last. Resume brings the WAF back, runs every D6 check, **unpauses**,
  proves the schedule is active, and re-opens sign-ups **last**: whatever fails on the way, the form
  is still closed. The invariant is that the scheduled run is off before protection is removed, and
  back on only after everything it depends on is verified.
- **Live ids come from the repo, not from flags.** The deployment id is read from
  `deployment.json`'s `_live_deployment_id` (`depl_01WXFPPJfy5JaQju9LUtXrcH` today), which is
  already the repo's source of truth and is updated by every cut-over; stack names, the bucket, the
  image name and the rule id are module constants. Nothing is typed at the prompt that could be
  typed wrong.
- **No secret values, ever.** Secrets are checked by `describe-secret` metadata only (D6).

### D6 — Resume gates on explicit checks, with an optional real run

`resume` refuses to unpause until all of these pass, and prints each: both stacks in
`*_COMPLETE` with no drift in the two parameters; the web ACL exists **and**
`list-resources-for-web-acl --resource-type API_GATEWAY` lists the `prod` stage (verified today as
`.../restapis/bz4yv27wjf/stages/prod` — an ACL that exists but is unassociated protects nothing);
microVM image version **13.0** still `ACTIVE`; all five secrets readable as metadata and not
scheduled for deletion; the Anthropic **webhook endpoint still enabled** (it auto-disables only on
sustained delivery failure, a redirect, or a non-public address — none of which a pause causes, but
a year is a long time); the agent's pinned model still served; and the computed next run time
printed for the owner to confirm. `--test-run` additionally triggers one `POST /run` with the
delivery step removed from the prompt, exactly as the 2026-10-17 no-delivery validation did —
`/run` works while paused, so this proves the pipeline end to end **before** the schedule is live.

### D7 — Harden two latent traps before suspending

Both are cheap now and expensive to rediscover in a year.

1. **Commit `"deliveryDecoupled": true` into `deploy/managed-agent/cdk/cdk.json`.** The flag is
   missing from it today, so a `cdk deploy` without `-c deliveryDecoupled=true` silently re-grants
   Polly/S3/SES/DynamoDB-Query and the feedback secret to `MicroVmExecutionRole` — undoing ADR-0015
   FR-1. A resume operator with no context would hit this on the first redeploy. The existing
   `tests/test_execution_role_strip.py` gains an assertion that the **default** synth is stripped.
2. **Pin the launcher's and the deliver Lambda's dependencies** to the versions actually running.
   Derive them from the **deployed artifacts** (`lambda get-function` → the code location → the
   bundled `*.dist-info` versions), not from a fresh resolve, which would pin whatever PyPI serves
   today. Keep the launcher's two-pass bundling comment intact — it documents a real, already-paid-
   for bug (`standardwebhooks` ships sdist-only and cannot pass `--only-binary=:all:`).

### D8 — `prune-images` is opt-in, is not part of `suspend`, and never touches the latest active version

All 13 ACTIVE versions together cost **$0.96/month**; pruning to one saves **~$0.89/month**, about
7% of the idle bill, and destroys every rollback target — irreversibly, since the image cannot be
rebuilt without Docker, the build role and the now-unpinned dependency set. The money is not where
the risk is. So `prune-images` is a separate command, never called by `suspend`, defaulting to
`--keep 2` (13.0 plus one predecessor), refusing to delete `latestActiveImageVersion` under any
flag, and requiring its own typed confirmation **in addition** to `--execute`.

**Amendment, 2026-12-13 (owner decision; PRD D1 decided YES).** The default is now **`--keep 1`**,
not 2: the owner decided the 12 superseded versions (1.0–12.0) need not be kept, leaving only 13.0,
the version `resume` depends on. Everything else in D8 stands — separate command, never called by
`suspend`, never deletes `latestActiveImageVersion`, own typed confirmation. The "destroys every
rollback target" consequence is therefore accepted rather than deferred, which this ADR's original
text understated in one respect: the image *can* be rebuilt, and its input is verified intact — the
artifact bucket's `app.zip` (2026-07-07 06:23:14 UTC, matching 13.0's `createdAt`) is byte-identical
to the current repo sources across all 11 files — but its pip/npm dependencies are unpinned, so a
rebuild produces a functionally equivalent **new** version requiring `--test-run` validation, not a
restored 13.0. See `deploy/lifecycle/README.md` → "Rebuilding the microVM image".

### D9 — The tool runs on the operator's own least-privilege credentials, and never reads a secret value

The tool needs: `sts:GetCallerIdentity`; `cloudformation:DescribeStacks` + `UpdateStack` (+
`CreateChangeSet`/`DescribeChangeSet`/`ExecuteChangeSet`) on the two stacks;
`s3:GetBucketLifecycleConfiguration` + `PutBucketLifecycleConfiguration` on the one bucket;
`wafv2:GetWebACL` + `ListResourcesForWebACL`; `lambda:ListMicrovmImageVersions` (+
`DeleteMicrovmImageVersion` only for `prune-images`); and `secretsmanager:DescribeSecret` — **never
`GetSecretValue`**. Anthropic calls use `ANTHROPIC_API_KEY` from
`~/.anthropic-managed-agents/ant-api-key.txt`, the convention `sync.py`, `trigger.py` and the eval
harness already use; the key is read from the environment and never written anywhere.

Two notes the runbook must carry. `update-stack` on these stacks executes as the CDK
**cfn-exec role**, which is effectively administrative — anyone who can run `suspend` can, through
that role, change anything in the stacks, so this is an owner-only tool, not something to hand out.
And the credentials used to verify this ADR were the account **root** identity (what `AWS_PROFILE=default`
resolves to here); the tool should be run under a scoped IAM principal with the policy above
instead, and the runbook should say so rather than assume.

### D10 — The Platform side is paused, never deleted

`suspend` calls `POST /v1/deployments/{id}/pause` and `resume` calls `/unpause`. The deployment, its
schedule (`7 6 * * 1-5`, Europe/Berlin), its environment and its pinned agent v4 all survive
untouched; `_deployment_history` is **not** rewritten, because nothing is archived. Resume therefore
restores the exact production configuration that was live, with no new deployment to create and no
prompt to re-POST. Missed weekdays are **not** backfilled, which is the intended behaviour: a stale
brief is worse than no brief.

## Alternatives considered

- **Full teardown and redeploy later.** Rejected: `RETAIN`ed tables/secrets/buckets collide on
  redeploy, and the webhook URL, delivery API URL, CloudFront DNS targets and suffixed secret ARNs
  all change — and three of those are hard-coded in the production prompt, the eval harness config
  and IAM policies (Context, fact 2). Saves ~$3/month more and costs a migration.
- **CDK context flags instead of parameters.** Rejected: the toggle would then require a synth
  (Node + pip), rebuild every Lambda asset — reintroducing exactly the unpinned-dependency risk D7
  removes — and keep the hibernation state in a local file instead of the account. Context is also
  easy to forget, which is precisely the `deliveryDecoupled` failure mode D7 is fixing.
- **Move the five secrets to SSM Parameter Store** (`$2/month` → $0). Rejected: every ARN changes,
  and those ARNs are embedded in the production prompt, in IAM policies and in the microVM image —
  a rebuild of the one thing this design most wants to avoid rebuilding. $2/month does not buy that.
- **Delete and recreate the secrets around the suspension.** Rejected: recreation produces new
  random ARN suffixes (same problem as above), the values would have to live somewhere in the
  meantime, and Secrets Manager's 7–30 day recovery window makes the timing awkward.
- **Delete just the WAF out-of-band (`wafv2 delete-web-acl`).** Rejected: it drifts the stack, and
  the next `cdk deploy` silently recreates it. The condition keeps CloudFormation's view true.
- **Set the schedule to a cron that never fires, instead of pausing.** Rejected: it edits the
  production deployment (immutable — a new deployment plus an archive) and leaves a misleading
  schedule in the repo. Pause is the platform's own, reversible switch.
- **Leave signups open while suspended.** Rejected: a confirming subscriber would get an instant
  welcome brief and then silence for months. 503 is the honest answer.

## Consequences

**Positive.** Idle cost falls from ~$13 to ~**$3/month** (secrets $2.00 + snapshots $0.96), ~$2.07
if images are later pruned, with **no resource renamed, no URL changed, no data deleted**. Suspend
and resume are each one command, auditable in `describe-stacks`, and need no toolchain — the
property that makes a restart a year from now plausible rather than a project. The pre-suspension
hardening (D7) fixes two real traps that exist today, independently of whether the suspension
happens.

**Negative / new constraints.**

- **The webhook endpoint stays public with no WAF in front of it while suspended.** The real gate is
  unchanged and was never the WAF: the launcher's fail-closed HMAC signature check (its own code
  comment says the WAF is "defense-in-depth, not authentication") plus ADR-0010's DynamoDB
  idempotency. What is actually lost is the per-IP rate limit (100 requests / 5 min on `/webhook`)
  and four AWS managed rule groups whose marginal value against a Lambda that only parses JSON and
  verifies an HMAC is low. The residual exposure is therefore **cost, not compromise**: an
  unauthenticated flood would be rejected at the signature check but still bill Lambda invocations,
  API Gateway requests and access-log ingestion. The stage carries no throttle today, so it inherits
  the 10,000 rps account default.
  **Mitigation, added here and shipped with the D3 change (not at toggle time): set a stage-level
  throttle on the webhook API** — single-digit rps with a small burst, orders of magnitude above the
  one legitimate webhook per weekday. It is free, it does not vanish with the WAF, and it bounds the
  worst case to a known invocation ceiling. It is not a substitute for the per-IP rule: it is a
  total-rate cap, not per-source. Suspending with neither is the only option this ADR rejects.
- **Things that can age out during a long suspension**, and are therefore D6 checks or watch items:
  the pinned model (`claude-haiku-5-5`) could be retired, which would need a new agent version and
  is an owner decision, not a resume step; the Anthropic webhook endpoint registration and the
  environment key; the python3.13 Lambda runtime (verified on all six pipeline functions) will
  eventually hit AWS's deprecation schedule, blocking updates and then invocations; CDK bootstrap
  v32 may fall below a future CLI's minimum, so a resume that needs a real `cdk deploy` could
  require a re-bootstrap first; ACM certificates for `briefing.`/`feedback.mschweier.com` renew
  automatically **only** while their DNS validation records and the domain registration survive —
  domain or DNS lapse is the one failure this design cannot absorb. *(Correction, 2026-12-13: this
  list originally ended "and SES remains in the sandbox, so the still-open production-access request
  does not get resolved by waiting." **SES production access is in fact enabled** — verified with
  `aws sesv2 get-account`: `ProductionAccessEnabled: true`, 50,000 sends/day, 14/s, enforcement
  HEALTHY. There is no open request, and SES is not an age-out item at all; a pause does not affect
  it. `CLAUDE.md` and `deploy/subscribers/README.md` carried the same stale claim and are
  corrected.)*
- **Rollback of each step is the inverse command, and each is cheap.** The Platform pause is undone
  by `/unpause`. The parameters are undone by the opposite `update-stack`, with the caveat that the
  WAF comes back as a new ACL id and its metric history does not (D2). The lifecycle rule is undone
  by `--reenable-brief-expiry`, which must be deliberate (D4). D7's pins and `cdk.json` flag are
  ordinary reviewed commits, revertable in git. The only step with **no** rollback is
  `prune-images`, which is why D8 fences it off from everything else.
- **New things to maintain:** one more deploy unit (`deploy/lifecycle/`) with its own README and
  tests; two CloudFormation parameters that must be considered on every future `cdk deploy` (safe by
  default, per D1's verified behaviour); and a paused-state branch in the subscribe handler and the
  site that needs a test each.
- **`status` reads from four places** — two stacks, S3, and the Platform — because hibernation state
  is genuinely distributed. It is the only command that should be run routinely while suspended.

## Not done, on purpose (2026-12-13, after the review and security pass)

Four things were raised, considered and deliberately left out of this change. None of them blocks
suspending or resuming; each is recorded here so the next reader does not have to rediscover the
reasoning.

1. **Caching the webhook signing secret in the launcher.** The launcher reads
   `daily-brief-agent/anthropic-webhook-signing-secret` from Secrets Manager on every invocation.
   Caching it in module scope would cut a GetSecretValue per webhook and shave cold-start latency.
   Rejected **for now**: it changes the code of the one Lambda that authenticates the webhook,
   immediately before freezing the pipeline for an open-ended period, and that code's current
   behaviour is proven by 45+ production sends. The saving is a fraction of a cent and milliseconds
   on one request per weekday. If it is ever done, it belongs in a normal change with a real webhook
   delivery behind it, not in a hibernation PR.
2. **Log retention on the implicit Lambda log groups.** The six pipeline functions' log groups were
   created implicitly by Lambda and retain **forever**; only the webhook API's access-log group has
   an explicit one-month retention. Setting retention on implicit groups from CDK means either a
   `logRetention` custom resource (a second Lambda plus its IAM) or importing each group — and a
   suspended pipeline writes no logs, so the cost does not grow while hibernating. Rejected as
   out of scope and not cost-relevant here; worth doing in a maintenance pass, with the custom
   resource's own IAM reviewed.
3. **A cost alert (AWS Budgets / a CloudWatch billing alarm).** Would catch "the bill did not fall
   after suspending" or "something started costing money while idle" without the owner watching
   Cost Explorer. Rejected as an **owner decision, created outside this PR**: it is a new always-on
   resource with its own notification target (an SNS topic and a confirmed email subscription),
   which is a choice about monitoring, not a part of hibernation. The PRD's AC-14 already says to
   verify the first suspended month's bill by hand.
4. **Minimising the data of the three `unsubscribed` rows.** Those rows keep `email`, `firstName`,
   `lastName`, `sourceIp` and `createdAt` for people who have asked to stop receiving the brief;
   only the status changed. Keeping them is what makes unsubscribe idempotent and stops a
   re-subscribe from being silently dropped. Reducing them to a hash, or deleting them outright
   after a retention period, is a **privacy/product decision for the owner** — and not one to make
   inside a change whose whole premise is "delete nothing". Flagged here so it is not forgotten:
   it is the only personal data in the system that serves no active purpose.
