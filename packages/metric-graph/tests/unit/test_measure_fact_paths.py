# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A measure's fact path: hops from the member to the fact, each forward or inverse, as one generic shape.

Lines point at their order (?line <line> ?order, the many side the subject), orders hang off their customer
(?member <placed> ?order). Units sold to jazz fans: C1's O1 lines 3 + 2 and C2's O3 line 4, so 9, as
``SELECT SUM(l.units) FROM lines l JOIN orders o ... JOIN customers c ... WHERE c is a jazz fan`` gives.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from measure_support import (
    AMOUNT,
    MEASURES,
    ORDER_DATE,
    PLACED,
    POLICY,
    PRODUCT,
    SCHEMA,
    UNITS,
    VARIANTS,
    XSD,
    interest,
    request,
    write_fixture,
)

from coa_metric_graph.admission import load_catalog, load_sources
from coa_metric_graph.compiler import selected_source
from coa_metric_graph.measure_catalog import load_measure_catalog
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_models import MeasureCompiled
from coa_metric_graph.measure_registration import probed_declarations
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

LINE = SCHEMA + "line"
VARIANTS["LINES"] = (
    'id:L1 ex:line id:O1 ; ex:units "3"^^xsd:integer . id:L2 ex:line id:O1 ; ex:units "2"^^xsd:integer . '
    'id:L3 ex:line id:O3 ; ex:units "4"^^xsd:integer . id:L4 ex:line id:O4 ; ex:units "7"^^xsd:integer .'
)
PATH = [{"predicate": PLACED}, {"predicate": LINE, "inverse": True}]


def fixture(tmp_path: Path, line: dict[str, object] | None = None) -> tuple[Path, Path, Path]:
    catalog = copy.deepcopy(MEASURES)
    measures = catalog["measures"]
    assert isinstance(measures, dict)
    measures["units"] = {"aggregate": "SUM", "fact": PATH, "value": UNITS}
    measures["lines"] = {"aggregate": "COUNT_FACTS", "fact": PATH}
    policy = {**POLICY, LINE: line or {"functional": True}, UNITS: {"functional": True, "datatypes": [XSD + "integer"]}}
    return write_fixture(tmp_path, "LINES", policy=policy, measures=catalog)


def value(result: dict) -> object:
    return result["value"] if result["status"] == "ok" else (result["status"], result["code"])


@pytest.mark.parametrize(("metric", "expected"), [("units", "9"), ("lines", 3)])
def test_a_two_hop_path_with_an_inverse_hop_answers_as_the_joins_do(
    tmp_path: Path, metric: str, expected: object
) -> None:
    assert value(execute_measure(*fixture(tmp_path), request(metric, interest()))) == expected


def test_a_one_predicate_fact_is_the_one_forward_hop(tmp_path: Path) -> None:
    query = compile_measure(*fixture(tmp_path), request("order_count", interest())).query  # type: ignore[union-attr]
    assert f"?member <{PLACED}> ?f ." in query


def test_an_inverse_hop_whose_predicate_is_not_functional_could_fan_out_and_is_refused(tmp_path: Path) -> None:
    result = execute_measure(*fixture(tmp_path, line={"inverseFunctional": True}), request("units", interest()))
    assert value(result) == ("refused", "fan_out_refused")


def test_the_guard_binds_every_hop(tmp_path: Path) -> None:
    compiled = compile_measure(*fixture(tmp_path), request("units", interest()))
    spec, source, query = compiled.spec, compiled.source, compiled.query  # type: ignore[union-attr]
    guard_measure_query(query, spec, source)
    assert f"?f <{LINE}> ?f1 ." in query
    turned = query.replace(f"?f <{LINE}> ?f1 .", f"?f1 <{LINE}> ?f .", 1)
    with pytest.raises(AdmissionError):
        guard_measure_query(turned, spec, source)


MAKER = SCHEMA + "maker"
VARIANTS["MAKERS"] = VARIANTS["LINES"] + ' id:P1 ex:maker "acme" . id:P2 ex:maker "zen" . id:P3 ex:maker "acme" .'


def by_maker(tmp_path: Path, product: dict[str, object] | None = None) -> tuple[Path, Path, Path]:
    catalog = copy.deepcopy(MEASURES)
    dimensions = catalog["dimensions"]
    assert isinstance(dimensions, dict)
    dimensions["maker"] = {"predicate": MAKER, "subject": "fact", "path": [{"predicate": PRODUCT}]}
    policy = {**POLICY, MAKER: {"functional": True, "datatypes": [XSD + "string"]}}
    if product is not None:
        policy[PRODUCT] = product
    return write_fixture(tmp_path, "MAKERS", policy=policy, measures=catalog)


def test_a_dimension_path_from_the_fact_groups_as_the_joins_do(tmp_path: Path) -> None:
    result = execute_measure(*by_maker(tmp_path), request("order_count", interest(), group_by="maker"))
    assert result["groups"] == [{"key": "acme", "value": 2}, {"key": "zen", "value": 2}]  # O1, O3 and O2, O5


def test_a_dimension_hop_that_could_reach_two_nodes_is_refused(tmp_path: Path) -> None:
    result = execute_measure(
        *by_maker(tmp_path, {"iriValued": True}), request("order_count", interest(), group_by="maker")
    )
    assert value(result) == ("refused", "fan_out_refused")


def test_the_guard_binds_every_dimension_hop(tmp_path: Path) -> None:
    compiled = compile_measure(*by_maker(tmp_path), request("order_count", interest(), group_by="maker"))
    spec, source, query = compiled.spec, compiled.source, compiled.query  # type: ignore[union-attr]
    guard_measure_query(query, spec, source)
    assert f"?f <{PRODUCT}> ?dh1 ." in query
    with pytest.raises(AdmissionError):
        guard_measure_query(query.replace(f"?f <{PRODUCT}> ?dh1 .", f"?dh1 <{PRODUCT}> ?f .", 1), spec, source)


def test_registration_probes_every_dimension_hop_the_catalog_relies_on(tmp_path: Path) -> None:
    metrics, sources, measures = by_maker(tmp_path)
    source = selected_source(load_catalog(metrics), load_sources(sources))
    assert (PRODUCT, "functional") in probed_declarations(source, load_measure_catalog(measures))


def scoped(tmp_path: Path, *, unscoped_fields: bool = False) -> tuple[Path, Path, Path]:
    """order_count on the orders dataset, lines on the lines dataset; maker and orders.amount are orders-side fields.

    With ``unscoped_fields``, maker declares no dataset and the filter is the undotted ``amount``.
    """
    catalog = copy.deepcopy(MEASURES)
    measures, dimensions = catalog["measures"], catalog["dimensions"]
    assert isinstance(measures, dict) and isinstance(dimensions, dict)
    measures["order_count"] = {"aggregate": "COUNT_FACTS", "fact": PLACED, "dataset": "orders"}
    measures["lines"] = {"aggregate": "COUNT_FACTS", "fact": PATH, "dataset": "lines"}
    dimensions["maker"] = {"predicate": MAKER, "subject": "fact", "path": [{"predicate": PRODUCT}], "dataset": "orders"}
    catalog["filterable"] = {"orders.amount": {"predicate": AMOUNT, "subject": "fact", "datatype": XSD + "decimal"}}
    if unscoped_fields:
        del dimensions["maker"]["dataset"]
        catalog["filterable"] = {"amount": catalog["filterable"]["orders.amount"]}
    policy = {**POLICY, LINE: {"functional": True}, MAKER: {"functional": True, "datatypes": [XSD + "string"]}}
    return write_fixture(tmp_path, "MAKERS", policy=policy, measures=catalog)


@pytest.mark.parametrize(
    ("group_by", "filters"),
    [("maker", []), (None, [{"dimension": "amount", "operator": "gt", "values": [1]}])],
    ids=["dimension", "filter"],
)
def test_a_fact_side_field_with_no_dataset_is_read_by_a_scoped_measure(
    tmp_path: Path, group_by: str | None, filters: list[object]
) -> None:
    read = request("order_count", interest(), group_by=group_by) | ({"filters": filters} if filters else {})
    result = execute_measure(*scoped(tmp_path, unscoped_fields=True), read)
    assert result["status"] == "ok", result


AMOUNT_OVER_ONE = {"dimension": "orders.amount", "operator": "gt", "values": [1]}


@pytest.mark.parametrize(
    ("metric", "group_by", "filters", "expected"),
    [
        ("lines", "maker", [], ("refused", "unreachable_dimension")),
        ("lines", None, [AMOUNT_OVER_ONE], ("refused", "undeclared_filter")),
        ("lines", "region", [], "ok"),
        ("order_count", "maker", [], "ok"),
        ("order_count", None, [AMOUNT_OVER_ONE], "ok"),
    ],
    ids=["other-dataset-dimension", "other-dataset-filter", "member-dimension", "own-dimension", "own-filter"],
)
def test_a_measure_reads_fact_side_fields_of_its_own_dataset_only(
    tmp_path: Path, metric: str, group_by: str | None, filters: list[object], expected: object
) -> None:
    read = request(metric, interest(), group_by=group_by) | ({"filters": filters} if filters else {})
    result = execute_measure(*scoped(tmp_path), read)
    assert (result["status"] if expected == "ok" else value(result)) == expected, result


def maker_filter(tmp_path: Path, product: dict[str, object] | None = None) -> tuple[Path, Path, Path]:
    metrics, sources, measures = by_maker(tmp_path, product)
    catalog = json.loads(measures.read_text())
    reached = {"predicate": MAKER, "subject": "fact", "datatype": XSD + "string", "path": [{"predicate": PRODUCT}]}
    catalog.setdefault("filterable", {})["products.maker"] = reached | {"dataset": "orders"}
    measures.write_text(json.dumps(catalog))
    return metrics, sources, measures


def by_filter(operator: str, *values: str, group_by: str | None = None) -> dict[str, object]:
    read = request("order_count", interest(), group_by=group_by)
    return read | {"filters": [{"dimension": "products.maker", "operator": operator, "values": list(values)}]}


@pytest.mark.parametrize(
    ("operator", "values", "expected"),
    [("equals", ("acme",), 2), ("notEquals", ("acme",), 2), ("equals", ("acme", "zen"), 4), ("equals", ("x",), 0)],
)
def test_a_filter_on_a_reached_field_reads_along_its_hops(
    tmp_path: Path, operator: str, values: tuple[str, ...], expected: int
) -> None:
    assert value(execute_measure(*maker_filter(tmp_path), by_filter(operator, *values))) == expected


def test_a_filter_hop_that_could_reach_two_nodes_is_refused(tmp_path: Path) -> None:
    result = execute_measure(*maker_filter(tmp_path, {"iriValued": True}), by_filter("equals", "acme"))
    assert value(result) == ("refused", "fan_out_refused")


@pytest.mark.parametrize("group_by", [None, "region"])
def test_the_guard_binds_every_filter_hop(tmp_path: Path, group_by: str | None) -> None:
    compiled = compile_measure(*maker_filter(tmp_path), by_filter("notEquals", "acme", group_by=group_by))
    assert isinstance(compiled, MeasureCompiled)
    spec, source, query = compiled.spec, compiled.source, compiled.query
    guard_measure_query(query, spec, source)
    hop = f"?f <{PRODUCT}> ?ph0_1 ."
    assert hop in query
    for tampered in (query.replace(hop, f"?ph0_1 <{PRODUCT}> ?f .", 1), query.replace(hop, "", 1)):
        with pytest.raises(AdmissionError):
            guard_measure_query(tampered, spec, source)


def test_a_reached_filter_is_declared_on_its_fact_dataset(tmp_path: Path) -> None:
    metrics, sources, measures = maker_filter(tmp_path)
    catalog = json.loads(measures.read_text())
    del catalog["filterable"]["products.maker"]["dataset"]
    measures.write_text(json.dumps(catalog))
    result = execute_measure(metrics, sources, measures, by_filter("equals", "acme"))
    assert (result["status"], result["code"]) == ("refused", "bad_definition")


def by_order_date(tmp_path: Path) -> tuple[Path, Path, Path]:
    catalog = copy.deepcopy(MEASURES)
    catalog["filterable"] = {
        "orders.order_date": {"predicate": ORDER_DATE, "subject": "fact", "datatype": XSD + "date"}
    }
    policy = {**POLICY, ORDER_DATE: {"functional": True, "datatypes": [XSD + "date"]}}
    return write_fixture(tmp_path, "TIMES", policy=policy, measures=catalog)


@pytest.mark.parametrize(
    ("operator", "day", "expected"),
    [("gte", "2026-04-01", 3), ("lt", "2026-04-10", 2), ("equals", "2026-04-15", 1), ("gte", "2026-13-01", None)],
)
def test_a_date_field_is_filterable_by_comparison(
    tmp_path: Path, operator: str, day: str, expected: int | None
) -> None:
    read = request("order_count", interest()) | {
        "filters": [{"dimension": "orders.order_date", "operator": operator, "values": [day]}]
    }
    result = execute_measure(*by_order_date(tmp_path), read)  # jazz orders: O1 03-31, O2 04-01, O3 04-15, O5 04-10
    assert value(result) == (expected if expected is not None else ("refused", "invalid_type"))
