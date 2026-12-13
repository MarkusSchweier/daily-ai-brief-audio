"""The Anthropic Managed Agents half of the hibernation tool (ADR-0019 D6/D10).

Reads: the scheduled deployment (status, pause reason, upcoming runs), its agent and
environment, the pinned model's lifecycle, the registered webhook endpoints, and
sessions (to prove none is in flight before the protection comes off).
Writes: exactly two calls -- `POST /v1/deployments/{id}/pause` and `/unpause` -- plus,
only for `--test-run`, one TEMPORARY deployment that is always archived again.

The API key comes from `$ANTHROPIC_API_KEY`, or from
`~/.anthropic-managed-agents/ant-api-key.txt` -- the convention `sync.py`, `trigger.py`
and the eval harness already use. It is never written anywhere and never printed.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import httpx

from .plan import Plan

ANTHROPIC_API_BASE_URL = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"
AGENTS_BETA_HEADER = "managed-agents-2026-04-01"
API_KEY_ENV_VAR = "ANTHROPIC_API_KEY"
API_KEY_FILE = Path.home() / ".anthropic-managed-agents" / "ant-api-key.txt"

#: A self-hosted session goes `idle` at EVERY tool call, with
#: `stop_reason.type == "requires_action"` -- the sandbox is being asked to run the tool.
#: Only an idle carrying some OTHER stop reason means the turn (and the run) is over.
#: Confirmed against the real production session sesn_01Hj8bCWxJ9ZUQZdLcB6TbiS
#: (2026-12-11): 26 `session.status_idle` events, the first 25 `requires_action`, the
#: last one `end_turn`.
REQUIRES_ACTION = "requires_action"

#: Session statuses that are terminal failures.
FAILED_SESSION_STATUSES = ("failed", "error", "errored", "terminated")

#: Transient conditions worth retrying rather than aborting a long poll on (the eval
#: harness lost two real runs to bare connection resets -- web-fetch-source-urls.md
#: §9.5 follow-up 3).
RETRYABLE_STATUS_CODES = (408, 429, 500, 502, 503, 504)

#: Calls that must NEVER be retried automatically, because repeating them creates a
#: second resource rather than re-asserting the same state: creating a deployment and
#: starting a run. `/pause`, `/unpause` and `/archive` are idempotent and are retried.
NON_IDEMPOTENT_ENDPOINTS = (
    ("POST", "/v1/deployments"),  # exact path only -- the sub-resources below are different
    ("POST", "/run"),  # suffix: /v1/deployments/{id}/run
)

#: Name prefix every temporary `--test-run` deployment gets, so a leftover from an
#: interrupted run can be found and archived at the start of the next one.
TEST_RUN_DEPLOYMENT_PREFIX = "lifecycle-resume-no-delivery-"


def _is_non_idempotent(method: str, url: str) -> bool:
    return method.upper() == "POST" and (url == "/v1/deployments" or url.endswith("/run"))


def get_api_key() -> str:
    key = os.environ.get(API_KEY_ENV_VAR, "").strip()
    if key:
        return key
    if API_KEY_FILE.is_file():
        key = API_KEY_FILE.read_text(encoding="utf-8").strip()
        if key:
            return key
    raise RuntimeError(
        f"no Anthropic API key: set ${API_KEY_ENV_VAR} or put it in {API_KEY_FILE} "
        "(the convention deploy/candidates/sync.py and the eval harness already use)"
    )


def build_client(api_key: str | None = None, *, timeout: float = 60.0) -> httpx.Client:
    return httpx.Client(
        base_url=ANTHROPIC_API_BASE_URL,
        headers={
            "x-api-key": api_key or get_api_key(),
            "anthropic-version": ANTHROPIC_VERSION,
            "anthropic-beta": AGENTS_BETA_HEADER,
        },
        timeout=timeout,
    )


@dataclass
class TestRunResult:
    deployment_id: str
    session_id: str
    final_stop_reason: str
    files_written: list[str] = field(default_factory=list)
    successful_fetches: int = 0
    rejected_fetches: int = 0
    declined_requests: int = 0
    #: The agent's last message, printed verbatim: the run was asked to report its outputs
    #: and fetch results there, and it is also where a refusal or a "I could not find
    #: anything" explains itself (reviewer finding H2).
    final_message: str = ""
    archived: bool = False


class PlatformOps:
    """Every Platform call this tool makes, with the retry/poll behaviour a multi-minute
    unattended run needs."""

    def __init__(
        self,
        plan: Plan,
        *,
        client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], float] = time.monotonic,
    ):
        self._plan = plan
        self._client_override = client
        self._client: httpx.Client | None = client
        self._sleep = sleep_fn
        self._now = now_fn

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            self._client = build_client()
        return self._client

    # -- transport -----------------------------------------------------------------
    def _request(self, method: str, url: str, *, attempts: int = 4, backoff: float = 3.0, **kwargs) -> httpx.Response:
        """One HTTP call, retrying transient network errors and 5xx/429 responses.

        Deliberately does NOT retry 4xx other than 429: a 404 on a deployment id is a
        real problem the operator must see, not something to paper over.

        **Nor does it retry a non-idempotent POST** (reviewer finding): a connection reset
        after `POST /v1/deployments` or `POST /run` has already reached the server leaves
        the request done but unacknowledged, so a retry creates a SECOND temporary
        deployment (leaked, unarchived, invisible to the caller) or starts a SECOND
        session — two concurrent agent runs, billed and writing into the same workspace.
        Those calls are listed in `NON_IDEMPOTENT_ENDPOINTS` and fail fast; `pause`,
        `unpause` and `archive` are idempotent state assertions and stay retried."""
        if _is_non_idempotent(method, url):
            attempts = 1
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                response = self.client.request(method, url, **kwargs)
            except (httpx.TransportError, httpx.TimeoutException) as exc:  # network blip
                last_error = exc
            else:
                if response.status_code not in RETRYABLE_STATUS_CODES:
                    response.raise_for_status()
                    return response
                last_error = httpx.HTTPStatusError(
                    f"{response.status_code} from {method} {url}", request=response.request, response=response
                )
            if attempt < attempts - 1:
                self._sleep(backoff * (attempt + 1))
        assert last_error is not None
        raise last_error

    def _get(self, url: str, **kwargs) -> dict[str, Any]:
        return self._request("GET", url, **kwargs).json()

    # -- reads ---------------------------------------------------------------------
    def deployment(self, deployment_id: str) -> dict[str, Any]:
        return self._get(f"/v1/deployments/{deployment_id}")

    def live_deployments(self) -> list[dict[str, Any]]:
        """`GET /v1/deployments` — every non-archived deployment.

        Verified live 2026-12-13: the response is `{"data": [...]}` with no pagination
        fields and contains only live deployments (one, the production schedule). The
        `next_page` handling below is defensive, for the day that changes."""
        deployments: list[dict[str, Any]] = []
        page: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 100, **({"page": page} if page else {})}
            body = self._get("/v1/deployments", params=params)
            deployments.extend(body.get("data", []))
            page = body.get("next_page")
            if not page:
                return deployments

    def agent(self, agent_id: str) -> dict[str, Any]:
        return self._get(f"/v1/agents/{agent_id}")

    def environment(self, environment_id: str) -> dict[str, Any]:
        return self._get(f"/v1/environments/{environment_id}")

    def model(self, model_id: str) -> dict[str, Any]:
        return self._get(f"/v1/models/{model_id}")

    def webhook_endpoints(self) -> list[dict[str, Any]]:
        """`GET /v1/webhooks` -- the registered endpoints, with `state` and
        `disabled_reason`.

        NOT part of the documented Managed Agents surface: probed live on 2026-12-13
        (`/v1/webhook_endpoints` and `/v1/webhook-endpoints` 404; `/v1/webhooks` 200 with
        the real endpoints, including this pipeline's enabled
        `.../prod/webhook`). Because it is undocumented, every caller must tolerate it
        disappearing -- `resume` degrades to a manual check rather than failing closed on
        a shape change (see `checks.webhook_endpoint_state`)."""
        return list(self._get("/v1/webhooks").get("data", []))

    def sessions(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return list(self._get("/v1/sessions", params={"limit": limit}).get("data", []))

    def session(self, session_id: str) -> dict[str, Any]:
        return self._get(f"/v1/sessions/{session_id}")

    def session_events(self, session_id: str) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        page: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 1000, **({"page": page} if page else {})}
            body = self._get(f"/v1/sessions/{session_id}/events", params=params)
            events.extend(body.get("data", []))
            page = body.get("next_page")
            if not page:
                break
        return events

    # -- the two production mutations (D10) --------------------------------------
    def pause(self, deployment_id: str) -> None:
        self._plan.act(
            f"POST /v1/deployments/{deployment_id}/pause (schedule, agent and environment all survive)",
            lambda: self._request("POST", f"/v1/deployments/{deployment_id}/pause"),
        )

    def unpause(self, deployment_id: str) -> None:
        self._plan.act(
            f"POST /v1/deployments/{deployment_id}/unpause (resumes from the NEXT occurrence; missed runs are not backfilled)",
            lambda: self._request("POST", f"/v1/deployments/{deployment_id}/unpause"),
        )

    # -- the no-delivery test run (D6) -----------------------------------------------
    def run_no_delivery_test(
        self,
        *,
        agent_id: str,
        agent_version: int | None,
        environment_id: str,
        task_prompt: str,
        deployment_name: str,
        poll_interval_seconds: float = 20.0,
        poll_timeout_seconds: float = 2700.0,
    ) -> TestRunResult | None:
        """One real run on the PRODUCTION self-hosted environment with delivery removed.

        Deliberately NOT `POST /v1/deployments/{production}/run`: the production prompt
        ends in a delivery step with `ENABLE_SUBSCRIBER_FANOUT=1`, so running it would
        email every confirmed subscriber a brief. Instead this creates a TEMPORARY,
        unscheduled deployment carrying the no-delivery prompt, runs it once, and
        archives it again -- always, including on failure (the same discipline
        `deploy/candidates/candidate_sync/trigger.py` applies to its temporaries).

        Returns None in dry-run mode, having printed exactly what it would do."""
        guard_no_delivery(task_prompt)

        if not self._plan.execute:
            self._plan.act(
                f"POST /v1/deployments (temporary, unscheduled, agent {agent_id}"
                f"{f' v{agent_version}' if agent_version else ''}, environment {environment_id}, "
                f"no-delivery prompt of {len(task_prompt)} chars), then POST /run, poll to a terminal "
                "stop reason, then POST /v1/deployments/{new}/archive",
                lambda: None,
            )
            return None

        self.archive_leftover_test_deployments()

        deployment_id = self._create_temporary_deployment(
            agent_id=agent_id,
            agent_version=agent_version,
            environment_id=environment_id,
            task_prompt=task_prompt,
            name=deployment_name,
        )
        self._plan.note(f"temporary deployment {deployment_id} created (unscheduled)")
        archived = False
        try:
            session_id = self._request("POST", f"/v1/deployments/{deployment_id}/run").json()["session_id"]
            self._plan.note(f"session {session_id} started — polling for a terminal stop reason")
            stop_reason = self._poll_until_turn_ends(
                session_id,
                poll_interval_seconds=poll_interval_seconds,
                poll_timeout_seconds=poll_timeout_seconds,
            )
            events = self.session_events(session_id)
            result = TestRunResult(
                deployment_id=deployment_id,
                session_id=session_id,
                final_stop_reason=stop_reason,
                **summarize_run(events),
            )
            return result
        finally:
            try:
                self._request("POST", f"/v1/deployments/{deployment_id}/archive")
                archived = True
            finally:
                self._plan.note(
                    f"temporary deployment {deployment_id} "
                    + ("archived" if archived else "COULD NOT BE ARCHIVED — archive it by hand")
                )

    def archive_leftover_test_deployments(self) -> list[str]:
        """Archive any temporary test deployment left behind by an earlier run.

        The `finally` in `run_no_delivery_test` archives its own deployment, but a killed
        process (Ctrl-C, a laptop that slept, the connection resets this repo has already
        hit twice) leaves a live, `/run`-able deployment carrying the production prompt
        behind. Found by name prefix, since that is the only handle we control. Returns
        the ids archived."""
        archived: list[str] = []
        for deployment in self.live_deployments():
            name = deployment.get("name") or ""
            if not name.startswith(TEST_RUN_DEPLOYMENT_PREFIX) or deployment.get("archived_at"):
                continue
            identifier = deployment.get("id")
            if not identifier:
                continue
            self._plan.note(f"archiving a leftover test deployment from an earlier run: {identifier} ({name})")
            self._request("POST", f"/v1/deployments/{identifier}/archive")
            archived.append(identifier)
        return archived

    def _create_temporary_deployment(
        self,
        *,
        agent_id: str,
        agent_version: int | None,
        environment_id: str,
        task_prompt: str,
        name: str,
    ) -> str:
        payload: dict[str, Any] = {
            "name": name,
            "environment_id": environment_id,
            "initial_events": [{"type": "user.message", "content": [{"type": "text", "text": task_prompt}]}],
        }
        # Pin the SAME agent version production runs, so the test proves the thing that
        # will actually run. `GET /v1/deployments/{id}` returns `agent` as
        # `{id, type, version}`; if the create endpoint rejects that object form, fall
        # back to the bare id (which resolves to the agent's current version) rather than
        # failing the whole check.
        if agent_version is not None:
            try:
                return self._request(
                    "POST", "/v1/deployments", json={**payload, "agent": {"id": agent_id, "version": agent_version}}
                ).json()["id"]
            except httpx.HTTPStatusError as exc:
                if exc.response is None or exc.response.status_code not in (400, 422):
                    raise
                self._plan.note(
                    "the create-deployment endpoint rejected the versioned agent form; "
                    "falling back to the bare agent id (its current version)"
                )
        return self._request("POST", "/v1/deployments", json={**payload, "agent": agent_id}).json()["id"]

    def _poll_until_turn_ends(
        self, session_id: str, *, poll_interval_seconds: float, poll_timeout_seconds: float
    ) -> str:
        """Poll until the session's turn genuinely ends.

        A self-hosted session is `idle` at every tool call (`requires_action`), so the
        session STATUS alone cannot say whether a run is over -- the event stream's last
        `session.status_idle` stop reason can. Returns that stop reason."""
        deadline = self._now() + poll_timeout_seconds
        while True:
            status = (self.session(session_id).get("status") or "").lower()
            if status in FAILED_SESSION_STATUSES:
                raise RuntimeError(f"test-run session {session_id} reached status {status!r}")
            if status == "idle":
                stop_reason = last_stop_reason(self.session_events(session_id))
                if stop_reason and stop_reason != REQUIRES_ACTION:
                    return stop_reason
            if self._now() >= deadline:
                raise TimeoutError(
                    f"test-run session {session_id} did not end within {poll_timeout_seconds:.0f}s "
                    f"(last status {status!r}). It may still be running — check the Console before re-running."
                )
            self._sleep(poll_interval_seconds)


# --- prompt surgery ------------------------------------------------------------------

#: The production prompt's delivery step and the marker that follows it. Matched
#: literally so a prompt change makes this fail loudly instead of silently shipping a
#: prompt that still delivers.
DELIVERY_STEP_MARKER = "4) Run the delivery step:"
SOURCE_BLOCK_MARKER = "=== BEGIN GENERATED SOURCE URL LIST"

# NOTE: this text deliberately spells out no environment-variable NAME from the
# production delivery step. `guard_no_delivery()` refuses any prompt containing one, and
# it must stay strict enough that the instruction "do not set X" cannot be mistaken for
# the instruction "set X" by the guard OR by a model skimming the step.
NO_DELIVERY_STEP = (
    "4) VALIDATION RUN — DO NOT DELIVER ANYTHING. This run exists only to prove the "
    "research and writing path works. Skip the delivery step entirely: do not invoke "
    "/opt/pipeline/delivery_client.py in its delivery mode, do not POST anything to the "
    "delivery boundary, do not set any delivery-related environment variable (no bearer "
    "secret, no subscriber fan-out), do not send any email, do not synthesize audio, and "
    "do not archive anything to S3. (The read-only read-recent-briefs call in step 0 is "
    "allowed and is the only delivery-side call permitted in this run.) Instead, finish "
    "by running `ls -la /workspace/` and stating in your final message: the four output "
    "files with their sizes, how many source URLs you fetched successfully, and every "
    "fetch that was rejected or declined. Then stop."
)

#: Substrings that must NEVER appear in a test-run prompt.
FORBIDDEN_IN_TEST_PROMPT = (
    "ENABLE_SUBSCRIBER_FANOUT=1",
    "DELIVERY_BEARER_SECRET_ARN",
    "delivery-bearer-secret",
)


class PromptSurgeryError(RuntimeError):
    """The production prompt no longer has the shape this transformation expects."""


def build_no_delivery_prompt(production_prompt: str) -> str:
    """Replace the production prompt's delivery step with a do-not-deliver instruction.

    Keeps everything else -- including the generated source-URL block, without which the
    run would not fetch the curated sources and would not be representative (ADR-0018)."""
    start = production_prompt.find(DELIVERY_STEP_MARKER)
    end = production_prompt.find(SOURCE_BLOCK_MARKER)
    if start == -1 or end == -1 or end <= start:
        raise PromptSurgeryError(
            "could not locate the delivery step in the production prompt "
            f"(looked for {DELIVERY_STEP_MARKER!r} followed by {SOURCE_BLOCK_MARKER!r}). "
            "The prompt has changed shape — update brief_lifecycle/platform_api.py rather than "
            "running a test that might deliver."
        )
    prompt = production_prompt[:start] + NO_DELIVERY_STEP + "\n\n" + production_prompt[end:]
    guard_no_delivery(prompt)
    return prompt


def guard_no_delivery(prompt: str) -> None:
    """Fail closed if a prompt about to be run could deliver to subscribers."""
    offenders = [needle for needle in FORBIDDEN_IN_TEST_PROMPT if needle in prompt]
    if offenders:
        raise PromptSurgeryError(
            f"refusing to run a 'no-delivery' prompt that still contains {offenders!r} — "
            "it would deliver to real subscribers"
        )


# --- event-stream readers ---------------------------------------------------------


def last_stop_reason(events: Iterable[dict[str, Any]]) -> str | None:
    """The stop reason of the most recent `session.status_idle` event."""
    stop_reason: str | None = None
    for event in events:
        if event.get("type") == "session.status_idle":
            reason = event.get("stop_reason") or {}
            stop_reason = reason.get("type") if isinstance(reason, dict) else str(reason)
    return stop_reason


def summarize_run(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Files written, successful fetches, rejected fetches and declined requests.

    Event shapes confirmed against the real production session
    sesn_01Hj8bCWxJ9ZUQZdLcB6TbiS (2026-12-11): a fetch is an `agent.tool_use` with
    `name == "web_fetch"`; its outcome is the `agent.tool_result` carrying the same
    `tool_use_id`, where `is_error` plus a `Web fetch error: <code>` body marks a
    rejection. A refusal (PRD web-fetch-source-urls.md R7) ends a turn with a stop reason
    that is neither `requires_action` nor `end_turn`."""
    fetch_tool_use_ids: set[str] = set()
    written: list[str] = []
    for event in events:
        event_type = event.get("type", "")
        if event_type == "agent.tool_use":
            name = event.get("name") or ""
            if name == "web_fetch":
                identifier = event.get("id")
                if identifier:
                    fetch_tool_use_ids.add(identifier)
            elif name == "write":
                path = (event.get("input") or {}).get("path") or (event.get("input") or {}).get("file_path")
                if path:
                    written.append(str(path))

    successful = 0
    rejected = 0
    for event in events:
        if event.get("type") != "agent.tool_result":
            continue
        if event.get("tool_use_id") not in fetch_tool_use_ids:
            continue
        if event.get("is_error") or "Web fetch error" in _result_text(event):
            rejected += 1
        else:
            successful += 1

    declined = sum(
        1
        for event in events
        if event.get("type") == "session.status_idle"
        and (event.get("stop_reason") or {}).get("type") not in (REQUIRES_ACTION, "end_turn", None)
    )

    return {
        "files_written": sorted(set(written)),
        "successful_fetches": successful,
        "rejected_fetches": rejected,
        "declined_requests": declined,
        "final_message": final_agent_message(events),
    }


def final_agent_message(events: Iterable[dict[str, Any]]) -> str:
    """The last `agent.message` text in the stream (the run's own report)."""
    message = ""
    for event in events:
        if event.get("type") != "agent.message":
            continue
        text = _result_text(event) or (event.get("content") if isinstance(event.get("content"), str) else "")
        if text:
            message = text
    return message


def _result_text(event: dict[str, Any]) -> str:
    parts = []
    for item in event.get("content") or []:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "\n".join(parts)
