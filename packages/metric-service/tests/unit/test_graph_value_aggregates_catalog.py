# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph metrics with AVG, MAX and MIN over a value, the target as the call's filter.

tests/unit/fixtures/t1a-catalog-and-calls.json is the shared contract with serve's graph Tier 1: the graph aggregate
metrics,
the GetEvaluateCatalog body served for them (its typed metricFilterFields names each graph metric's entity, filter
field and the field's entityClass; metric documents carry discovery member hints),
and, per question, the call serve binds, the value this route answers (hand-computed from data.json) and the body it
serves. The registered-source path is in test_graph_route_registered_allowlist.py.

The catalog and the served bodies in that file are recorded by the code they pin: T1A_WRITE_CATALOG=1 rewrites them
and fails the test, so the review of their diff is the check. The values are hand-computed, not recorded.
"""

from __future__ import annotations

import json
import os
import shutil
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_common.testing import dumps_records
from coa_metrics import metric_grant
from coa_metrics.api import evaluate_metrics
from coa_metrics.api.evaluate_catalog import catalog_view
from coa_metrics.api.graph_source import graph_metric_entities

from .interchange_fixtures import dispatch
from .test_evaluate_metrics_handler import _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

REPO = Path(__file__).resolve().parents[4]
AFFINITY = REPO / "packages" / "metric-graph" / "tests" / "fixtures" / "affinity"
if not AFFINITY.exists():
    pytest.skip(f"{AFFINITY} is not in the public mirror", allow_module_level=True)
DEMO = json.loads((AFFINITY / "demo_catalog.json").read_text())
CONTRACT_PATH = REPO / "tests" / "unit" / "fixtures" / "t1a-catalog-and-calls.json"
CONTRACT = json.loads(CONTRACT_PATH.read_text())
GRANTED_PATH = REPO / "tests" / "unit" / "fixtures" / "t1a-granted-catalogs.json"
FEAT1C = json.loads((REPO / "tests" / "unit" / "fixtures" / "evaluate-graph-metric-call.json").read_text())
SOURCE = DEMO["source"]
NS = "N1"
SCHEMA = "https://example.test/affinity/schema/"
EVALUATE = "/namespaces/{namespaceId}/evaluate-metrics"
IMPORT = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
CATALOG = "/namespaces/{namespaceId}/evaluate-metrics/catalog"
SERVED_KEYS = ("status", "value", "columns", "rows", "answerExecutions")  # what serve reads; not the engine's query
PROTOTYPE = (
    find_spec("coa_metric_graph") is not None
)  # without it (ms-unit-plain) the graph route refuses unsupported_kind


def _refused_without_the_prototype(status: int, answer: dict[str, Any]) -> bool:
    """In plain mode the route refuses every graph call the same way; the test asserts that and stops."""
    if PROTOTYPE:
        return False
    assert (status, answer.get("status"), answer.get("code")) == (200, "refused", "unsupported_kind"), answer
    return True


def _send(method: str, resource: str, body: object = None, env: dict[str, str] | None = None) -> tuple[int, Any]:
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": NS},
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "console-user"}},
    }
    with (
        patch.object(
            evaluate_metrics,
            "_sources_registry",
            return_value=_Sources({SOURCE["sourceId"]: {**SOURCE, "status": "APPROVED"}}),
        ),
        patch.dict("os.environ", env or {}),
    ):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _import(documents: list[dict[str, Any]]) -> None:
    status, answer = _send("POST", IMPORT, {"dataSourceId": SOURCE["sourceId"], "documents": documents, "loss": []})
    assert status == 200, answer


@pytest.fixture
def demo(tmp_path: Path) -> dict[str, str]:
    folder = tmp_path / "affinity"
    shutil.copytree(AFFINITY / "prototype", folder)
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    (folder / "manifest.json").write_text(json.dumps({"namespaces": {NS: files}}))
    _import(DEMO["documents"])
    _import(CONTRACT["documents"])
    return {"COA_LOCAL_DEMO": "1", "COA_DEMO_GRAPH_CATALOG": str(folder / "manifest.json")}


def test_the_served_catalog_is_the_shared_contract(demo: dict[str, str]) -> None:
    status, catalog = _send("GET", CATALOG)
    assert status == 200, catalog
    if os.environ.get("T1A_WRITE_CATALOG") == "1":
        CONTRACT_PATH.write_text(dumps_records({**CONTRACT, "catalog": catalog}))
        pytest.fail(f"rewrote {CONTRACT_PATH.name}: review the diff, then run again without T1A_WRITE_CATALOG")
    assert catalog == CONTRACT["catalog"]


def test_the_catalog_served_under_each_question_s_metric_only_grant_is_the_shared_contract(
    demo: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A strict grant naming only a graph metric lists none of its class's segments: serve gets segments [].

    t1a-granted-catalogs.json records the body for each question's grant (its call's metrics), keyed by those names
    joined with ","; serve's graph Tier 1 tests read it. T1A_WRITE_CATALOG=1 rewrites it as above.
    """
    served = {}
    for names in sorted({tuple(item["call"]["metrics"]) for item in CONTRACT["questions"]}):

        def strict(event: dict[str, Any], namespace: str, surface: str, names=names) -> metric_grant.MetricGrant:
            return metric_grant.MetricGrant(surface=surface, namespace=namespace, allowed=frozenset(names), strict=True)

        monkeypatch.setattr(metric_grant, "for_caller", strict)
        status, catalog = _send("GET", CATALOG)
        assert status == 200, catalog
        assert sorted(m["name"] for m in catalog["metrics"]) == sorted(names) and catalog["segments"] == []
        served[",".join(names)] = catalog
    if os.environ.get("T1A_WRITE_CATALOG") == "1":
        comment = (
            "The GetEvaluateCatalog body metric-service serves for the T1A documents under a strict grant naming only "
            "each question's metrics (keyed by the names joined with ','). Recorded by "
            "packages/metric-service/tests/unit/test_graph_value_aggregates_catalog.py "
            "(regenerate with T1A_WRITE_CATALOG=1)."
        )
        GRANTED_PATH.write_text(dumps_records({"_comment": comment, "catalogs": served}))
        pytest.fail(f"rewrote {GRANTED_PATH.name}: review the diff, then run again without T1A_WRITE_CATALOG")
    assert served == json.loads(GRANTED_PATH.read_text())["catalogs"]


def test_the_catalog_lists_each_graph_metric_s_filter_field_with_its_entity_and_class(demo: dict[str, str]) -> None:
    """The typed filter fields and canonical binding hints leave stored metric definitions unchanged."""
    _import(FEAT1C["documents"])
    body = _send("GET", CATALOG)[1]
    household = next(e["entityId"] for e in body["entities"] if e["name"] == "household")
    metric_ids = {m["name"]: m["metricId"] for m in body["metrics"]}
    entries = {e["metricId"]: e for e in body["metricFilterFields"]}
    assert len(body["metricFilterFields"]) == len(entries) == 12
    assert entries[metric_ids["app_affinity_score_avg"]] == {
        "metricId": metric_ids["app_affinity_score_avg"],
        "entityId": household,
        "field": "app_affinity_records.target",
        "entityClass": "https://example.test/affinity/schema/App",
    }
    assert metric_ids["app_affinity_total"] not in entries  # a metric with no filter field
    stored = {d["key"]: d["document"] for d in CONTRACT["documents"] + FEAT1C["documents"] if d["kind"] == "metric"}
    for metric in body["metrics"]:
        assert metric["entities"] == ["household"], metric["name"]
        assert {k: v for k, v in metric.items() if k not in {"metricId", "entities"}} == stored[metric["metricId"]], (
            metric["name"]
        )


def test_a_metric_with_no_dataset_gets_no_filter_field_entry_and_no_error() -> None:
    """A sqlStatement metric has no dataset; graph_metric_entities lists no entity for it."""
    catalog = Catalog()
    catalog.register_source(NS, Source("S1", "sql", "TRINO"))
    statement = {"dialects": {"TRINO": "SELECT 1 AS t"}, "sourceTable": "orders", "dataSourceId": "S1"}
    metric = catalog.create_metric(NS, {"name": "legacy_total", "measure": {"sqlStatement": statement}}, "P")
    assert metric.dataset is None
    assert graph_metric_entities(catalog, NS, metric) == []
    assert "metricFilterFields" not in catalog_view(catalog, NS)


def test_a_sql_metric_gets_no_filter_field_entry() -> None:
    """MetricFilterFields is for graph metrics only, so a SQL AVG metric on App values cannot be offered."""
    catalog = Catalog()
    catalog.register_source(NS, Source("S1", "sql", "TRINO"))
    catalog.create_dataset(
        NS,
        {
            "name": "visits",
            "source": {"dataSourceId": "S1", "table": "web.visits"},
            "primaryKey": ["visit_id"],
            "fields": [
                {"name": "visit_id", "datatype": "string"},
                {"name": "app", "datatype": "iri", "filterable": True, "entityClass": SCHEMA + "App"},
                {"name": "minutes", "datatype": "decimal"},
            ],
        },
    )
    measure = {"agg": "AVG", "field": "visits.minutes"}
    doc = {"name": "visit_minutes_avg", "dataset": "visits", "measure": measure, "allowedFilters": ["visits.app"]}
    catalog.create_metric(NS, doc, "P")
    view = catalog_view(catalog, NS)
    assert "metricFilterFields" not in view
    assert all("filterFields" not in m for m in view["metrics"])  # the document is exactly as stored


def _text(value: object) -> str:
    return str(value["avg"]) if isinstance(value, dict) else str(value)


@pytest.mark.parametrize("item", CONTRACT["questions"], ids=[q["question"] for q in CONTRACT["questions"]])
def test_each_bound_call_gets_its_hand_computed_value(demo: dict[str, str], item: dict[str, Any]) -> None:
    status, answer = _send("POST", EVALUATE, item["call"], demo)
    if _refused_without_the_prototype(status, answer):
        return
    assert (status, answer.get("status")) == (200, "ok"), answer
    assert _text(answer["value"]) == item["value"], answer  # AVG at its declared scale 4; a true 0.00 served
    assert Decimal(_text(answer["value"])) == Decimal(item["value"])
    served = {k: answer[k] for k in SERVED_KEYS if k in answer}
    if os.environ.get("T1A_WRITE_CATALOG") == "1":
        contract = json.loads(CONTRACT_PATH.read_text())
        (mine,) = [q for q in contract["questions"] if q["question"] == item["question"]]
        mine["body"] = served
        CONTRACT_PATH.write_text(dumps_records(contract))
        pytest.fail(f"rewrote {CONTRACT_PATH.name}: review the diff, then run again without T1A_WRITE_CATALOG")
    assert served == item.get("body")  # what serve's contract test answers with
