# PRD: Suspend & resume the Daily AI Brief (hibernation)

- Status: **Draft — prepared, not executed.** The owner asked for suspension to be *prepared*
  (2026-12-13). Building and deploying the mechanism is authorized; **executing the suspension on
  live systems needs a separate owner go.**
- Author: product-manager (Claude) · Date: 2026-12-13
- Linked ADRs: `docs/adr/0019-suspend-resume-hibernation.md` (written in parallel by the architect).
  No prior decision is reversed — ADR-0006, ADR-0015 and ADR-0017 stay as they are, dormant.
- Scope boundary: **operational state only.** Hibernate, do not tear down. Nothing is deleted, except
  the explicitly confirmed, separate image-pruning step (§7 D1).

## 1. Problem

The pipeline is healthy — 45 of 45 weekday sends since 2026-10-12, 0 failures, 4 confirmed
subscribers, next run Mon 2026-12-14 06:07 Europe/Berlin — but the owner wants it **off for now**,
cheaply, and restartable later with essentially one deploy action.

**Cost today** (Nov 2026: $17.88 for the whole account incl. tax; a few cents are other projects):

| Item | $/month |
|---|---|
| WAF — one web ACL on the webhook API, 5 rules | 10.00 |
| Secrets Manager — 5 secrets | 2.00 |
| Lambda microVM — run compute $0.72 + snapshot reads $0.98 + snapshot storage $0.96 (13 images) | ~2.66 |
| Claude Platform — ~$0.63/run | ~14 |

Lambda, API Gateway, CloudFront, DynamoDB on-demand, S3 (13 MB) and SES cost effectively nothing when
idle. **Expected after suspension: secrets $2.00 + image storage ~$0.07** (if the 12 superseded image
versions are deleted; ~$0.96 otherwise), before tax, plus no Platform run cost — the docs state no
idle fee for a paused deployment, agents or environments.

**Pausing the schedule alone is not enough.** Three traps turn a quiet suspension into damage:

1. **Data loss.** The pipeline bucket's `expire-briefs-90-days` rule keeps deleting the archive while
   suspended; after 90 days nothing is left. (`audio/`, 7 days, is regenerable from the archived
   listening script and may expire.)
2. **Deploy trap.** A plain `cdk deploy ManagedAgentSandboxStack` **re-grants the microVM its old
   delivery IAM**, because `deliveryDecoupled=true` is not in the committed `cdk.json`; the launcher
   Lambda's dependencies are also unpinned, so a redeploy can silently change deployed code.
3. **Sign-up trap.** While suspended, `briefing.mschweier.com` still accepts sign-ups and sends a
   welcome email with an **old** edition, to someone who then receives nothing.

## 2. Goals & non-goals

**Goals** — cut recurring infrastructure cost to **~$2/month plus stored data**, no Platform run cost ·
keep **all code and all data** so restart is essentially one action · make suspend **idempotent and
reversible** and resume **verified**, refusing to restart a pipeline whose prerequisites have rotted ·
close the three traps **before** the suspension · keep unsubscribe and feedback links in already-sent
emails working.

**Non-goals** — **no teardown** of stacks, domains, DNS, certificates, secrets, tables, buckets or
data · **no migration of secrets to another store** to save the $2.00 (the **$2.00/month residual for
5 secrets is accepted** as the price of a one-action restart) · **no email to subscribers about the
pause at all** (owner decision 2026-12-13, §7 D2 — not automatic, and not hand-sent either) · no change to content logic,
skill, delivery contract, agent definition or email template · no new monitoring or re-platforming.

## 3. Users & use cases

- **Owner as operator** — one honest `status`, one `suspend` with a dry run by default, later one
  `resume` that either works or says exactly what is broken; and a bill near the predicted figure.
- **The 4 subscribers** — receive nothing new, but their unsubscribe links and the feedback links in
  briefs they already hold must keep working; a dead link is the one subscriber-visible failure this
  PRD must prevent.
- **A would-be subscriber during the pause** — sees a friendly "currently paused" state, is **not**
  signed up and **not** emailed.
- **Owner as restarter, months later** — needs a runbook naming what may have aged out.

## 4. Functional requirements

- **FR-1 (one tool, three verbs).** A single operator command shall provide `status`, `suspend` and
  `resume`. **Dry run is the default**; mutating anything requires an explicit apply flag.
- **FR-2 (status).** `status` shall report from the live systems: deployment paused/active and next
  run time, WAF present/absent, the bucket's lifecycle rules, and the sign-up form's state.
- **FR-3 (suspend).** `suspend` shall, in one run, pause the scheduled deployment via the Platform
  API, remove the WAF, stop the `briefs/` expiry, and put the sign-up path into its paused state.
- **FR-4 (WAF by parameter).** The web ACL and its association shall be controlled by a stack
  parameter, so both states are a normal deploy of the same committed stack.
- **FR-5 (archive preservation).** Suspend shall remove the `briefs/` expiry rule while **preserving
  the `audio/` rule in the same `put-bucket-lifecycle-configuration` call** (that call replaces the
  whole configuration); resume restores the exact prior configuration.
- **FR-6 (sign-up paused state).** While paused the subscribe path shall **store no row and send no
  email**, answering with a friendly "currently paused" message, and the public page shall say so.
  **Unsubscribe and feedback shall work unchanged in both states.**
- **FR-7 (state record).** Suspend shall write a committed record of what it changed — deployment id,
  prior lifecycle configuration, WAF state, sign-up state, image versions — so resume restores from a
  record, not from memory.
- **FR-8 (idempotent & reversible).** Both verbs shall be safe to re-run: a second run detects the
  state is already reached and changes nothing. Every suspend action shall have a documented inverse.
- **FR-9 (resume preflight).** `resume` shall verify prerequisites **before** unpausing — Platform
  deployment/agent/environment exist, webhook endpoint still registered and valid, secrets readable,
  stacks in the expected state, archive reachable — and shall **refuse to unpause if any check
  fails**, naming it. It shall optionally run **one no-delivery test run** first.
- **FR-10 (no rebuild).** Neither verb shall rebuild code: no microVM image build, no agent, skill or
  prompt version. The launcher Lambda's dependencies shall be **pinned** so a stack deploy during
  suspend or resume cannot change deployed code.
- **FR-11 (deploy trap closed).** `deliveryDecoupled=true` shall be committed into the stack's own
  configuration so a **plain `cdk deploy ManagedAgentSandboxStack` can no longer re-grant the microVM
  its delivery permissions**.
- **FR-12 (pruning separate).** Deleting the 12 superseded microVM image versions shall be its own
  subcommand, requiring explicit confirmation, documented **irreversible**, never part of `suspend`.
- **FR-13 (resume runbook).** A runbook shall document the resume sequence and an **aged-out
  checklist**: Haiku 5.5 retirement (not sooner than 2027-10-07), SDK/runtime deprecations (Lambda
  runtime, CDK, pinned deps), webhook endpoint validity, secret rotation, certificate and DNS
  validity, and that **missed runs are not backfilled** while manual runs stay possible when paused.

## 5. Acceptance criteria

- **AC-1 (dry run).** Any subcommand without the apply flag prints the actions it would take and
  **changes nothing** in AWS or on the Platform. *(FR-1)*
- **AC-2 (idempotent, reversible).** `suspend --apply` on an already-suspended system reports
  "already suspended", changes nothing, exits 0; and a full suspend→resume cycle exercises every
  action's inverse. *(FR-8)*
- **AC-3 (no scheduled run).** After suspend, the next weekday 06:07 Europe/Berlin passes with **no
  run fired**, no brief sent, and the deployment paused with no upcoming run. *(FR-3)*
- **AC-4 (no WAF).** After suspend, listing web ACLs shows **none for this project** and the webhook
  API has no association. *(FR-3, FR-4)*
- **AC-5 (archive safe).** After suspend, the lifecycle configuration has **no expiry rule on
  `briefs/`** and the `audio/` 7-day rule unchanged. *(FR-5)*
- **AC-6 (sign-up inert).** After suspend, a submitted sign-up writes **no row and sends no email**,
  and both the response and the page state the brief is paused. *(FR-6)*
- **AC-7 (old links live).** After suspend, an unsubscribe link from an existing brief email still
  unsubscribes, and a feedback link still accepts a submission. *(FR-6)*
- **AC-8 (resume restores exactly).** A successful `resume --apply` leaves the deployment active on
  the unchanged schedule, the WAF present with its 5 rules, both lifecycle rules and the sign-up path
  as before — `status` matching the output recorded pre-suspension. *(FR-2, FR-7, FR-8)*
- **AC-9 (resume refuses).** With a deliberately failed prerequisite, `resume --apply` **does not
  unpause**, names the failing check, exits non-zero. *(FR-9)*
- **AC-10 (no rebuild).** Across a full suspend→resume cycle, microVM image version, agent version,
  skill version and deployed Lambda code are **identical** before and after. *(FR-10)*
- **AC-11 (deploy trap closed).** Synthesizing a plain `cdk deploy ManagedAgentSandboxStack` with no
  extra flags leaves the microVM execution role with **zero AWS delivery permissions**, proven by a
  test over the synthesized template. *(FR-11)*
- **AC-12 (runbook).** The resume runbook holds the ordered resume steps and the full aged-out
  checklist of FR-13. *(FR-13)*
- **AC-13 (pruning gated).** The pruning subcommand without explicit confirmation deletes nothing and
  states the action is irreversible; `suspend` never invokes it. *(FR-12)*
- **AC-14 (cost).** After one full calendar month suspended, this project's charges are **secrets
  $2.00 + image storage (~$0.07 pruned / ~$0.96 unpruned)** before tax, with **no Platform run
  charges**. *(§1)*

## 6. Constraints & dependencies

- **Platform.** Deployments pause/unpause via API; **missed runs are not backfilled**; manual runs
  remain possible while paused. No documented expiry of environment keys, agents or environments
  through inactivity. A webhook endpoint is auto-disabled only after sustained delivery failures or a
  redirect — **its URL must stay valid**. Haiku 5.5 retirement: not sooner than 2027-10-07.
- **Lifecycle rules are imperative, not CDK** (`deploy/managed-agent/README.md` step 2) — one call
  replaces the entire configuration, hence FR-5.
- **AWS account `740353583786`, us-east-1** — confirm the active account before any mutation. SES is
  unchanged by suspension. *(Correction, 2026-12-13: this line said "SES stays in the sandbox".
  Production access is enabled — `ProductionAccessEnabled: true`, 50,000/day, enforcement HEALTHY.
  Either way it is unaffected by hibernation.)*
- **Touched:** `deploy/managed-agent/cdk/` (WAF parameter, `cdk.json`, pinned deps),
  `deploy/managed-agent/deployment.json` (pause bookkeeping), `deploy/subscribers/` (paused state +
  site copy), the bucket's lifecycle configuration, a new operator tool. **Untouched:**
  `deploy/delivery/`, `deploy/feedback/`, the skill, the agent definition, the eval harness.

## 7. Risks & open questions

- **R1 — Archive loss.** A missed or prematurely restored expiry rule erases the archive silently;
  AC-5 asserts it, FR-7 carries the prior configuration.
- **R2 — Accidental redeploy re-grants delivery IAM.** A live trap today, closed by FR-11/AC-11
  rather than by operator discipline.
- **R3 — Resume rot.** Inactivity may age out a runtime, SDK, certificate or the model; FR-9/FR-13
  make it a checklist item, not a surprise — neither can fix a retired dependency, only report it.
- **R4 — Unpinned dependencies** could change deployed code invisibly on any redeploy; pinned (FR-10)
  before the stacks are redeployed.
- **R5 — Partial suspend** could leave the WAF gone but the schedule live; idempotence (FR-8) plus a
  truthful `status` (FR-2) means re-running converges.
- **R6 — Stale welcome brief** for a sign-up inside the deploy window between states; accepted.
- **R7 — Restart is one action, not zero.** A long suspension may legitimately require preflight work
  before `resume --apply` succeeds.

**Open decisions for the owner**

- **D1 [DECIDED — owner, 2026-12-13] — Delete the 12 superseded microVM image versions: YES.**
  Versions 1.0–12.0 do not need to be kept; **13.0 stays**, because `resume` depends on it. The
  tool's `prune-images` default is therefore `--keep 1` (was 2), it still refuses to delete
  `latestActiveImageVersion` under any flag, it still requires its own typed confirmation on top of
  `--execute`, and `suspend` still never calls it — the orchestrator runs it as its own step at
  suspension time. Saves ~$0.89/month and is **irreversible**: afterwards there is no older version
  to roll back to, so a lost 13.0 means a rebuild. That rebuild is possible and its input is
  verified — the artifact bucket's `app.zip` (46,324 bytes, 2026-07-07 06:23:14 UTC, matching
  13.0's `createdAt` to the second) and the current repo sources are **byte-identical across all 11
  files** — but the image's pip/npm dependencies are unpinned, so a rebuild yields a functionally
  equivalent **new** version that must be validated with `--test-run`, not a restored 13.0. Runbook:
  `deploy/lifecycle/README.md` → "Rebuilding the microVM image".
- **D2 [DECIDED — owner, 2026-12-13] — Tell the 4 subscribers: NO.** Subscribers are not notified
  about the pause, by hand or otherwise. (The PM recommendation had been one hand-sent note; the
  owner decided against it. Nothing in the build changes either way — there was never an automatic
  email, and `/subscribe`'s paused page still tells a *would-be* subscriber the brief is paused.)
- **D3 [DECISION NEEDED] — Should the WAF come back on resume at all?** $10.00/month, the largest
  line, protecting one webhook endpoint. **Default: yes, it returns.** *PM: keep the default and
  revisit WAF-vs-cost as its own question.*

## 8. Rollout & metrics

1. **Build.** Operator tool (dry run default), WAF stack parameter, committed
   `deliveryDecoupled=true`, pinned launcher dependencies, sign-up paused state, state record, resume
   runbook, tests for AC-1/AC-2/AC-11/AC-13. No live state change.
2. **Deploy in the ACTIVE state** — parameterized stacks with the WAF **on** and the pipeline
   running, proving the refactor is a no-op (AC-11, active half of AC-8). Daily sends continue.
3. **Validate.** `status` against the live active system; `suspend`/`resume` dry runs reviewed line by
   line (AC-1).
4. **Owner go — suspend.** Only on explicit approval: record the pre-suspension `status`, run
   `suspend --apply`, verify AC-3 to AC-7.
5. **Image pruning (D1) — decided YES (owner, 2026-12-13), as its own step at suspension time:**
   `prune-images --execute --confirm "delete image versions"` with the default `--keep 1`, leaving
   only version 13.0. Never folded into `suspend`.
6. **Verify** the first full suspended month's bill (AC-14) and that the archive is intact.

**Success metrics.** Monthly project cost **~$2.07** — the pruned figure, now that D1 is decided
(the ~$2.96 unpruned figure applies only in the window between suspending and pruning) — before tax,
zero Platform run cost · zero scheduled runs while suspended · the `briefs/` archive complete at 90+
days · unsubscribe and feedback links working · and a resume that, when asked for, restores the
pre-suspension `status` output with no code change.
