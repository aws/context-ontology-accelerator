# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Reachability before the filters, and allowedFilters only narrows.

The metric's dataset must reach the entity (step 2), and each segment must select the
read's entity from a dataset that reaches it (step 3), before any filter is read. So a bad filter cannot hide
incompatible_member or unreachable_dimension.

A filter is allowed only on a field that its dataset declares filterable AND, when the metric
lists allowedFilters, that the list holds. allowedFilters never makes a field filterable.
"""

from __future__ import annotations

import dataclasses

import pytest
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_types import DatasetRelationship, MetricRead

from .test_metric_read_sql import CATALOG

pytestmark = pytest.mark.unit

_NOSUCH = {"dimension": "customers.nosuch", "operator": "equals", "values": ["x"]}
_REGION = {"dimension": "customers.region", "operator": "equals", "values": ["West"]}
_PRODUCT = {"dimension": "orders.product", "operator": "equals", "values": ["https://example.test/p"]}
_AMOUNT = {"dimension": "orders.amount", "operator": "gt", "values": [1]}


def _code(request: dict, catalog=CATALOG) -> str:
    read = bind_metric_request({"entity": "customer", **request}, catalog)
    if isinstance(read, MetricRead):
        read = compile_read(read, catalog)
    return "ok" if isinstance(read, CompiledRead) else str(read.reason)


# --- the dataset reaches the entity, before any filter ----------------------------------------------------


@pytest.mark.parametrize(
    ("request_", "code"),
    [
        (
            {"metrics": ["sum_amount"], "segments": [{"segment": "normal_rheumatoid_factor"}], "filters": [_NOSUCH]},
            "incompatible_member",
        ),
        (
            {
                "metrics": ["sum_amount"],
                "segments": [{"segment": "order_kind_is", "params": {"kind": "sale"}}],
                "filters": [_NOSUCH],
            },
            "incompatible_member",
        ),
        (
            {"metrics": ["reach_count"], "segments": [{"segment": "buyers"}], "filters": [_NOSUCH]},
            "unreachable_dimension",
        ),
    ],
    ids=["segment_of_another_entity", "row_scope_segment", "metric_dataset_does_not_reach_the_entity"],
)
def test_reachability_comes_before_the_filters(request_: dict, code: str) -> None:
    assert _code(request_) == code


@pytest.mark.parametrize(
    ("request_", "code"),
    [
        ({"metrics": ["sum_amount"], "segments": [{"segment": "normal_rheumatoid_factor"}]}, "incompatible_member"),
        ({"metrics": ["reach_count"], "segments": [{"segment": "buyers"}]}, "unreachable_dimension"),
    ],
    ids=["segment_of_another_entity", "metric_dataset_does_not_reach_the_entity"],
)
def test_the_same_codes_without_a_filter(request_: dict, code: str) -> None:
    assert _code(request_) == code


# --- a filter needs a filterable field, and allowedFilters only narrows ----------------------------------


def _listing(*fields: str):
    """CATALOG whose sum_amount lists allowedFilters ``fields``."""
    metric = dataclasses.replace(CATALOG.metrics["sum_amount"], allowed_filters=tuple(fields))
    return dataclasses.replace(CATALOG, metrics={**CATALOG.metrics, "sum_amount": metric})


_BUYERS = {"metrics": ["sum_amount"], "segments": [{"segment": "buyers"}]}


def test_allowed_filters_never_make_a_field_filterable() -> None:
    # orders.amount is not declared filterable; listing it does not make it so
    assert _code({**_BUYERS, "filters": [_AMOUNT]}, _listing("orders.amount")) == "undeclared_filter"


def test_allowed_filters_narrow_the_filterable_fields() -> None:
    # orders.product is filterable, but the metric lists only customers.region
    assert _code({**_BUYERS, "filters": [_PRODUCT]}, _listing("customers.region")) == "undeclared_filter"


def test_a_listed_filterable_field_is_served() -> None:
    assert _code({**_BUYERS, "filters": [_REGION]}, _listing("customers.region")) == "ok"


def test_with_no_list_every_filterable_field_is_served() -> None:
    assert _code({**_BUYERS, "filters": [_PRODUCT]}) == "ok"
    assert _code({**_BUYERS, "filters": [_AMOUNT]}) == "undeclared_filter"


# --- The compiler's order among the reach and groupBy checks --------

_MANAGED = DatasetRelationship("orders_to_managers", "orders", "customers", ("store_id",), ("customer_id",))
_AMBIGUOUS = dataclasses.replace(CATALOG, relationships=(_MANAGED, *CATALOG.relationships))


# the segments, their reach included, are step 3, before groupBy (step 4). The shared validator answers the
# segment's ambiguous path first; an earlier expectation was undeclared_dimension (a ruling is requested).
@pytest.mark.parametrize("filters", [[], [_NOSUCH]], ids=["no_filter", "with_a_bad_filter"])
def test_the_shared_order_answers_the_segments_ambiguous_path_before_an_undeclared_group_by(filters: list) -> None:
    request = {**_BUYERS, "groupBy": [{"field": "customers.nosuch"}], "filters": filters}
    assert _code(request, _AMBIGUOUS) == "ambiguous_join_path"


def test_an_ambiguous_metric_path_alone_is_ambiguous_join_path_before_a_bad_filter() -> None:
    assert _code({**_BUYERS, "filters": [_NOSUCH]}, _AMBIGUOUS) == "ambiguous_join_path"
