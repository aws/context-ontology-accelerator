# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Pin what keeps a delete's preview and its apply apart, as the skill describes it.

- The ``confirmationCode`` is a hash of what the preview shows (for an ontology, the ontology as listed and the
  proposals that go with it; for metrics, the selection and the selected names), so it refuses an apply only
  when that changed since the preview. It is not tied to the caller, the run or a time limit.
- "Preview, then apply in a later request" is an instruction in the sub-agent's prompt, not a code check.
- The ``confirm_mutations`` gate decides on the tool name only, never on its arguments, so a preview and
  an apply on another target get the same decision.

The code is pinned to a golden value for a fixed preview, so a code that gains any other input (a nonce, the
time, the run or the caller) fails here and the skill is updated with it.
"""

from __future__ import annotations

import time
from typing import Any

import pytest
from coa_workflow_agents.agents import sub_agents
from coa_workflow_agents.agents.supervisor import ALL_MUTATING_TOOL_NAMES
from coa_workflow_agents.intervention import MutatingToolGate
from coa_workflow_agents.run_context import RunContext, reset_run, set_run
from coa_workflow_agents.tools import admin, grants, metrics
from coa_workflow_agents.tools.ontology import build_ontology_tools
from coa_workflow_agents.tools.rules import build_rules_tools
from strands.interventions.actions import Deny, Proceed

from tests.unit.conftest import FakeOntologyClient, FakeRulesClient

pytestmark = pytest.mark.unit

NS = "abcdef01-2345-4678-89ab-cdef01234567"
GOLDEN_CODE = "03979f8a75a3"
GOLDEN_PUBLISH_CODE = "45972fa5f498"


def _preview() -> str:
    client = FakeOntologyClient()
    client.listings = [[{"ontologyId": "ont-1", "uri": "ont-1", "ontologyType": "induced", "classCount": 4}]]
    client.proposals = [
        {"proposal_id": "p-2", "status": "accepted", "ontology_id": "ont-1"},
        {"proposal_id": "p-1", "status": "pending", "metadata": {"grounding_ontologies_used": ["ont-1"]}},
    ]
    delete = next(t for t in build_ontology_tools(client, NS) if t.tool_name == "delete_ontology")
    return delete(ontology_id="ont-1")["confirmationCode"]


def test_the_delete_ontology_code_depends_only_on_the_previewed_state():
    assert _preview() == GOLDEN_CODE
    token = set_run(RunContext(deadline=time.monotonic() + 60.0, progress=lambda _m: None))
    try:
        assert _preview() == GOLDEN_CODE  # the same inside a run
    finally:
        reset_run(token)


def test_the_ontology_prompt_says_apply_only_in_a_later_request_and_never_in_the_same_one():
    flat = " ".join(sub_agents.ONTOLOGY_SYSTEM_PROMPT.split())
    assert "apply=True only in a LATER request" in flat
    assert "never preview and apply in the same request" in flat


def test_the_delete_metrics_code_depends_only_on_the_selection_and_the_selected_names():
    by_names = {"names": True, "all": False, "filter": [None, None, None]}
    by_prefix = {"names": False, "all": False, "filter": [None, None, "a"]}
    # sha256 of the canonical JSON of the documented inputs, first 12 hex digits.
    assert metrics._confirmation_code(NS, by_names, ["a", "b"]) == "2b1e9e36d4b4"
    assert metrics._confirmation_code(NS, by_names, ["b", "a"]) == "2b1e9e36d4b4"  # order does not matter
    # A different way of selecting the same names, or a different set of names, is a different code.
    assert metrics._confirmation_code(NS, by_prefix, ["a", "b"]) == "c32c9c5defaa"
    assert metrics._confirmation_code(NS, by_names, ["a", "b", "c"]) != metrics._confirmation_code(
        NS, by_names, ["a", "b"]
    )


def test_the_metrics_prompt_says_apply_only_in_a_later_request():
    flat = " ".join(sub_agents.METRICS_SYSTEM_PROMPT.split())
    assert "apply=True only in a LATER request" in flat
    assert "SAME selection arguments as the dry run" in flat


class _FakeToolCallEvent:
    """Stands in for ``BeforeToolCallEvent``: the gate reads only ``tool_use``."""

    def __init__(self, tool_name: str, tool_input: dict[str, Any]) -> None:
        self.tool_use = {"name": tool_name, "toolUseId": "fake-id", "input": tool_input}


def _publish_preview(updated_at: str = "t0", extra: bool = False) -> str:
    active = [{"ruleId": "r1", "kind": "value", "status": "active", "updatedAt": updated_at, "turtle": "x"}]
    if extra:
        active.append({"ruleId": "r2", "kind": "cross_field", "status": "active", "updatedAt": "t0", "turtle": "y"})
    publish = next(t for t in build_rules_tools(FakeRulesClient(active), NS) if t.tool_name == "publish_rules")
    return publish()["confirmationCode"]


def test_the_publish_rules_code_depends_only_on_the_active_rules_as_last_edited():
    assert _publish_preview() == GOLDEN_PUBLISH_CODE
    assert _publish_preview(updated_at="t1") != GOLDEN_PUBLISH_CODE
    assert _publish_preview(extra=True) != GOLDEN_PUBLISH_CODE


def test_the_rules_prompt_says_apply_only_in_a_later_request():
    flat = " ".join(sub_agents.RULES_SYSTEM_PROMPT.split())
    assert "Call it with apply=True only in a LATER request in which the caller confirms and passes that code" in flat


@pytest.mark.parametrize(
    ("confirmed", "expected"),
    [(frozenset({"delete_ontology"}), Proceed), (frozenset({"approve_source"}), Deny)],
)
def test_the_gate_ignores_arguments(confirmed, expected):
    gate = MutatingToolGate(mutating_tool_names=ALL_MUTATING_TOOL_NAMES, confirmed_tools=confirmed)
    preview = _FakeToolCallEvent("delete_ontology", {"ontology_id": "ont-1", "apply": False})
    apply_other = _FakeToolCallEvent(
        "delete_ontology", {"ontology_id": "ont-2", "apply": True, "confirmation_code": "abc123def456"}
    )
    assert isinstance(gate.before_tool_call(preview), expected)  # type: ignore[arg-type]
    assert isinstance(gate.before_tool_call(apply_other), expected)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("code", "same", "changed", "golden"),
    [
        pytest.param(
            admin._confirmation_code,
            (NS, "sales", "ACTIVE", {"sources": 2, "ontologies": 1}),
            (NS, "sales", "ACTIVE", {"sources": 3, "ontologies": 1}),
            "f43063fe67f5",
            id="delete_namespace",
        ),
        pytest.param(
            grants._code,
            ("grant", NS, {"principal": "a@example.com", "roleId": "data-analyst"}),
            ("grant", NS, {"principal": "a@example.com", "roleId": "namespace-owner"}),
            "224a641d929e",
            id="grants",
        ),
    ],
)
def test_the_admin_codes_depend_only_on_the_previewed_target(code, same, changed, golden):
    assert code(*same) == golden
    token = set_run(RunContext(deadline=time.monotonic() + 60.0, progress=lambda _m: None))
    try:
        assert code(*same) == golden  # the same inside a run
    finally:
        reset_run(token)
    assert code(*same) != code(*changed)
