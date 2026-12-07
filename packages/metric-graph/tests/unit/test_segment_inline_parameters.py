# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Single-row segment parameters become typed RDF terms without loosening the guard."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Literal, cast

import pytest
from measure_support import JAZZ, request, write_fixture
from rdflib.plugins.sparql.parserutils import CompValue

from coa_metric_graph.grammar import parse_body
from coa_metric_graph.guard import comparison_operands, filter_units, is_numeric_literal, node_items
from coa_metric_graph.measure_compiler import segment_lines
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure
from coa_metric_graph.models import AdmissionError, Condition, Metric, Parameter
from coa_metric_graph.sparql_parsing import query_algebra
from coa_metric_graph.values import bind, string_literal

PREDICATE = "https://example.test/schema/value"
DECIMAL = "http://www.w3.org/2001/XMLSchema#decimal"
INTERESTED = {"segment": "interested_in", "params": {"topic": JAZZ, "threshold": Decimal("0.8000000000000000001")}}


def condition(body: str, parameters: tuple[Parameter, ...], values: dict[str, object]) -> list[str]:
    metric = Metric(
        name="typed",
        source_id="demo",
        member="member",
        body=parse_body(body, "member", {item.name for item in parameters}, {PREDICATE}),
        parameters=parameters,
        presets=(),
    )
    return segment_lines(bind(metric, values, None), 2, "t_")


@pytest.mark.parametrize(
    ("parameter", "value", "expected"),
    [
        (Parameter(name="value", type="entity"), "https://example.test/id/target", "<https://example.test/id/target>"),
        (
            Parameter(name="value", type="number"),
            Decimal("0.8000000000000000001"),
            f'"0.8000000000000000001"^^<{DECIMAL}>',
        ),
        (Parameter(name="value", type="number"), Decimal("-0.00"), f'"-0.00"^^<{DECIMAL}>'),
        (
            Parameter(name="value", type="enum", allowed_values=('?member "\\\n\t',)),
            '?member "\\\n\t',
            string_literal('?member "\\\n\t'),
        ),
    ],
)
def test_segment_parameter_is_a_typed_triple_object(parameter: Parameter, value: object, expected: str) -> None:
    lines = condition(f"?member <{PREDICATE}> ?value .", (parameter,), {"value": value})
    assert lines == [f"?member <{PREDICATE}> {expected} ."]


@pytest.mark.parametrize("comparison", ["?score >= ?minimum", "?minimum <= ?score"])
def test_threshold_is_inline_exact_decimal_with_numeric_guard(comparison: str) -> None:
    lines = condition(
        f"?member <{PREDICATE}> ?score . FILTER ({comparison})",
        (Parameter(name="minimum", type="number"),),
        {"minimum": Decimal("0.8000000000000000001")},
    )
    assert len(lines) == 2
    assert "VALUES" not in " ".join(lines)
    assert "isNumeric(?t_c2_v2)" in lines[1]
    assert f'"0.8000000000000000001"^^<{DECIMAL}>' in lines[1]


def test_repeated_parameter_and_parameter_only_comparison_remain_bound() -> None:
    lines = condition(
        f"?member <{PREDICATE}> ?value . FILTER (?value >= ?minimum)",
        (Parameter(name="value", type="number"), Parameter(name="minimum", type="number")),
        {"value": Decimal("0.8"), "minimum": Decimal("0.7")},
    )
    assert lines == [
        f'?member <{PREDICATE}> "0.8"^^<{DECIMAL}> .',
        f'FILTER ("0.8"^^<{DECIMAL}> >= "0.7"^^<{DECIMAL}>)',
    ]


def assert_no_unguarded_mixed_constants(unit: object) -> None:
    numeric_guard: object = None
    comparison = unit
    if isinstance(unit, CompValue) and unit.name == "ConditionalAndExpression":
        parts = node_items(unit)
        guard = parts["expr"]
        assert isinstance(guard, CompValue) and guard.name == "Builtin_isNUMERIC"
        numeric_guard = node_items(guard)["arg"]
        comparisons = cast(list[object], parts["other"])
        assert len(comparisons) == 1
        comparison = comparisons[0]
    pair = comparison_operands(comparison)
    for nonnumeric, numeric in (pair, pair[::-1]):
        if not is_numeric_literal(nonnumeric) and is_numeric_literal(numeric):
            assert numeric_guard == nonnumeric, "Compiler emitted an unguarded mixed-type numeric comparison"


@pytest.mark.parametrize("kind", ["number", "entity", "enum"])
@pytest.mark.parametrize("numeric_operand", ["literal", "parameter"])
@pytest.mark.parametrize("reversed_operands", [False, True])
@pytest.mark.parametrize("operator", ["=", "!=", "<", "<=", ">", ">="])
def test_compiled_parameters_never_emit_unguarded_mixed_numeric_constants(
    kind: Literal["number", "entity", "enum"],
    numeric_operand: str,
    reversed_operands: bool,
    operator: str,
) -> None:
    value: Decimal | str = Decimal("10") if kind == "number" else "https://example.test/id/target"
    parameter = Parameter(
        name="value",
        type=kind,
        allowed_values=(str(value),) if kind == "enum" else (),
    )
    parameters = (parameter,)
    values: dict[str, object] = {"value": value}
    number = "10"
    if numeric_operand == "parameter":
        parameters += (Parameter(name="minimum", type="number"),)
        values["minimum"] = Decimal("10")
        number = "?minimum"
    left, right = (number, "?value") if reversed_operands else ("?value", number)
    lines = condition(
        f"?member <{PREDICATE}> ?score . FILTER ({left} {operator} {right})",
        parameters,
        values,
    )
    node: object = query_algebra(f"SELECT ?member WHERE {{ {' '.join(lines)} }}")
    while isinstance(node, CompValue) and node.name != "Filter":
        node = node_items(node)["p"]
    assert isinstance(node, CompValue) and node.name == "Filter"
    for unit in filter_units(node_items(node)["expr"]):
        assert_no_unguarded_mixed_constants(unit)


@pytest.mark.parametrize("metric", ["sum_amount", "member_count"])
@pytest.mark.parametrize("group_by", [None, "region"])
def test_non_numeric_parameter_numeric_filter_remains_false_and_guarded(
    tmp_path: Path,
    metric: str,
    group_by: str | None,
) -> None:
    segment = {
        "name": "mixed",
        "queryBackend": "SPARQL",
        "dataSourceId": "fm",
        "memberKey": "?member",
        "body": f"?member <{PREDICATE}> ?score . FILTER (?topic != ?threshold)",
        "parameters": {
            "topic": {"type": "entity", "binding": {"kind": "iri"}},
            "threshold": {"type": "number", "binding": {"kind": "literal", "datatype": DECIMAL}},
        },
    }
    metrics, sources, catalog = write_fixture(tmp_path, extra_predicates=(PREDICATE,), extra_segments=(segment,))
    selection = {"segment": "mixed", "params": {"topic": JAZZ, "threshold": Decimal("0.8")}}
    item = compile_measure(metrics, sources, catalog, request(metric, selection, group_by=group_by))
    false_filter = f'FILTER ("0"^^<{DECIMAL}> = "1"^^<{DECIMAL}>)'
    assert false_filter in item.query
    assert "VALUES" not in item.query
    guard_measure_query(item.query, item.spec, item.source)
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(item.query.replace(false_filter, ""), item.spec, item.source)
    assert caught.value.payload.code == "final_query_shape"


@pytest.mark.parametrize("value", ["relative", "https://example.test/id/> } UNION {", "https://example.test/id/%zz"])
def test_inline_entity_keeps_the_render_boundary_iri_validation(value: str) -> None:
    metric = Metric(
        name="entity",
        source_id="demo",
        member="member",
        body=parse_body(f"?member <{PREDICATE}> ?target .", "member", {"target"}, {PREDICATE}),
        parameters=(Parameter(name="target", type="entity"),),
        presets=(),
    )
    direct = Condition(metric=metric, values=(("target", value),))
    with pytest.raises(AdmissionError) as caught:
        segment_lines(direct, 0)
    assert caught.value.payload.code == "invalid_iri"


@pytest.mark.parametrize(
    ("metric", "group_by"),
    [("sum_amount", None), ("sum_amount", "region"), ("member_count", None), ("member_count", "region")],
)
def test_compiled_measure_inlines_parameters_on_every_side(tmp_path: Path, metric: str, group_by: str | None) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    item = compile_measure(metrics, sources, catalog, request(metric, INTERESTED, group_by=group_by))
    assert "VALUES" not in item.query
    assert f"<{JAZZ}>" in item.query
    assert f'"0.8000000000000000001"^^<{DECIMAL}>' in item.query
    guard_measure_query(item.query, item.spec, item.source)


@pytest.mark.parametrize(
    "replacement",
    ['"0.8000000000000000001"', '"0.8000000000000000001"^^<http://www.w3.org/2001/XMLSchema#double>', "0.8"],
)
def test_guard_rejects_inline_threshold_with_changed_type_or_precision(tmp_path: Path, replacement: str) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    item = compile_measure(metrics, sources, catalog, request("sum_amount", INTERESTED, group_by="region"))
    query = item.query.replace(f'"0.8000000000000000001"^^<{DECIMAL}>', replacement)
    assert query != item.query
    with pytest.raises(AdmissionError) as caught:
        guard_measure_query(query, item.spec, item.source)
    assert caught.value.payload.code == "final_query_shape"
