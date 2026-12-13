"""The CLI's own guarantees (dry run is the DEFAULT) and the state-record comparison."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from brief_lifecycle import config, state

_BRIEF_PY = Path(__file__).resolve().parent.parent / "brief.py"


def _load_cli():
    spec = importlib.util.spec_from_file_location("brief_cli_under_test", _BRIEF_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CLI = _load_cli()


# --- argparse-level guarantees ------------------------------------------------------


@pytest.mark.parametrize("command", ["suspend", "resume", "prune-images"])
def test_execute_defaults_to_false(command):
    args = CLI.build_parser().parse_args([command])
    assert args.execute is False


def test_status_has_no_execute_flag_at_all():
    args = CLI.build_parser().parse_args(["status"])
    assert not hasattr(args, "execute")


def test_a_command_is_required():
    with pytest.raises(SystemExit):
        CLI.build_parser().parse_args([])


def test_resume_flags():
    args = CLI.build_parser().parse_args(["resume", "--execute", "--test-run", "--confirm-webhook"])
    assert args.execute and args.test_run and args.confirm_webhook
    assert args.reenable_brief_expiry is False


def test_prune_defaults_to_keeping_only_the_latest_active_version():
    """Owner decision 2026-12-13 (PRD D1): the 12 superseded versions are not kept, so the
    default is 1, not the 2 ADR-0019 D8 was written with. The confirmation is still not
    pre-supplied."""
    args = CLI.build_parser().parse_args(["prune-images"])
    assert args.keep == 1
    assert args.confirm is None


# --- the state record -----------------------------------------------------------


def _record(**overrides) -> state.StateRecord:
    data = {
        "capturedAt": "2026-12-13T09:00:00Z",
        "platform": {"agentVersion": 4, "agentModelId": "claude-haiku-5-5", "schedule": {"expression": "7 6 * * 1-5", "timezone": "Europe/Berlin"}},
        "microvmImage": {"latestActiveImageVersion": "13.0"},
        "s3Lifecycle": {"configuration": {"Rules": [{"ID": config.BRIEFS_EXPIRY_RULE_ID, "Status": "Enabled"}]}},
        "secrets": [{"name": config.SECRET_NAMES[0], "exists": True}],
    }
    data.update(overrides)
    return state.StateRecord(data)


def _current(**overrides) -> dict:
    current = {
        "platform": {"agentVersion": 4, "agentModelId": "claude-haiku-5-5", "schedule": {"expression": "7 6 * * 1-5", "timezone": "Europe/Berlin"}},
        "microvmImage": {"latestActiveImageVersion": "13.0"},
        "s3Lifecycle": {"configuration": {"Rules": [{"ID": config.BRIEFS_EXPIRY_RULE_ID, "Status": "Disabled"}]}},
        "secrets": [{"name": config.SECRET_NAMES[0], "exists": True}],
    }
    current.update(overrides)
    return current


def test_an_unchanged_system_compares_clean():
    assert state.compare(_record(), _current()) == []


def test_a_changed_image_version_is_reported():
    differences = state.compare(_record(), _current(microvmImage={"latestActiveImageVersion": "14.0"}))
    assert any("13.0" in d and "14.0" in d for d in differences)


def test_a_changed_model_or_agent_version_is_reported():
    differences = state.compare(
        _record(),
        _current(platform={"agentVersion": 5, "agentModelId": "claude-haiku-6", "schedule": {"expression": "7 6 * * 1-5", "timezone": "Europe/Berlin"}}),
    )
    assert any("agent version" in d for d in differences)
    assert any("agent model" in d for d in differences)


def test_a_vanished_lifecycle_rule_is_reported():
    differences = state.compare(_record(), _current(s3Lifecycle={"configuration": {"Rules": []}}))
    assert any("GONE" in d for d in differences)


def test_an_unreadable_secret_is_reported():
    differences = state.compare(_record(), _current(secrets=[]))
    assert any("no longer readable" in d for d in differences)


def test_writing_refuses_a_record_that_contains_an_address(tmp_path):
    with pytest.raises(state.StateRecordError, match="email"):
        state.write_record({"note": "owner mail@example.com"}, tmp_path / "s.json")
    assert not (tmp_path / "s.json").exists()


def test_writing_refuses_a_record_that_contains_a_secret_value(tmp_path):
    with pytest.raises(state.StateRecordError, match="SecretString"):
        state.write_record({"SecretString": "hunter2"}, tmp_path / "s.json")


def test_an_sso_caller_arn_is_redacted():
    assert state.redact_identity("arn:aws:iam::740353583786:root") == "arn:aws:iam::740353583786:root"
    assert (
        state.redact_identity("arn:aws:sts::740353583786:assumed-role/AWSReservedSSO_Admin/person@example.com")
        == "arn:aws:sts::740353583786:assumed-role/AWSReservedSSO_Admin/<redacted>"
    )


def test_reading_a_missing_record_returns_none(tmp_path):
    assert state.read_record(tmp_path / "nope.json") is None
