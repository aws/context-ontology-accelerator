# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The one check-order matrix (libs/common's test_filter_validation_matrix) through tier1's entry point.

Every case is sent as an EvaluateMetrics request with one segment and the case's filters, bound by
bind_metric_request and compiled by compile_read, on PostgreSQL and Trino. Its outcome must be the matrix's: the
refusal code, or "ok" when the statement compiles. tier1 calls coa_common.filter_options.validate itself, so
the matrix is the shared validator's; this file proves tier1 reaches it, with the catalog's fields as the
matrix declares them (region allows West, East and North; quantity allows 100 and 50).
"""

from __future__ import annotations

import dataclasses
import importlib.util
from pathlib import Path
from typing import Any

import pytest
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import ComposeRefusal, DatasetField, MeasureCatalog, MetricRead

from .test_metric_read_dialects import _trino
from .test_metric_read_sql import CATALOG

pytestmark = pytest.mark.unit

_MATRIX_PATH = Path(__file__).resolve().parents[4] / "libs/common/tests/unit/test_filter_validation_matrix.py"
_SPEC = importlib.util.spec_from_file_location("shared_filter_matrix", _MATRIX_PATH)
assert _SPEC is not None and _SPEC.loader is not None
MATRIX = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(MATRIX)


def _matrix_catalog() -> MeasureCatalog:
    """CATALOG with the matrix's fields: region and quantity carry its allowed values; amount is filterable."""
    customers, orders = CATALOG.datasets["customers"], CATALOG.datasets["orders"]
    region = dataclasses.replace(customers.fields["region"], allowed_values=("West", "East", "North"))
    amount = dataclasses.replace(orders.fields["amount"], filterable=True)
    quantity = DatasetField("quantity", "decimal", filterable=True, allowed_values=(100, 50))
    datasets = {
        **CATALOG.datasets,
        "customers": dataclasses.replace(customers, fields={**customers.fields, "region": region}),
        "orders": dataclasses.replace(orders, fields={**orders.fields, "amount": amount, "quantity": quantity}),
    }
    return dataclasses.replace(CATALOG, datasets=datasets)


def _outcome(filters: list[Any], catalog: MeasureCatalog) -> str:
    request = {
        "entity": "customer",
        "segments": [{"segment": "buyers"}],
        "metrics": ["sum_amount"],
        "filters": [MATRIX.mapped(f) for f in filters],
    }
    read = bind_metric_request(request, catalog)
    compiled = compile_read(read, catalog) if isinstance(read, MetricRead) else read
    if isinstance(compiled, ComposeRefusal):
        return str(compiled.reason)
    assert isinstance(compiled, CompiledRead)
    return "ok"


# tier1 answers the matrix as written; the upper-case seam spelling (EQ ...) is not_in_enum.


def _param(case: str, filters: list[Any], expected: str):
    return pytest.param(filters, expected, id=case)


_ALL = [
    *[_param(case, [entry], expected) for case, _rules, entry, expected in MATRIX.CASES],
    *[_param(case, filters, expected) for case, _rules, filters, expected in MATRIX.MULTI],
    *[_param(case, [entry], expected) for case, _rules, entry, expected in MATRIX.NUMERIC],
]


@pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
@pytest.mark.parametrize(("filters", "expected"), _ALL)
def test_tier1_answers_the_shared_matrix(filters: list[Any], expected: str, dialect: str) -> None:
    catalog = _matrix_catalog() if dialect == "POSTGRESQL" else _trino(_matrix_catalog())
    assert _outcome(filters, catalog) == expected


def test_the_matrix_is_the_shared_one() -> None:
    assert len(MATRIX.CASES) == 59


# The filter check's precedence among the request's other checks.

_NOSUCH = {"dimension": "customers.nosuch", "operator": "equals", "values": ["x"]}


def _bind(**request: Any):
    return bind_metric_request({"entity": "customer", "segments": [{"segment": "buyers"}], **request}, CATALOG)


def test_a_null_filters_member_is_no_filter_as_the_shared_reading_has_it() -> None:
    assert isinstance(_bind(metrics=["sum_amount"], filters=None), MetricRead)


@pytest.mark.parametrize(
    ("request_", "code"),
    [
        ({"metrics": ["nosuch"], "filters": [_NOSUCH]}, "unknown_metric"),
        ({"metrics": ["buyers"], "filters": [_NOSUCH]}, "wrong_kind"),
        ({"metrics": ["sum_amount", "avg_amount"], "filters": [_NOSUCH]}, "unsupported_composition"),
        ({"metrics": ["sum_amount"], "segments": [{"segment": "zz"}], "filters": [_NOSUCH]}, "unknown_metric"),
    ],
    ids=["unknown_metric", "segment_as_metric", "two_metrics", "unknown_segment"],
)
def test_the_metric_and_segment_checks_come_before_the_filter_check(request_: dict, code: str) -> None:
    refused = bind_metric_request({"entity": "customer", "segments": [{"segment": "buyers"}], **request_}, CATALOG)
    assert isinstance(refused, ComposeRefusal) and str(refused.reason) == code, refused


@pytest.mark.parametrize("read", [{"read": "count"}, {"metrics": ["member_count"]}], ids=["read_count", "member_count"])
def test_a_segment_free_count_with_an_undeclared_filter_stays_undeclared_filter(read: dict) -> None:
    refused = bind_metric_request({"entity": "customer", **read, "filters": [_NOSUCH]}, CATALOG)
    assert isinstance(refused, ComposeRefusal) and str(refused.reason) == "undeclared_filter", refused


def test_the_tier1_catalog_declares_the_matrix_fields_and_all_case_sets_are_present() -> None:
    catalog = _matrix_catalog()
    for name, field in MATRIX.FIELDS.items():
        dataset, _, column = name.partition(".")
        ours = catalog.datasets[dataset].fields[column]
        assert (ours.datatype, ours.filterable, tuple(ours.allowed_values)) == (
            field.datatype,
            field.filterable,
            tuple(field.allowed_values),
        ), name
    assert (len(MATRIX.CASES), len(MATRIX.MULTI), len(MATRIX.NUMERIC)) == (59, len(MATRIX.MULTI), len(MATRIX.NUMERIC))
    assert MATRIX.MULTI and MATRIX.NUMERIC
