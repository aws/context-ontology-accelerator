# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The RulesAgent's tools (``rules.smithy``) and the traps they handle.

Pinned here: a created rule is Active but nothing is enforced until a publish; a publish replaces every
applied rule and has no preview in COA, so the tool lists the Active rules and applies only with the
preview's code (and, with no Active rule that has a definition, only on request); an update changes
only the fields given; infer, import and dry-run are jobs the tool waits for (dry-run statuses are
lower case); the upload URL never reaches a result.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from coa_workflow_agents.clients.coa_api_client import LIST_RULES_MAX_RESULTS, CoaApiError
from coa_workflow_agents.tools import _shared as shared_module
from coa_workflow_agents.tools import rules as rules_module
from coa_workflow_agents.tools.polling import PollTimeoutError
from coa_workflow_agents.tools.rules import build_rules_tools

from tests.unit.conftest import FakeRulesClient

pytestmark = pytest.mark.unit


_UUID = "4a7c45c7-a837-4d4d-85c9-e2edc4c52f03"


def _rule(rule_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "ruleId": rule_id,
        "name": f"{rule_id} name",
        "kind": "value",
        "source": "user_added",
        "status": "active",
        "classUri": "urn:c",
        "property": "amount",
        "description": f"{rule_id} desc",
        "spec": {"constraint_type": "range_min", "min": 0},
        "turtle": "@prefix : <x> .",
        "updatedAt": "t0",
        **extra,
    }


def _tool(client: FakeRulesClient, name: str):
    return next(t for t in build_rules_tools(client, "ns1") if t.tool_name == name)  # type: ignore[arg-type]


def _http(status: int, body: str = "{}") -> CoaApiError:
    return CoaApiError("POST", "/x", status, body)


def _names(client: FakeRulesClient) -> list[str]:
    return [c[0] for c in client.calls]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("coa_workflow_agents.tools.polling.time.sleep", lambda _s: None)


# ── reads ───────────────────────────────────────────────────────────────


def test_list_rules_follows_every_page_passes_the_filters_and_leaves_out_spec_and_turtle():
    client = FakeRulesClient([_rule("r1"), _rule("r2", status="disabled"), _rule("r3", kind="cross_field")])
    everything = _tool(client, "list_rules")()
    assert [r["ruleId"] for r in everything["rules"]] == ["r1", "r2", "r3"] and everything["count"] == 3
    assert all("spec" not in r and "turtle" not in r for r in everything["rules"])
    only = _tool(client, "list_rules")(status="disabled", kind="value")
    assert [r["ruleId"] for r in only["rules"]] == ["r2"]
    assert ("list_rules", ("value", "disabled", None)) in client.calls
    assert set(client.page_sizes) == {LIST_RULES_MAX_RESULTS}


def test_list_rules_cuts_a_long_description_and_the_list_at_the_cap(monkeypatch):
    monkeypatch.setattr(rules_module, "_LIST_MAX_ITEMS", 2)
    client = FakeRulesClient([_rule(f"r{i}", description="d" * 1000) for i in range(4)])
    out = _tool(client, "list_rules")()
    assert out["count"] == 2 and out["truncated"] is True
    assert len(out["rules"][0]["description"]) == 300


def test_list_rules_refuses_an_unknown_status_or_kind_without_calling_coa():
    client = FakeRulesClient()
    with pytest.raises(ValueError, match="status 'live' is not one of"):
        _tool(client, "list_rules")(status="live")
    with pytest.raises(ValueError, match="kind 'x' is not one of"):
        _tool(client, "list_rules")(kind="x")
    assert client.calls == []


def test_get_rule_returns_the_whole_rule_and_a_missing_id_raises_a_404():
    client = FakeRulesClient([_rule("r1")])
    assert _tool(client, "get_rule")(rule_id="r1")["rule"]["spec"] == {"constraint_type": "range_min", "min": 0}
    with pytest.raises(CoaApiError) as excinfo:
        _tool(client, "get_rule")(rule_id="ghost")
    assert excinfo.value.status_code == 404


def test_get_rule_turtle_of_an_unknown_id_raises_a_404():
    with pytest.raises(CoaApiError) as excinfo:
        _tool(FakeRulesClient(), "get_rule_turtle")(rule_id="ghost")
    assert excinfo.value.status_code == 404


def test_get_rule_and_get_rule_turtle_cut_a_turtle_over_the_limit(monkeypatch):
    monkeypatch.setattr(rules_module, "_TURTLE_MAX_CHARS", 10)
    client = FakeRulesClient([_rule("r1", turtle="x" * 50)])
    rule = _tool(client, "get_rule")(rule_id="r1")["rule"]
    assert rule["turtle"] == "x" * 10 and rule["turtleTruncated"] is True and rule["turtleCharacters"] == 50
    out = _tool(client, "get_rule_turtle")(rule_id="r1")
    assert out["turtle"] == "x" * 10 and out["turtleTruncated"] is True


@pytest.mark.parametrize("name", ["get_rule", "get_rule_turtle", "delete_rule", "approve_rule", "update_rule"])
def test_a_blank_rule_id_is_refused_without_calling_coa(name):
    client = FakeRulesClient()
    args: dict[str, Any] = {"rule_id": " "}
    if name == "update_rule":
        args["name"] = "x"
    with pytest.raises(ValueError, match="rule_id must be 1-128"):
        _tool(client, name)(**args)
    assert client.calls == []


# ── draft and create ────────────────────────────────────────────────────


def test_draft_rule_sends_the_sentence_and_target_and_stores_nothing():
    client = FakeRulesClient()
    out = _tool(client, "draft_rule")(description="An amount is never negative", class_uri="urn:c", property="amount")
    assert out["spec"] == {"constraint_type": "range_min"}
    assert client.calls == [
        ("draft_rule", {"description": "An amount is never negative", "classUri": "urn:c", "property": "amount"})
    ]


def test_draft_rule_refuses_a_blank_sentence():
    client = FakeRulesClient()
    with pytest.raises(ValueError, match="non-blank sentence"):
        _tool(client, "draft_rule")(description="  ")
    assert client.calls == []


def test_create_rule_sends_a_wire_body_with_a_fresh_token_and_says_nothing_is_enforced_yet():
    client = FakeRulesClient()
    tool = _tool(client, "create_rule")
    first = tool(
        name="amount floor", description="Never below zero", class_uri="urn:c", property="amount", spec={"a": 1}
    )
    tool(name="second", turtle="@prefix : <x> .")
    bodies = [c[1][0] for c in client.calls if c[0] == "create_rule"]
    assert bodies[0] == {
        "name": "amount floor",
        "kind": "value",
        "description": "Never below zero",
        "classUri": "urn:c",
        "property": "amount",
        "spec": {"a": 1},
    }
    assert bodies[1] == {"name": "second", "kind": "value", "description": "", "turtle": "@prefix : <x> ."}
    tokens = [c[1][1] for c in client.calls if c[0] == "create_rule"]
    assert tokens[0] and tokens[0] != tokens[1]
    assert "publish_rules" in first["note"]


@pytest.mark.parametrize(
    ("kind", "spec", "expected"),
    [
        (None, {"constraint_type": "temporal"}, "cross_field"),
        (None, {"constraint_type": "Cross_Field"}, "cross_field"),
        (None, {"constraint_type": "custom"}, "cross_field"),
        (None, {"constraint_type": "range_min"}, "value"),
        (None, None, "value"),
        ("cross_field", {"constraint_type": "range_min"}, "cross_field"),
        ("value", {"constraint_type": "temporal"}, "value"),
    ],
)
def test_create_rule_follows_the_spec_for_the_kind_unless_told(kind, spec, expected):
    client = FakeRulesClient()
    _tool(client, "create_rule")(name="r", kind=kind, spec=spec, class_uri="urn:c")
    assert next(c for c in client.calls if c[0] == "create_rule")[1][0]["kind"] == expected


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"name": " "}, "name must be 1-256"),
        ({"name": "n" * 257}, "name must be 1-256"),
        ({"name": "a\tb"}, "name: .*regular expression"),
        ({"name": "a\nb"}, "name: .*regular expression"),
        ({"name": "r", "spec": {"a": 1}, "turtle": "x"}, "not both"),
        ({"name": "r", "spec": {"constraint_type": "range_min"}}, "a spec needs class_uri"),
        ({"name": "r", "spec": {"constraint_type": "range_min"}, "class_uri": " "}, "a spec needs class_uri"),
        ({"name": "r", "kind": "sometimes"}, "kind 'sometimes' is not one of"),
    ],
)
def test_create_rule_refuses_bad_arguments_without_calling_coa(kwargs, match):
    client = FakeRulesClient()
    with pytest.raises(ValueError, match=match):
        _tool(client, "create_rule")(**kwargs)
    assert client.calls == []


def test_a_rule_name_may_be_as_long_as_coa_allows():
    client = FakeRulesClient([_rule("r1")])
    _tool(client, "create_rule")(name="n" * 256)
    _tool(client, "update_rule")(rule_id="r1", name="m" * 256)
    assert [c[0] for c in client.calls] == ["create_rule", "get_rule", "update_rule"]
    assert client.calls[0][1][0]["name"] == "n" * 256 and client.calls[2][1][1]["name"] == "m" * 256


@pytest.mark.parametrize(
    ("name", "match"),
    [
        (" ", "name must be 1-256"),
        ("x" * 257, "name must be 1-256"),
        ("a\tb", "name: .*regular expression"),
        ("a\nb", "name: .*regular expression"),
    ],
)
def test_update_rule_refuses_a_blank_over_long_or_tabbed_name_without_calling_coa(name, match):
    client = FakeRulesClient([_rule("r1")])
    with pytest.raises(ValueError, match=match):
        _tool(client, "update_rule")(rule_id="r1", name=name)
    assert client.calls == []


def test_create_and_update_cut_a_turtle_over_the_limit_in_what_they_return(monkeypatch):
    monkeypatch.setattr(rules_module, "_TURTLE_MAX_CHARS", 10)
    client = FakeRulesClient([_rule("r1", turtle="t" * 50), _rule("r2", turtle="d" * 50)])
    client.draft = {"turtle": "z" * 50, "spec": None}
    assert _tool(client, "draft_rule")(description="d")["turtleTruncated"] is True
    deleted = _tool(client, "delete_rule")(rule_id="r2")
    assert deleted["rule"]["turtle"] == "d" * 10 and deleted["rule"]["turtleTruncated"] is True
    created = _tool(client, "create_rule")(name="r", turtle="x" * 50)
    assert created["rule"]["turtle"] == "x" * 10 and created["rule"]["turtleTruncated"] is True
    updated = _tool(client, "update_rule")(rule_id="r1", turtle="y" * 50)
    assert updated["rule"]["turtle"] == "y" * 10 and updated["previous"]["turtle"] == "t" * 10
    assert updated["previous"]["turtleTruncated"] is True


def test_create_rule_raises_a_409_for_a_name_that_exists():
    client = FakeRulesClient()
    client.fail["create_rule"] = _http(409, '{"message": "exists"}')
    with pytest.raises(CoaApiError, match="exists"):
        _tool(client, "create_rule")(name="r")


# ── update, approve, disable, delete ────────────────────────────────────


def test_update_rule_sends_only_the_fields_given_and_returns_what_they_were():
    client = FakeRulesClient([_rule("r1")])
    out = _tool(client, "update_rule")(rule_id="r1", description="new text", class_uri="urn:d")
    assert client.calls[-1] == (
        "update_rule",
        ("r1", {"description": "new text", "classUri": "urn:d", "expectedUpdatedAt": "t0"}),
    )
    assert out["changedFields"] == ["classUri", "description"]
    assert out["previous"] == {"description": "r1 desc", "classUri": "urn:c"}
    assert "publish_rules" in out["note"]
    renamed = _tool(client, "update_rule")(rule_id="r1", description="new text", name="renamed")
    assert renamed["changedFields"] == ["name"]


def test_update_rule_with_nothing_to_change_or_an_unknown_id():
    client = FakeRulesClient([_rule("r1")])
    with pytest.raises(ValueError, match="nothing to change"):
        _tool(client, "update_rule")(rule_id="r1")
    assert client.calls == []
    with pytest.raises(CoaApiError) as excinfo:
        _tool(client, "update_rule")(rule_id="ghost", name="x")
    assert excinfo.value.status_code == 404
    assert "update_rule" not in _names(client)


@pytest.mark.parametrize(
    ("tool", "status", "start"),
    [("approve_rule", "active", "pending_review"), ("disable_rule", "disabled", "active")],
)
def test_approve_and_disable_send_only_the_status(tool, status, start):
    client = FakeRulesClient([_rule("r1", status=start)])
    out = _tool(client, tool)(rule_id="r1")
    assert client.calls[-1] == ("update_rule", ("r1", {"status": status, "expectedUpdatedAt": "t0"}))
    assert out["updated"] is True and out["previousStatus"] == start and out["rule"]["status"] == status
    assert "publish_rules" in out["note"]


@pytest.mark.parametrize(("tool", "status"), [("approve_rule", "active"), ("disable_rule", "disabled")])
def test_approve_and_disable_of_a_rule_already_there_send_nothing(tool, status):
    client = FakeRulesClient([_rule("r1", status=status)])
    out = _tool(client, tool)(rule_id="r1")
    assert out["updated"] is False and out["unchanged"] is True
    assert "update_rule" not in _names(client)


def test_approve_of_an_unknown_rule_is_refused_as_not_found_and_other_errors_raise():
    client = FakeRulesClient()
    assert _tool(client, "approve_rule")(rule_id="ghost") == {"updated": False, "notFound": True, "ruleId": "ghost"}
    assert _names(client) == ["get_rule"]
    client.store["r1"] = _rule("r1", status="pending_review")
    client.fail["get_rule"] = _http(503, "down")
    with pytest.raises(CoaApiError):
        _tool(client, "approve_rule")(rule_id="r1")


def test_delete_rule_reads_it_first_and_returns_it_and_an_active_one_stays_enforced():
    client = FakeRulesClient([_rule("r1"), _rule("r2", status="disabled")])
    out = _tool(client, "delete_rule")(rule_id="r1")
    assert out["deleted"] is True and out["rule"]["ruleId"] == "r1" and "publish_rules" in out["note"]
    assert _names(client)[-2:] == ["get_rule", "delete_rule"]
    disabled = _tool(client, "delete_rule")(rule_id="r2")
    assert "published before it was disabled" in disabled["note"]
    pending = FakeRulesClient([_rule("r3", status="pending_review")])
    assert "note" not in _tool(pending, "delete_rule")(rule_id="r3")


def test_delete_rule_of_a_rule_removed_after_the_read_reports_not_found():
    client = FakeRulesClient([_rule("r1")])
    client.fail["delete_rule"] = _http(404, '{"message": "Rule not found"}')
    assert _tool(client, "delete_rule")(rule_id="r1") == {"deleted": False, "notFound": True, "ruleId": "r1"}


def test_delete_rule_raises_any_other_error_from_the_delete():
    client = FakeRulesClient([_rule("r1")])
    client.fail["delete_rule"] = _http(503)
    with pytest.raises(CoaApiError):
        _tool(client, "delete_rule")(rule_id="r1")


def test_delete_rule_of_a_missing_id_reports_not_found_and_sends_no_delete():
    client = FakeRulesClient()
    assert _tool(client, "delete_rule")(rule_id="ghost") == {"deleted": False, "notFound": True, "ruleId": "ghost"}
    assert "delete_rule" not in _names(client)


# ── publish ─────────────────────────────────────────────────────────────


def _publishable() -> FakeRulesClient:
    return FakeRulesClient(
        [
            _rule("r1"),
            _rule("r2", kind="cross_field"),
            _rule("r3", status="disabled"),
            _rule("r4", status="pending_review"),
        ]
    )


def test_publish_rules_previews_the_active_rules_and_publishes_nothing():
    client = _publishable()
    out = _tool(client, "publish_rules")()
    assert out["dryRun"] is True and out["count"] == 2
    assert out["valueRules"] == 1 and out["crossFieldRules"] == 1
    assert [r["ruleId"] for r in out["activeRules"]] == ["r1", "r2"]
    assert out["confirmationCode"] and "warning" not in out
    assert "publish_rules" not in _names(client)
    assert ("list_rules", (None, "active", None)) in client.calls
    # A defined rule raises no warning, so the note is where a caller learns that older SHACL goes.
    assert "earlier ontology proposal accept" in out["note"]


def test_publish_rules_preview_names_the_active_rules_with_no_definition():
    client = FakeRulesClient([_rule("r1"), _rule("r2", spec=None, turtle=None, name="csv rule")])
    out = _tool(client, "publish_rules")()
    assert out["noDefinition"] == ["csv rule"]
    assert "noDefinition" not in _tool(FakeRulesClient([_rule("r1")]), "publish_rules")()


def test_publish_rules_preview_treats_a_blank_turtle_as_no_definition():
    client = FakeRulesClient([_rule("r1"), _rule("r2", spec=None, turtle="  \n", name="blank")])
    assert _tool(client, "publish_rules")()["noDefinition"] == ["blank"]


def test_publish_rules_with_only_empty_active_rules_publishes_nothing_unless_removal_is_asked_for():
    """COA skips a rule with no definition: publishing only such rules writes empty artifacts."""
    client = FakeRulesClient([_rule("r1", spec=None, turtle=None), _rule("r2", spec=None, turtle=None)])
    tool = _tool(client, "publish_rules")
    preview = tool()
    assert preview["count"] == 2 and len(preview["noDefinition"]) == 2
    assert "removes every rule currently applied" in preview["warning"]
    assert "no ontology, COA refuses the publish instead" in preview["warning"]
    refused = tool(apply=True, confirmation_code=preview["confirmationCode"])
    assert refused["error"] == "remove_all_rules" and "remove_all_rules=True" in refused["errors"][0]
    assert "publish_rules" not in _names(client)
    assert tool(apply=True, confirmation_code=preview["confirmationCode"], remove_all_rules=True)["dryRun"] is False


def test_publish_rules_applies_a_mix_of_defined_and_empty_rules_without_remove_all_rules():
    client = FakeRulesClient([_rule("r1"), _rule("r2", spec=None, turtle=None)])
    tool = _tool(client, "publish_rules")
    assert "warning" not in tool()
    out = tool(apply=True, confirmation_code=tool()["confirmationCode"])
    assert out["dryRun"] is False and _names(client).count("publish_rules") == 1


def test_publish_rules_with_no_active_rule_warns_that_every_applied_rule_goes():
    client = FakeRulesClient([_rule("r1", status="disabled")])
    out = _tool(client, "publish_rules")()
    assert out["count"] == 0 and "removes every rule currently applied" in out["warning"]


def test_publish_rules_applies_with_the_preview_code_and_a_fresh_token_each_time():
    client = _publishable()
    client.publish_response = {"constraintsPublished": 1, "rulesPublished": 1, "warnings": ["w"]}
    tool = _tool(client, "publish_rules")
    code = tool()["confirmationCode"]
    out = tool(apply=True, confirmation_code=code)
    assert out == {"dryRun": False, "constraintsPublished": 1, "rulesPublished": 1, "warnings": ["w"]}
    tool(apply=True, confirmation_code=code)
    tokens = [c[1] for c in client.calls if c[0] == "publish_rules"]
    assert len(tokens) == 2 and tokens[0] != tokens[1]


@pytest.mark.parametrize("code", [None, "", "000000000000"])
def test_publish_rules_refuses_a_missing_or_wrong_code_and_publishes_nothing(code):
    client = _publishable()
    out = _tool(client, "publish_rules")(apply=True, confirmation_code=code)
    assert out["error"] == "confirmation"
    assert "publish_rules" not in _names(client)


@pytest.mark.parametrize("change", ["edit", "kind", "add", "remove", "disable"])
def test_publish_rules_refuses_a_code_from_before_an_active_rule_changed(change):
    client = _publishable()
    tool = _tool(client, "publish_rules")
    code = tool()["confirmationCode"]
    if change == "edit":
        client.store["r1"]["updatedAt"] = "t9"
    elif change == "kind":
        client.store["r1"]["kind"] = "cross_field"
    elif change == "add":
        client.store["r9"] = _rule("r9")
    elif change == "remove":
        del client.store["r2"]
    else:
        client.store["r1"]["status"] = "disabled"
    assert tool(apply=True, confirmation_code=code)["error"] == "confirmation"
    assert "publish_rules" not in _names(client)
    assert tool(apply=True, confirmation_code=tool()["confirmationCode"])["dryRun"] is False


def test_each_edit_through_update_rule_invalidates_the_publish_code():
    client = _publishable()
    tools = {name: _tool(client, name) for name in ("publish_rules", "update_rule")}
    first = tools["publish_rules"]()["confirmationCode"]
    tools["update_rule"](rule_id="r1", description="one")
    second = tools["publish_rules"]()["confirmationCode"]
    tools["update_rule"](rule_id="r1", description="two")
    assert len({first, second, tools["publish_rules"]()["confirmationCode"]}) == 3
    assert tools["publish_rules"](apply=True, confirmation_code=second)["error"] == "confirmation"


def test_the_publish_code_binds_the_namespace_and_the_set_not_the_order():
    rows = [_rule("a"), _rule("b", kind="cross_field")]
    code = rules_module._publish_code("ns1", rows)
    assert rules_module._publish_code("ns1", list(reversed(rows))) == code
    assert rules_module._publish_code("ns2", rows) != code
    assert rules_module._publish_code("ns1", rows[:1]) != code


def test_publish_rules_with_none_active_needs_the_removal_to_be_asked_for():
    client = FakeRulesClient([_rule("r1", status="disabled")])
    tool = _tool(client, "publish_rules")
    code = tool()["confirmationCode"]
    refused = tool(apply=True, confirmation_code=code)
    assert refused["error"] == "remove_all_rules" and "remove_all_rules=True" in refused["errors"][0]
    assert "publish_rules" not in _names(client)
    assert tool(apply=True, confirmation_code=code, remove_all_rules=True)["dryRun"] is False


def test_publish_rules_reports_a_409_as_a_conflict_and_raises_other_errors():
    client = _publishable()
    tool = _tool(client, "publish_rules")
    code = tool()["confirmationCode"]
    client.fail["publish_rules"] = _http(409, '{"message": "changed"}')
    out = tool(apply=True, confirmation_code=code)
    assert out["error"] == "conflict" and "preview again" in out["errors"][0]
    client.fail["publish_rules"] = _http(422, '{"message": "cannot compile"}')
    with pytest.raises(CoaApiError, match="cannot compile"):
        tool(apply=True, confirmation_code=code)


def test_publish_rules_does_not_take_a_client_token_conflict_for_a_changed_rule_set():
    client = _publishable()
    tool = _tool(client, "publish_rules")
    code = tool()["confirmationCode"]
    client.fail["publish_rules"] = _http(409, '{"message": "clientToken is still in progress"}')
    with pytest.raises(CoaApiError, match="clientToken"):
        tool(apply=True, confirmation_code=code)


def test_publish_rules_warns_when_an_apply_enforces_nothing_although_a_rule_had_a_definition():
    client = _publishable()
    client.publish_response = {"constraintsPublished": 0, "rulesPublished": 0, "warnings": ["rule x was not published"]}
    tool = _tool(client, "publish_rules")
    out = tool(apply=True, confirmation_code=tool()["confirmationCode"])
    assert "enforces no rule" in out["warning"] and out["warnings"] == ["rule x was not published"]


@pytest.mark.parametrize("counts", [(1, 0), (0, 1)])
def test_publish_rules_does_not_warn_when_only_value_or_only_cross_field_rules_were_published(counts):
    client = _publishable()
    client.publish_response = {"constraintsPublished": counts[0], "rulesPublished": counts[1]}
    tool = _tool(client, "publish_rules")
    assert "warning" not in tool(apply=True, confirmation_code=tool()["confirmationCode"])


def test_publish_rules_does_not_warn_when_the_removal_of_every_rule_was_asked_for():
    client = FakeRulesClient([_rule("r1", status="disabled")])
    client.publish_response = {"constraintsPublished": 0, "rulesPublished": 0}
    tool = _tool(client, "publish_rules")
    out = tool(apply=True, confirmation_code=tool()["confirmationCode"], remove_all_rules=True)
    assert "warning" not in out


def test_publish_rules_treats_a_spec_with_no_constraint_type_as_no_definition():
    client = FakeRulesClient(
        [_rule("r1", spec={"min": 0}, turtle=None), _rule("r2", spec={"constraint_type": " "}, turtle=None)]
    )
    tool = _tool(client, "publish_rules")
    assert tool()["noDefinition"] == ["r1 name", "r2 name"]
    assert tool(apply=True, confirmation_code=tool()["confirmationCode"])["error"] == "remove_all_rules"


def test_publish_rules_cuts_a_long_warning_list_and_the_preview_names_at_most_the_cap(monkeypatch):
    monkeypatch.setattr(rules_module, "_PREVIEW_MAX_RULES", 1)
    client = _publishable()
    client.publish_response = {"constraintsPublished": 1, "rulesPublished": 0, "warnings": [str(i) for i in range(80)]}
    tool = _tool(client, "publish_rules")
    preview = tool()
    assert len(preview["activeRules"]) == 1 and preview["activeRulesTruncated"] is True and preview["count"] == 2
    out = tool(apply=True, confirmation_code=preview["confirmationCode"])
    assert len(out["warnings"]) == 50 and out["warningsCount"] == 80


def test_publish_rules_flags_a_cut_list_of_rules_with_no_definition(monkeypatch):
    monkeypatch.setattr(rules_module, "_PREVIEW_MAX_RULES", 2)
    client = FakeRulesClient([_rule("r0")] + [_rule(f"e{i}", spec=None, turtle=None) for i in range(1, 4)])
    preview = _tool(client, "publish_rules")()
    assert len(preview["noDefinition"]) == 2 and preview["noDefinitionTruncated"] is True
    few = FakeRulesClient(
        [_rule(f"d{i}") for i in range(3)] + [_rule(f"e{i}", spec=None, turtle=None) for i in range(2)]
    )
    assert "noDefinitionTruncated" not in _tool(few, "publish_rules")()


# ── infer, import, dry-run ──────────────────────────────────────────────


def test_infer_rules_starts_the_job_waits_and_returns_the_final_record():
    client = FakeRulesClient()
    client.jobs["infer"] = [
        {"status": "IN_PROGRESS"},
        {"status": "COMPLETED", "inferredCount": 3, "warnings": ["w"]},
    ]
    out = _tool(client, "infer_rules")()
    assert out["status"] == "COMPLETED" and out["inferredCount"] == 3
    assert _names(client).count("infer_rules") == 1


def test_each_job_start_sends_a_fresh_token(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeRulesClient()
    for _ in range(2):
        _tool(client, "infer_rules")()
        _tool(client, "import_rules")(content="a,b", file_name="r.csv")
        _tool(client, "dry_run_rules")()
    for name in ("infer_rules", "import_rules", "dry_run_rules"):
        tokens = [c[1][-1] for c in client.calls if c[0] == name]
        assert len(tokens) == 2 and tokens[0] != tokens[1], name


def test_infer_rules_returns_a_failed_job_instead_of_raising_and_tolerates_an_early_404():
    client = FakeRulesClient()
    client.jobs["infer"] = [
        CoaApiError("GET", "/x", 404, "{}"),
        {"status": "FAILED", "errors": ["no ontology"]},
    ]
    out = _tool(client, "infer_rules")()
    assert out["status"] == "FAILED" and out["errors"] == ["no ontology"]
    client.jobs["infer"] = [{"status": "FAILED", "error": "namespace has no published ontology to infer from"}]
    assert _tool(client, "infer_rules")()["error"].startswith("namespace has no published ontology")


@pytest.mark.usefixtures("instant_polls")
def test_infer_rules_that_never_finishes_times_out_and_a_start_with_no_job_id_raises(monkeypatch):
    # Each clock read moves on 10 s, so the 1 s minimum wait ends on the next poll instead of spinning.
    clock = {"t": 0.0}

    def tick() -> float:
        clock["t"] += 10.0
        return clock["t"]

    monkeypatch.setattr(shared_module.time, "monotonic", tick)
    client = FakeRulesClient()
    client.jobs["infer"] = [{"status": "IN_PROGRESS"}]
    with pytest.raises(PollTimeoutError):
        _tool(client, "infer_rules")(timeout_seconds=0)
    client.started = {"status": "IN_PROGRESS"}
    with pytest.raises(RuntimeError, match="no job id"):
        _tool(client, "infer_rules")()


def test_an_inference_already_running_is_a_refusal_not_a_retry():
    client = FakeRulesClient()
    client.fail["infer_rules"] = _http(409, '{"message": "running"}')
    out = _tool(client, "infer_rules")()
    assert out["error"] == "refused" and "already running" in out["errors"][0]
    assert _names(client).count("infer_rules") == 1


def test_an_inference_start_that_hits_a_client_token_conflict_raises():
    client = FakeRulesClient()
    client.fail["infer_rules"] = _http(409, '{"message": "clientToken is still in progress"}')
    with pytest.raises(CoaApiError, match="clientToken"):
        _tool(client, "infer_rules")()


def test_an_import_refused_by_coa_raises_because_only_inference_has_a_one_at_a_time_guard():
    client = FakeRulesClient()
    client.fail["import_rules"] = _http(409, '{"message": "x"}')
    with pytest.raises(CoaApiError):
        _tool(client, "import_rules")(content="a,b", file_name="r.csv")


def test_import_rules_uploads_a_file_by_extension_sends_the_key_and_never_returns_the_url(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "rules.csv").write_text("name,class\nr,c\n")
    client = FakeRulesClient()
    client.started = {"jobId": "j1", "status": "COMPLETED", "importedCount": 1}
    out = _tool(client, "import_rules")(file_path="rules.csv")
    assert ("get_rule_upload_url", "rules.csv") in client.calls
    assert client.uploaded == [(b"name,class\nr,c\n", "text/csv")]
    assert client.upload_urls == ["https://s3.example/put?X-Amz-Signature=abc"]
    body, token = next(c for c in client.calls if c[0] == "import_rules")[1]
    assert body == {"s3Key": "rules-import/ns1/u/rules.csv"} and token
    assert out["status"] == "COMPLETED" and "X-Amz-Signature" not in str(out)


@pytest.mark.parametrize(
    ("file_name", "content_type"),
    [("a.ttl", "text/turtle"), ("a.TURTLE", "text/turtle"), ("a.md", "text/markdown"), ("a.txt", "text/plain")],
)
def test_import_rules_uploads_inline_content_under_the_given_name(file_name, content_type):
    client = FakeRulesClient()
    _tool(client, "import_rules")(content="some rules", file_name=file_name)
    assert client.uploaded == [(b"some rules", content_type)]
    assert ("get_rule_upload_url", file_name) in client.calls


def test_import_rules_reads_a_pdf_from_a_file_as_bytes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "policy.pdf").write_bytes(b"%PDF-1.4\xff\xfe")
    client = FakeRulesClient()
    _tool(client, "import_rules")(file_path="policy.pdf")
    assert client.uploaded == [(b"%PDF-1.4\xff\xfe", "application/pdf")]


def test_import_rules_fills_a_missing_job_record_from_the_start_answer():
    """A parsed file completes inside the call and its job record is written best-effort."""
    client = FakeRulesClient()
    client.started = {"jobId": "j1", "status": "COMPLETED", "importedCount": 4, "warnings": ["w"]}
    client.jobs["import"] = [CoaApiError("GET", "/x", 404, "{}")]
    out = _tool(client, "import_rules")(content="a,b", file_name="r.csv")
    assert out["importedCount"] == 4 and out["warnings"] == ["w"]


def test_import_rules_waits_for_an_async_document_job_and_returns_its_counts():
    client = FakeRulesClient()
    client.started = {"jobId": "j1", "status": "IN_PROGRESS"}
    client.jobs["import"] = [
        {"status": "IN_PROGRESS"},
        {"status": "COMPLETED", "importedCount": 2, "skippedUnchanged": 1, "changed": 1},
    ]
    out = _tool(client, "import_rules")(content="Claims must be filed in 30 days.", file_name="policy.md")
    assert (out["importedCount"], out["skippedUnchanged"], out["changed"]) == (2, 1, 1)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({}, "exactly one of"),
        ({"file_path": "a.csv", "content": "x", "file_name": "a.csv"}, "exactly one of"),
        ({"content": "x"}, "needs file_name"),
        ({"content": "x", "file_name": "a.docx"}, "must end in one of"),
        ({"content": "x", "file_name": "a.pdf"}, "must end in one of"),
        ({"content": "  ", "file_name": "a.csv"}, "must not be empty"),
        ({"file_path": "a.docx"}, "must end in one of"),
        ({"file_path": "../a.csv"}, "escapes the working directory"),
        ({"file_path": ".secret.csv"}, "hidden"),
    ],
)
def test_import_rules_refuses_bad_input_before_any_call(kwargs, match, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".secret.csv").write_text("a")
    client = FakeRulesClient()
    with pytest.raises(ValueError, match=match):
        _tool(client, "import_rules")(**kwargs)
    assert client.calls == []


@pytest.mark.parametrize(("target", "match"), [(".secret.csv", "hidden"), ("notes.docx", "must end in one of")])
def test_import_rules_judges_the_file_a_link_points_to_not_the_link(target, match, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / target).write_text("a")
    (tmp_path / "ok.csv").symlink_to(tmp_path / target)
    client = FakeRulesClient()
    with pytest.raises(ValueError, match=match):
        _tool(client, "import_rules")(file_path="ok.csv")
    assert client.calls == []


def test_import_rules_refuses_a_file_that_changed_between_the_check_and_the_read(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.csv").write_text("name,class\nr,c\n")
    (tmp_path / "b.md").write_text("rules in prose")
    client = FakeRulesClient()
    real = rules_module.read_local_file
    monkeypatch.setattr(rules_module, "read_local_file", lambda _p, **kw: real("b.md", **kw))
    with pytest.raises(ValueError, match="changed while it was being read"):
        _tool(client, "import_rules")(file_path="a.csv")
    assert client.calls == [] and client.uploaded == []


def test_a_status_or_edit_answer_with_no_rule_raises_instead_of_reporting_a_change(monkeypatch):
    client = FakeRulesClient([_rule("r1", status="pending_review")])
    monkeypatch.setattr(client, "update_rule", lambda *_a, **_k: {"warnings": []})
    with pytest.raises(RuntimeError, match="returned no rule"):
        _tool(client, "approve_rule")(rule_id="r1")
    with pytest.raises(RuntimeError, match="returned no rule"):
        _tool(client, "update_rule")(rule_id="r1", name="x")


def test_import_rules_uploads_inline_content_under_the_base_name_only():
    client = FakeRulesClient()
    _tool(client, "import_rules")(content="a,b", file_name="sub/../r.csv")
    assert ("get_rule_upload_url", "r.csv") in client.calls


def test_import_rules_refuses_content_and_a_file_over_what_coa_reads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(rules_module, "_IMPORT_MAX_BYTES", 5)
    (tmp_path / "big.csv").write_text("123456789")
    client = FakeRulesClient()
    with pytest.raises(ValueError, match="at most 5 bytes"):
        _tool(client, "import_rules")(content="123456789", file_name="a.csv")
    with pytest.raises(ValueError, match="1 byte to 5 bytes"):
        _tool(client, "import_rules")(file_path="big.csv")
    assert client.calls == []


def test_import_rules_raises_without_echoing_a_url_when_the_upload_link_is_incomplete():
    client = FakeRulesClient()
    client.get_rule_upload_url = lambda ns, name: {"s3Key": "k", "note": "X-Amz-Signature=zzz"}  # type: ignore[method-assign]
    with pytest.raises(RuntimeError) as exc_info:
        _tool(client, "import_rules")(content="a", file_name="r.csv")
    assert "X-Amz-Signature" not in str(exc_info.value) and "import_rules" not in _names(client)


def test_dry_run_rules_sends_only_the_options_given_and_reads_lower_case_statuses():
    client = FakeRulesClient()
    client.jobs["dry_run"] = [
        {"status": "running"},
        {
            "status": "completed",
            "results": [{"ruleId": "r1", "status": "violations", "violationCount": 2, "sampleSize": 50}],
            "warnings": ["w"],
        },
    ]
    out = _tool(client, "dry_run_rules")(rule_id=_UUID, sample_limit=50)
    assert next(c for c in client.calls if c[0] == "dry_run_rules")[1][0] == {"ruleId": _UUID, "sampleLimit": 50}
    assert out["status"] == "completed" and out["results"][0]["violationCount"] == 2
    _tool(client, "dry_run_rules")()
    assert [c[1][0] for c in client.calls if c[0] == "dry_run_rules"][1] == {}


def test_dry_run_rules_returns_a_failed_job_and_cuts_a_long_result_list():
    client = FakeRulesClient()
    client.jobs["dry_run"] = [{"status": "failed", "error": "no ontology"}]
    assert _tool(client, "dry_run_rules")()["error"] == "no ontology"
    client.jobs["dry_run"] = [{"status": "completed", "results": [{"ruleId": str(i)} for i in range(130)]}]
    out = _tool(client, "dry_run_rules")()
    assert len(out["results"]) == 100 and out["resultsCount"] == 130


def test_dry_run_rules_refuses_a_rule_id_that_is_not_a_uuid_before_calling_coa():
    client = FakeRulesClient()
    with pytest.raises(ValueError, match="invalid dry_run_rules: ruleId"):
        _tool(client, "dry_run_rules")(rule_id="r1")
    assert client.calls == []


@pytest.mark.parametrize("limit", [0, 5001, -1])
def test_dry_run_rules_refuses_a_sample_limit_outside_the_range(limit):
    client = FakeRulesClient()
    with pytest.raises(ValueError, match="invalid dry_run_rules: sampleLimit"):
        _tool(client, "dry_run_rules")(sample_limit=limit)
    assert client.calls == []


def test_a_dry_run_started_but_not_yet_visible_reads_as_pending_until_it_shows():
    client = FakeRulesClient()
    client.jobs["dry_run"] = [CoaApiError("GET", "/x", 404, "{}"), {"status": "completed", "results": []}]
    assert _tool(client, "dry_run_rules")()["status"] == "completed"


@pytest.mark.parametrize("kind", ["infer", "import", "dry_run"])
def test_a_job_that_stays_missing_past_the_grace_raises_its_404(kind, monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(shared_module.time, "monotonic", lambda: clock["t"])
    client = FakeRulesClient()
    client.started = {"jobId": "j1", "status": "IN_PROGRESS"}

    def gone(ns, job_id):
        clock["t"] += 100.0
        raise CoaApiError("GET", "/x", 404, "{}")

    setattr(
        client,
        {"infer": "get_infer_rules_job", "import": "get_rule_import_job", "dry_run": "get_dry_run_rules_job"}[kind],
        gone,
    )
    args = {"content": "a,b", "file_name": "r.csv"} if kind == "import" else {}
    with pytest.raises(CoaApiError) as excinfo:
        _tool(client, {"infer": "infer_rules", "import": "import_rules", "dry_run": "dry_run_rules"}[kind])(**args)
    assert excinfo.value.status_code == 404


def test_job_records_cut_a_long_warning_list_on_every_path():
    long = [str(i) for i in range(80)]
    client = FakeRulesClient()
    client.jobs["infer"] = [{"status": "COMPLETED", "warnings": long, "errors": long}]
    client.jobs["import"] = [{"status": "COMPLETED", "warnings": long}]
    client.jobs["dry_run"] = [{"status": "completed", "warnings": long}]
    for name, args in (
        ("infer_rules", {}),
        ("get_infer_rules_job", {"job_id": "j"}),
        ("import_rules", {"content": "a,b", "file_name": "r.csv"}),
        ("get_rule_import_job", {"job_id": "j"}),
        ("dry_run_rules", {}),
        ("get_dry_run_rules_job", {"job_id": "j"}),
    ):
        out = _tool(client, name)(**args)
        assert len(out["warnings"]) == 50 and out["warningsCount"] == 80, name
        if name in ("infer_rules", "get_infer_rules_job"):
            assert len(out["errors"]) == 50 and out["errorsCount"] == 80, name


def test_a_get_rule_answer_with_no_rule_stops_an_update_and_a_delete_before_they_change_anything():
    client = FakeRulesClient()
    client.get_rule = lambda ns, rule_id: {}  # type: ignore[method-assign]
    for call in (
        lambda: _tool(client, "update_rule")(rule_id="r1", name="x"),
        lambda: _tool(client, "delete_rule")(rule_id="r1"),
        lambda: _tool(client, "approve_rule")(rule_id="r1"),
    ):
        with pytest.raises(RuntimeError, match="returned no rule"):
            call()
    assert not {"update_rule", "delete_rule"} & set(_names(client))


def test_get_job_tools_read_the_named_job_and_get_dry_run_cuts_results():
    client = FakeRulesClient()
    assert _tool(client, "get_infer_rules_job")(job_id="j9")["jobId"] == "j9"
    assert _tool(client, "get_rule_import_job")(job_id="j9")["jobId"] == "j9"
    assert ("get_infer_rules_job", "j9") in client.calls and ("get_rule_import_job", "j9") in client.calls
    client.jobs["dry_run"] = [{"status": "completed", "results": [{"ruleId": str(i)} for i in range(101)]}]
    assert _tool(client, "get_dry_run_rules_job")(job_id="j9")["resultsCount"] == 101


# ── gate ────────────────────────────────────────────────────────────────


def test_every_rules_tool_but_the_reads_is_gated():
    names = {t.tool_name for t in build_rules_tools(FakeRulesClient(), "ns1")}  # type: ignore[arg-type]
    assert names - rules_module.MUTATING_TOOL_NAMES == {
        "list_rules",
        "get_rule",
        "get_rule_turtle",
        "get_infer_rules_job",
        "get_rule_import_job",
        "get_dry_run_rules_job",
    }
    assert names >= rules_module.MUTATING_TOOL_NAMES


def test_the_cross_field_constraint_types_match_the_ones_coa_derives_a_kind_from():
    server = Path(__file__).parents[4] / "packages/ontology-engine/src/coa_ontology/rules.py"
    assigned = next(
        node.value
        for node in ast.parse(server.read_text()).body
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == "_RULE_CONSTRAINT_TYPES"
    )
    assert isinstance(assigned, ast.Call) and assigned.args, "COA's set is no longer a frozenset({...}) literal"
    assert frozenset(ast.literal_eval(assigned.args[0])) == rules_module._CROSS_FIELD_TYPES


@pytest.mark.parametrize(("given", "waited"), [(0, 1.0), (-5, 1.0), (10**400, 3600.0), (600, 600.0)])
@pytest.mark.parametrize("tool_name", ["infer_rules", "import_rules", "dry_run_rules"])
def test_a_rules_job_wait_is_clamped_like_the_other_job_tools(tool_name, given, waited, monkeypatch):
    seen: list[float] = []

    def fake_poll(_label, fetch, *, timeout_s, **_kw):
        seen.append(timeout_s)
        return fetch()

    monkeypatch.setattr(rules_module, "poll_to_terminal", fake_poll)
    kwargs = {"content": "a,b", "file_name": "r.csv"} if tool_name == "import_rules" else {}
    _tool(FakeRulesClient(), tool_name)(**kwargs, timeout_seconds=given)
    assert seen == [waited]


def test_a_job_record_cuts_each_warning_and_error_as_well_as_their_number():
    client = FakeRulesClient()
    client.jobs["import"] = [{"jobId": "j", "status": "COMPLETED", "warnings": ["w" * 900, 7], "errors": ["e" * 600]}]
    out = _tool(client, "get_rule_import_job")(job_id="j")
    assert out["warnings"] == ["w" * 500 + " [truncated]", 7] and out["errors"] == ["e" * 500 + " [truncated]"]


def test_a_failed_job_record_cuts_its_single_error_string_too():
    client = FakeRulesClient()
    client.jobs["import"] = [{"jobId": "j", "status": "FAILED", "error": "x" * 900, "errors": ["x" * 900]}]
    out = _tool(client, "get_rule_import_job")(job_id="j")
    assert out["error"] == "x" * 500 + " [truncated]" and out["errors"] == ["x" * 500 + " [truncated]"]


def test_a_job_record_keeps_a_message_of_exactly_the_limit_unmarked():
    client = FakeRulesClient()
    client.jobs["import"] = [{"jobId": "j", "status": "COMPLETED", "warnings": ["w" * 500]}]
    assert _tool(client, "get_rule_import_job")(job_id="j")["warnings"] == ["w" * 500]
