# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The console's measure Save requests are admitted by the real routes, then answered on the graph route.

tests/unit/fixtures/graph-measure-save-body.json holds, for each state the namespace can be in, the exact requests the
console's graph metric form sends, in order, to save an aggregate of a member property (the console's own change pins
its builder to the same file): the member dataset declaring the property as a field, alone under replace, when it lacks
it; then the segment and the metric aggregating that field, filtered by the segment with its parameters' defaults,
without replace. Clients first: the server takes what the client sends, before either changes. Each case starts from
the documents it says are stored.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_control_plane_server.models.import_metrics_request_content import (  # type: ignore[import-untyped]
    ImportMetricsRequestContent,
)

from . import golden_compat as gc
from . import h2_recorder as h2
from .test_graph_metric_segment_filter import AGGREGATES, FANS, _expected, _value, _with_income

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

REPO = Path(__file__).resolve().parents[4]
CASES = json.loads((REPO / "tests" / "unit" / "fixtures" / "graph-measure-save-body.json").read_text())["cases"]
VALIDATE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents&dryRun=true"
IMPORT = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
EXPORT = "/namespaces/{namespaceId}/export-metrics?documentFormat=coa-native"


def _ids(case: dict[str, Any]) -> str:
    return str(case["name"]).split(":")[0].replace(" ", "-")


def _metric(case: dict[str, Any]) -> dict[str, Any]:
    (metric,) = [d["document"] for r in case["requests"] for d in r["documents"] if d["kind"] == "metric"]
    return dict(metric)


def _as(case: dict[str, Any], agg: str) -> dict[str, Any]:
    """The case with the console's metric aggregating by ``agg``, as its form sends any of the four."""
    out = copy.deepcopy(case)
    for request in out["requests"]:
        for d in request["documents"]:
            if d["kind"] == "metric":
                d["document"]["measure"]["agg"] = agg
    return out


def _starting(case: dict[str, Any]) -> None:
    _with_income()
    if case["stored"]:
        stored = {"dataSourceId": case["requests"][0]["dataSourceId"], "documents": case["stored"]}
        assert h2._send("POST", IMPORT, stored)["status"] == 200


def _exported() -> dict[tuple[str, str], dict[str, Any]]:
    answer = h2._send("GET", EXPORT, None)
    assert answer["status"] == 200, answer
    return {(d["kind"], d["key"]): d["document"] for d in json.loads(answer["body"]["content"])["documents"]}


def _harness() -> tuple[Any, ...]:
    return (
        gc.local_store(),
        patch.object(gc._Sources, "items", h2.SOURCES),
        h2._graph_runtime("graph-aggregates"),
        h2._caller(None),
    )


@pytest.mark.parametrize("case", CASES, ids=_ids)
def test_each_console_measure_request_is_the_smithy_shape(case: dict[str, Any]) -> None:
    for request in case["requests"]:
        ImportMetricsRequestContent.model_validate({"documentFormat": "governed-documents", **(request)})


@pytest.mark.parametrize("case", CASES, ids=_ids)
def test_replace_carries_only_the_member_dataset(case: dict[str, Any]) -> None:
    """Replace removes and recreates any stored record it names: the console sends it only for the dataset it widens."""
    for request in case["requests"]:
        if request["replace"]:
            assert [d["kind"] for d in request["documents"]] == ["dataset"], request


@pytest.mark.parametrize("agg", AGGREGATES)
@pytest.mark.parametrize("case", CASES, ids=_ids)
def test_the_console_measure_requests_validate_import_and_answer(case: dict[str, Any], agg: str) -> None:
    """Over the stored documents, each request validates and imports in turn, and the metric answers exactly."""
    case = _as(case, agg)
    a, b, c, d = _harness()
    with a, b, c, d:
        _starting(case)
        answers = []
        for request in case["requests"]:
            answers.append((h2._send("POST", VALIDATE, request), h2._send("POST", IMPORT, request)))
        answer = h2._send("POST", h2.EVALUATE, {"entity": "household", "metrics": [_metric(case)["name"]]})
    for validated, imported in answers:
        assert (validated["status"], validated["body"]) == (200, {"valid": True}), validated
        assert (imported["status"], imported["body"]["refused"]) == (200, []), imported
    assert _value(answer) == _expected(agg, FANS)


@pytest.mark.parametrize("case", [c for c in CASES if len(c["requests"]) > 1], ids=_ids)
def test_a_segment_and_metric_saved_meanwhile_are_refused_not_overwritten(case: dict[str, Any]) -> None:
    """Another caller saves the same segment and metric keys after the console read the namespace: the console's
    creating request is refused duplicate_name, their records stay as they saved them, and only the widened field is
    what the console saved."""
    created = case["requests"][-1]
    theirs = copy.deepcopy(created["documents"])
    for d in theirs:
        d["document"]["description"] = "THEIRS"
        if d["kind"] == "metric":  # a COUNT of the member field, which the stored dataset already declares
            d["document"]["measure"] = {"agg": "COUNT", "field": f"{d['document']['dataset']}.household"}
            d["document"].pop("scale")
    a, b, c, d = _harness()
    with a, b, c, d:
        _starting(case)
        assert h2._send("POST", IMPORT, {"dataSourceId": created["dataSourceId"], "documents": theirs})["status"] == 200
        answers = [h2._send("POST", IMPORT, request) for request in case["requests"]]
        after = _exported()
    *widened, refused = answers
    assert [w["status"] for w in widened] == [200] * len(widened), widened
    assert (refused["status"], refused["body"]["code"]) == (400, "duplicate_name"), refused
    for d in theirs:
        assert after[(d["kind"], d["key"])]["description"] == "THEIRS", d["key"]
    assert after[("metric", _metric(case)["name"])]["measure"]["agg"] == "COUNT"
    (dataset,) = case["requests"][0]["documents"]
    assert after[("dataset", dataset["key"])]["fields"] == dataset["document"]["fields"]


def test_the_demo_namespace_case_is_the_demo_seed() -> None:
    """The demo-namespace case's stored documents are the demo seed's, so the two can't drift apart."""
    seed = json.loads(
        (Path(__file__).parent / "fixtures" / "compat" / "inputs" / "coa-native-1-t1a-seed.json").read_text()
    )
    (demo,) = [case for case in CASES if case["name"].startswith("the demo namespace")]
    assert demo["stored"] == seed["documents"]
