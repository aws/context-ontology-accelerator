# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The rules tools against what the Rules API does now.

Pinned here: a publish with no Active rule needs ``confirmEmpty: true``, which the tool sends only on the removal
the caller asked for, and COA's refusal of an unconfirmed one is reported as ``remove_all_rules``; an edit sends
the ``updatedAt`` it read, so a change made since is refused as ``rule_changed`` with nothing saved, while a name
clash stays an error; ListRules' flags about what is applied reach the result; and the tool docs and the
RulesAgent prompt say what COA does with publishes, edits, imports and deletes.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest
from coa_workflow_agents.agents import sub_agents
from coa_workflow_agents.clients.coa_api_client import CoaApiError
from coa_workflow_agents.tools.rules import build_rules_tools

from tests.unit.conftest import FakeRulesClient

pytestmark = pytest.mark.unit

_CONFIRM_EMPTY_422 = '{"detail": "every Active rule was left out; reworded text", "code": "confirm_empty_required"}'
_CONFIRM_EMPTY_TEXT_ONLY_422 = (
    '{"detail": "no rule is Active, so publishing would remove every rule; send confirmEmpty: true"}'
)


def _rule(rule_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "ruleId": rule_id,
        "name": f"{rule_id} name",
        "kind": "value",
        "source": "user_added",
        "status": "active",
        "classUri": "urn:c",
        "property": "amount",
        "description": "d",
        "spec": {"constraint_type": "range_min", "min": 0},
        "turtle": "@prefix : <x> .",
        "updatedAt": "t0",
        **extra,
    }


def _tool(client: FakeRulesClient, name: str):
    return next(t for t in build_rules_tools(client, "ns1") if t.tool_name == name)  # type: ignore[arg-type]


def _doc(name: str) -> str:
    return " ".join(inspect.getdoc(_tool(FakeRulesClient(), name)._tool_func).split())  # type: ignore[attr-defined]


# ── publish: confirmEmpty ──────────────────────────────────────────────


def test_the_removal_of_every_rule_asked_for_is_sent_as_confirm_empty():
    client = FakeRulesClient([_rule("r1", status="disabled")])
    tool = _tool(client, "publish_rules")
    code = tool()["confirmationCode"]
    out = tool(apply=True, confirmation_code=code, remove_all_rules=True)
    assert out["dryRun"] is False
    assert client.confirm_empty == [True]


def test_a_publish_of_defined_rules_never_confirms_an_empty_one():
    client = FakeRulesClient([_rule("r1")])
    tool = _tool(client, "publish_rules")
    tool(apply=True, confirmation_code=tool()["confirmationCode"], remove_all_rules=True)
    assert client.confirm_empty == [False]


def test_coa_refusing_an_unconfirmed_empty_publish_is_reported_as_remove_all_rules():
    client = FakeRulesClient([_rule("r1")])
    tool = _tool(client, "publish_rules")
    code = tool()["confirmationCode"]
    # The rules went inactive between the preview and the publish.
    client.fail["publish_rules"] = CoaApiError("POST", "/x", 422, _CONFIRM_EMPTY_422)
    out = tool(apply=True, confirmation_code=code)
    assert out["error"] == "remove_all_rules" and "Preview again" in out["errors"][0]


def test_the_refusal_is_matched_on_its_code_not_its_english_text():
    client = FakeRulesClient([_rule("r1")])
    tool = _tool(client, "publish_rules")
    code = tool()["confirmationCode"]
    # The same words without the code are not the refusal.
    client.fail["publish_rules"] = CoaApiError("POST", "/x", 422, _CONFIRM_EMPTY_TEXT_ONLY_422)
    with pytest.raises(CoaApiError):
        tool(apply=True, confirmation_code=code)


def test_the_refusal_carries_coa_s_reason():
    client = FakeRulesClient([_rule("r1")])
    tool = _tool(client, "publish_rules")
    code = tool()["confirmationCode"]
    client.fail["publish_rules"] = CoaApiError("POST", "/x", 422, _CONFIRM_EMPTY_422)
    out = tool(apply=True, confirmation_code=code)
    assert "every Active rule was left out" in out["errors"][0]


def test_another_422_from_a_publish_is_still_an_error():
    client = FakeRulesClient([_rule("r1")])
    tool = _tool(client, "publish_rules")
    code = tool()["confirmationCode"]
    client.fail["publish_rules"] = CoaApiError("POST", "/x", 422, '{"detail": "no registered ontology"}')
    with pytest.raises(CoaApiError, match="no registered ontology"):
        tool(apply=True, confirmation_code=code)


# ── update: expectedUpdatedAt ──────────────────────────────────────────


def test_an_edit_made_since_the_read_is_refused_as_rule_changed_and_nothing_is_saved():
    client = FakeRulesClient([_rule("r1")])
    real_get = client.get_rule

    def stale_read(namespace_id: str, rule_id: str) -> dict[str, Any]:
        read = real_get(namespace_id, rule_id)
        client.store[rule_id] = {**client.store[rule_id], "description": "theirs", "updatedAt": "t9"}
        return read

    client.get_rule = stale_read  # type: ignore[method-assign]
    out = _tool(client, "update_rule")(rule_id="r1", description="mine")
    assert out["error"] == "rule_changed" and out["ruleId"] == "r1"
    assert "nothing was saved" in out["errors"][0]
    assert client.store["r1"]["description"] == "theirs"
    sent = next(c[1][1] for c in client.calls if c[0] == "update_rule")
    assert sent["expectedUpdatedAt"] == "t0"


@pytest.mark.parametrize("name", ["approve_rule", "disable_rule"])
def test_a_status_change_on_a_rule_changed_since_the_read_is_refused(name):
    client = FakeRulesClient([_rule("r1", status="pending_review" if name == "approve_rule" else "active")])
    client.fail["update_rule"] = CoaApiError("PUT", "/x", 409, '{"detail": "changed", "code": "rule_changed"}')
    out = _tool(client, name)(rule_id="r1")
    assert out == {"updated": False, "error": "rule_changed", "errors": [out["errors"][0]], "ruleId": "r1"}


def test_a_name_clash_is_not_taken_for_a_changed_rule():
    client = FakeRulesClient([_rule("r1")])
    client.fail["update_rule"] = CoaApiError("PUT", "/x", 409, '{"detail": "a rule named x already exists"}')
    with pytest.raises(CoaApiError, match="already exists"):
        _tool(client, "update_rule")(rule_id="r1", name="x")


# ── list: what is applied now ──────────────────────────────────────────


def test_list_rules_says_when_applied_rules_came_from_elsewhere_or_the_ontology_was_removed():
    client = FakeRulesClient([_rule(f"r{i}") for i in range(5)])
    client.list_flags = {"publishedOutsideRules": True, "ontologyRemoved": True}
    out = _tool(client, "list_rules")()
    assert out["publishedOutsideRules"] is True and out["ontologyRemoved"] is True and out["count"] == 5


def test_list_rules_leaves_out_flags_that_are_false():
    client = FakeRulesClient([_rule("r1")])
    client.list_flags = {"publishedOutsideRules": False, "ontologyRemoved": False}
    out = _tool(client, "list_rules")()
    assert "publishedOutsideRules" not in out and "ontologyRemoved" not in out


# ── what the tools and the prompt tell the model ───────────────────────


def test_the_tool_docs_say_what_coa_does_now():
    assert "a rule on a class the namespace's ontology does not have" in _doc("publish_rules")
    assert "confirmEmpty: true" in _doc("publish_rules")
    update = _doc("update_rule")
    assert "no version check" not in update and "rule_changed" in update
    assert "merged over the stored spec" in update and "New spec (replaces it whole)" not in update
    assert "cannot compile is refused (422)" in _doc("create_rule")
    imported = _doc("import_rules")
    assert "in another format" in imported and "scanned PDF" in imported and "60,000 characters" in imported
    assert "a later ``infer_rules`` skips it" in _doc("delete_rule")
    listed = _doc("list_rules")
    assert "publishedOutsideRules" in listed and "ontologyRemoved" in listed


def test_the_rules_agent_prompt_says_what_coa_does_now():
    prompt = " ".join(inspect.getsource(sub_agents).replace("\\\n", " ").split())
    assert 'returns error "rule_changed", someone changed the rule after it was read and nothing was saved' in prompt
    assert "a spec you pass is merged over the stored one" in prompt
    assert "publishedOutsideRules" in prompt and "ontologyRemoved" in prompt
    assert "Deleting an inferred rule also keeps infer_rules from proposing it again" in prompt
    assert "targets a class the ontology does not have" in prompt
    assert "a scanned PDF" in prompt
