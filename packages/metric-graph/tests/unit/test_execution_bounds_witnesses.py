# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Witnesses for behaviour that already holds: max_rows is range-checked at source admission and an unusable
source serves neither profile; invalid_member wins over row_limit on real RDFLib, because the compiled order
puts a non-IRI member inside LIMIT n+1; a measure-profile predicate the source never declared is judged by its
declarations alone (there is no predicate allowlist): an undeclared fact or value refuses fan_out_refused with 0
submissions, an undeclared filter predicate is read."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from measure_support import AMOUNT, MEASURES, PLACED, SCHEMA, write_fixture

from coa_metric_graph import measure_runtime
from coa_metric_graph.admission import load_sources
from coa_metric_graph.models import AdmissionError
from coa_metric_graph.runtime import execute

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
METRICS = EXAMPLES / "metrics.yaml"
SOURCES = EXAMPLES / "source-policy.json"
DATASET = EXAMPLES / "dataset.trig"
JAZZ_MEMBERS = {"conditions": [{"metric": "interest", "preset": "jazz_direct"}], "read": "members"}
BLANK_JAZZ_FAN = (
    "<https://example.test/graph/primary> { _:fan <https://example.test/schema/affinity> _:w_fan .\n"
    "  _:w_fan <https://example.test/schema/target> <https://example.test/entity/jazz> ;\n"
    '    <https://example.test/schema/strength> "9"^^<http://www.w3.org/2001/XMLSchema#decimal> ;\n'
    '    <https://example.test/schema/category> "direct" . }\n'
)
UNDECLARED = SCHEMA + "undeclared"  # in no declaration and on no list


def policy(tmp_path: Path, max_rows: object, dataset: Path = DATASET) -> Path:
    value = json.loads(SOURCES.read_text())
    value["sources"]["local-demo"].update(dataset_path=str(dataset), max_rows=max_rows, timeout_seconds=10)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(value))
    return path


@pytest.mark.parametrize("max_rows", [True, False, "10", 10.0, None, 0, -1, 100001])
def test_max_rows_outside_1_to_100000_refuses_source_admission(tmp_path: Path, max_rows: object) -> None:
    with pytest.raises(AdmissionError) as caught:
        load_sources(policy(tmp_path, max_rows))
    assert (caught.value.payload.stage, caught.value.payload.code) == ("configuration", "invalid_type")


@pytest.mark.parametrize("max_rows", [1, 100000])
def test_max_rows_bounds_are_admitted(tmp_path: Path, max_rows: int) -> None:
    assert load_sources(policy(tmp_path, max_rows))["local-demo"].max_rows == max_rows


def test_a_source_with_a_bad_max_rows_serves_neither_profile(tmp_path: Path) -> None:
    members = execute(METRICS, policy(tmp_path, 0), JAZZ_MEMBERS)
    (tmp_path / "measure").mkdir()
    metrics, sources, catalog = write_fixture(tmp_path / "measure")
    raw = json.loads(sources.read_text())
    raw["sources"]["fm"]["max_rows"] = 100001
    sources.write_text(json.dumps(raw))
    measure = measure_runtime.execute_measure(metrics, sources, catalog, {"segments": [{"segment": "buyers"}]})
    for result in (members, measure):
        assert (result["status"], result["stage"], result["code"]) == ("refused", "configuration", "invalid_type")


def test_control_iri_members_beyond_max_rows_refuse_row_limit(tmp_path: Path) -> None:
    result = execute(METRICS, policy(tmp_path, 2), JAZZ_MEMBERS)
    assert (result["status"], result["code"]) == ("refused", "row_limit")


def test_a_non_iri_member_beyond_max_rows_refuses_invalid_member(tmp_path: Path) -> None:
    dataset = tmp_path / "blank-fan.trig"
    dataset.write_text(DATASET.read_text() + BLANK_JAZZ_FAN)
    assert execute(METRICS, policy(tmp_path, 100, dataset), JAZZ_MEMBERS)["code"] == "invalid_member"  # control
    result = execute(METRICS, policy(tmp_path, 2, dataset), JAZZ_MEMBERS)
    assert (result["status"], result["stage"], result["code"]) == ("refused", "execution", "invalid_member")


@pytest.mark.parametrize(
    "metric",
    [
        {"aggregate": "SUM", "fact": PLACED, "value": UNDECLARED, "valueScale": 2},
        {"aggregate": "COUNT_FACTS", "fact": UNDECLARED},
    ],
)  # fmt: skip
def test_an_undeclared_measure_fact_or_value_refuses_fan_out_before_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metric: dict[str, object]
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", lambda *args: calls.append(args))
    monkeypatch.setattr(measure_runtime, "deadline_rows", lambda *args: calls.append(args))
    catalog = copy.deepcopy(MEASURES)
    catalog["measures"]["probe"] = metric  # type: ignore[index]
    paths = write_fixture(tmp_path, measures=catalog)
    result = measure_runtime.execute_measure(*paths, {"segments": [{"segment": "buyers"}], "metrics": ["probe"]})
    assert (result["status"], result["stage"], result["code"]) == ("refused", "composition", "fan_out_refused")
    assert calls == []


@pytest.mark.parametrize(
    ("metric", "value"),
    [
        ({"aggregate": "COUNT_FACTS", "fact": PLACED, "filters": [{"predicate": UNDECLARED, "literal": "x"}]}, 0),
        ({"aggregate": "SUM", "fact": PLACED, "value": AMOUNT, "valueScale": 2,
          "filters": [{"predicate": UNDECLARED, "iri": SCHEMA + "x"}]}, None),
    ],
)  # fmt: skip
def test_a_filter_predicate_on_no_allowlist_is_read(tmp_path: Path, metric: dict[str, object], value: object) -> None:
    catalog = copy.deepcopy(MEASURES)
    catalog["measures"]["probe"] = metric  # type: ignore[index]
    paths = write_fixture(tmp_path, measures=catalog)
    result = measure_runtime.execute_measure(*paths, {"segments": [{"segment": "buyers"}], "metrics": ["probe"]})
    assert (result["status"], result["value"]) == ("ok", value), result
