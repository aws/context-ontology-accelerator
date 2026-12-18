# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ``shacl_validate`` trace step names the rules it applied, on the row and graph paths.

The detail carries ``rulesApplied`` (each rule's name and whether it passed, was violated or
could not be checked) and each violation group carries the rule's name. A namespace
published before rule names were recorded keeps the counts-only detail.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from coa_common.shacl import CompositeValidator, RuntimeShaclValidator, S3ConstraintsTtlSource, parse_rule_shapes
from coa_common.shacl.rule_identity import RuleRef, annotate_rule_shapes
from coa_common.shacl.runtime_validator import ConformanceWarning, ValidationOutcome
from coa_serve.orchestrator import Orchestrator
from coa_serve.trace import TraceCollector
from rdflib import Graph

from tests.unit.test_shacl_tier3_graph import (
    CONSTRAINTS_TTL,
    ROWS,
    RULES_TTL,
    FakeGraphClient,
    _orchestrator_with_graph,
    _shacl_steps,
)

pytestmark = pytest.mark.unit

# Marked per rule, as the publisher writes them: the value rule's property shapes, then the cross-node rule.
_TUITION_RULE = RuleRef("r1", "A tuition request must be permitted by its trust")
_ELIGIBILITY_RULE = RuleRef("r2", "A conditional request must meet the eligibility tests")


def _marked(ttl: str, rule: RuleRef) -> str:
    g = Graph().parse(data=ttl, format="turtle")
    annotate_rule_shapes(g, rule.rule_id, rule.name)
    return g.serialize(format="turtle")


def _validator(*, marked: bool) -> CompositeValidator:
    constraints = _marked(CONSTRAINTS_TTL, _ELIGIBILITY_RULE) if marked else CONSTRAINTS_TTL
    rules = _marked(RULES_TTL, _TUITION_RULE) if marked else RULES_TTL
    return CompositeValidator(
        [
            RuntimeShaclValidator(
                S3ConstraintsTtlSource(lambda _n, _v: constraints), object(), name="shacl_constraints"
            ),
            RuntimeShaclValidator(
                S3ConstraintsTtlSource(lambda _n, _v: rules, parser=parse_rule_shapes),
                object(),
                name="shacl_rules",
                advanced=True,
            ),
        ]
    )


def _graph_step(*, marked: bool) -> dict:
    orch = _orchestrator_with_graph(FakeGraphClient(ROWS), _validator(marked=marked))
    trace = TraceCollector()
    asyncio.run(orch._run_tier3_shacl_validation(namespace="ns", ontology_version="v1", trace=trace, explain=False))
    (step,) = _shacl_steps(trace)
    return step


def test_graph_path_names_each_rule_and_marks_the_violated_ones():
    detail = _graph_step(marked=True)["detail"]
    assert detail["rulesApplied"] == [
        {"name": _ELIGIBILITY_RULE.name, "result": "violated"},
        {"name": _TUITION_RULE.name, "result": "violated"},
    ]
    assert detail["rulesAppliedCount"] == 2
    assert {g["rule"] for g in detail["violationsByGroup"]} == {_ELIGIBILITY_RULE.name, _TUITION_RULE.name}


def test_graph_path_warnings_carry_the_rule_name():
    warnings = _graph_step(marked=True)["conformanceWarnings"]
    assert warnings and all(w["rule"] in {_ELIGIBILITY_RULE.name, _TUITION_RULE.name} for w in warnings)


def test_graph_path_without_published_names_keeps_the_counts_only_detail():
    step = _graph_step(marked=False)
    assert "rulesApplied" not in step["detail"] and "rulesAppliedCount" not in step["detail"]
    assert all("rule" not in g for g in step["detail"]["violationsByGroup"])
    assert all("rule" not in w for w in step["conformanceWarnings"])


async def test_row_path_lists_a_rule_that_passed_and_one_that_could_not_be_checked():
    refs = [RuleRef("a", "Amount is positive"), RuleRef("b", "Status is allowed"), RuleRef("c", "Region is set")]
    val = MagicMock()
    val.validate.return_value = ValidationOutcome(
        skipped=False,
        warnings=[ConformanceWarning(1, "ind:amount", "neg", rule=refs[0].name, rule_id=refs[0].rule_id)],
        rules_evaluated=refs[:2],
        rules_not_evaluated=refs[2:],
    )
    orch = Orchestrator(
        metric_resolver=MagicMock(),
        knowledge_retriever=MagicMock(),
        structured_query_tier=MagicMock(),
        shacl_validator=val,
    )
    trace = TraceCollector()
    await orch._run_shacl_validation(
        rows=[{"amount": 1}, {"amount": -5}], columns=["amount"], namespace="ns", ontology_version=None, trace=trace
    )
    (step,) = [s for s in trace.steps_serializable if s["step"] == "shacl_validate"]
    assert step["detail"]["rulesApplied"] == [
        {"name": "Amount is positive", "result": "violated"},
        {"name": "Region is set", "result": "not_checked"},
        {"name": "Status is allowed", "result": "passed"},
    ]
    assert step["detail"]["violationsByGroup"][0]["rule"] == "Amount is positive"
    assert step["conformanceWarnings"][0]["rule"] == "Amount is positive"
