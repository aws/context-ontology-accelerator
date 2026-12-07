# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The graph route answers governed graph metrics.

tests/unit/fixtures/evaluate-graph-metric-call.json holds the Evaluate panel's real call (pinned on the web side
by EvaluatePanel.graph-metric.test.ts) and the answer, computed by hand from the demo data. On the graph route:
- L1/L2: the answer is the fixture's, in the SQL route's own value / average shapes (coa_serve's _wire_value);
- L3: only the metrics the call names are translated (prototype_measures), named by id through the catalog;
- L4: AVG with no declared scale refuses missing_declaration, 0 executions; empty input; a fact with two
  values is a fan-out refusal;
- L5: segment and count calls are unchanged on the bundled path (the demo seam on the local RDFLib dataset) and on
  the registered-source path (the deployed entry point).
"""

from __future__ import annotations

import json
import shutil
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_control_plane_server.models.evaluate_metrics_response_content import EvaluateMetricsResponseContent
from coa_metrics.api import evaluate_metrics
from coa_serve.tier1.measure_decode import AvgValue
from coa_serve.tier1.metric_evaluate import _wire_value

from . import test_graph_route_registered_allowlist as registered
from .interchange_fixtures import dispatch
from .test_evaluate_metrics_handler import _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

REPO = Path(__file__).resolve().parents[4]
AFFINITY = REPO / "packages" / "metric-graph" / "tests" / "fixtures" / "affinity"
if not AFFINITY.exists():
    pytest.skip(f"{AFFINITY} is not in the public mirror", allow_module_level=True)
CATALOG = json.loads((AFFINITY / "demo_catalog.json").read_text())
CONTRACT = json.loads((REPO / "tests" / "unit" / "fixtures" / "evaluate-graph-metric-call.json").read_text())
CALLS = {call["name"]: call for call in CONTRACT["calls"]}
SOURCE = CATALOG["source"]
S = "https://example.test/affinity/schema/"
NS = "N1"
EVALUATE = "/namespaces/{namespaceId}/evaluate-metrics"
IMPORT = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
SQL_SHAPES = {  # the SQL route's encoding of the same aggregates (coa_serve.tier1.metric_evaluate._wire_value)
    "sum": _wire_value(Decimal("20.85")),
    "avg": _wire_value(AvgValue(Decimal("0.7722"), Decimal("20.85"), 27)),
    "sum-empty": _wire_value(None),
    "avg-empty": _wire_value(AvgValue(None, None, 0)),
}


def _send(resource: str, body: object, env: dict[str, str] | None = None) -> tuple[int, Any]:
    event = {
        "httpMethod": "POST",
        "resource": resource,
        "pathParameters": {"namespaceId": NS},
        "body": json.dumps(body),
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


def _import(documents: list[dict[str, Any]], replace: bool = False) -> None:
    status, answer = _send(IMPORT, {"dataSourceId": SOURCE["sourceId"], "documents": documents, "loss": [],
                                    "replace": replace})  # fmt: skip
    assert status == 200, answer


@pytest.fixture
def demo(tmp_path: Path) -> tuple[dict[str, str], Path]:
    folder = tmp_path / "affinity"
    shutil.copytree(AFFINITY / "prototype", folder)
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    (folder / "manifest.json").write_text(json.dumps({"namespaces": {NS: files}}))
    _import(CATALOG["documents"])
    _import(CONTRACT["documents"])
    return {"COA_LOCAL_DEMO": "1", "COA_DEMO_GRAPH_CATALOG": str(folder / "manifest.json")}, folder


def _shape(value: object) -> object:
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in value.items()}
    return type(value).__name__


@pytest.mark.parametrize("name", sorted(CALLS))
def test_the_panel_s_call_gets_the_hand_computed_answer_in_the_sql_route_s_shape(
    demo: tuple[dict[str, str], Path], name: str
) -> None:
    call = CALLS[name]
    status, answer = _send(EVALUATE, call["body"], demo[0])
    assert status == 200, answer
    assert {k: answer[k] for k in ("status", "value") if k in answer} == call["answer"], answer
    assert answer["answerExecutions"] == 1
    assert _shape(answer["value"]) == _shape(SQL_SHAPES[name])  # L2: the SQL route's shape for the same aggregate
    EvaluateMetricsResponseContent.model_validate(answer)


def test_a_metric_is_named_by_its_id_and_only_named_metrics_are_translated(tmp_path: Path) -> None:
    """L3, on the registered-source path: the deployed entry point gets the one named metric, keyed by its name."""
    documents = json.loads(
        json.dumps(CONTRACT["documents"]).replace('"affinity_graph"', json.dumps(registered.SOURCE_ID))
    )
    status, _ = registered._send(IMPORT, {"dataSourceId": registered.SOURCE_ID, "documents": registered._documents(),
                                          "loss": []}, registered._row())  # fmt: skip
    assert status == 200
    status, _ = registered._send(IMPORT, {"dataSourceId": registered.SOURCE_ID, "documents": documents, "loss": []},
                                 registered._row())  # fmt: skip
    assert status == 200
    module, calls = registered._recording_entry_point(tmp_path)
    body = json.loads(json.dumps(CALLS["sum"]["body"]))
    with patch.dict("sys.modules", {"coa_metric_graph.deployed": module}):
        status, answer = registered._send(EVALUATE, body, registered._row(), registered._deployed_env())
        count_body = {k: v for k, v in body.items() if k != "metrics"} | {"metrics": ["member_count"]}
        count_status, _ = registered._send(EVALUATE, count_body, registered._row(), registered._deployed_env())
    assert (status, count_status, len(calls)) == (200, 200, 2), answer
    measures = json.loads(calls[0]["measures"].read_text())["measures"]
    assert list(measures) == ["app_affinity_total"]
    assert measures["app_affinity_total"]["aggregate"] == "SUM"
    assert json.loads(calls[1]["measures"].read_text())["measures"] == {}  # a count call: nothing translated


def test_avg_with_no_declared_scale_is_refused_missing_declaration(demo: tuple[dict[str, str], Path]) -> None:
    unscaled = json.loads(json.dumps(CONTRACT["documents"]))
    for item in unscaled:
        item["document"].pop("scale", None)
        for field in item["document"].get("fields", []):
            field.pop("scale", None)
    _import(unscaled, replace=True)
    status, answer = _send(EVALUATE, CALLS["avg"]["body"], demo[0])
    assert (status, answer["status"], answer["code"], answer["answerExecutions"]) == (
        200,
        "refused",
        "missing_declaration",
        0,
    ), answer


def test_a_fact_with_two_values_is_refused_before_execution(demo: tuple[dict[str, str], Path]) -> None:
    """The demo seam's registration probes see the second value: fan_out_refused, 0 executions (refusal_codes.json).

    On the deployed route (no probes) the prototype's execution check answers fan_out_detected instead.
    """
    env, folder = demo
    graph = folder / "graph.trig"
    fact = "<https://example.test/affinity/id/aff/H01/app/youtube>"
    extra = f'{fact} <{S}score> "0.11"^^<http://www.w3.org/2001/XMLSchema#decimal> .'
    graph.write_text(graph.read_text().rstrip().removesuffix("}") + f"  {extra}\n}}\n")
    status, answer = _send(EVALUATE, CALLS["sum"]["body"], env)
    assert (status, answer["status"], answer["code"], answer["answerExecutions"]) == (
        200,
        "refused",
        "fan_out_refused",
        0,
    ), answer


def test_segment_count_and_members_calls_are_unchanged(demo: tuple[dict[str, str], Path]) -> None:
    """L5 on the bundled path: 9 households score above 0.8 for youtube (hand-computed from data.json)."""
    segments = CALLS["sum"]["body"]["segments"]
    status, count = _send(EVALUATE, {"entity": "household", "segments": segments, "metrics": ["member_count"]},
                          demo[0])  # fmt: skip
    assert (status, count["status"], count["value"]) == (200, "ok", 9), count
    status, members = _send(EVALUATE, {"entity": "household", "segments": segments, "read": "members",
                                       "maxMembers": 40}, demo[0])  # fmt: skip
    expected = [f"https://example.test/affinity/id/hh/{h}" for h in
                ("H01", "H02", "H03", "H04", "H05", "H08", "H30", "H32", "H34")]  # fmt: skip
    assert sorted(m["value"] for m in members["members"]) == expected
