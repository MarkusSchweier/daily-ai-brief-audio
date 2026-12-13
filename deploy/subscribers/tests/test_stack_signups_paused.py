"""Synth-level assertions on the `SignupsPaused` hibernation parameter (docs/adr/0019
D1/D3).

`deploy/lifecycle/brief.py` flips this with `update-stack --use-previous-template`, so
the parameter's name, type, allowed values and default must stay exactly as asserted
here -- and the env var must reach ONLY the subscribe Lambda, because confirm,
unsubscribe and feedback have to keep working while the brief is paused (AC-7).
"""

from __future__ import annotations

import json

import aws_cdk as cdk
from aws_cdk.assertions import Template

from brief_subscribers.stack import BriefSubscribersStack

_PARAMETER_NAME = "SignupsPaused"
_ENV_VAR = "SIGNUPS_PAUSED"


def _template() -> Template:
    app = cdk.App(context={})
    stack = BriefSubscribersStack(
        app,
        "TestBriefSubscribersStack",
        env=cdk.Environment(account="740353583786", region="us-east-1"),
    )
    return Template.from_stack(stack)


def test_parameter_exists_with_the_live_state_as_its_default():
    parameters = _template().to_json()["Parameters"]
    assert parameters[_PARAMETER_NAME]["Type"] == "String"
    assert parameters[_PARAMETER_NAME]["Default"] == "false"
    assert parameters[_PARAMETER_NAME]["AllowedValues"] == ["true", "false"]


def test_only_the_subscribe_function_gets_the_env_var():
    functions = _template().find_resources("AWS::Lambda::Function")
    carriers = {
        logical_id
        for logical_id, resource in functions.items()
        if _ENV_VAR in (resource["Properties"].get("Environment", {}).get("Variables", {}))
    }
    assert len(carriers) == 1, f"expected exactly one carrier, got {carriers}"
    assert next(iter(carriers)).startswith("SubscribeFunction")


def test_the_env_var_is_the_parameter_itself_not_a_hardcoded_value():
    functions = _template().find_resources("AWS::Lambda::Function")
    (properties,) = [
        resource["Properties"]
        for resource in functions.values()
        if _ENV_VAR in resource["Properties"].get("Environment", {}).get("Variables", {})
    ]
    assert properties["Environment"]["Variables"][_ENV_VAR] == {"Ref": _PARAMETER_NAME}


def test_confirm_unsubscribe_and_welcome_send_are_untouched_by_the_parameter():
    """Nothing but the subscribe function may depend on the parameter -- a pause must not
    be able to break an existing subscriber's unsubscribe link (AC-7)."""
    template = _template().to_json()
    for logical_id, resource in template["Resources"].items():
        if logical_id.startswith("SubscribeFunction"):
            continue
        assert _PARAMETER_NAME not in json.dumps(resource), f"{logical_id} references {_PARAMETER_NAME}"


def test_no_resource_is_conditioned_on_the_pause():
    """Unlike the WAF switch in `ManagedAgentSandboxStack`, this parameter deletes
    nothing: every row, Lambda, route and the site itself survive a pause."""
    template = _template().to_json()
    assert "Conditions" not in template or not template["Conditions"]
    assert all("Condition" not in resource for resource in template["Resources"].values())


# --- data durability (ADR-0019; reviewer item) ---------------------------------


def test_the_subscriber_table_has_deletion_protection_and_retain():
    """The subscriber rows are the only thing in this stack that cannot be regenerated,
    and they have to survive an open-ended hibernation. RETAIN covers CloudFormation;
    deletion protection also covers a direct `delete-table` or a console click."""
    table_resources = _template().find_resources("AWS::DynamoDB::Table")
    assert len(table_resources) == 1
    (table,) = table_resources.values()
    assert table["Properties"]["DeletionProtectionEnabled"] is True
    assert table["DeletionPolicy"] == "Retain"
    assert table["UpdateReplacePolicy"] == "Retain"


def test_enabling_deletion_protection_does_not_rename_or_replace_the_table():
    """A replacement would create a NEW empty table and orphan the real one. The table
    name is explicit and the key schema is unchanged, so CloudFormation updates in place."""
    (table,) = _template().find_resources("AWS::DynamoDB::Table").values()
    assert table["Properties"]["TableName"] == "brief-subscribers"
    assert table["Properties"]["KeySchema"] == [{"AttributeName": "email", "KeyType": "HASH"}]
