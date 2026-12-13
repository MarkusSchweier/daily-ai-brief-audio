# Self-hosted Claude Managed Agents sandbox — CDK deploy & runbook

> Built 2026-07-03 per `docs/prd/managed-agents-migration.md` and `docs/adr/0004`,
> `docs/adr/0005`, `docs/adr/0006`, `docs/adr/0007`. This is the **new, additive**
> self-hosted AWS infrastructure that lets the daily AI brief pipeline run inside Claude
> Managed Agents on AWS Lambda MicroVMs, instead of the owner's Mac-based Desktop
> scheduled task. It does **not** replace or touch `deploy/subscribers/` (the public
> subscribe surface, live and complete) or the local Desktop task, which stays running as
> a monitored fallback for the whole epic (PRD non-goal: do not retire it here).
>
> This adapts AWS's reference implementation
> (`github.com/aws-samples/sample-lambda-microvm-claude-managed-agents`, SAM/CloudFormation)
> into **AWS CDK (Python)**, per `docs/adr/0006`'s IaC decision, so it matches this repo's
> existing `deploy/subscribers/` convention (one CDK Python app per deploy surface).
> Every exact resource shape below (the `lambda:RunMicroVm` IAM action name, the
> network-connector ARNs, the Secrets Manager secret layout, the webhook API/WAF shape)
> was confirmed directly against that reference implementation's `template.yaml` and
> `launcher.py` at build time — see "What was and wasn't confirmed" below.

## What CDK deploys (account `740353583786`, region `us-east-1`)

One stack, `ManagedAgentSandboxStack`, in `deploy/managed-agent/cdk/`:

| Resource | Logical ID | Purpose |
|---|---|---|
| Secrets Manager secret | `EnvironmentKeySecret` | Anthropic environment key (worker auth) — **created empty**, populated out-of-band (step 4 below) |
| Secrets Manager secret | `SigningSecret` | Anthropic webhook signing secret (`whsec_...`) — **created empty**, populated out-of-band |
| S3 bucket | `ImageArtifactBucket` | Holds the zipped microVM image source (`app.zip`) for `create-microvm-image`; distinct from the pipeline's existing `cowork-polly-tts-740353583786` bucket, which this stack does **not** touch |
| IAM role | `MicroVmBuildRole` | Build-time role passed to `create-microvm-image`; scoped to the artifact bucket + its own logs only |
| IAM role | `MicroVmExecutionRole` | **The pipeline's runtime identity** — read the environment-key secret, write its own runtime logs, **plus** the full `deploy/iam-policy.json` permission set, verbatim (Polly synth; S3 rw on `cowork-polly-tts-740353583786/*`; `s3:ListBucket` on `briefs/*` per ADR-0005; SES send gated by `ses:FromAddress: aibriefing@mschweier.com` — the pipeline's single unified sender, per `CLAUDE.md`; `mail@mschweier.com` is the owner's recipient address only, never granted as a From address; DynamoDB `Query` on `brief-subscribers`'s `status-index` GSI). No static AWS key anywhere (ADR-0004) — assumed via IMDSv2 at microVM run time. |
| Lambda | `LauncherFunction` | Webhook handler: verifies the Anthropic signature, then calls `RunMicroVm` to boot a microVM per session |
| IAM role | `LauncherFunctionRole` | Exactly: `lambda:RunMicroVm`, `iam:PassRole` (scoped to `MicroVmExecutionRole` only), `lambda:PassNetworkConnector` (the two AWS-managed connector ARNs), read-only on the signing secret, CloudWatch Logs — nothing broader |
| REST API | `WebhookApi` | `POST /webhook` — the public endpoint registered with Anthropic for `session.status_run_started` |
| WAF WebACL | `WebhookWebACL` | Defense-in-depth on the public webhook (managed rule groups + per-IP rate limit) — **not** authentication; the launcher's HMAC signature check is the only thing that authenticates a delivery |

The microVM **container image itself** (`deploy/managed-agent/microvm/Dockerfile` +
`worker/worker.mjs`) is **not** built or pushed by this CDK stack — that is a separate CLI
step (step 5 below), matching the reference implementation's own separation of "control
plane" (CDK/SAM) from "image build" (CLI script).

## Prerequisites

- Node.js + npm (for the `aws-cdk` CLI — same reason as `deploy/subscribers/`, jsii shells
  out to Node). If missing: `brew install node && npm install -g aws-cdk`.
- Python 3.13 with a project-local virtualenv:
  ```bash
  cd deploy/managed-agent/cdk
  python3 -m venv .venv
  .venv/bin/pip install -r requirements-dev.txt
  ```
- **Docker (optional but preferred)**, for a real `cdk deploy` of the `LauncherFunction`.
  The launcher has third-party Python dependencies (`anthropic`, `boto3`/`botocore` — see
  `deploy/managed-agent/microvm/launcher/requirements.txt`) that must be installed
  alongside its source before zipping. The stack's asset bundling **prefers local `pip
  install` (no Docker)** so `cdk deploy` also works in a plain dev sandbox without
  Docker, but **falls back to Docker bundling** (`public.ecr.aws/sam/build-python3.13`)
  automatically if local bundling fails or `pip` isn't on `PATH`.

  **CONFIRMED LIVE BUG (2026-07-03), now fixed:** the first real deploy from a
  Docker-less macOS host used local bundling with a bare `pip install -t <dir>` — no
  `--platform` pin — which resolves wheels for the **host's** platform (macOS arm64),
  not the Lambda's actual runtime (Linux arm64/manylinux). `anthropic`'s compiled
  dependency (`pydantic-core`, a Rust extension) built for macOS silently failed to
  import inside the deployed Lambda; the launcher's own fail-closed guard (see
  `launcher.py`'s `verify_signature()`) correctly rejected every webhook delivery as
  unverifiable, which is the right behavior but made the packaging bug look like a
  signature/secret problem. Fixed two ways, together:
  1. `_LocalPipBundling` now passes `--platform manylinux2014_aarch64 --implementation
     cp --python-version 3.13 --abi cp313 --only-binary=:all:`, so `pip` downloads
     prebuilt Linux/aarch64 wheels for CPython 3.13 regardless of host platform — this
     needs no Docker because it's a wheel *selection* constraint, not a build step.
  2. The Lambda's `Code.from_asset(...)` now sets `asset_hash_type=AssetHashType.OUTPUT`
     (hash the bundled output, not just the source files) — otherwise a bundling-*logic*
     change like this one doesn't touch the launcher's source files, so CDK's default
     source-hash would treat the asset as unchanged and keep serving the previously
     published (wrong-platform) zip forever.

  Docker bundling remains the stronger guarantee (it builds against the *exact* Lambda
  execution image, not just a matching platform triple) and is still worth having; if
  you don't have it, `brew install --cask docker` (or run in an environment that has
  it).

  A second, related bug in the same area: `client.beta.webhooks.unwrap()` (used in
  `verify_signature()`) does a plain `from standardwebhooks import Webhook` guarded by
  `except ImportError` — no extras-marker check, just whether the module is importable.
  `standardwebhooks` (the dependency behind the `anthropic[webhooks]` extra) ships
  **only a source sdist on PyPI, no wheel for any platform**, so once the platform pin
  above forces `--only-binary=:all:`, it can never resolve — pip fails outright with "No
  matching distribution found for standardwebhooks". Since it's pure Python (no compiled
  extensions), the fix is to install it in a **second, unlocked** `pip install --no-deps`
  pass (no `--platform`/`--only-binary` flags) — the resulting files are
  platform-independent and run fine on the Lambda's Linux/aarch64 runtime regardless of
  build host. `_LocalPipBundling.try_bundle()` splits `requirements.txt` into these two
  passes automatically; see the comments there and in `requirements.txt` for the full
  incident history (an intermediate, incorrect fix briefly dropped the `[webhooks]`
  extra's underlying dependency entirely, which broke signature verification the other
  way — "You need to install `anthropic[webhooks]`" — before this was diagnosed
  correctly).
- AWS credentials for account `740353583786` with permission to create the resources
  above. **Confirm the active AWS account before any deploy** (`/aws-account` /
  `aws-account-guard` convention, this repo's global operating manual). This CDK app is a
  separate deploy surface from both `deploy/subscribers/`'s CDK app and the
  `cowork-polly-tts` IAM user — use whatever credentials/profile you deploy CDK stacks
  with, never the `cowork-polly-tts` static key.

**CONFIRMED LIVE BUG (2026-07-03), now fixed — microVM idle-suspend killed real runs
mid-pipeline.** The reference implementation's `idlePolicy` (`maxIdleDurationSeconds:
300` — 5 minutes) assumes something periodically invokes the microVM's own AWS-facing
endpoint to prove liveness, the classic scale-to-zero pattern. This worker
(`microvm/worker/worker.mjs`) does the opposite: it *polls* Anthropic's Sessions API
outward (`WorkPoller`/`EnvironmentWorker`) and is never itself invoked inbound, so AWS's
idle clock starts at boot and never resets no matter how much real research/tool-call
activity happens inside. A real end-to-end validation run was killed
(`stateReason: "MicroVM exceeded maximum lifetime"`, actual runtime ~367s = 300s idle +
60s suspended, `autoResumeEnabled: false`) less than 6 minutes in, mid-brief-writing,
well before Polly synthesis or the SES send. Fixed in
`microvm/launcher/shared/constants.py` by setting `DEFAULT_IDLE_POLICY.maxIdleDurationSeconds`
to the same 8-hour ceiling as `DEFAULT_MAX_LIFETIME_SECONDS` — the idle-suspend mechanism
is structurally meaningless for this poll-based worker, so it should never fire before the
real hard cap does. Confirmed fixed by a full successful run (research → write → HTML →
Polly → SES → S3 archive, ~16 minutes) after redeploying.
- **"Claude Platform on AWS" must be stood up first** (AWS Marketplace subscription +
  IAM-federated console access, PRD FR-1/AC-1) — this is an Anthropic/AWS Marketplace
  step done through the AWS Console, not something this CDK stack or the `aws` CLI can do.
  Do this before step 3 below (creating the `self_hosted` environment needs it).

## Context parameters

| Context key | Purpose | Default when unset |
|---|---|---|
| `projectName` | Lower-case resource-name prefix (Lambda names, role names, the image-artifact bucket name). **Keep short** — the bucket name is `<projectName>-image-artifacts-<account>-<region>`, capped at AWS's 63-character S3 bucket-name limit; the stack raises a synth-time error if a longer value would violate it. | `daily-brief-agent` |
| `anthropicEnvironmentId` | The Claude self_hosted environment id (`env_...`) created in step 3 below. Required for the launcher to reference the right environment; a placeholder is fine for `cdk synth`, but a real deploy needs the real id. | empty placeholder |
| `microvmImageIdentifier` | Name of the microVM image built in step 5. Resolved to a full ARN (`arn:aws:lambda:<region>:<account>:microvm-image:<name>`) inside the stack. | `claude-daily-brief-worker` |
| `feedbackTokenSecretArn` | The `deploy/feedback/` stack's `FeedbackTokenSecretArn` output (docs/prd/reader-feedback.md, ADR-0011/ADR-0012). Optional and backward-compatible: when supplied, `MicroVmExecutionRole` gains a `ReadFeedbackTokenSecret` statement scoped to exactly that ARN; when absent, no grant is added and the stack still synths/deploys cleanly (e.g. before the feedback stack exists). Deploy `deploy/feedback/` first, populate its secret, then re-deploy this stack with this context value — see `deploy/feedback/README.md`'s wiring section. | unset — no grant added |
| `deliveryDecoupled` | **Committed as `true` in `cdk.json`** (ADR-0019 D7): `MicroVmExecutionRole` carries no AWS delivery IAM (ADR-0015 FR-1), so a plain `cdk deploy` can no longer silently re-grant Polly/S3/SES/DynamoDB. Pass `-c deliveryDecoupled=false` **only** for the documented ADR-0015 rollback, together with re-pointing the scheduled deployment at the in-VM `audio_email.py` prompt. | `true` (from `cdk.json`) |

Pass via `-c key=value` on any `cdk` command, e.g.:

```bash
cdk deploy -c anthropicEnvironmentId=env_abc123
```

### CloudFormation parameters (not context)

| Parameter | Default | Effect |
|---|---|---|
| `WebhookWafEnabled` | `"true"` (= today's live state) | `"false"` deletes the WAF web ACL **and** its stage association — the hibernation state. Flip it with `deploy/lifecycle/brief.py`, never by hand, and **never** pass it on a `cdk deploy`: the CLI preserves an already-set value, which is what keeps an unrelated deploy from un-hibernating the pipeline. See [`../lifecycle/README.md`](../lifecycle/README.md). |

The webhook stage also carries a 5 rps / burst 10 throttle, which does **not** disappear with the
WAF — it is what bounds a flood's invocation bill while the ACL is gone (ADR-0019).

## Suspending the pipeline

To stop the daily brief cheaply and restart it later, use the hibernation tool and its runbook:
[`deploy/lifecycle/README.md`](../lifecycle/README.md) (`brief.py status | suspend | resume`, dry
run by default). It pauses the scheduled deployment via the Platform API rather than editing the
schedule here, and nothing in this directory needs to change.

## Deploy

```bash
cd deploy/managed-agent/cdk
source .venv/bin/activate   # or prefix commands with .venv/bin/
cdk bootstrap                                   # once per account/region, if not already done
cdk synth -c anthropicEnvironmentId=env_abc123  # static validation, no AWS calls
cdk diff  -c anthropicEnvironmentId=env_abc123  # review what would change
cdk deploy -c anthropicEnvironmentId=env_abc123
```

Note the stack outputs after a successful deploy — you will need them for the manual
steps below:

- `WebhookUrl` — register this with Anthropic (step 2).
- `EnvironmentKeySecretArn` / `SigningSecretArn` — populate these (step 4).
- `MicroVmExecutionRoleArn` — the pipeline's runtime identity; also needed if you ever
  want to audit its attached policy directly.
- `ImageArtifactBucketName` / `MicroVmBuildRoleArn` — needed to build the microVM image
  (step 5).

## Manual steps this stack does NOT do

This is a **one IaC step plus several out-of-band steps** deploy, same shape as the
reference implementation. None of the following are CDK/CloudFormation resources —
they are Claude Console/API actions or CLI steps against the platform, done in this order:

### 1. Stand up "Claude Platform on AWS" (prerequisite, PRD FR-1/AC-1)

AWS Marketplace subscription + IAM-federated console access in account `740353583786`,
per Anthropic's own setup docs. Not automatable from this repo; confirms account
`740353583786` is the one you're standing this up in (same account this CDK stack
deploys into).

### 2. Deploy this CDK stack, then register the webhook

After `cdk deploy` succeeds, take the `WebhookUrl` output and register it in the
[Claude Console](https://platform.claude.com/settings/workspaces/default/webhooks) as a
webhook endpoint subscribed to `session.status_run_started`. The Console generates a
**webhook signing secret** (`whsec_...`) at this point — save it for step 4.

### 3. Create the `self_hosted` environment and the agent

Via the Claude Console or the Deployments API (with the beta header
`managed-agents-2026-04-01`, PRD FR-2):

- Create a `self_hosted` Managed Agents environment. Note its `env_...` id — this is the
  `anthropicEnvironmentId` context value for a re-deploy of this stack (the launcher
  needs it at runtime) and the `environment.environment_id` value in
  `deploy/managed-agent/deployment.json`.
- Generate the **environment key** for that environment (worker auth) — save it for
  step 4.
- Create the agent definition (the `agent.agent_id` in `deployment.json`), loading the
  ported research/writing skill (ADR-0007,
  `deploy/managed-agent/skills/daily-ai-brief/SKILL.md` — ported; see that file's own
  provenance note for exactly what it was reconstructed from).

### 3a. Push a new version of the `daily-ai-brief` skill (after any content edit)

Per ADR-0008 (two-way lockstep — in-repo ↔ live Skills-API — + live version push; the local Desktop
copy is dead, per ADR-0008's 2026-07-06 amendment). Editing
`deploy/managed-agent/skills/daily-ai-brief/{SKILL.md,sources.md}` in the repo has **no effect
on the live deployment** until a new version is pushed to the live Skills API resource —
`agent.json`'s `skills[].version: "latest"` only re-resolves once a new version actually
exists, it does not watch the repo. This was previously undocumented (commit `606330f` created
the skill via API but committed no runbook); confirmed live (2026-07-03) against the beta Skills
API.

**CORRECTION, confirmed live 2026-07-04 — the Skills API push alone is NOT sufficient for this
self-hosted microVM deployment; a step 5 image rebuild is ALSO required.** The eval-harness epic
pushed a new skill version (the `candidates.json` instruction, `0fc475b`), confirmed
`latest_version` updated, and even confirmed a real triggered session's resolved `skills[].version`
showed the new version id — and the session still read the **old** `SKILL.md` content. Root cause,
traced directly from that session's own tool-call transcript (`GET /v1/sessions/{id}/events`): the
agent discovers and reads the skill via a plain `cat /opt/skills/daily-ai-brief/SKILL.md` bash
call, and `microvm/Dockerfile:71` (`COPY skills/daily-ai-brief /opt/skills/daily-ai-brief`) bakes
that path into the container **image at build time**. `worker.mjs` has no runtime skill-fetch
logic at all. So for THIS self-hosted topology, the Skills API's `skill_id`/`version` metadata is
not actually consulted for content delivery — only the image matters, exactly like a code change to
`pipeline/`. **Steps 1–4 below update the Skills API resource (worth doing for the record/audit
trail and for any future non-self-hosted environment type), but step 5 ("Build and pushing the
microVM container image") must ALSO be done — with no code change needed, since the in-repo
`skills/daily-ai-brief/` is already what step 5 copies into the image — for a skill-content change
to actually reach a running session.** Treat "push skill version" and "rebuild+push the image" as
one combined, required step for this deployment, not two independent options.

1. **Edit the in-repo copy first.** The lockstep is now **two-way** (in-repo ↔ live Skills-API) —
   the former local Desktop fallback copy (`~/Claude/Scheduled/daily-ai-brief-weekday/SKILL.md`) is
   **dead and is no longer mirrored to** (ADR-0008's 2026-07-06 amendment; agent-system-redesign
   epic — the owner retired the local task, it will not run or be reactivated). Do **not** mirror
   skill-content changes there anymore. (The separately-registered local Claude Desktop **Cowork**
   skill, if you still maintain one, remains a distinct manual surface with no API — package
   `daily-ai-brief/{SKILL.md,sources.md}` as a `.skill` zip and re-import via the Cowork UI, stripping
   any microVM-specific adaptation like `WORKING_FOLDER=/workspace` first — but that is a separate,
   optional surface, not part of this deployment's required lockstep.)
2. **Validate** per whatever the change's own PRD requires before pushing live.
3. **Zip and push a new version:**
   ```bash
   cd deploy/managed-agent/skills
   zip -r -q /tmp/daily-ai-brief-version-push.zip daily-ai-brief -x "*.DS_Store"
   curl -X POST "https://api.anthropic.com/v1/skills/skill_01H2qu83NwnJ5zqcbrqsCcJ6/versions" \
     -H "x-api-key: $ANTHROPIC_API_KEY" \
     -H "anthropic-version: 2023-06-01" \
     -H "anthropic-beta: skills-2025-10-02" \
     -F "files[]=@/tmp/daily-ai-brief-version-push.zip"
   ```
   Endpoint/header confirmed live 2026-07-03 (not `/v1/beta/skills/...` — that path 404s; the
   correct path is `/v1/skills/{skill_id}/versions`, and it needs the Skills API's own
   `skills-2025-10-02` beta header, not `managed-agents-2026-04-01`). New versions are
   auto-assigned an epoch-timestamp version id (e.g. `1783096569199829`) — you cannot choose one.
4. **Confirm, don't assume** — `GET /v1/skills/{skill_id}` and check `latest_version` matches
   what step 3 returned; `GET /v1/skills/{skill_id}/versions` to see both old and new versions
   listed. The agent's `skills[].version: "latest"` needs **no `agent.json` change** — confirmed
   live by re-fetching the agent resource and checking its resolved `skills` config.

No API key is ever committed — `$ANTHROPIC_API_KEY` is read from the environment
(`~/.anthropic-managed-agents/ant-api-key.txt` in this repo's convention) at run time only.

### 3b. Regenerate the source-URL block (required after ANY `sources.md` edit)

Per **ADR-0018** (`docs/adr/0018-source-urls-in-initial-prompt.md`). Since 2026-10-08 the
platform's `web_fetch` only retrieves a URL that **already appeared in the conversation** — in a
user message, in a client-side tool result, or in an earlier `web_search`/`web_fetch` result. The
agent reading `sources.md` with its built-in file/shell tools does **not** satisfy that rule
(measured: 4 of the 5 rejected URLs in the 2026-10-16 run had appeared verbatim in an earlier
bash/read result and were still rejected with `url_not_in_prior_context`). So the curated URLs are
generated into the run's **first user message**: `deployment.json`'s `agent.initial_prompt` carries
a generated **source-URL block**, appended at the end between fixed marker lines.

`sources.md` remains the single source of truth. The block is derived from it, never hand-edited,
and `tests/test_source_url_block_drift.py` fails if the two diverge — **a stale block is worse than
no block**, because it hands the agent dead URLs with an instruction to fetch them.

**So a `sources.md` edit now costs four steps, not two.** On top of step 3a's skill-version push
*and* step 5's image rebuild:

1. **Regenerate and paste the block into both carriers** — the production prompt and the eval arm:
   ```bash
   # from the repo root; prints the block for the skill's current sources.md
   python3 deploy/managed-agent/tools/source_url_block.py

   # ...as a JSON string literal, for deployment.json's agent.initial_prompt
   # (drop the outer quotes and append to the existing prompt string)
   python3 deploy/managed-agent/tools/source_url_block.py --json-string
   ```
   Carriers: `deploy/managed-agent/deployment.json`'s `agent.initial_prompt` and the task
   prompts of every candidate that carries the block (today `haiku-5-5-source-urls` and
   `haiku-5-5-source-urls-capped`). Replace everything from the
   `=== BEGIN GENERATED SOURCE URL LIST …` marker through the `=== END GENERATED SOURCE URL LIST ===`
   marker, keeping exactly one blank line before the begin marker. In `deployment.json` the whole
   prompt is a single JSON string with escaped newlines, so there are no lines to select there:
   cut the string from `=== BEGIN` to the end and append the `--json-string` output without its
   outer quotes, preceded by `\n\n`. Leave every other byte of the prompts alone (the block is **appended**, which is what
   keeps the eval single-variable). The generator never writes a prompt file — enforcement is
   check-only by design, so `deployment.json` stays the literal, reviewable payload that was POSTed
   and a rollback stays a copy-paste out of git history.
2. **Run the tests** (from `deploy/managed-agent/` and `deploy/candidates/` — see "Local validation"
   below). `tests/test_source_url_block_drift.py` asserts both carriers are byte-current, that no
   other prompt surface carries a stale block, and that the four `*-hardened` candidates carry none.
3. **Push the skill version + rebuild the image** exactly as step 3a says (unchanged).
4. **Create a NEW scheduled deployment** per step 6 and archive the old one. Deployments are
   **immutable** — a changed `initial_prompt` cannot be patched in place, so a source-list edit that
   stops at "pasted and committed" never reaches production. Record the archive note and rollback
   recipe in `deployment.json`'s `_deployment_history`, as every prior cut-over did.

The block itself is ~1K tokens, paid on every run (cached). It deliberately does **not** tell the
agent to fetch everything — fetch budgeting stays with the skill — and its fallback sentence names
the skill's own chain (that outlet's own site/index page, then `web_search`), so it cannot
contradict the skill.

### 4. Populate the two Secrets Manager secrets

Never put these values in code, CDK, or git — populate directly:

```bash
aws secretsmanager put-secret-value \
  --secret-id <EnvironmentKeySecretArn output> \
  --secret-string "<the environment key from step 3>"

aws secretsmanager put-secret-value \
  --secret-id <SigningSecretArn output> \
  --secret-string "<the webhook signing secret from step 2>"
```

Verify (values are redacted by AWS in the CLI's default output unless you explicitly
request them — do not paste secret values into logs or chat):

```bash
aws secretsmanager describe-secret --secret-id <EnvironmentKeySecretArn output>
aws secretsmanager describe-secret --secret-id <SigningSecretArn output>
```

### 5. Build and push the microVM container image

This stack provisions the `ImageArtifactBucket` and `MicroVmBuildRole` the build needs,
but does not run the build itself (matches the reference implementation's own separation
of concerns — `build-image.sh` is a CLI step, not a CloudFormation resource). The image
source is complete as of the ADR-0007 pipeline port: `microvm/Dockerfile` now copies in
the ported research/writing skill (`skills/daily-ai-brief/`) and the microVM-adapted
audio/email pipeline (`pipeline/`).

**AWS's `create-microvm-image` requires the `Dockerfile` inside a single top-level
folder within the zipped archive** — confirmed live (2026-07-03): a flat zip (`Dockerfile`
at the archive root, no wrapping folder) is rejected with `"Zip must contain a
top-level folder with all files inside it, including SKILL.md"`-style errors (the same
constraint applies to the Skills API's zip format, and to this image-build zip).
**Only stage `Dockerfile` + `worker/` from `microvm/`** — not `launcher/`, which is the
separate launcher *Lambda's* own source (nested under `microvm/launcher/` for
repo-organization reasons only; it is not part of the microVM image and must not be
zipped into it):

```bash
cd deploy/managed-agent
STAGE=$(mktemp -d)
cp microvm/Dockerfile "$STAGE"/
cp -R microvm/worker "$STAGE"/worker
cp -R skills "$STAGE"/skills
cp -R pipeline "$STAGE"/pipeline
find "$STAGE" \( -name __pycache__ -o -name ".DS_Store" -o -name node_modules \) -exec rm -rf {} + 2>/dev/null
(cd "$STAGE" && zip -r -q /tmp/app.zip .)   # Dockerfile ends up at the archive root
aws s3 cp /tmp/app.zip s3://<ImageArtifactBucketName output>/app.zip

aws lambda-microvms create-microvm-image \
  --name claude-daily-brief-worker \
  --base-image-arn "arn:aws:lambda:us-east-1:aws:microvm-image:al2023-1" \
  --build-role-arn "<MicroVmBuildRoleArn output>" \
  --code-artifact '{"uri":"s3://<ImageArtifactBucketName output>/app.zip"}' \
  --hooks '{"port":9000,"microvmImageHooks":{"ready":"ENABLED","validate":"ENABLED"},"microvmHooks":{"run":"ENABLED","resume":"ENABLED","suspend":"ENABLED","terminate":"ENABLED"}}'
```

**Note on the CLI flags above — corrected 2026-07-03 against the live API,
superseding what the reference implementation's `build-image.sh` documented**:
`--base-image-arn` is a **required** parameter not present in the reference script at
all (discover available base images with `aws lambda-microvms
list-managed-microvm-images`; this repo uses `al2023-1`, the only one available at
build time). `--code-artifact` takes a JSON/shorthand object (`{"uri": "s3://..."}`),
not separate `--source-s3-bucket`/`--source-s3-key` flags. `--build-role-arn` replaces
`--execution-role-arn`. `--enable-lifecycle-hooks` does not exist; use `--hooks` with an
explicit `port` (required once any hook is enabled — the worker's hook server listens
on `9000`, `worker.mjs`'s `HOOK_PORT`) and the six hooks the worker actually implements
(`ready`/`validate` at build time, `run`/`resume`/`suspend`/`terminate` at runtime — see
`worker.mjs`'s own lifecycle-hook contract comment). Despite the flag-name drift, the
underlying model is unchanged: you supply a Dockerfile inside the code artifact, and
Lambda builds and snapshots it — this is not a different build model, just a newer CLI
surface than the reference implementation's.

Poll build status (`get-microvm-image` needs the full ARN, not the bare name):

```bash
aws lambda-microvms get-microvm-image \
  --image-identifier "arn:aws:lambda:us-east-1:<account>:microvm-image:claude-daily-brief-worker" \
  --query "{state:state,latestActiveImageVersion:latestActiveImageVersion,latestFailedImageVersion:latestFailedImageVersion}"
```

`state` transitions `CREATING → CREATED` (or `CREATE_FAILED`). Build logs stream to
CloudWatch under `/aws/lambda/microvms/claude-daily-brief-worker`. If you changed
`microvmImageIdentifier` from the default, use that name instead and re-deploy the CDK
stack first (the launcher's `MICROVM_IMAGE_IDENTIFIER` env var is derived from this
context value).

**Note on the `aws lambda-microvms` CLI/API:** confirmed live (2026-07-03) that a
current AWS CLI v2 (2.35.11) recognizes `lambda-microvms` natively — no `aws configure
add-model` needed, contrary to what the reference implementation's prerequisites
suggested (that may have been true for an earlier CLI version during the service's
earlier beta). AWS Lambda MicroVMs remains a newer/beta service surface generally; the
exact flag set above was verified against a real build on this date and may drift
further as the beta evolves.

### 6. Create/update the scheduled deployment

Using `deploy/managed-agent/deployment.json`'s `agent`, `environment`, and `schedule`
values (via the Deployments API or Console, beta header `managed-agents-2026-04-01`):
create a scheduled deployment targeting the `self_hosted` environment from step 3, with
`schedule.cron = "7 6 * * 1-5"` and `timezone: "America/Los_Angeles"` — matching today's
weekday 6:07 AM run. **Confirm the owner's actual local timezone before this step**; the
value in `deployment.json` is this repo's ADR assumption, not independently re-verified
against the owner's Mac locale settings.

**Deployments are immutable — confirmed live 2026-07-04.** `GET /v1/deployments/{id}`'s
`Allow` header lists `DELETE, GET, HEAD, POST`, but both `PATCH` and `PUT` return `405`,
and `DELETE` on an *active* deployment returns a **404** (not the expected success) — the
actual archival mechanism is `POST /v1/deployments/{id}/archive`. There is no in-place
update. To change anything (e.g. the `initial_prompt`'s env exports), the only path is:
1. `POST /v1/deployments` with the **same** `agent` (a bare agent-id string, not an
   object — `{"agent": {...}}` fails with a confusing `agent.selector.type: Field
   required` error that is really just "wrong shape", not a real missing-selector case),
   `environment_id`, and `schedule`, plus the revised `initial_events`
   (`[{"type": "user.message", "content": [{"type": "text", "text": "<prompt>"}]}]` —
   this is the wire shape `deployment.json`'s flatter `agent.initial_prompt` field maps
   to; `deployment.json` stays in the friendlier flat shape as this repo's
   source-of-truth, translated to `initial_events` only at call time).
2. Confirm the new deployment is `"status": "active"` with the expected
   `schedule.upcoming_runs_at`.
3. **Only then** `POST /v1/deployments/{old_id}/archive` on the old one — confirm its
   `upcoming_runs_at` becomes `[]`. Do this promptly; two active deployments on the same
   cron/agent/environment would both fire on the next scheduled run.
4. Update `deployment.json`'s `_live_deployment_id` to the new id (and log the
   superseded id + reason in `_deployment_history`, so a future reader isn't left
   wondering why the id in this file doesn't match what a stale note/memory says).

### 7. Verify end-to-end

Mirrors the reference implementation's own `verify.py` operator flow and this repo's
`deploy/validation-handoff.md` style:

1. Trigger a session manually (via the Deployments API `POST .../sessions` or the
   Console's "run now") rather than waiting for the schedule.
2. Confirm the webhook fires: check `LauncherFunction`'s CloudWatch Logs for a
   `"launched microvm"` log line.
3. Confirm the microVM launched: `aws lambda-microvms list-microvms` /
   `get-microvm --microvm-id <id>`.
4. Confirm the microVM's IAM execution role resolves via IMDSv2 with a live boto3 call —
   this is the credential mechanism ADR-0004 depends on end-to-end, not just at the IAM
   policy level (PRD AC-13). The simplest check: have the ported pipeline's first tool
   call log `boto3.client("sts").get_caller_identity()`'s `Arn`, and confirm it resolves
   to `MicroVmExecutionRoleArn`, not an error.
5. Once the pipeline is ported (ADR-0007, separate task): confirm a full run produces
   the brief artifacts, the owner's unchanged copy arrives, and the subscriber fan-out
   works — this is the PRD's full AC-7 through AC-11 checklist, run against this
   infrastructure once the pipeline code exists.
6. **The real proof of the migration's purpose (PRD AC-2):** trigger the *scheduled* run
   (not a manual one) with the owner's Mac genuinely powered off or asleep, and confirm
   it still completes. This cannot be simulated — it must be tested for real.

## What was and wasn't confirmed

Per this task's instructions: `mcp__aws-docs` was **not available** in this session's
toolset. Research instead came from **live internet access** (`curl` against
`raw.githubusercontent.com`), reading AWS's own reference implementation
(`github.com/aws-samples/sample-lambda-microvm-claude-managed-agents`) directly — its
`template.yaml` (SAM/CloudFormation), `src/functions/launcher.py`, `src/functions/shared/`,
and `src/microvm-image/` (`Dockerfile`, `worker/worker.mjs`, `worker/package.json`) were
all read in full and ported/adapted faithfully into this stack, not invented from memory.
This is the same confidence level the ADRs describe as "confirmed with the human this
session" (ADR-0004/0006's verification notes) — concretely:

- **Confirmed directly from the reference implementation's source** (not memory): the IAM
  action `lambda:RunMicroVm` (capital V; the reference's own comment notes this was
  confirmed against the deployed service's 403 behavior even though the API operation is
  `RunMicrovm`, lowercase v); the `lambda:PassNetworkConnector` action and its two
  AWS-managed connector ARN templates (`ALL_INGRESS`, `INTERNET_EGRESS`); the Secrets
  Manager secret-per-purpose split (environment key vs. signing secret) and which role
  reads which; the `RunMicrovm` request field names (`imageIdentifier`,
  `runHookPayload`, `maximumDurationInSeconds`, `executionRoleArn`, `idlePolicy`,
  `logging`, `ingressNetworkConnectors`, `egressNetworkConnectors`); the webhook's
  request-validation + in-process HMAC-signature-verification pattern (`AuthorizationType:
  NONE` is correct here because a REQUEST authorizer never receives the raw body needed
  for HMAC verification); the microVM lifecycle-hook HTTP contract
  (`/aws/lambda-microvms/runtime/v1/{ready,validate,run,resume,suspend,terminate}`).
- **NOT independently re-verified against live AWS Lambda MicroVMs docs or the AWS CLI's
  current `lambda-microvms` service-model support** (no `mcp__aws-docs` access, and this
  task did not attempt an actual `create-microvm-image`/`run-microvm` API call — that
  requires the platform setup steps above to exist first). If the beta API surface has
  moved since the reference implementation was last updated, `cdk synth` will still
  succeed (it doesn't call these AWS APIs), but a real `cdk deploy` + image build could
  surface a mismatch. Re-confirm against current AWS docs (or `mcp__aws-docs` if
  available in a future session) before or during step 5 above.
- **This repo's own port deliberately drops** the reference implementation's DynamoDB-backed
  webhook-idempotency table (see the docstring in
  `deploy/managed-agent/microvm/launcher/launcher.py` for the rationale — this pipeline
  fires one scheduled session per weekday, so webhook volume is negligible and a
  double-launch is observable/annoying, not unsafe). If double-launches are ever actually
  observed in practice, restore that table from the reference implementation's
  `IdempotencyTable` resource as a follow-up hardening step.
- The **CDK-vs-SAM port itself** (translating `template.yaml`'s CloudFormation resources
  into `aws_cdk` Python constructs) was done by hand against the confirmed source above,
  then validated with `cdk synth` (see "Local validation" below) — this catches
  CloudFormation-shape errors (e.g. a bucket-name length violation was caught and fixed
  this way during the build) but does **not** prove the deployed stack behaves correctly
  against the live `lambda-microvms` service; that is only provable by an actual deploy
  and the step 7 verification above.

## Manual/out-of-band steps summary (what the human must still do)

In order, before this can run a real scheduled brief:

1. AWS Marketplace subscription + IAM-federated console access for "Claude Platform on
   AWS" in account `740353583786` (Claude Console/AWS Console, not this repo).
2. `cdk deploy` this stack (gated — requires human confirmation per this repo's DevOps
   conventions; **not run automatically by this build**). Also create the **`briefs/`
   lifecycle rule** on the existing `cowork-polly-tts-740353583786` bucket (ADR-0005,
   90-day expiry) — an imperative step, not a CDK/CloudFormation resource, mirroring how
   the existing `audio/` 7-day rule was created. **DONE 2026-07-27** — and a drift was
   found and fixed in the process: the original `expire-audio-7-days` rule had
   `Filter.Prefix = ""` (empty), so it expired the **entire bucket** after 7 days,
   `briefs/` included (archived briefs older than 7 days were lost; nothing user-facing
   broke because welcome-send/recent-briefs only read the last few days). The live
   config is now two prefix-scoped rules, applied imperatively in one
   `put-bucket-lifecycle-configuration` call (it replaces the whole config):
   `expire-audio-7-days` (`audio/`, 7 days — ratified by ADR-0017, which surfaces the
   expiry date in emails) and `expire-briefs-90-days` (`briefs/`, 90 days —
   owner-chosen 2026-07-27).
3. Register the webhook URL with Anthropic; create the `self_hosted` environment and
   generate the environment key; create the agent definition (Claude Console/API),
   loading the now-ported research/writing skill
   (`deploy/managed-agent/skills/daily-ai-brief/SKILL.md`, ADR-0007).
4. Populate the two Secrets Manager secrets with the real environment key and webhook
   signing secret (`aws secretsmanager put-secret-value`, never in git).
5. Build and push the microVM container image (`create-microvm-image`, step 5 above) —
   the image source is complete (skill + pipeline code both ported and wired into
   `microvm/Dockerfile`).
6. Create the scheduled deployment via the Deployments API/Console using
   `deploy/managed-agent/deployment.json`'s values, after confirming the owner's real
   local timezone.
7. Run the end-to-end verification (step 7 above), **including the Mac-off scheduled-run
   test (PRD AC-2)** — the entire point of this migration.

## Teardown

```bash
cd deploy/managed-agent/cdk
cdk destroy -c anthropicEnvironmentId=env_abc123
```

`cdk destroy` will **not** remove:

- The two Secrets Manager secrets and the `ImageArtifactBucket` — all have
  `RemovalPolicy.RETAIN` deliberately (avoid silently losing a populated secret or the
  built image source on an accidental `cdk destroy`). Delete manually if you really mean
  to tear this down entirely:
  ```bash
  aws secretsmanager delete-secret --secret-id <EnvironmentKeySecretArn> --force-delete-without-recovery
  aws secretsmanager delete-secret --secret-id <SigningSecretArn> --force-delete-without-recovery
  aws s3 rb s3://<ImageArtifactBucketName> --force
  ```
- The built microVM image itself (`aws lambda-microvms delete-microvm-image`) — not a
  CloudFormation resource.
- The webhook registration, the `self_hosted` environment, the agent definition, or the
  scheduled deployment — all Claude Console/API state, not AWS resources this stack owns.
- The existing `cowork-polly-tts-740353583786` bucket, the SES identity/senders, or the
  `brief-subscribers` DynamoDB table — this stack never created them and never touches
  them (PRD AC-12).

## Local validation without a real AWS deploy

```bash
cd deploy/managed-agent/cdk
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python3 -m py_compile app.py managed_agent/*.py
source .venv/bin/activate && cdk synth -c anthropicEnvironmentId=env_test_placeholder   # requires Node.js + `npm install -g aws-cdk`; no Docker required for synth alone

cd ../microvm/launcher
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python3 -m py_compile launcher.py shared/*.py
.venv/bin/python3 -m pytest tests/ -v

cd ../..
python3 -m json.tool deployment.json > /dev/null && echo "deployment.json OK"

# Pipeline code (ADR-0007 port): S3 brief-history persistence + the microVM-adapted
# audio_email.py fan-out logic, unit-tested against moto (no real AWS calls).
# The same suite also covers tools/source_url_block.py (the ADR-0018 source-URL block
# generator) and the drift test that holds deployment.json's initial_prompt and the
# haiku-5-5-source-urls candidate byte-current with the skill's sources.md.
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python3 -m py_compile pipeline/*.py tools/*.py
.venv/bin/python3 -m pytest tests/ -v
```
