"""`prune-images` (ADR-0019 D8, PRD AC-13) and `status` (FR-2), plus the credential
plumbing (D9)."""

from __future__ import annotations

import os

import pytest
from conftest import DEPLOYMENT_ID, FakeAwsWorld, FakeHttpClient, make_aws, make_platform

from brief_lifecycle import commands, config
from brief_lifecycle.aws import INHERITED_CREDENTIAL_ENV_VARS, strip_inherited_aws_credentials
from brief_lifecycle.plan import Plan

# --- prune-images -----------------------------------------------------------------


def test_the_default_keeps_only_the_latest_active_version(world, capsys):
    """Owner decision 2026-12-13 (PRD D1): the 12 superseded versions do not need to be
    kept. The default is 1 — 13.0, the version `resume` depends on."""
    world.forbid_mutations()
    plan = Plan(execute=False)
    commands.prune_images(plan, make_aws(plan, world))  # no --keep given

    assert commands.DEFAULT_IMAGE_VERSIONS_TO_KEEP == 1
    assert world.microvms.mutating_calls == []
    printed = capsys.readouterr().out
    assert "Keeping (1): 13.0" in printed
    assert "Deleting (12)" in printed


def test_dry_run_deletes_nothing_and_says_it_is_irreversible(world, capsys):
    world.forbid_mutations()
    plan = Plan(execute=False)
    commands.prune_images(plan, make_aws(plan, world), keep=2)

    assert world.microvms.mutating_calls == []
    assert len(world.image_versions) == 13
    printed = capsys.readouterr().out
    assert "IRREVERSIBLE" in printed
    assert "Keeping (2): 13.0, 12.0" in printed
    assert "Deleting (11)" in printed


def test_execute_without_the_typed_confirmation_deletes_nothing(world):
    plan = Plan(execute=True)
    with pytest.raises(RuntimeError, match="delete image versions"):
        commands.prune_images(plan, make_aws(plan, world))
    assert world.microvms.mutating_calls == []
    assert len(world.image_versions) == 13


def test_a_wrong_confirmation_phrase_deletes_nothing(world):
    plan = Plan(execute=True)
    with pytest.raises(RuntimeError, match="delete image versions"):
        commands.prune_images(plan, make_aws(plan, world), confirmation="yes")
    assert world.microvms.mutating_calls == []


def test_the_typed_confirmation_prunes_down_to_keep(world):
    plan = Plan(execute=True)
    commands.prune_images(
        plan, make_aws(plan, world), keep=2, confirmation=commands.PRUNE_CONFIRMATION_PHRASE
    )
    remaining = sorted(float(v["imageVersion"]) for v in world.image_versions)
    assert remaining == [12.0, 13.0]


def test_the_default_prune_leaves_exactly_the_latest_active_version(world):
    plan = Plan(execute=True)
    commands.prune_images(plan, make_aws(plan, world), confirmation=commands.PRUNE_CONFIRMATION_PHRASE)
    remaining = [v["imageVersion"] for v in world.image_versions]
    assert remaining == ["13.0"]
    assert world.microvms.responses["get_microvm_image"]["latestActiveImageVersion"] == "13.0"


def test_the_latest_active_version_is_never_deleted_even_if_keep_excluded_it(world):
    """The guard is independent of --keep: even when the newest ACTIVE version is not the
    latest active one (so `--keep` would slice it away), it survives."""
    world.image_versions.append({"imageVersion": "14.0", "status": "ACTIVE", "state": "SUCCESSFUL"})
    plan = Plan(execute=True)
    commands.prune_images(plan, make_aws(plan, world), keep=1, confirmation=commands.PRUNE_CONFIRMATION_PHRASE)
    remaining = sorted(v["imageVersion"] for v in world.image_versions)
    assert remaining == ["13.0", "14.0"], "13.0 is latestActiveImageVersion and must survive"


def test_keep_zero_is_rejected(world):
    plan = Plan(execute=True)
    with pytest.raises(ValueError, match="at least 1"):
        commands.prune_images(plan, make_aws(plan, world), keep=0, confirmation=commands.PRUNE_CONFIRMATION_PHRASE)
    assert world.microvms.mutating_calls == []


def test_prune_is_never_invoked_by_suspend(world, tmp_path, monkeypatch):
    """AC-13's other half. Asserted by making any delete fatal."""
    called: list[str] = []
    monkeypatch.setattr(commands, "prune_images", lambda *a, **k: called.append("pruned"))
    plan = Plan(execute=True)
    aws = make_aws(plan, world)
    platform = make_platform(plan, FakeHttpClient())
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)
    commands.suspend(plan, aws, platform, live, deployment_id=DEPLOYMENT_ID, state_path=tmp_path / "s.json")

    assert called == []
    assert "delete_microvm_image_version" not in world.microvms.method_names()


# --- status -------------------------------------------------------------------------


def _status_output(world: FakeAwsWorld, http: FakeHttpClient, capsys) -> str:
    plan = Plan(execute=False)
    aws = make_aws(plan, world)
    platform = make_platform(plan, http)
    live = commands.gather(aws, platform, deployment_id=DEPLOYMENT_ID)
    commands.status(plan, live)
    return capsys.readouterr().out


def test_status_on_an_active_system_says_active_and_names_the_next_run(world, capsys):
    out = _status_output(world, FakeHttpClient(), capsys)
    assert "Overall:            ACTIVE" in out
    assert "2026-12-14T05:07:00Z" in out
    assert "WAF:                PRESENT" in out
    assert "Sign-ups:           OPEN" in out
    assert "13 ACTIVE version(s)" in out
    assert "5/5 present" in out
    assert "4 confirmed" in out


def test_status_on_a_suspended_system_says_suspended_and_zero_run_cost(world, capsys):
    suspended = FakeAwsWorld(waf_parameter="false", signups_parameter="true")
    suspended.lifecycle["Rules"][1]["Status"] = "Disabled"
    out = _status_output(suspended, FakeHttpClient(paused=True), capsys)

    assert "Overall:            SUSPENDED" in out
    assert "PAUSED (manual)" in out
    assert "WAF:                ABSENT" in out
    assert "Sign-ups:           PAUSED" in out
    assert "archive expiry is OFF" in out
    assert "deployment paused, no scheduled runs" in out
    # The hibernating estimate: secrets + snapshots only.
    assert "~$2.96/month" in out


def test_status_on_a_half_suspended_system_says_mixed(world, capsys):
    mixed = FakeAwsWorld(waf_parameter="false", signups_parameter="false")
    out = _status_output(mixed, FakeHttpClient(paused=False), capsys)
    assert "MIXED (WAF removed)" in out


def test_status_never_prints_a_subscriber_address(world, capsys):
    out = _status_output(world, FakeHttpClient(), capsys)
    assert "@" not in out
    assert "counts only" in out


def test_status_makes_no_mutating_call_at_all(world, capsys):
    world.forbid_mutations()
    _status_output(world, FakeHttpClient(), capsys)
    assert world.all_mutating_calls == []


def test_the_cost_estimate_adds_up(world):
    plan = Plan(execute=False)
    aws = make_aws(plan, world)
    live = commands.gather(aws, make_platform(plan, FakeHttpClient()), deployment_id=DEPLOYMENT_ID)
    total, lines = commands.estimated_monthly_cost(live)
    # 5 secrets ($2.00) + 13 snapshots ($0.96) + WAF ($10) + ~21.7 runs ($13.67)
    assert round(total, 2) == pytest.approx(26.63, abs=0.02)
    assert len(lines) == 5


# --- credential plumbing (D9) --------------------------------------------------------


def test_inherited_static_credentials_are_stripped():
    environ = {
        "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE",
        "AWS_SECRET_ACCESS_KEY": "shhh",
        "AWS_SESSION_TOKEN": "token",
        "AWS_PROFILE": "default",
        "PATH": "/usr/bin",
    }
    removed = strip_inherited_aws_credentials(environ)

    assert set(removed) == {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"}
    assert "AWS_ACCESS_KEY_ID" not in environ
    assert environ["AWS_PROFILE"] == "default", "the profile selection must survive"
    assert environ["PATH"] == "/usr/bin"


def test_stripping_is_a_no_op_when_nothing_was_inherited():
    environ = {"AWS_PROFILE": "default"}
    assert strip_inherited_aws_credentials(environ) == []
    assert environ == {"AWS_PROFILE": "default"}


def test_the_shared_credentials_file_override_is_also_stripped():
    assert "AWS_SHARED_CREDENTIALS_FILE" in INHERITED_CREDENTIAL_ENV_VARS


def test_no_iam_principal_is_ever_created(world):
    """D9: the tool documents a least-privilege policy, it does not create one."""
    plan = Plan(execute=True)
    aws = make_aws(plan, world)
    assert "iam" not in aws._given  # no IAM client is even wired up
    with pytest.raises(KeyError):
        _ = world.clients["iam"]


def test_the_live_deployment_id_comes_from_the_repo(tmp_path):
    assert config.live_deployment_id().startswith("depl_")
    bad = tmp_path / "deployment.json"
    bad.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="_live_deployment_id"):
        config.live_deployment_id(bad)


def test_the_expected_account_is_the_repos_account():
    assert config.AWS_ACCOUNT_ID == "740353583786"
    assert os.environ.get("AWS_PROFILE", config.DEFAULT_AWS_PROFILE) is not None
