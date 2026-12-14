# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every refusal of EvaluateMetrics and CompileMetrics carries a plain-language ``message``; its code is unchanged.

A refusal with a code only (``unsupported_composition``) leaves the caller guessing what to change. Each place a
route refuses a call is exercised here, on both routes, and each answer says why. The message is the route's own
reason where it has one, else what the public code means (the registry's definition).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_common.refusal_registry import REGISTRY, refusal_meaning
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics, graph_source
from coa_metrics.api.evaluate_metrics import DEADLINE_EXHAUSTED, REVISION_MISMATCH

from .test_compile_metrics import _compile
from .test_evaluate_metrics_graph import SOCCER_FANS_INTO_JAZZ, _demo, declare_member
from .test_evaluate_metrics_graph import _call as _graph_call
from .test_evaluate_metrics_handler import CALL, _governed
from .test_evaluate_metrics_handler import _call as _evaluate
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

SQL_REFUSALS = {
    "shape: two metrics": ({**CALL, "metrics": ["revenue", "revenue"]}, "unsupported_composition"),
    "shape: undeclared member": ({**CALL, "bogus": 1}, "undeclared_field"),
    "validator: unknown metric": ({**CALL, "metrics": ["no_such_metric"]}, "unknown_metric"),
    "validator: unknown segment": ({**CALL, "segments": [{"segment": "nope"}]}, "unknown_metric"),
    "validator: undeclared entity": ({**CALL, "entity": "ghost"}, None),
    "filters: a count with no segment and no filter": ({"entity": "customer", "read": "count"}, None),
    "filters: a count filtered on a field the entity lacks": (
        {
            "entity": "customer",
            "read": "count",
            "filters": [{"dimension": "orders.amount", "operator": "gt", "values": [1]}],
        },
        None,
    ),
    "filters: an undeclared filter field": (
        {**CALL, "filters": [{"dimension": "orders.nope", "operator": "equals", "values": [1]}]},
        None,
    ),
    "revision: a stale pin": ({**CALL, "expectedMetricRevisions": {"revenue": 99}}, "revision_mismatch"),
    "engine seam: an unknown preset": ({**CALL, "segments": [{"segment": "real", "preset": "nope"}]}, None),
    "members: an unknown segment": (
        {"entity": "customer", "read": "members", "maxMembers": 5, "segments": [{"segment": "nope"}]},
        None,
    ),
    "members: an unknown preset": (
        {"entity": "customer", "read": "members", "maxMembers": 5, "segments": [{"segment": "real", "preset": "nope"}]},
        None,
    ),
}


def _assert_says_why(answer: dict[str, Any], code: str | None) -> None:
    assert answer["status"] == "refused", answer
    assert code is None or answer["code"] == code, answer
    assert isinstance(answer.get("message"), str) and len(answer["message"]) > 20, answer
    assert answer["message"] != answer["code"], answer


@pytest.mark.parametrize(("call", "code"), SQL_REFUSALS.values(), ids=SQL_REFUSALS.keys())
def test_every_sql_evaluate_refusal_says_why(call: dict[str, Any], code: str | None) -> None:
    _governed()
    response, answer, executor, _ = _evaluate(call)
    assert response["statusCode"] == 200 and executor.calls == []
    _assert_says_why(answer, code)


@pytest.mark.parametrize(("call", "code"), SQL_REFUSALS.values(), ids=SQL_REFUSALS.keys())
def test_every_sql_compile_refusal_says_why_with_the_evaluate_code(call: dict[str, Any], code: str | None) -> None:
    _governed()
    response, compiled, _ = _compile(call)
    _, evaluated, _, _ = _evaluate(call)
    assert response["statusCode"] == 200
    _assert_says_why(compiled, code)
    assert compiled["code"] == evaluated["code"]


def _entity_without_a_universe(*, with_universe: bool) -> None:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["customer_id"],
            "fields": [{"name": "customer_id", "datatype": "string"}, {"name": "tier", "datatype": "string"}],
        },
    )
    catalog.create_entity(
        "N1", {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}
    )
    if with_universe:
        catalog.create_segment(
            "N1", {"name": "everyone", "scope": {"dataset": "customers"}, "body": {"sql": {"predicate": "tier <> 'x'"}}}
        )


@pytest.mark.parametrize("route", ["evaluate", "compile"])
@pytest.mark.parametrize(
    "call", [{"entity": "customer", "read": "count"}, {"entity": "customer", "read": "members", "maxMembers": 3}]
)
def test_a_call_naming_no_segment_on_an_entity_with_no_universe_segment_says_what_to_add(
    route: str, call: dict[str, Any]
) -> None:
    _entity_without_a_universe(with_universe=False)
    answer = _evaluate(call)[1] if route == "evaluate" else _compile(call)[1]
    assert (answer["status"], answer["code"]) == ("refused", "unsupported_composition")
    assert "entity 'customer' declares no universe segment" in answer["message"], answer
    assert "parameterless segment over every member" in answer["message"], answer


def test_an_entity_with_a_universe_segment_is_not_told_to_add_one() -> None:
    _entity_without_a_universe(with_universe=True)
    answer = _evaluate({"entity": "customer", "read": "count"})[1]
    assert (answer["status"], answer["code"]) == ("refused", "unsupported_composition")
    assert "no universe segment" not in answer["message"] and answer["message"], answer


@pytest.mark.parametrize("refusal", [DEADLINE_EXHAUSTED, REVISION_MISMATCH], ids=["deadline", "revision"])
def test_the_fixed_refusals_carry_their_message(refusal: dict[str, Any]) -> None:
    assert len(refusal["message"]) > 20 and refusal["status"] == "refused" and refusal["answerExecutions"] == 0


@pytest.mark.parametrize("code", sorted(REGISTRY))
def test_every_registered_code_has_a_meaning_a_refusal_can_fall_back_on(code: str) -> None:
    answer = evaluate_metrics._public_codes({"status": "refused", "code": code, "answerExecutions": 0})
    assert answer["message"] == refusal_meaning(evaluate_metrics.public_code(code)) and answer["message"]


def test_a_route_reason_wins_over_the_fallback_and_an_unregistered_code_still_says_something() -> None:
    kept = evaluate_metrics._public_codes({"status": "refused", "code": "unsupported_composition", "message": "why"})
    assert kept["message"] == "why"
    odd = evaluate_metrics._public_codes({"status": "refused", "code": "never_registered"})
    assert odd["code"] == "internal_refusal" and odd["message"]


# -- graph route ------------------------------------------------------------------------------------------------------


def test_the_graph_engine_s_reason_reaches_the_wire() -> None:
    refused = {"status": "refused", "stage": "request_shape", "code": "unsupported_composition", "message": "reason"}
    assert graph_source.to_wire(refused)["message"] == "reason"
    assert "message" not in graph_source.to_wire({"status": "refused", "code": "x"})


@pytest.mark.parametrize(
    "call",
    [
        {**SOCCER_FANS_INTO_JAZZ, "segments": [{"segment": "nope"}]},
        {**SOCCER_FANS_INTO_JAZZ, "bogus": 1},
        {**SOCCER_FANS_INTO_JAZZ, "entity": "ghost"},
    ],
    ids=["unknown segment", "undeclared member", "undeclared entity"],
)
def test_a_graph_refusal_says_why(tmp_path: Path, call: dict[str, Any]) -> None:
    declare_member()
    _, answer, _ = _graph_call(call, _demo(tmp_path))
    _assert_says_why(answer, None)


def test_a_graph_compile_refusal_says_why(tmp_path: Path) -> None:
    declare_member()
    from coa_metrics.api import metric_api_handler

    demo = _demo(tmp_path)
    event = {
        "httpMethod": "POST",
        "resource": "/namespaces/{namespaceId}/evaluate-metrics/compile",
        "pathParameters": {"namespaceId": "N1"},
        "body": json.dumps({**SOCCER_FANS_INTO_JAZZ, "segments": [{"segment": "nope"}]}),
    }
    from .test_evaluate_metrics_handler import _Sources

    with (
        patch.dict("os.environ", {"COA_DEMO_GRAPH_CATALOG": str(demo), "COA_LOCAL_DEMO": "1"}, clear=False),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"G1": {"sourceId": "G1"}})),
    ):
        body = json.loads(metric_api_handler.handler(event, None)["body"])
    _assert_says_why(body, "unknown_metric")


def test_an_internal_code_never_carries_a_detail_message() -> None:
    answer = evaluate_metrics._public_codes(
        {"status": "refused", "code": "bad_definition", "message": "stored definition 'x' names table t"}
    )
    assert answer["code"] == "internal_refusal" and "table t" not in answer["message"] and answer["message"]


def test_a_members_statement_the_guard_denies_never_echoes_the_denied_text() -> None:
    from coa_metrics.api import sql_members

    refused = sql_members._bounded_statement(
        "SELECT 1 FROM secret_table", "k", 5, lambda sql: "denied: secret_table", complete=True
    )
    assert isinstance(refused, dict)
    denied = evaluate_metrics._public_codes(refused)  # the route's answer: the code's meaning, never the guard's text
    assert denied["code"] == "guard_denied" and "secret_table" not in denied["message"] and denied["message"]
