# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A measure on the one side uses that dataset as its base: with no fact predicate the facts are the members
themselves, ?member <value> ?v, so a customer column is summed once per qualifying member (a reference case: buyers'
credit 1700.00 = 1000.00 + 500.00 + 200.00), grouped by member dimensions, with the duplicate checks."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import CREDIT, MEASURES, POLICY, PRODUCT, REGION, XSD, interest, write_fixture

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

BUYERS = {"segment": "buyers"}


def fixture(tmp_path: Path, variant: str = "CREDIT") -> tuple[Path, Path, Path]:
    catalog = copy.deepcopy(MEASURES)
    measures = catalog["measures"]
    assert isinstance(measures, dict)
    measures["customer_credit"] = {"aggregate": "SUM", "value": CREDIT, "valueScale": 2}
    measures["max_credit"] = {"aggregate": "MAX", "value": CREDIT, "valueScale": 2}
    catalog["dimensions"] = {"region": {"predicate": REGION}, "product": {"predicate": PRODUCT, "subject": "fact"}}
    policy = {**POLICY, CREDIT: {"functional": True, "datatypes": [XSD + "decimal"]}}
    return write_fixture(tmp_path, variant, policy=policy, measures=catalog, extra_predicates=(CREDIT,))


def read(metric: str, *segments: dict[str, object], group_by: str | None = None) -> dict[str, object]:
    request: dict[str, object] = {"segments": list(segments) or [BUYERS], "metrics": [metric]}
    if group_by:
        request["groupBy"] = [{"field": group_by}]
    return request


def outcome(result: dict) -> object:
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    return [(g["key"], g["value"]) for g in result["groups"]] if "groups" in result else result["value"]


@pytest.mark.parametrize(
    ("request_", "variant", "expected"),
    [
        (read("customer_credit"), "CREDIT", "1700.00"),  # each buyer once, never once per order (2 800.00)
        (read("customer_credit", interest()), "CREDIT", "1500.00"),
        (read("max_credit"), "CREDIT", "1000.00"),
        (read("customer_credit", group_by="region"), "CREDIT", [("East", "500.00"), ("West", "1200.00")]),
        (read("customer_credit"), "CREDIT_TWICE", ("refused", "execution", "fan_out_detected")),
        (read("customer_credit", group_by="product"), "CREDIT", ("refused", "query_semantics", "unsupported_feature")),
    ],
)
def test_a_member_dataset_measure_counts_each_member_once(
    tmp_path: Path, request_: dict[str, object], variant: str, expected: object
) -> None:
    assert outcome(execute_measure(*fixture(tmp_path, variant), request_)) == expected


@pytest.mark.parametrize("group_by", [None, "region"])
def test_the_guard_binds_the_member_base(tmp_path: Path, group_by: str | None) -> None:
    compiled = compile_measure(*fixture(tmp_path), read("customer_credit", group_by=group_by))
    spec, source, query = compiled.spec, compiled.source, compiled.query  # type: ignore[union-attr]
    guard_measure_query(query, spec, source)
    placed = query.replace(f"?member <{CREDIT}> ?v .", f"?member <{CREDIT}> ?v . ?member <{PRODUCT}> ?x .", 1)
    with pytest.raises(AdmissionError):
        guard_measure_query(placed, spec, source)


def test_counting_a_member_datasets_rows_is_member_count(tmp_path: Path) -> None:
    metrics, sources, catalog = fixture(tmp_path)
    catalog.write_text(
        catalog.read_text().replace('"measures": {', '"measures": {"customer_count": {"aggregate": "COUNT_FACTS"}, ', 1)
    )
    result = execute_measure(metrics, sources, catalog, read("customer_credit"))
    assert (result["code"], result.get("path"), result.get("rule")) == (
        "bad_definition",
        "/measures/customer_count/fact",
        "measure.fact",
    )
