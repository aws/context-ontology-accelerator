# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Refusals of authored metric definitions name the rule and the location (measure catalog part): the typed
code, the JSON pointer of the offending element and the admission rule's identifier. Text bodies (segments) are not
part of this file: their line and column need the segment grammar's token positions."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import MEASURES, ORDER_TS, PLACED, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

BUYERS_SUM = {"segments": [{"segment": "buyers"}], "metrics": ["sum_amount"]}
SUM = {"aggregate": "SUM", "fact": PLACED, "value": MEASURES["measures"]["sum_amount"]["value"]}  # type: ignore[index]
TIME = {"timeDimension": "orders.order_ts", "timezone": "UTC", "timeSemantics": "EVENT"}
TIME_FIELDS = {"orders.order_ts": {"predicate": ORDER_TS, "datatype": "dateTime", "grains": ["MONTH"]}}


def refusal(tmp_path: Path, **catalog: object) -> tuple[object, ...]:
    measures = {**copy.deepcopy(MEASURES), **catalog}
    result = execute_measure(*write_fixture(tmp_path, measures=measures), BUYERS_SUM)
    return result["status"], result["stage"], result["code"], result.get("path"), result.get("rule")


def with_measure(name: str, value: object) -> dict[str, object]:
    return {"measures": {**MEASURES["measures"], name: value}}  # type: ignore[dict-item]


@pytest.mark.parametrize(
    ("catalog", "expected"),
    [
        (with_measure("bad", {**SUM, "aggregate": "MEDIAN"}),
         ("bad_definition", "/measures/bad/aggregate", "measure.aggregate")),
        (with_measure("bad", {**SUM, "key": PLACED}), ("bad_definition", "/measures/bad", "measure.value-or-key")),
        (with_measure("bad", {**SUM, "value": "not an iri"}), ("invalid_iri", "/measures/bad/value", "measure.iri")),
        (with_measure("bad", {**SUM, "scale": 31}), ("bad_definition", "/measures/bad/scale", "measure.scale")),
        (with_measure("bad", {**SUM, "colour": "red"}), ("undeclared_field", "/measures/bad", "measure.members")),
        (with_measure("bad", {**SUM, "filters": [{"predicate": PLACED}]}),
         ("bad_definition", "/measures/bad/filters/0", "measure.row-filter")),
        (with_measure("bad", {**SUM, "segmentFilters": [{"params": {}}]}),
         ("undeclared_field", "/measures/bad/segmentFilters/0", "measure.segment-filter")),
        (with_measure("bad", {**SUM, **TIME, "timezone": "EST5EDT"}),
         ("bad_definition", "/measures/bad/timezone", "measure.timezone")),
        (with_measure("bad", {**SUM, "timeDimension": "orders.order_ts", "timezone": "UTC"}),
         ("bad_definition", "/measures/bad/timeSemantics", "measure.time-semantics")),
        (with_measure("bad", {**SUM, **TIME}),
         ("schema_validation", "/measures/bad/timeDimension", "measure.time-dimension")),
        (with_measure("member_count", SUM), ("bad_definition", "/measures/member_count", "measure.builtin")),
        (with_measure("a/b~c", {**SUM, "aggregate": "MEDIAN"}),
         ("bad_definition", "/measures/a~1b~0c/aggregate", "measure.aggregate")),
        ({"dimensions": {"region": {"predicate": PLACED, "subject": "planet"}}},
         ("bad_definition", "/dimensions/region/subject", "dimension.subject")),
        ({"filterable": {"amount": {"predicate": PLACED, "subject": "fact", "datatype": "decimal"}}},
         ("bad_definition", "/filterable/amount/datatype", "filterable.datatype")),
        ({"timeFields": {"orders.t": {**TIME_FIELDS["orders.order_ts"], "grains": ["HOUR"]}}},
         ("bad_definition", "/timeFields/orders.t", "time-field")),
        ({"bogus": {}}, ("undeclared_field", "", "catalog.members")),
    ],
)  # fmt: skip
def test_definition_refusals_carry_code_path_and_rule(
    tmp_path: Path, catalog: dict[str, object], expected: tuple[str, str, str]
) -> None:
    assert refusal(tmp_path, **catalog) == ("refused", "definition", *expected)


def test_request_refusals_are_unchanged(tmp_path: Path) -> None:
    result = execute_measure(*write_fixture(tmp_path), {"segments": [], "metrics": ["nosuch"]})
    assert result == {
        "status": "refused",
        "stage": "references",
        "code": "unknown_metric",
        "message": result["message"],
    }
