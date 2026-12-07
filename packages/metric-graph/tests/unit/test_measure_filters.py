# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Graph filters with the SQL semantics: query-time filters on declared filterable fields, metric
row filters on the fact, mandatory member filters as EXISTS segments and fact-side
dimensions; the guard binds every filter to the registered shape."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import (
    ACCOUNT,
    CHANNEL,
    ENTITY,
    ID,
    KIND,
    MEASURES,
    POLICY,
    PRODUCT,
    REGION,
    XSD,
    interest,
    write_fixture,
)

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

P1, P2 = ID + "P1", ID + "P2"
BUYERS = {"segment": "buyers"}
ACCOUNT_TYPE_IS = {
    "queryBackend": "SPARQL",
    "dataSourceId": "fm",
    "memberKey": "?member",
    "name": "account_type_is",
    "body": f"?member <{ACCOUNT}> ?kind .",
    "parameters": {
        "kind": {
            "type": "enum",
            "allowedValues": ["customer", "test"],
            "binding": {"kind": "literal", "datatype": XSD + "string"},
        }
    },
}
_ = ENTITY


def filter_catalog() -> dict[str, object]:
    catalog = copy.deepcopy(MEASURES)
    measures = catalog["measures"]
    assert isinstance(measures, dict)
    sum_amount = measures["sum_amount"]
    measures["sum_amount_p1"] = {**sum_amount, "filters": [{"predicate": PRODUCT, "iri": P1}]}
    measures["revenue"] = {
        **sum_amount,
        "filters": [{"predicate": KIND, "literal": "sale"}],
        "segmentFilters": [{"segment": "account_type_is", "params": {"kind": "customer"}}],
    }
    catalog["dimensions"] = {"region": {"predicate": REGION}, "channel": {"predicate": CHANNEL, "subject": "fact"}}
    catalog["filterable"] = {
        "region": {"predicate": REGION, "subject": "member", "datatype": XSD + "string"},
        "product": {"predicate": PRODUCT, "subject": "fact", "datatype": "iri"},
    }
    return catalog


def fixture(tmp_path: Path, variant: str = "FM") -> tuple[Path, Path, Path]:
    policy = {
        **POLICY,
        CHANNEL: {"functional": True, "datatypes": [XSD + "string"]},
        KIND: {"functional": True, "datatypes": [XSD + "string"]},
        ACCOUNT: {"functional": True, "datatypes": [XSD + "string"]},
    }
    return write_fixture(
        tmp_path,
        variant,
        policy=policy,
        measures=filter_catalog(),
        extra_predicates=(CHANNEL, KIND, ACCOUNT),
        extra_segments=(ACCOUNT_TYPE_IS,),
    )


def read(metric: str, *segments: dict[str, object], filters: list[object] | None = None, group_by: str = "") -> dict:
    value: dict[str, object] = {"segments": list(segments) or [BUYERS], "metrics": [metric]}
    if filters is not None:
        value["filters"] = filters
    if group_by:
        value["groupBy"] = [{"field": group_by}]
    return value


def outcome(result: dict) -> object:
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    if "groups" in result:
        return [(group["key"], group["value"]) for group in result["groups"]]
    return result["value"]


def eq(field: str, value: object) -> dict[str, object]:
    return {"field": field, "op": "EQ", "value": value}


@pytest.mark.parametrize(
    ("metric", "segments", "filters", "expected"),
    [
        ("sum_amount", (), [eq("product", P1)], "130.00"),
        ("sum_amount", (), [eq("region", "West")], "170.00"),
        ("sum_amount", (), [eq("region", "East")], "30.00"),
        ("sum_amount", (interest(),), [eq("region", "West")], "150.00"),
        ("avg_amount", (), [eq("region", "East")], {"avg": "30.00000000", "sum": "30.00", "count": 1}),
        ("order_count", (), [eq("region", "East")], 2),
        ("sum_amount", (), [eq("region", "West"), eq("product", P1)], "100.00"),
    ],
)
def test_query_filters_narrow_the_facts_on_declared_fields(
    tmp_path: Path, metric: str, segments: tuple[dict[str, object], ...], filters: list[object], expected: object
) -> None:
    assert outcome(execute_measure(*fixture(tmp_path), read(metric, *segments, filters=filters))) == expected


def test_a_grouped_read_applies_the_filter_in_the_groups_and_every_total(tmp_path: Path) -> None:
    result = execute_measure(*fixture(tmp_path), read("sum_amount", filters=[eq("product", P1)], group_by="region"))
    assert outcome(result) == [("East", "30.00"), ("West", "100.00")]
    assert result["query"].count(f"<{PRODUCT}> <{P1}>") == 3


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ([eq("amount", "30.00")], ("refused", "query_semantics", "undeclared_filter")),
        ([eq("nosuch", "x")], ("refused", "query_semantics", "undeclared_filter")),
        ([{"field": "region", "op": "LIKE", "value": "East"}], ("refused", "request_shape", "not_in_enum")),  # no LIKE
        ([{"field": "region", "value": "East"}], ("refused", "request_shape", "invalid_shape")),  # filter_contract
        ([eq("region", 5)], ("refused", "query_semantics", "invalid_type")),
        ([eq("product", "not an iri")], ("refused", "query_semantics", "invalid_iri")),
        ({"field": "region"}, ("refused", "request_shape", "invalid_shape")),
    ],
)
def test_undeclared_or_mistyped_filters_refuse_and_are_never_dropped(
    tmp_path: Path, filters: object, expected: tuple[str, str, str]
) -> None:
    result = execute_measure(*fixture(tmp_path), read("sum_amount", filters=filters))  # type: ignore[arg-type]
    assert outcome(result) == expected


@pytest.mark.parametrize(
    ("metric", "variant", "segments", "group_by", "expected"),
    [
        ("sum_amount_p1", "FM", (), "", "130.00"),
        ("sum_amount_p1", "FM", (), "region", [("East", "30.00"), ("West", "100.00")]),
        ("sum_amount_p1", "FILTERS", (), "channel", [("store", "5.00"), ("web", "1129.00")]),
        ("revenue", "FILTERS", (), "", "200.00"),
        ("revenue", "FILTERS", (), "region", [("East", "30.00"), ("West", "170.00")]),
        ("revenue", "FILTERS", (), "channel", [("store", "70.00"), ("web", "130.00")]),
        ("revenue", "FILTERS", (interest(),), "", "180.00"),
        (
            "revenue",
            "FILTERS",
            (interest(), {"segment": "account_type_is", "params": {"kind": "test"}}),
            "",
            None,
        ),
        ("sum_amount", "FILTERS", (), "", "1204.00"),
    ],
)
def test_metric_row_and_mandatory_member_filters_always_apply(
    tmp_path: Path,
    metric: str,
    variant: str,
    segments: tuple[dict[str, object], ...],
    group_by: str,
    expected: object,
) -> None:
    assert outcome(execute_measure(*fixture(tmp_path, variant), read(metric, *segments, group_by=group_by))) == expected


def test_a_fact_side_dimension_is_read_from_the_fact(tmp_path: Path) -> None:
    result = execute_measure(*fixture(tmp_path, "FILTERS"), read("order_count", group_by="channel"))
    assert outcome(result) == [("store", 3), ("web", 4)]  # O2, O4, O11; O1, O3, O5, O7
    assert f"?f <{CHANNEL}> ?d ." in result["query"]


def test_a_fact_side_dimension_is_refused_for_member_counts(tmp_path: Path) -> None:
    result = execute_measure(*fixture(tmp_path, "FILTERS"), read("member_count", group_by="channel"))
    assert result["status"] == "refused" and result["code"] == "unsupported_feature"


def guard_refuses(compiled: object, text: str) -> str:
    spec, source = compiled.spec, compiled.source  # type: ignore[attr-defined]
    with pytest.raises(AdmissionError) as raised:
        guard_measure_query(text, spec, source)
    return str(raised.value.payload.code)


@pytest.mark.parametrize("group_by", ["", "region", "channel"])
def test_the_guard_binds_row_filters_and_mandatory_segments(tmp_path: Path, group_by: str) -> None:
    compiled = compile_measure(*fixture(tmp_path, "FILTERS"), read("revenue", group_by=group_by))
    query = compiled.query  # type: ignore[union-attr]
    kind = f'?f <{KIND}> "sale"^^<{XSD}string> .'
    assert kind in query
    assert guard_refuses(compiled, query.replace(kind, "", 1)) == "final_query_shape"
    assert guard_refuses(compiled, query.replace('"sale"', '"staff_comp"')) == "final_query_shape"
    mandatory = query.index("FILTER EXISTS", query.index(f"<{ACCOUNT}>") - 200)
    assert guard_refuses(compiled, query[:mandatory] + query[mandatory:].replace("FILTER EXISTS", "", 1)) in {
        "final_query_shape",
        "invalid_query",
    }


def test_the_guard_binds_query_filters(tmp_path: Path) -> None:
    compiled = compile_measure(*fixture(tmp_path), read("sum_amount", filters=[eq("product", P1)]))
    query = compiled.query  # type: ignore[union-attr]
    assert guard_refuses(compiled, query.replace(P1, P2)) == "final_query_shape"
    assert guard_refuses(compiled, query.replace(f"?f <{PRODUCT}> <{P1}> .", "")) == "final_query_shape"
