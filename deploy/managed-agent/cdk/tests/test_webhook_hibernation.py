"""Tests for the hibernation switch and the webhook stage throttle (ADR-0019 D1/D2 and
the WAF-removal mitigation in that ADR's Consequences).

What matters here is the SYNTHESIZED TEMPLATE, because `deploy/lifecycle/brief.py`
flips the state with `update-stack --use-previous-template` -- i.e. against exactly the
template these assertions describe, never a fresh synth.

Run from `deploy/managed-agent/cdk/` with its own venv (`.venv/bin/python -m pytest`).
"""

from __future__ import annotations

import pytest

from managed_agent.stack import (
    WEBHOOK_STAGE_THROTTLE_BURST_LIMIT,
    WEBHOOK_STAGE_THROTTLE_RATE_LIMIT,
    _context_flag,
)
from test_execution_role_strip import synth_template

_PARAMETER_NAME = "WebhookWafEnabled"
_CONDITION_NAME = "WebhookWafEnabledCondition"


def _resources_of_type(template: dict, resource_type: str) -> dict[str, dict]:
    return {lid: r for lid, r in template["Resources"].items() if r["Type"] == resource_type}


# --- The parameter itself ---------------------------------------------------------


def test_parameter_exists_with_the_live_state_as_its_default():
    """Default "true" == today's live state, so introducing the parameter is a no-op
    deployment (ADR-0019 D1). The operator tool matches on this exact parameter key, and
    the logical id must stay stable for `update-stack --use-previous-template`."""
    parameter = synth_template()["Parameters"][_PARAMETER_NAME]
    assert parameter["Type"] == "String"
    assert parameter["Default"] == "true"
    assert parameter["AllowedValues"] == ["true", "false"]


def test_condition_is_an_equality_test_against_the_parameter():
    condition = synth_template()["Conditions"][_CONDITION_NAME]
    assert condition == {"Fn::Equals": [{"Ref": _PARAMETER_NAME}, "true"]}


# --- The conditioned WAF ----------------------------------------------------------


def test_default_synth_still_has_the_web_acl_with_its_five_rules():
    """Hibernation must not quietly change the ACTIVE state: the default synth keeps the
    four AWS managed rule groups plus the per-IP rate limit (PRD AC-8's active half)."""
    acls = _resources_of_type(synth_template(), "AWS::WAFv2::WebACL")
    assert len(acls) == 1
    (acl,) = acls.values()
    rules = acl["Properties"]["Rules"]
    assert [rule["Name"] for rule in rules] == [
        "AWSManagedRulesCommonRuleSet",
        "AWSManagedRulesKnownBadInputsRuleSet",
        "AWSManagedRulesSQLiRuleSet",
        "AWSManagedRulesAmazonIpReputationList",
        "RateLimitWebhookPerIP",
    ]
    assert acl["Properties"]["Name"] == "daily-brief-agent-webhook-web-acl"


def test_web_acl_and_its_association_carry_the_same_condition():
    """ADR-0019 D2: they cannot be split -- the association references the ACL's ARN, and
    CloudFormation forbids an unconditioned resource referencing a conditioned one."""
    template = synth_template()
    acls = _resources_of_type(template, "AWS::WAFv2::WebACL")
    associations = _resources_of_type(template, "AWS::WAFv2::WebACLAssociation")
    assert len(acls) == 1 and len(associations) == 1
    for resource in (*acls.values(), *associations.values()):
        assert resource.get("Condition") == _CONDITION_NAME


def test_nothing_unconditioned_references_the_conditioned_web_acl():
    """A conditioned resource may not be referenced by an unconditioned one -- that is a
    deploy-time CloudFormation error, not a synth-time one, so assert it here."""
    template = synth_template()
    (acl_logical_id,) = _resources_of_type(template, "AWS::WAFv2::WebACL")
    for logical_id, resource in template["Resources"].items():
        if logical_id == acl_logical_id or resource.get("Condition") == _CONDITION_NAME:
            continue
        assert acl_logical_id not in str(resource), f"{logical_id} references the conditioned web ACL"
    assert acl_logical_id not in str(template.get("Outputs", {}))


# --- The throttle (the mitigation that survives the WAF going away) ----------------


def test_webhook_stage_carries_the_total_rate_throttle():
    """Without this the stage inherits the 10,000 rps account default; with the WAF off
    that is the only thing bounding a flood's invocation bill (ADR-0019 Consequences)."""
    stages = _resources_of_type(synth_template(), "AWS::ApiGateway::Stage")
    assert len(stages) == 1
    (stage,) = stages.values()
    settings = stage["Properties"]["MethodSettings"]
    throttles = [
        s
        for s in settings
        if s.get("ThrottlingRateLimit") == WEBHOOK_STAGE_THROTTLE_RATE_LIMIT
        and s.get("ThrottlingBurstLimit") == WEBHOOK_STAGE_THROTTLE_BURST_LIMIT
    ]
    assert throttles, f"no stage throttle found in {settings!r}"
    # Applied to every method on every resource, so a future route inherits it too.
    assert any(s.get("HttpMethod") == "*" and s.get("ResourcePath") == "/*" for s in throttles)


def test_throttle_values_stay_far_above_the_one_legitimate_webhook_per_weekday():
    """Guard rail on the numbers themselves: modest enough to bound a flood, but orders
    of magnitude above one delivery per weekday plus its retries."""
    assert 1 <= WEBHOOK_STAGE_THROTTLE_RATE_LIMIT <= 50
    assert WEBHOOK_STAGE_THROTTLE_BURST_LIMIT >= WEBHOOK_STAGE_THROTTLE_RATE_LIMIT


def test_throttle_is_independent_of_the_waf_parameter():
    """It must NOT be conditioned -- the whole point is that it stays when the WAF goes."""
    (stage,) = _resources_of_type(synth_template(), "AWS::ApiGateway::Stage").values()
    assert "Condition" not in stage


# --- The string-vs-bool context trap ----------------------------------------------


def test_context_flag_reads_cli_strings_the_way_an_operator_means_them():
    assert _context_flag("false") is False
    assert _context_flag("FALSE") is False
    assert _context_flag("True") is True
    assert _context_flag("true") is True
    assert _context_flag(True) is True
    assert _context_flag(False) is False
    # Unset context (the flag absent entirely) is OFF, not an error.
    assert _context_flag(None) is False


@pytest.mark.parametrize("value", ["", "   ", "0", "1", "yes", "no", "off", "on", "flase", "True!", 1, 0, [], {}])
def test_context_flag_refuses_anything_that_is_not_true_or_false(value):
    """Reviewer finding: this flag decides whether the production microVM role carries AWS
    delivery IAM, so a typo must stop the synth rather than be guessed at in either
    direction."""
    with pytest.raises(ValueError, match="is not a boolean"):
        _context_flag(value, name="deliveryDecoupled")


def test_the_refusal_names_the_flag_and_the_accepted_values():
    with pytest.raises(ValueError) as excinfo:
        _context_flag("flase", name="deliveryDecoupled")
    message = str(excinfo.value)
    assert "deliveryDecoupled='flase'" in message
    assert "`true` or `false`" in message
