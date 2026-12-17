# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""CompileMetrics: the statement an EvaluateMetrics call runs, returned and never executed.

The contract is parity: for a call EvaluateMetrics answers, CompileMetrics returns byte for byte the statement
EvaluateMetrics submitted (SQL on a SQL source, SPARQL on a graph source); for a call EvaluateMetrics refuses before
execution, CompileMetrics refuses with the same code. Either way nothing reaches an executor.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.sources import Source
from coa_control_plane_server.models.compile_metrics_response_content import CompileMetricsResponseContent
from coa_metrics import metric_grant
from coa_metrics.api import evaluate_metrics, metric_api_handler
from coa_serve.tier1 import metric_evaluate
from coa_serve.tier1.metric_types import RefusalReason
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError

from .interchange_fixtures import dispatch
from .registered_graph_source import CONSOLE_AUTHORIZER, SOURCE_ID, _documents, _row, _send
from .test_evaluate_metrics_graph import TV_PARAMS, _tv_manifest
from .test_evaluate_metrics_graph import _call as _evaluate_graph
from .test_evaluate_metrics_handler import (
    CALL,
    CELLS,
    PG_ITEM,
    SUM_REVENUE_SQL,
    _Executor,
    _governed,
    _Sources,
)
from .test_evaluate_metrics_handler import _call as _evaluate_sql
from .test_evaluate_metrics_sql_members_filters import DMA, YOUTUBE
from .test_evaluate_metrics_sql_members_filters import _catalog as affinity_catalog
from .test_evaluate_metrics_sql_members_filters import _handle as evaluate_affinity
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_graph_source_usable import LAMBDA
from .test_graph_source_usable import REQUEST as GRAPH_REQUEST

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

ROUTE = "/namespaces/{namespaceId}/evaluate-metrics/compile"
EVALUATE_ROUTE = "/namespaces/{namespaceId}/evaluate-metrics"


def _event(body: object) -> dict[str, Any]:
    text = body if isinstance(body, str) else json.dumps(body)
    return {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": text}


def _compile(
    body: object, sources: _Sources | None = None, *, route: bool = False, env: dict[str, str] | None = None
) -> tuple[dict[str, Any], dict[str, Any], _Executor]:
    executor = _Executor([CELLS])
    sources = sources or _Sources({"S1": PG_ITEM})
    with (
        patch.dict("os.environ", env or {}, clear=False),
        patch.object(evaluate_metrics, "_sources_registry", return_value=sources),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        handle = metric_api_handler.handler if route else evaluate_metrics.compile_handler
        response = handle(_event(body), None)
    return response, json.loads(response["body"]), executor


# ── SQL route ────────────────────────────────────────────────────────────


def test_compile_metrics_sql_call_returns_the_statement_without_executing() -> None:
    _governed()
    response, body, executor = _compile(CALL)
    assert response["statusCode"] == 200
    assert body == {
        "status": "ok",
        "language": "SQL",
        "dialect": "POSTGRESQL",
        "dataSourceId": "S1",
        "query": SUM_REVENUE_SQL,
    }
    CompileMetricsResponseContent.model_validate(body)
    assert executor.calls == []


def test_compile_metrics_sql_statement_is_the_one_evaluate_metrics_executes() -> None:
    _governed()
    _, compiled, _ = _compile(CALL)
    _, answered, executor, _ = _evaluate_sql(CALL)
    [(executed, _, _)] = executor.calls
    assert compiled["query"] == answered["query"] == executed


@pytest.mark.parametrize(
    "call",
    [
        {"entity": "customer", "segments": [{"segment": "real"}], "read": "count"},
        {"entity": "customer", "segments": [{"segment": "real"}], "read": "members", "maxMembers": 10},
    ],
    ids=["count", "members"],
)
def test_compile_metrics_sql_count_and_members_reads_match_evaluate(call: dict[str, Any]) -> None:
    _governed()
    _, compiled, executor = _compile(call)
    assert executor.calls == []
    assert compiled["status"] == "ok" and compiled["language"] == "SQL"
    _, _, evaluated, _ = _evaluate_sql(call, rows=[{"customer_id": "c1"}] if call["read"] == "members" else None)
    assert [sql for sql, _, _ in evaluated.calls] == [compiled["query"]]


@pytest.mark.parametrize(
    ("call", "code"),
    [
        ({**CALL, "bogus": 1}, "undeclared_field"),
        ({**CALL, "metrics": ["no_such_metric"]}, None),
        ({**CALL, "segments": [{"segment": "nope"}]}, None),
    ],
)
def test_compile_metrics_refuses_with_the_evaluate_metrics_code(call: dict[str, Any], code: str | None) -> None:
    _governed()
    response, compiled, executor = _compile(call)
    _, answered, _, _ = _evaluate_sql(call)
    assert response["statusCode"] == 200 and compiled["status"] == "refused"
    assert compiled["code"] == answered["code"] and (code is None or compiled["code"] == code)
    assert "query" not in compiled and "answerExecutions" not in compiled
    CompileMetricsResponseContent.model_validate(compiled)
    assert executor.calls == []


def test_compile_metrics_a_metric_outside_the_grant_is_refused_as_unknown() -> None:
    _governed()

    def restricted(event: dict[str, Any], namespace: str, surface: str) -> metric_grant.MetricGrant:
        assert surface == "CompileMetrics"
        return metric_grant.MetricGrant(surface=surface, namespace=namespace, allowed=frozenset(), strict=True)

    with patch.object(metric_grant, "for_caller", restricted):
        _, denied, executor = _compile(CALL)
    _, missing, _ = _compile({**CALL, "metrics": ["no_such_metric"]})
    assert denied["status"] == "refused" and denied["code"] == missing["code"]
    assert "query" not in denied and executor.calls == []


def test_compile_metrics_without_a_caller_identity_is_403() -> None:
    _governed()

    def no_identity(event: dict[str, Any], namespace: str, surface: str) -> metric_grant.MetricGrant:
        from coa_common.response import api_response

        raise metric_grant.GrantRefusedError("no_identity", api_response(403, {"message": "Access denied"}))

    with patch.object(metric_grant, "for_caller", no_identity):
        response, _, executor = _compile(CALL)
    assert response["statusCode"] == 403 and executor.calls == []


@pytest.mark.parametrize("body", ["{not json", {"metrics": ["revenue"]}])
def test_compile_metrics_a_body_outside_the_smithy_model_is_400(body: object) -> None:
    _governed()
    response, _, executor = _compile(body)
    assert response["statusCode"] == 400 and executor.calls == []


def test_compile_metrics_timeout_ms_is_undeclared_since_nothing_runs() -> None:
    _governed()
    _, compiled, executor = _compile({**CALL, "timeoutMs": 5000})
    assert (compiled["status"], compiled["code"]) == ("refused", "undeclared_field") and executor.calls == []


def test_compile_metrics_unknown_namespace_is_404() -> None:
    _governed()
    event = {**_event(CALL), "pathParameters": {"namespaceId": "N2"}}
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})):
        response = evaluate_metrics.compile_handler(event, None)
    assert response["statusCode"] == 404


def test_compile_metrics_is_routed_before_evaluate_metrics() -> None:
    _governed()
    response, body, executor = _compile(CALL, route=True)
    assert (response["statusCode"], body["status"], body["language"]) == (200, "ok", "SQL")
    assert "answerExecutions" not in body and executor.calls == []


# ── Graph route ──────────────────────────────────────────────────────────


def _sent_sparql() -> tuple[list[str], Any]:
    """Record every SPARQL the demo graph runtime hands to its executor (the child that runs it on the dataset).

    The engine boundary, as the SQL tests read the statement at ``executor.calls``: a rewrite after the statement
    is reported would change what is sent, not what is reported.
    """
    from contextlib import ExitStack

    from coa_metric_graph import measure_members, measure_runtime

    sent: list[str] = []

    def recording(real: Any) -> Any:
        def call(compiled: Any, operation: Any) -> Any:
            sent.append(compiled.query)
            return real(compiled, operation)

        return call

    stack = ExitStack()
    for module, name in (
        (measure_runtime, "deadline_rows"),
        (measure_runtime, "deadline_measure_rows"),
        (measure_members, "deadline_rows"),
    ):
        stack.enter_context(patch.object(module, name, recording(getattr(module, name))))
    return sent, stack


@pytest.mark.parametrize("item", TV_PARAMS)
def test_compile_metrics_graph_call_returns_the_sparql_evaluate_metrics_runs(
    tmp_path: Path, item: dict[str, Any]
) -> None:
    manifest = _tv_manifest(tmp_path)
    sent, boundary = _sent_sparql()
    with boundary:
        _, answered, _ = _evaluate_graph(item["call"], manifest)
    env = {"COA_DEMO_GRAPH_CATALOG": str(manifest), "COA_LOCAL_DEMO": "1"}
    _, compiled, executor = _compile(
        item["call"], _Sources({"G1": {"sourceId": "G1", "sourceSubType": "RDF_SPARQL"}}), env=env
    )
    CompileMetricsResponseContent.model_validate(compiled)
    assert answered["answerExecutions"] == 1 and len(sent) == 1  # exactly the one answer execution
    assert compiled == {"status": "ok", "language": "SPARQL", "query": sent[0]}
    assert executor.calls == []


# ── Firewall and the tier1 seam ──────────────────────────────────────────


class _DenyingFirewall:
    def validate(self, sql: str, dialect: str = "trino") -> None:
        raise UnsafeSQLError("denied for the test")


def test_compile_metrics_a_statement_the_firewall_denies_is_refused_as_evaluate_refuses_it() -> None:
    _governed()
    with patch.object(evaluate_metrics, "_firewall", return_value=_DenyingFirewall()):
        executor = _Executor([CELLS])
        with (
            patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
            patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        ):
            compiled = json.loads(evaluate_metrics.compile_handler(_event(CALL), None)["body"])
            evaluated = json.loads(evaluate_metrics.handler({**_event(CALL), "resource": EVALUATE_ROUTE}, None)["body"])
    assert compiled["status"] == evaluated["status"] == "refused"
    assert compiled["code"] == evaluated["code"] and "query" not in compiled
    assert executor.calls == []


def test_tier1_compile_metrics_runs_the_guard_and_returns_the_guarded_statement() -> None:
    _governed()
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})):
        governed = evaluate_metrics.run_sync(evaluate_metrics._namespace_catalog("N1"))
    governed.register_source("N1", Source("S1", "sql", "POSTGRESQL"))  # as _answering_source registers it
    catalog = evaluate_metrics._projected(governed, "N1")
    seen: list[str] = []
    allowed = metric_evaluate.compile_metrics(CALL, catalog, guard=lambda sql: seen.append(sql))
    assert allowed.refusal is None and allowed.sql == seen[0] == SUM_REVENUE_SQL
    denied = metric_evaluate.compile_metrics(CALL, catalog, guard=lambda sql: "no")
    assert denied.refusal is not None and denied.refusal.reason is RefusalReason.GUARD_DENIED


# ── Review gaps: members with filters, revision pins, refusal messages, the deployed graph route ──


@pytest.mark.parametrize("segments", [[], [YOUTUBE]], ids=["filter-only", "segment-and-filter"])
def test_compile_metrics_members_read_with_filters_is_the_statement_evaluate_runs(segments: list[Any]) -> None:
    affinity_catalog()
    call = {"entity": "housemate", "segments": segments, "filters": [DMA], "read": "members", "maxMembers": 40}
    _, executor = evaluate_affinity(call)
    [executed] = executor.statements
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})):
        compiled = json.loads(evaluate_metrics.compile_handler(_event(call), None)["body"])
    assert compiled == {"status": "ok", "language": "SQL", "dialect": "POSTGRESQL", "dataSourceId": "S1",
                        "query": executed}  # fmt: skip


def test_compile_metrics_a_stale_revision_pin_is_refused_as_evaluate_refuses_it() -> None:
    _governed()
    pinned = {**CALL, "expectedMetricRevisions": {"revenue": 999}}
    _, compiled, executor = _compile(pinned)
    _, answered, _, _ = _evaluate_sql(pinned)
    assert {k: v for k, v in compiled.items() if k != "message"} == {"status": "refused", "code": answered["code"]}
    assert compiled["code"] == "revision_mismatch" and compiled["message"]  # a refusal says why
    assert executor.calls == []


def test_compile_metrics_a_refusal_keeps_the_message_evaluate_gives() -> None:
    _governed()
    refusal = metric_evaluate.CompileResult(
        metric_evaluate.ComposeRefusal(RefusalReason.MISSING_DECLARATION, "dataset 'orders' declares no time field")
    )
    with (
        patch.object(metric_evaluate, "compile_metrics", lambda *a, **k: refusal),
        patch.object(evaluate_metrics, "compile_metrics", lambda *a, **k: refusal),
    ):
        _, compiled, _ = _compile(CALL)
        _, answered, _, _ = _evaluate_sql(CALL)
    assert compiled["message"] == answered["message"] == "dataset 'orders' declares no time field"
    assert compiled["code"] == answered["code"] and "answerExecutions" not in compiled


def _deployed_compile(
    tmp_path: Path, row: dict[str, Any], env: dict[str, str] = LAMBDA
) -> tuple[dict[str, Any], list[Any], list[Any]]:
    """CompileMetrics in the Lambda on a registered graph source, the entry point recording what it is asked."""
    status, imported = _send("/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents",
                             {"dataSourceId": SOURCE_ID, "documents": _documents(), "loss": []}, _row())  # fmt: skip
    assert status == 200, imported
    compiled_calls: list[Any] = []
    evaluated: list[Any] = []
    module = ModuleType("coa_metric_graph.deployed")

    def compile_graph(*files: Path, request: dict[str, Any], executor: Any) -> dict[str, Any]:
        assert executor.endpoint == f"https://{json.loads(row['configuration'])['dataEndpoint']}:8182"  # never called
        compiled_calls.append((json.loads(Path(files[1]).read_text()), request))
        return {"status": "ok", "query": "SELECT ?member {}"}

    module.compile_graph = compile_graph  # type: ignore[attr-defined]
    module.evaluate_graph = lambda *a, **k: evaluated.append(a) or {}  # type: ignore[attr-defined]
    event = {**_event(GRAPH_REQUEST), "requestContext": {"authorizer": CONSOLE_AUTHORIZER}}
    with (
        patch.dict("sys.modules", {"coa_metric_graph.deployed": module}),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({SOURCE_ID: row})),
        patch.dict("os.environ", env),
    ):
        response = dispatch(event, None)
    return {"statusCode": response["statusCode"], **json.loads(response["body"])}, compiled_calls, evaluated


def test_compile_metrics_in_the_lambda_compiles_on_the_registered_graph_source(tmp_path: Path) -> None:
    answer, compiled_calls, evaluated = _deployed_compile(tmp_path, _row())
    assert answer == {"statusCode": 200, "status": "ok", "language": "SPARQL", "query": "SELECT ?member {}"}
    [(sources, request)] = compiled_calls
    assert list(sources["sources"]) == [SOURCE_ID] and "entity" not in request  # the prototype's request
    assert evaluated == []


@pytest.mark.parametrize(
    ("row", "env"),
    [
        pytest.param({**_row(), "status": "PENDING", "queryable": False}, LAMBDA, id="not-approved-or-queryable-yet"),
        pytest.param({k: v for k, v in _row().items() if k != "graphClusterClaim"}, LAMBDA, id="no-cluster-claim"),
        pytest.param(_row(), {"AWS_LAMBDA_FUNCTION_NAME": "coa-dev-metric-api"}, id="no-graph-cluster-configured"),
        pytest.param(_row(predicatePolicy=None), LAMBDA, id="no-predicate-policy"),
    ],
)
def test_compile_metrics_needs_no_usable_executor(tmp_path: Path, row: dict[str, Any], env: dict[str, str]) -> None:
    """Nothing is sent, so a compile shows the SPARQL whatever the source's verification state or cluster claim.

    The registry here holds no claim row at all: a compile never reads one.
    """
    answer, compiled_calls, evaluated = _deployed_compile(tmp_path, row, env)
    assert answer == {"statusCode": 200, "status": "ok", "language": "SPARQL", "query": "SELECT ?member {}"}
    assert len(compiled_calls) == 1 and evaluated == []


@pytest.mark.parametrize(
    "row",
    [
        pytest.param(_row(dataNamedGraph=None), id="no-named-graph"),
        pytest.param({**_row(), "sourceSubType": "GLUE_DATABASE"}, id="not-a-graph-source"),
    ],
)
def test_compile_metrics_still_needs_a_query_it_can_confine(tmp_path: Path, row: dict[str, Any]) -> None:
    answer, compiled_calls, evaluated = _deployed_compile(tmp_path, row)
    assert (answer["status"], answer["code"]) == ("refused", "graph_source_unusable") and answer["message"]
    assert compiled_calls == [] and evaluated == []


def test_compile_metrics_in_the_lambda_refuses_an_unusable_graph_source_by_its_reason(tmp_path: Path) -> None:
    answer, compiled_calls, evaluated = _deployed_compile(tmp_path, _row(dataNamedGraph=None))
    assert (answer["status"], answer["code"]) == ("refused", "graph_source_unusable") and answer["message"]
    assert compiled_calls == [] and evaluated == []


def test_compile_metrics_a_compiler_that_returns_neither_statement_nor_refusal_is_an_error() -> None:
    """Never a 200 with no query: the response model makes ``query`` required on ``ok``."""
    from types import SimpleNamespace

    with (
        patch.object(evaluate_metrics, "compile_metrics", return_value=SimpleNamespace(refusal=None, sql=None)),
        patch.object(evaluate_metrics, "_projected", return_value=object()),
        patch.object(evaluate_metrics.sql_members, "is_members_read", return_value=False),
        pytest.raises(RuntimeError, match="neither a statement nor a refusal"),
    ):
        evaluate_metrics._sql_statement(object(), "N1", {"metrics": ["revenue"]}, None)  # type: ignore[arg-type]


def test_compile_stops_before_catalog_io_when_the_forwarded_budget_is_spent(monkeypatch):
    from unittest.mock import AsyncMock

    event = _event(CALL)
    event["headers"] = {"x-coa-query-budget-ms": "0"}
    catalog = AsyncMock()
    monkeypatch.setattr(evaluate_metrics, "_namespace_catalog", catalog)
    response = evaluate_metrics.compile_handler(event, None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["code"] == "deadline_exhausted"
    catalog.assert_not_awaited()
