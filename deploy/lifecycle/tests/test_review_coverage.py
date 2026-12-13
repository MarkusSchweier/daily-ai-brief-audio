"""Reviewer-added coverage for behaviour that was exercised only indirectly.

All of these PASS against the current code; they exist so a later change cannot break
them quietly.

  * the CLI entry point: exit codes for every refusal, and "a dry run of every verb
    mutates nothing" asserted through `main()` rather than through the command functions
  * `sessions_in_flight`'s three filters -- the guard that stops a suspend from pulling
    the protection off a run that is still going
  * `summarize_run` against the event shapes a REAL production session emits (verified
    2026-12-13 against sesn_01Hj8bCWxJ9ZUQZdLcB6TbiS: `write` carries `input.file_path`,
    a web_fetch outcome is an `agent.tool_result` with `is_error`)
"""

from __future__ import annotations

import importlib.util
import io
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import DEPLOYMENT_ID, FakeAwsWorld, FakeHttpClient, make_aws, make_platform

from brief_lifecycle import commands, config
from brief_lifecycle.plan import Plan
from brief_lifecycle.platform_api import summarize_run

_BRIEF_PY = Path(__file__).resolve().parent.parent / "brief.py"


def _load_cli():
    spec = importlib.util.spec_from_file_location("brief_cli_exit_codes", _BRIEF_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_cli(monkeypatch, argv: list[str], *, world: FakeAwsWorld, http: FakeHttpClient) -> int:
    """Drive `brief.py main()` with the fake world behind it."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "build_session", lambda profile=None: None)
    monkeypatch.setattr(cli, "AwsOps", lambda plan, session=None: make_aws(plan, world))
    monkeypatch.setattr(cli, "PlatformOps", lambda plan: make_platform(plan, http))
    monkeypatch.setattr(cli.config, "live_deployment_id", lambda: DEPLOYMENT_ID)
    return cli.main(argv)


# --- exit codes -----------------------------------------------------------------


def test_status_exits_zero_and_reports_the_overall_state(monkeypatch, capsys):
    code = _run_cli(monkeypatch, ["status"], world=FakeAwsWorld(), http=FakeHttpClient())
    assert code == 0
    assert "ACTIVE" in capsys.readouterr().out


def test_the_wrong_account_exits_two_and_touches_nothing(monkeypatch, capsys):
    world = FakeAwsWorld()
    world.sts.responses["get_caller_identity"] = {"Account": "111122223333", "Arn": "arn:aws:iam::111122223333:root"}
    world.forbid_mutations()

    code = _run_cli(monkeypatch, ["suspend", "--execute"], world=world, http=FakeHttpClient())

    assert code == 2
    assert "REFUSED" in capsys.readouterr().err
    assert world.cloudformation.calls == []


def test_a_stack_without_the_parameter_exits_two(monkeypatch):
    world = FakeAwsWorld()
    del world.stack_parameters[config.MANAGED_AGENT_STACK][config.WAF_PARAMETER]
    world.forbid_mutations()

    code = _run_cli(monkeypatch, ["suspend", "--execute"], world=world, http=FakeHttpClient())

    assert code == 2
    assert world.all_mutating_calls == []


def test_a_refused_resume_exits_three(monkeypatch, capsys):
    world = FakeAwsWorld(waf_parameter="false", signups_parameter="true")
    world.lifecycle["Rules"][1]["Status"] = "Disabled"
    http = FakeHttpClient(paused=True, webhook_state="disabled")

    code = _run_cli(monkeypatch, ["resume", "--execute"], world=world, http=http)

    assert code == 3
    assert "REFUSED" in capsys.readouterr().err
    assert "/unpause" not in "".join(http.posts)


def test_an_aborted_suspend_exits_four(monkeypatch, capsys):
    world = FakeAwsWorld()
    world.stack_status[config.SUBSCRIBERS_STACK] = "UPDATE_IN_PROGRESS"
    world.forbid_mutations()

    code = _run_cli(monkeypatch, ["suspend", "--execute"], world=world, http=FakeHttpClient())

    assert code == 4
    assert "STOPPED" in capsys.readouterr().err
    assert world.all_mutating_calls == []


# --- AC-1 through the real entry point ------------------------------------------


@pytest.mark.parametrize("argv", [["status"], ["suspend"], ["resume"], ["prune-images"]])
def test_no_verb_mutates_anything_without_execute(monkeypatch, argv):
    """AC-1 asserted at the CLI boundary: the fakes raise on any mutating call."""
    world = FakeAwsWorld()
    world.forbid_mutations()
    http = FakeHttpClient()

    assert _run_cli(monkeypatch, argv, world=world, http=http) == 0
    assert world.all_mutating_calls == []
    assert http.posts == []


# --- sessions_in_flight ------------------------------------------------------------


def _session(identifier: str, *, status: str, deployment: str = DEPLOYMENT_ID, minutes_ago: int = 1) -> dict:
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return {
        "id": identifier,
        "status": status,
        "deployment_id": deployment,
        "updated_at": moment.isoformat().replace("+00:00", "Z"),
    }


def _in_flight(sessions: list[dict], *, events: list[dict] | None = None) -> list[str]:
    http = FakeHttpClient(routes={"GET /v1/sessions": {"data": sessions}})
    http.session_events = events or []
    platform = make_platform(Plan(execute=True, out=io.StringIO()), http)
    return commands.sessions_in_flight(platform, DEPLOYMENT_ID)


def test_a_running_session_of_this_deployment_is_in_flight():
    assert _in_flight([_session("sesn_A", status="running")]) == ["sesn_A"]


def test_a_running_session_of_another_deployment_is_ignored():
    assert _in_flight([_session("sesn_B", status="running", deployment="depl_OTHER")]) == []


def test_a_stale_session_is_ignored_however_it_looks():
    """Older than SESSION_RECENCY_SECONDS: a production run takes ~6 minutes, so a
    'running' record from yesterday is a stuck record, not a live run."""
    stale = _session("sesn_C", status="running", minutes_ago=24 * 60)
    assert _in_flight([stale]) == []


def test_an_idle_session_mid_tool_call_is_in_flight():
    """A self-hosted session sits `idle` with stop_reason `requires_action` at EVERY tool
    call -- which is most of a run."""
    events = [{"type": "session.status_idle", "stop_reason": {"type": "requires_action"}}]
    assert _in_flight([_session("sesn_D", status="idle")], events=events) == ["sesn_D"]


def test_an_idle_session_that_ended_its_turn_is_not_in_flight():
    events = [
        {"type": "session.status_idle", "stop_reason": {"type": "requires_action"}},
        {"type": "session.status_idle", "stop_reason": {"type": "end_turn"}},
    ]
    assert _in_flight([_session("sesn_E", status="idle")], events=events) == []


# --- summarize_run against the real event shapes -----------------------------------


def test_summarize_run_reads_the_shapes_a_real_production_session_emits():
    """Shapes verified live on 2026-12-13 against sesn_01Hj8bCWxJ9ZUQZdLcB6TbiS: `write`
    tool_use carries `input.file_path` (not `path`), and a rejected fetch is an
    `agent.tool_result` with `is_error` true."""
    events = [
        {"type": "agent.tool_use", "id": "tu_1", "name": "web_fetch", "input": {"url": "https://example.test/feed"}},
        {"type": "agent.tool_use", "id": "tu_2", "name": "web_fetch", "input": {"url": "https://example.test/x"}},
        {"type": "agent.tool_use", "id": "tu_3", "name": "bash", "input": {"command": "ls -la /workspace/"}},
        {
            "type": "agent.tool_use",
            "id": "tu_4",
            "name": "write",
            "input": {"file_path": "/workspace/AI Brief - 2026-12-11.md", "content": "# brief"},
        },
        {"type": "agent.tool_result", "tool_use_id": "tu_1", "is_error": False, "content": [{"text": "ok"}]},
        {
            "type": "agent.tool_result",
            "tool_use_id": "tu_2",
            "is_error": True,
            "content": [{"text": "Web fetch error: url_not_in_prior_context"}],
        },
        {"type": "user.tool_result", "tool_use_id": "tu_3", "is_error": False, "content": [{"text": "total 0"}]},
        {"type": "session.status_idle", "stop_reason": {"type": "requires_action"}},
        {"type": "session.status_idle", "stop_reason": {"type": "end_turn"}},
    ]

    summary = summarize_run(events)

    assert summary["successful_fetches"] == 1
    assert summary["rejected_fetches"] == 1
    assert summary["files_written"] == ["/workspace/AI Brief - 2026-12-11.md"]
    assert summary["declined_requests"] == 0


def test_summarize_run_counts_a_classifier_refusal_as_a_declined_request():
    """PRD web-fetch-source-urls.md R7: the turn ends with a stop reason that is neither
    `requires_action` nor `end_turn`, and nothing is produced."""
    events = [{"type": "session.status_idle", "stop_reason": {"type": "refusal"}}]
    assert summarize_run(events)["declined_requests"] == 1
