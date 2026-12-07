# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""EvaluateMetrics routed by source language: RDF_SPARQL goes to the graph prototype on local RDFLib.

The graph route is a demo-only seam, configured by ``COA_DEMO_GRAPH_CATALOG``. Without it, a graph source is
refused with a typed code. The fixture is the prototype's documented ``examples/`` set, copied unchanged.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_control_plane_server.models.evaluate_metrics_response_content import EvaluateMetricsResponseContent
from coa_metrics import governed_store
from coa_metrics.demo_catalog import LocalSources, load_demo_catalog

from .test_evaluate_metrics_handler import ROUTE, _Executor, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

EXAMPLES = Path(__file__).resolve().parents[4] / "packages" / "metric-graph" / "examples"
SOCCER_MOMS_INTO_JAZZ = {
    "entity": "member",
    "segments": [
        {"segment": "soccer_demographic", "preset": "soccer_female"},
        {"segment": "interest", "preset": "jazz_direct"},
    ],
    "read": "count",
}


def declare_member() -> None:
    """The examples' member space in the governed store: a graph dataset, the entity on it and its two segments."""
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]))
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    member = "https://example.test/schema/Member"
    catalog.create_dataset(
        "N1",
        {
            "name": "members",
            "source": {"dataSourceId": "G1", "graphClass": member},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    entity = catalog.create_entity(
        "N1", {"name": "member", "identity": {"kind": "RDF_IRI", "class": member, "memberVariable": "member"}}
    )
    for name in ("soccer_demographic", "interest"):  # the examples' segments, held by the store too
        body = {"sparql": "?member <https://example.test/p> ?o"}
        scope = {"entityId": entity.entity_id}
        catalog.create_segment("N1", {"name": name, "scope": scope, "body": body, "absence": "no_row_or_edge"})


def declare_examples() -> None:
    """declare_member, with the examples' two segments stored as authored: the graph route executes what is stored."""
    declare_member()
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]))
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    payload = json.loads(yaml.safe_load((EXAMPLES / "metrics.yaml").read_text())["custom_extensions"][0]["data"])
    for authored in payload["metrics"]:
        stored = next(s for s in catalog.segments("N1") if s.name == authored["name"])
        parameters = [_governed_parameter(name, p) for name, p in authored["parameters"].items()]
        document = {
            "name": authored["name"],
            "scope": {"entityId": stored.scope.entity_id},
            "parameters": parameters,
            "presets": authored.get("presets", {}),
            "absence": "no_row_or_edge",
            "body": {"sparql": authored["body"]},
        }
        catalog.delete("N1", "segment", stored.segment_id)
        catalog.create_segment("N1", document)


def _governed_parameter(name: str, authored: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"name": name, "type": authored["type"]}
    if authored["type"] == "number":  # the examples compare with >= (FILTER (?value >= ?minimum))
        out |= {k: str(authored[k]) for k in ("minimum", "maximum", "default") if k in authored}
        out |= {"operator": ">=", "operatorOverride": True}
    else:
        out |= {k: authored[k] for k in ("allowedValues", "default") if k in authored}
    if authored["type"] == "entity":
        out["entityClass"] = "https://example.test/schema/Thing"  # governed metadata the prototype does not read
    return out


def _demo(tmp_path: Path) -> Path:
    for name in ("metrics.yaml", "source-policy.json", "dataset.trig"):
        shutil.copy(EXAMPLES / name, tmp_path / name)
    (tmp_path / "measures.json").write_text(json.dumps({"measures": {}, "dimensions": {}}))
    manifest = tmp_path / "demo.json"
    files = {"metrics": "metrics.yaml", "sources": "source-policy.json", "measures": "measures.json"}
    manifest.write_text(json.dumps({"namespaces": {"N1": files}}))
    return manifest


def _call(body: object, demo: Path | None) -> tuple[dict[str, Any], dict[str, Any], _Executor]:
    from coa_metrics.api import evaluate_metrics

    executor = _Executor([])
    env = {"COA_DEMO_GRAPH_CATALOG": str(demo), "COA_LOCAL_DEMO": "1"} if demo is not None else {}
    graph_item = {"sourceId": "G1", "sourceSubType": "RDF_SPARQL"}
    with (
        patch.dict("os.environ", env, clear=False),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"G1": graph_item})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
    ):
        if demo is None:
            __import__("os").environ.pop("COA_DEMO_GRAPH_CATALOG", None)
        event = {
            "httpMethod": "POST",
            "resource": ROUTE,
            "pathParameters": {"namespaceId": "N1"},
            "body": json.dumps(body),
        }
        response = evaluate_metrics.handler(event, None)
    return response, json.loads(response["body"]), executor


@pytest.mark.xfail(
    strict=True,
    raises=KeyError,  # the refusal has no "value"
    reason="a read without the catalog's memberClass refuses missing_declaration; "
    "the prototype examples catalog declares none and types no Member (neptune to type it)",
)
def test_a_graph_count_is_answered_on_local_rdflib_with_its_compiled_query(tmp_path: Path) -> None:
    declare_examples()
    response, body, executor = _call(SOCCER_MOMS_INTO_JAZZ, _demo(tmp_path))
    assert response["statusCode"] == 200
    assert (body["status"], body["value"], body["answerExecutions"]) == ("ok", 2, 1)
    assert body["query"].startswith("SELECT (COUNT(DISTINCT ?member) AS ?count)")
    EvaluateMetricsResponseContent.model_validate(body)
    assert executor.calls == []  # never the SQL executor


def test_a_catalog_without_a_member_class_is_refused_before_any_execution(tmp_path: Path) -> None:
    """A graph example without memberClass refuses with a typed answer and zero executions."""
    declare_examples()
    _, body, executor = _call(SOCCER_MOMS_INTO_JAZZ, _demo(tmp_path))
    assert (body["status"], body["code"], body["answerExecutions"]) == ("refused", "missing_declaration", 0)
    assert executor.calls == []


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({**SOCCER_MOMS_INTO_JAZZ, "segments": [{"segment": "nope"}]}, "unknown_metric"),
        ({**SOCCER_MOMS_INTO_JAZZ, "bogus": 1}, "undeclared_field"),
    ],
)
def test_a_graph_refusal_is_typed_with_no_execution(tmp_path: Path, body: dict[str, Any], code: str) -> None:
    declare_member()
    _, answer, _ = _call(body, _demo(tmp_path))
    assert (answer["status"], answer["code"], answer["answerExecutions"]) == ("refused", code, 0)
    EvaluateMetricsResponseContent.model_validate(answer)


def test_without_the_demo_seam_a_graph_source_is_refused_unsupported_kind() -> None:
    declare_member()
    response, answer, executor = _call(SOCCER_MOMS_INTO_JAZZ, None)
    assert response["statusCode"] == 200
    assert (answer["status"], answer["code"], answer["answerExecutions"]) == ("refused", "unsupported_kind", 0)
    assert executor.calls == []


TV_DEMO = Path(__file__).resolve().parent / "fixtures" / "tv_demo"
TV_CALLS = json.loads((TV_DEMO / "EXPECTED.json").read_text())["calls"]


def _tv_manifest(tmp_path: Path) -> Path:
    load_demo_catalog("N1", TV_DEMO / "demo_catalog.json", LocalSources())
    manifest = tmp_path / "demo.json"
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    manifest.write_text(json.dumps({"namespaces": {"N1": {k: str(TV_DEMO / v) for k, v in files.items()}}}))
    return manifest


def _wire_expected(expected: dict[str, Any]) -> dict[str, Any]:
    """EXPECTED.json in the EvaluateMetrics output spelling (resolved_range is resolvedRange there)."""
    out = {k: v for k, v in expected.items() if k != "resolved_range"}
    if "resolved_range" in expected:
        out["resolvedRange"] = expected["resolved_range"]
    return out


TV_PARAMS = [pytest.param(c, id=c["name"]) for c in TV_CALLS]


@pytest.mark.parametrize("item", TV_PARAMS)
def test_the_tv_demo_ui_calls_answer_as_expected(tmp_path: Path, item: dict[str, Any]) -> None:
    _, body, executor = _call(item["call"], _tv_manifest(tmp_path))
    EvaluateMetricsResponseContent.model_validate(body)
    observed = {k: v for k, v in body.items() if k not in ("query", "answerExecutions", "columns", "rows")}
    assert observed == _wire_expected(item["expected"])
    cells = [[g["key"], g["value"]] for g in body["groups"]] if "groups" in body else [[body.get("value")]]
    assert body.get("rows", cells) == cells  # the rows are the answer, in the tabular shape
    assert body["answerExecutions"] == 1 and executor.calls == []


def test_the_published_dma_example_is_what_the_handler_returns(tmp_path: Path) -> None:
    """metric-service-examples.smithy's first EvaluateMetrics example, on the TV demo."""
    call = {
        "entity": "household",
        "segments": [
            {
                "segment": "watched_genre",
                "params": {"genre": "https://example.test/tv/id/genre/sports", "minMinutes": 30},
            }
        ],
        "metrics": ["total_minutes"],
        "groupBy": [{"field": "households.dma"}],
    }
    _, body, _ = _call(call, _tv_manifest(tmp_path))
    body.pop("query")
    assert body == {
        "status": "ok",
        "groups": [
            {"key": "Chicago", "value": "210"},
            {"key": "Los Angeles", "value": "105"},
            {"key": "New York", "value": "270"},
        ],
        "answerExecutions": 1,
        "columns": [
            {"name": "households.dma", "role": "dimension", "datatype": "string"},
            {"name": "total_minutes", "role": "measure", "datatype": "decimal"},
        ],
        "rows": [["Chicago", "210"], ["Los Angeles", "105"], ["New York", "270"]],
    }


NEVER_RUNS = SimpleNamespace(
    register_measures=lambda *_: None,
    execute_measure=lambda *_, **__: pytest.fail("the graph runtime ran for an undeclared entity"),
)


def _sql_entity_beside_the_graph() -> None:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]))
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["customer_id"],
            "fields": [{"name": "customer_id", "datatype": "string"}],
        },
    )
    catalog.create_entity(
        "N1", {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}}
    )


@pytest.mark.parametrize("entity", ["no_such_entity", "customer"])
def test_a_graph_call_must_name_an_entity_declared_on_the_graph(tmp_path: Path, entity: str) -> None:
    """The graph route binds ``entity`` as the SQL route does."""
    declare_member()
    _sql_entity_beside_the_graph()
    with patch("coa_metrics.api.graph_source._runtime", return_value=NEVER_RUNS):
        response, answer, executor = _call({**SOCCER_MOMS_INTO_JAZZ, "entity": entity}, _demo(tmp_path))
    assert response["statusCode"] == 200
    assert (answer["status"], answer["code"], answer["answerExecutions"]) == ("refused", "incompatible_member", 0)
    EvaluateMetricsResponseContent.model_validate(answer)
    assert executor.calls == []
