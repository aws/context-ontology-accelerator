# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Evaluate catalog and EvaluateMetrics withhold source and ontology schema as GetMetric does.

Without viewSource a caller gets no SQL or fragment body, source table, data source or dataset; without viewOntology
no SPARQL body and no ontology concepts. Ids, names, parameters, presets, an aggregate's agg and field, and a
``bodyKind`` saying which language a withheld body was in, stay. A caller holding both, or a request that predates the
flags, is unchanged.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_authorization.schema_visibility import SchemaVisibility
from coa_metrics.api import evaluate_metrics, metric_api_handler
from coa_metrics.api.schema_visibility import withhold_catalog_schema, withhold_evaluated_query

from .test_evaluate_metrics_handler import PG_ITEM, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_segment_discovery import _governed

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

CATALOG_ROUTE = "/namespaces/{namespaceId}/evaluate-metrics/catalog"
BLIND = {"canViewSource": "false", "canViewOntology": "false"}
SOURCE_ONLY = {"canViewSource": "true", "canViewOntology": "false"}
FULL = {"canViewSource": "true", "canViewOntology": "true"}
SQL_SCHEMA = ('"is_test"', '"credit"', '"orders.amount"', '"customers"', '"orders"', '"S1"')


def _catalog(flags: dict[str, str] | None) -> dict[str, Any]:
    event: dict[str, Any] = {"httpMethod": "GET", "resource": CATALOG_ROUTE, "pathParameters": {"namespaceId": "N1"}}
    if flags is not None:
        event["requestContext"] = {"authorizer": dict(flags)}
    with patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})):
        response = metric_api_handler.handler(event, None)
    assert response["statusCode"] == 200, response
    return json.loads(response["body"])


def test_a_schema_blind_caller_gets_no_source_schema_from_the_catalog() -> None:
    _governed()
    body = _catalog(BLIND)
    text = json.dumps(body)
    assert [s["name"] for s in body["segments"]] and [m["name"] for m in body["metrics"]] == ["revenue"]
    assert not [w for w in SQL_SCHEMA if w in text], text
    assert all("body" not in s and s["bodyKind"] == "sql" for s in body["segments"])
    assert all("dataset" not in m for m in body["metrics"])
    assert body["metrics"][0]["measure"] == {"agg": "SUM"}  # the function stays; the field names a table and column


def test_deployed_metric_reads_require_explicit_schema_permissions(monkeypatch: pytest.MonkeyPatch) -> None:
    from coa_metrics.api.schema_visibility import visibility_from_event

    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "metric-api")
    assert visibility_from_event({}) == SchemaVisibility(False, False)
    assert visibility_from_event({"requestContext": {"authorizer": FULL}}) == SchemaVisibility(True, True)


def test_a_full_caller_and_a_pre_flag_request_get_the_catalog_as_stored() -> None:
    _governed()
    full, pre_flag = _catalog(FULL), _catalog(None)
    assert full == pre_flag
    assert all("body" in s and "bodyKind" not in s for s in full["segments"])
    assert full["metrics"][0]["dataset"] == "orders"


def test_withholding_keeps_what_binding_reads_and_drops_each_language_by_its_right() -> None:
    view = {
        "entities": [{"entityId": "E", "name": "housemate", "dimensions": ["dma"]}],
        "segments": [
            {"segmentId": "g", "name": "affinity", "scope": {"entityId": "E"}, "parameters": [], "presets": {},
             "body": {"sparql": {"pattern": "?m <urn:x:watches> ?app"}}},
            {"segmentId": "s", "name": "real", "scope": {"dataset": "customers"}, "parameters": [], "presets": {},
             "body": {"sql": {"predicate": {"all": []}}}},
        ],
        "metrics": [
            {"metricId": "a", "name": "count", "measure": {"agg": "COUNT", "field": "housemate.id"}},
            {"metricId": "q", "name": "graphq", "measure": {"sparqlStatement": {"query": "SELECT ?x WHERE {?x ?p ?o}"}},
             "ontologyConcepts": ["urn:x:Housemate"]},
            {"metricId": "f", "name": "frag", "dataset": "customers",
             "measure": {"fragment": {"spec": {"member_key": "c.id"}, "sourceTable": "customers",
                                      "dataSourceId": "S1"}}},
        ],
        "metricFilterFields": [{"metricId": "a", "entityId": "E", "field": "app", "entityClass": "urn:x:App"}],
    }  # fmt: skip
    view["metrics"].append({"metricId": "s", "name": "revenue", "measure": {"agg": "SUM", "field": "orders.amount"}})
    graph = frozenset({"a"})
    source_only = withhold_catalog_schema(view, SchemaVisibility(source=True, ontology=False), graph)
    graph_seg, sql_seg = source_only["segments"]
    assert (
        "body" not in graph_seg and graph_seg["bodyKind"] == "sparql" and sql_seg["body"] == view["segments"][1]["body"]
    )
    agg, sparql_metric, fragment, sql_agg = source_only["metrics"]
    assert agg["measure"] == {"agg": "COUNT"}  # a graph aggregate's field is ontology schema
    assert sql_agg["measure"] == {"agg": "SUM", "field": "orders.amount"}
    assert sparql_metric["measure"] == {"bodyKind": "sparql"} and "ontologyConcepts" not in sparql_metric
    assert fragment["measure"]["fragment"]["sourceTable"] == "customers"
    blind = withhold_catalog_schema(view, SchemaVisibility(source=False, ontology=False), graph)
    assert blind["metrics"][3]["measure"] == {"agg": "SUM"}
    ontology_only = withhold_catalog_schema(view, SchemaVisibility(source=False, ontology=True), graph)
    assert ontology_only["metrics"][0]["measure"] == {"agg": "COUNT", "field": "housemate.id"}
    assert ontology_only["metrics"][3]["measure"] == {"agg": "SUM"}
    assert blind["metrics"][2]["measure"] == {"bodyKind": "sql"} and "dataset" not in blind["metrics"][2]
    assert blind["segments"][1]["scope"] == {} and blind["metricFilterFields"] == view["metricFilterFields"]
    assert blind["entities"] == view["entities"]
    assert withhold_catalog_schema(view, SchemaVisibility(source=True, ontology=True), graph) == view


def test_withholding_drops_the_listed_datasets_relationships_and_identities_by_their_language() -> None:
    sql_key = {"kind": "SQL_KEY", "dataset": "customers", "key": ["id"]}
    rdf = {"kind": "RDF_IRI", "class": "urn:x:Housemate", "memberVariable": "member"}
    view = {
        "entities": [{"entityId": "C", "name": "customer", "identity": sql_key},
                     {"entityId": "H", "name": "housemate", "identity": rdf}],
        "datasets": [{"name": "customers", "source": {"dataSourceId": "S1", "table": "db.customers"}},
                     {"name": "orders", "source": {"dataSourceId": "S1", "table": "db.orders"}},
                     {"name": "housemates", "source": {"dataSourceId": "G1", "graphClass": "urn:x:Housemate"}},
                     {"name": "apps", "source": {"dataSourceId": "G1", "graphClass": "urn:x:App"}}],
        "relationships": [{"name": "orders_to_customers", "from": "orders", "to": "customers"},
                          {"name": "watches", "from": "housemates", "to": "apps", "graph": {"predicate": "urn:x:w"}}],
        "segments": [],
        "metrics": [],
    }  # fmt: skip
    source_only = withhold_catalog_schema(view, SchemaVisibility(source=True, ontology=False))
    assert [d["name"] for d in source_only["datasets"]] == ["customers", "orders"]
    assert [r["name"] for r in source_only["relationships"]] == ["orders_to_customers"]
    assert [("identity" in e) for e in source_only["entities"]] == [True, False]
    ontology_only = withhold_catalog_schema(view, SchemaVisibility(source=False, ontology=True))
    assert [d["name"] for d in ontology_only["datasets"]] == ["housemates", "apps"]
    assert [r["name"] for r in ontology_only["relationships"]] == ["watches"]
    assert [("identity" in e) for e in ontology_only["entities"]] == [False, True]
    blind = withhold_catalog_schema(view, SchemaVisibility(source=False, ontology=False))
    assert blind["datasets"] == [] and blind["relationships"] == []
    assert [e["name"] for e in blind["entities"]] == ["customer", "housemate"]
    assert not any("identity" in e for e in blind["entities"])


@pytest.mark.parametrize(
    ("query", "source", "ontology", "shown"),
    [
        ("SELECT SUM(o.amount) AS v FROM orders o", True, False, True),
        ("SELECT SUM(o.amount) AS v FROM orders o", False, True, False),
        ("SELECT (COUNT(?m) AS ?n) WHERE { ?m <urn:x:watches> ?app }", False, True, True),
        ("SELECT (COUNT(?m) AS ?n) WHERE { ?m <urn:x:watches> ?app }", True, False, False),
    ],
    ids=["sql-with-viewSource", "sql-without", "sparql-with-viewOntology", "sparql-without"],
)
def test_an_evaluated_answer_shows_its_query_only_with_the_right_for_its_language(
    query: str, source: bool, ontology: bool, shown: bool
) -> None:
    answer = {"status": "ok", "value": "1", "answerExecutions": 1, "query": query}
    out = withhold_evaluated_query(answer, SchemaVisibility(source=source, ontology=ontology))
    assert ("query" in out) is shown
    assert {k: v for k, v in out.items() if k != "query"} == {"status": "ok", "value": "1", "answerExecutions": 1}
