# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Per-metric allowedFilters: a filter is admitted only on a field the catalog declares
filterable AND, when the metric lists allowedFilters, that the list names. The list only narrows: a declared field
that is not filterable refuses undeclared_filter even when the metric lists it, and a filterable field the list
leaves out refuses undeclared_filter for that metric. A metric list naming an undeclared field is refused at load."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import MEASURES, PRODUCT, REGION, SKU, XSD, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

BUYERS = {"segment": "buyers"}
REFUSED = ("refused", "query_semantics", "undeclared_filter")


def catalog(allowed: object = ("sku",)) -> dict[str, object]:
    value = copy.deepcopy(MEASURES)
    measures = value["measures"]
    assert isinstance(measures, dict)
    listed = allowed if isinstance(allowed, str) else list(allowed)  # type: ignore[call-overload]
    measures["sum_by_sku"] = {**measures["sum_amount"], "allowedFilters": listed}
    measures["sum_by_region"] = {**measures["sum_amount"], "allowedFilters": ["region"]}
    value["filterable"] = {
        "product": {"predicate": PRODUCT, "subject": "fact", "datatype": "iri"},
        "sku": {"predicate": SKU, "subject": "fact", "datatype": XSD + "string"},
    }
    value["fields"] = {"region": {"predicate": REGION, "subject": "member", "datatype": XSD + "string"}}
    return value


def answer(tmp_path: Path, metric: str, field: str, value: str, measures: dict[str, object] | None = None) -> object:
    request = {"segments": [BUYERS], "metrics": [metric], "filters": [{"field": field, "op": "EQ", "value": value}]}
    result = execute_measure(*write_fixture(tmp_path, measures=measures or catalog()), request)
    return result["value"] if result["status"] == "ok" else (result["status"], result["stage"], result["code"])


@pytest.mark.parametrize(
    ("metric", "field", "value", "expected"),
    [
        ("sum_by_sku", "sku", "A", "130.00"),  # O1 100.00 + O3 30.00: filterable and listed
        ("sum_amount", "sku", "A", "130.00"),  # filterable; the metric lists nothing, so nothing narrows
        ("sum_amount", "product", "https://example.test/fm/id/P1", "130.00"),
        ("sum_by_sku", "product", "https://example.test/fm/id/P1", REFUSED),  # filterable, but not in this list
        ("sum_by_region", "region", "West", REFUSED),  # listed, but only declared: the list never widens
        ("sum_amount", "region", "West", REFUSED),  # declared, not filterable
    ],
)
def test_a_filter_needs_a_filterable_and_listed_field(
    tmp_path: Path, metric: str, field: str, value: str, expected: object
) -> None:
    assert answer(tmp_path, metric, field, value) == expected


@pytest.mark.parametrize("read", [{"read": "members", "maxMembers": 10}, {"metrics": ["member_count"]}])
def test_member_reads_take_the_filterable_fields(tmp_path: Path, read: dict[str, object]) -> None:
    request = {
        "segments": [BUYERS],
        **read,
        "filters": [{"dimension": "region", "operator": "equals", "values": ["West"]}],
    }
    result = execute_measure(*write_fixture(tmp_path, measures=catalog()), request)
    assert (result["status"], result.get("stage"), result.get("code")) == ("refused", *REFUSED[1:]), result


@pytest.mark.parametrize("allowed", [["nosuch"], "sku"])
def test_an_allowed_filter_on_an_undeclared_field_is_refused_at_load(tmp_path: Path, allowed: object) -> None:
    request = {"segments": [BUYERS], "metrics": ["sum_amount"]}
    result = execute_measure(*write_fixture(tmp_path, measures=catalog(allowed)), request)
    assert (result["stage"], result["code"], result.get("path")) == (
        "definition",
        "bad_definition" if isinstance(allowed, list) else "invalid_shape",
        "/measures/sum_by_sku/allowedFilters",
    )
