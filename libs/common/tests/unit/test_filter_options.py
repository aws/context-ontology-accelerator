# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One reading of an EvaluateMetrics filter on every layer (filter_contract, Cube's idiom).

A filter is ``{dimension, operator, values}``. ``equals`` with several values means any of them, ``notEquals``
none of them, and ``gt``/``gte``/``lt``/``lte`` take exactly one value. The list holds 1 to 50 values. The legacy
``{field, op, value}`` form is read as one value until every served client sends the new form.
"""

from __future__ import annotations

import ast
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from coa_common import filter_options
from coa_common.filter_options import MAX_VALUES, Filter, FilterError, read_filter
from coa_common.governed_model.datasets import Field

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        ({"dimension": "housemates.dma", "operator": "equals", "values": ["Lakeside"]}, ("equals", ("Lakeside",))),
        ({"dimension": "housemates.dma", "operator": "equals", "values": ["A", "B"]}, ("equals", ("A", "B"))),
        ({"dimension": "housemates.dma", "operator": "notEquals", "values": ["A", "B"]}, ("notEquals", ("A", "B"))),
        ({"dimension": "t.n", "operator": "gte", "values": [Decimal("0.5")]}, ("gte", (Decimal("0.5"),))),
        ({"dimension": "t.n", "operator": "lt", "values": [3]}, ("lt", (3,))),
        ({"field": "housemates.dma", "op": "eq", "value": "A"}, ("equals", ("A",))),
        ({"field": "housemates.dma", "op": "ne", "value": "A"}, ("notEquals", ("A",))),
        ({"field": "t.n", "op": "gt", "value": 2}, ("gt", (2,))),
    ],
)
def test_both_forms_read_as_one_filter(entry: dict[str, object], expected: tuple[str, tuple[object, ...]]) -> None:
    read = read_filter(entry)
    assert isinstance(read, Filter) and (read.operator, read.values) == expected
    assert read.dimension == entry.get("dimension", entry.get("field"))


def test_fifty_values_are_read() -> None:
    values = [f"v{i}" for i in range(MAX_VALUES)]
    assert MAX_VALUES == 50
    assert read_filter({"dimension": "d.f", "operator": "equals", "values": values}).values == tuple(values)


def test_a_bool_is_a_value_whose_type_the_binder_checks() -> None:
    """The reading checks shape; whether true suits the dimension is checked against its datatype."""
    assert read_filter({"dimension": "c.is_test", "operator": "equals", "values": [False]}).values == (False,)


def test_the_value_cap_counts_values_as_submitted() -> None:
    """51 entries are over the cap even when they repeat one value, as for conditions."""
    with pytest.raises(FilterError) as raised:
        read_filter({"dimension": "d.f", "operator": "equals", "values": ["A"] * 51})
    assert raised.value.code == "unsupported_composition"


@pytest.mark.parametrize(
    ("entry", "code"),
    [
        ({"dimension": "d.f", "operator": "equals", "values": []}, "invalid_shape"),
        ({"dimension": "d.f", "operator": "equals", "values": "A"}, "invalid_shape"),
        ({"dimension": "d.f", "operator": "equals", "values": [["A"]]}, "invalid_shape"),
        ({"dimension": "d.f", "operator": "equals", "values": [None]}, "invalid_shape"),
        ({"dimension": "d.f", "operator": "gt", "values": [1, 2]}, "invalid_shape"),
        ({"dimension": "d.f", "operator": "lte", "values": []}, "invalid_shape"),
        ({"dimension": "d.f", "operator": "equals", "values": [f"v{i}" for i in range(51)]}, "unsupported_composition"),
        ({"dimension": "d.f", "operator": "eq", "values": ["A"]}, "not_in_enum"),
        ({"dimension": "d.f", "operator": "EQUALS", "values": ["A"]}, "not_in_enum"),
        ({"dimension": "d.f", "operator": 1, "values": ["A"]}, "invalid_type"),
        ({"dimension": 7, "operator": "equals", "values": ["A"]}, "invalid_shape"),
        ({"dimension": "d.f", "values": ["A"]}, "invalid_shape"),
        ({"dimension": "d.f", "operator": "equals", "values": ["A"], "logic": "OR"}, "undeclared_field"),
        ({"dimension": "d.f", "operator": "equals", "values": ["A"], "field": "d.f"}, "invalid_shape"),
        ({"field": "d.f", "op": "equals", "value": "A"}, "not_in_enum"),
        ({"field": "d.f", "op": "eq", "value": ["A", "B"]}, "invalid_shape"),
        ({"field": "d.f", "op": "eq"}, "invalid_shape"),
        ("housemates.dma = A", "invalid_shape"),
    ],
    ids=[
        "empty",
        "not-a-list",
        "nested-list",
        "null-value",
        "gt-two",
        "lte-none",
        "fifty-one",
        "legacy-op-in-new",
        "upper-case",
        "operator-type",
        "dimension-type",
        "no-operator",
        "extra-member",
        "mixed-forms",
        "new-op-in-legacy",
        "legacy-list",
        "legacy-no-value",
        "not-an-object",
    ],
)
def test_an_unreadable_filter_is_refused_with_its_code(entry: object, code: str) -> None:
    with pytest.raises(FilterError) as raised:
        read_filter(entry)
    assert raised.value.code == code


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity")])
def test_a_non_finite_number_is_invalid_type(value: object) -> None:
    """NaN and infinities are no filter value, as tier1 already says (invalid_type)."""
    with pytest.raises(FilterError) as raised:
        read_filter({"dimension": "d.f", "operator": "equals", "values": [value]})
    assert raised.value.code == "invalid_type"


@pytest.mark.parametrize(
    "entry",
    [
        {"dimension": "d.f", "operator": "eq", "values": []},
        {"dimension": "d.f", "operator": "eq", "values": [None]},
        {"dimension": "d.f", "operator": "eq", "values": "A"},
        {"dimension": "d.f", "operator": 7, "values": [["A"]]},
    ],
    ids=["empty", "null", "not-a-list", "nested"],
)
def test_the_shape_is_checked_before_the_operator(entry: dict[str, object]) -> None:
    """The contract's check order puts shape first, so a bad list beats a bad operator."""
    with pytest.raises(FilterError) as raised:
        read_filter(entry)
    assert raised.value.code == "invalid_shape"


FIELDS = {
    "h.dma": Field("dma", "string", "dma", filterable=True, allowed_values=("Lakeside", "Metro East")),
    "h.qty": Field("qty", "integer", "qty", filterable=True),
    "h.vip": Field("vip", "boolean", "vip", filterable=True),
    "h.score": Field("score", "decimal", "score", filterable=True),
    "h.hidden": Field("hidden", "integer", "hidden"),
}


def _code(entry: dict[str, Any]) -> str:
    with pytest.raises(FilterError) as raised:
        read_filter(entry, FIELDS)
    return raised.value.code


@pytest.mark.parametrize(
    ("entry", "code"),
    [
        ({"dimension": "h.nosuch", "operator": "equals", "values": []}, "invalid_shape"),
        ({"dimension": "h.nosuch", "operator": "like", "values": ["2"]}, "undeclared_filter"),
        ({"dimension": "h.hidden", "operator": "equals", "values": ["2"]}, "undeclared_filter"),
        ({"dimension": "h.hidden", "operator": "equals", "values": [2]}, "undeclared_filter"),
        ({"field": "h.hidden", "op": "eq", "value": "2"}, "undeclared_filter"),
        ({"dimension": "h.dma", "operator": "like", "values": [5]}, "not_in_enum"),
        ({"dimension": "h.dma", "operator": "equals", "values": [5]}, "invalid_type"),
        ({"dimension": "h.dma", "operator": "equals", "values": ["Hill Country"]}, "not_in_enum"),
        ({"dimension": "h.dma", "operator": "equals", "values": [5, "Hill Country"]}, "invalid_type"),
        ({"dimension": "h.qty", "operator": "equals", "values": ["2"]}, "invalid_type"),
        ({"dimension": "h.qty", "operator": "equals", "values": [Decimal("2.0")]}, "invalid_type"),
        ({"dimension": "h.qty", "operator": "gt", "values": [True]}, "invalid_type"),
        ({"dimension": "h.vip", "operator": "equals", "values": ["true"]}, "invalid_type"),
        ({"dimension": "h.vip", "operator": "equals", "values": [1]}, "invalid_type"),
        ({"dimension": "h.score", "operator": "gt", "values": ["0.5"]}, "invalid_type"),
        ({"dimension": "h.score", "operator": "gt", "values": [float("nan")]}, "invalid_type"),
    ],
    ids=[
        "shape-before-field",
        "field-before-operator",
        "hidden-string",
        "hidden-number",
        "hidden-legacy",
        "operator-before-type",
        "type",
        "allowed",
        "type-before-allowed",
        "string-for-integer",
        "2.0-for-integer",
        "bool-for-integer",
        "string-for-boolean",
        "1-for-boolean",
        "string-for-decimal",
        "nan",
    ],
)
def test_the_filter_check_order_with_the_governed_fields(entry: dict[str, Any], code: str) -> None:
    """Shape, field (undeclared_filter, whatever the value), operator, value type (no coercion), allowed."""
    assert _code(entry) == code


@pytest.mark.parametrize(
    "entry",
    [
        {"dimension": "h.dma", "operator": "equals", "values": ["Lakeside", "Metro East"]},
        {"dimension": "h.qty", "operator": "gte", "values": [2]},
        {"dimension": "h.vip", "operator": "equals", "values": [False]},
        {"dimension": "h.score", "operator": "lt", "values": [Decimal("0.5")]},
        {"field": "h.dma", "op": "ne", "value": "Lakeside"},
    ],
)
def test_a_value_of_the_fields_type_and_allowed_values_reads(entry: dict[str, Any]) -> None:
    assert isinstance(read_filter(entry, FIELDS), Filter)


@pytest.mark.parametrize(
    ("entries", "code"),
    [
        (
            [
                {"dimension": "h.qty", "operator": "equals", "values": ["2"]},
                {"dimension": "h.nosuch", "operator": "equals", "values": [2]},
            ],
            "undeclared_filter",
        ),
        (
            [
                {"dimension": "h.nosuch", "operator": "equals", "values": [2]},
                {"dimension": "h.dma", "operator": "equals", "values": []},
            ],
            "invalid_shape",
        ),
        (
            [
                {"dimension": "h.dma", "operator": "equals", "values": ["Hill Country"]},
                {"dimension": "h.qty", "operator": "equals", "values": ["2"]},
            ],
            "invalid_type",
        ),
        (
            [
                {"dimension": "h.qty", "operator": "equals", "values": ["2"]},
                {"dimension": "h.dma", "operator": "like", "values": ["Lakeside"]},
            ],
            "not_in_enum",
        ),
    ],
    ids=["field-before-a-later-type", "shape-before-an-earlier-field", "type-before-an-earlier-allowed", "operator"],
)
def test_each_step_runs_across_all_filters_before_the_next(entries: list[dict[str, Any]], code: str) -> None:
    """The check order runs step by step across every filter, so a later filter's earlier step wins."""
    with pytest.raises(FilterError) as raised:
        filter_options.read_filters(entries, FIELDS)
    assert raised.value.code == code


def test_read_filters_reads_every_filter_in_order() -> None:
    entries = [{"dimension": "h.qty", "operator": "gt", "values": [2]}, {"field": "h.vip", "op": "eq", "value": True}]
    assert [(f.dimension, f.operator, f.values) for f in filter_options.read_filters(entries, FIELDS)] == [
        ("h.qty", "gt", (2,)),
        ("h.vip", "equals", (True,)),
    ]


@pytest.mark.parametrize(
    "module",
    ["filter_options", "filter_conformance", "request_validation", "request_conformance", "segment_options", "flags"],
)
def test_the_shared_readers_import_only_the_standard_library(module: str) -> None:
    """The graph prototype loads these files from the checkout, without coa_common's package __init__ (it needs
    boto3), so each imports only the standard library and its sibling readers."""
    source = Path(filter_options.__file__).with_name(f"{module}.py")
    imported = set()
    for node in ast.walk(ast.parse(source.read_text())):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            assert node.module in ("flags", "segment_options", "filter_options"), node.module
    assert imported <= set(sys.stdlib_module_names) | {"__future__"}, imported - set(sys.stdlib_module_names)


@pytest.mark.parametrize(
    ("allowed", "value", "code"),
    [
        ((Decimal("0.1"),), 0.1, None),
        ((0.1,), Decimal("0.10"), None),
        ((Decimal("0.1"),), 0.30000000000000004, "not_in_enum"),
        ((Decimal("2"),), True, "invalid_type"),
        ((100,), 100, None),
        ((100,), 100.0, None),
        ((100,), Decimal("100.00"), None),
        ((100,), Decimal("1E+2"), None),
        ((Decimal("100.00"),), 100, None),
        ((100,), Decimal("100.01"), "not_in_enum"),
    ],
    ids=[
        "float-as-written",
        "decimal-for-float",
        "near-miss",
        "bool-is-no-number",
        "100",
        "100.0",
        "100.00",
        "1e2",
        "allowed-100.00",
        "100.01",
    ],
)
def test_allowed_numbers_compare_as_the_decimals_written(
    allowed: tuple[object, ...], value: object, code: str | None
) -> None:
    """A JSON number is the decimal it is written as, so 0.1 matches 0.1 whatever its Python type."""
    fields = {"t.n": Field("n", "decimal", "n", filterable=True, allowed_values=allowed)}
    refusal = filter_options.validate([{"dimension": "t.n", "operator": "equals", "values": [value]}], fields)
    assert (refusal and refusal.code) == code


@pytest.mark.parametrize(
    ("value", "scale", "code"),
    [
        (Decimal("1E+400"), None, None),
        (10**400, None, None),
        (Decimal("-1E+400"), 2, None),
        (Decimal("1.50"), 2, None),
        (Decimal("1.500"), 2, None),
        (Decimal("1.005"), 2, "invalid_type"),
        (0.125, 2, "invalid_type"),
        (Decimal("sNaN"), None, "invalid_type"),
        (Decimal("NaN"), None, "invalid_type"),
        (float("inf"), None, "invalid_type"),
    ],
    ids=[
        "1e400",
        "10**400",
        "-1e400-scale-2",
        "1.50-scale-2",
        "1.500-scale-2",
        "1.005-scale-2",
        "0.125-scale-2",
        "snan",
        "nan",
        "inf",
    ],
)
def test_a_decimal_is_checked_against_its_fields_scale_not_the_float_range(
    value: object, scale: int | None, code: str | None
) -> None:
    """Values stay exact decimals; 1e400 is finite, and a declared scale bounds the
    digits after the point (1.500 is 1.5); a signaling NaN is a refusal, never an exception."""
    fields = {"t.n": Field("n", "decimal", "n", filterable=True, scale=scale)}
    refusal = filter_options.validate([{"dimension": "t.n", "operator": "gt", "values": [value]}], fields)
    assert (refusal and refusal.code) == code


TIME_FIELDS = {
    "c.since": Field("since", "date", "since", filterable=True),
    "c.seen": Field("seen", "dateTime", "seen", filterable=True),
    "c.at": Field("at", "dateTimeStamp", "at", filterable=True),
    "c.region": Field("region", "string", "region", filterable=True, allowed_values=("West",)),
}


@pytest.mark.parametrize(
    ("dimension", "value", "code"),
    [
        ("c.since", "2026-10-01", None),
        ("c.since", "2026-13-01", "invalid_type"),
        ("c.since", "2026-02-30", "invalid_type"),
        ("c.since", "20261001", "invalid_type"),
        ("c.since", "2026-10-01T00:00:00", "invalid_type"),
        ("c.seen", "2026-10-01T08:30:00", None),
        ("c.seen", "2026-10-01T25:00:00", "invalid_type"),
        ("c.seen", "2026-10-01T08:30:00+02:00", "invalid_type"),
        ("c.seen", "yesterday", "invalid_type"),
        ("c.at", "2026-10-01T08:30:00+02:00", None),
        ("c.at", "2026-10-01T08:30:00Z", None),
        ("c.at", "2026-10-01T08:30:00", "invalid_type"),
    ],
)
def test_date_and_time_text_must_parse_as_its_fields_type(dimension: str, value: str, code: str | None) -> None:
    """Step 4 parses date and time text as tier1 does: an ISO date, a dateTime without an
    offset, a dateTimeStamp with one. A date that does not parse is invalid_type before any engine."""
    refusal = filter_options.validate([{"dimension": dimension, "operator": "equals", "values": [value]}], TIME_FIELDS)
    assert (refusal and refusal.code) == code


def test_a_bad_date_is_a_type_error_before_a_later_filters_allowed_values() -> None:
    """Step 4 across all filters comes before step 5, so the bad date wins over Mars."""
    filters = [
        {"dimension": "c.since", "operator": "equals", "values": ["2026-13-01"]},
        {"dimension": "c.region", "operator": "equals", "values": ["Mars"]},
    ]
    refusal = filter_options.validate(filters, TIME_FIELDS)
    assert refusal is not None and refusal.code == "invalid_type"


@pytest.mark.parametrize(
    ("dimension", "value", "code"),
    [
        ("c.seen", "2026-10-01T08:30:00.250", None),
        ("c.seen", "20261001T083000", "invalid_type"),
        ("c.seen", "2026-W40-4T08:30:00", "invalid_type"),
        ("c.seen", "2026-10-01T08:30", "invalid_type"),
        ("c.seen", "2026-10-01 08:30:00", "invalid_type"),
        ("c.since", "2026-W40-4", "invalid_type"),
        ("c.since", "2026-274", "invalid_type"),
        ("c.at", "2026-10-01T08:30:00.5+05:30", None),
        ("c.at", "20261001T083000Z", "invalid_type"),
        ("c.at", "2026-10-01T08:30:00+0530", "invalid_type"),
        ("c.at", "2026-10-01T08:30Z", "invalid_type"),
    ],
)
def test_only_the_iso_extended_and_rfc3339_forms_are_dates_and_times(
    dimension: str, value: str, code: str | None
) -> None:
    """A date is YYYY-MM-DD and a date-time is RFC 3339; compact and week forms are refused."""
    refusal = filter_options.validate([{"dimension": dimension, "operator": "equals", "values": [value]}], TIME_FIELDS)
    assert (refusal and refusal.code) == code


@pytest.mark.parametrize(
    ("datatype", "precision", "scale", "value", "code"),
    [
        ("double", None, None, Decimal("1E+400"), "invalid_type"),
        ("double", None, None, Decimal("1E+300"), None),
        ("double", None, None, 10**400, "invalid_type"),
        ("decimal", None, None, Decimal("1E+400"), None),
        ("decimal", 5, 2, Decimal("123.45"), None),
        ("decimal", 5, 2, Decimal("1234.5"), "invalid_type"),
        ("decimal", 5, 2, Decimal("100.000"), None),
        ("decimal", 5, None, Decimal("123456"), "invalid_type"),
        ("decimal", 5, 2, Decimal("-999.99"), None),
    ],
    ids=[
        "double-1e400",
        "double-1e300",
        "double-10**400",
        "decimal-1e400",
        "5,2-123.45",
        "5,2-1234.5",
        "5,2-100.000",
        "5-123456",
        "5,2--999.99",
    ],
)
def test_the_fields_type_governs_a_number(
    datatype: str, precision: int | None, scale: int | None, value: object, code: str | None
) -> None:
    """A double must be finite in float64; a decimal is exact against its precision and scale."""
    field = Field("n", datatype, "n", filterable=True, precision=precision, scale=scale)
    refusal = filter_options.validate([{"dimension": "t.n", "operator": "gt", "values": [value]}], {"t.n": field})
    assert (refusal and refusal.code) == code


def test_the_members_ceiling_is_the_most_rows_a_source_registers() -> None:
    from coa_common import request_validation
    from coa_common.governed_model.sources import MAX_ROWS

    assert request_validation.MAX_MEMBERS == MAX_ROWS
