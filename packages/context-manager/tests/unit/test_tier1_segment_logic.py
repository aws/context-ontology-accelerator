# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""1 to 8 segment conditions in one flat AND or OR group, on count and measure reads.

The structured call takes ``segments[]`` plus an optional ``segmentLogic`` (``AND`` by default). The
ceiling is the catalog's server-owned ``max_segments`` (default 8); beyond it the call refuses
``unsupported_composition`` with 0 executions. Each segment stays one EXISTS on the entity key, so it
only selects members and never adds rows. Under OR the caller's segments form one parenthesised group;
query filters, row scope and a metric's mandatory filters stay AND-ed outside it. AND text is unchanged.
"""

from __future__ import annotations

import dataclasses

import pytest
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.measure_guard import measure_shape_error
from coa_serve.tier1.measure_sql import CompiledRead, compile_read
from coa_serve.tier1.metric_evaluate import evaluate_metrics
from coa_serve.tier1.metric_types import BoundSegment, ComposeRefusal, MetricRead, RefusalReason

from .test_metric_read_dialects import _trino
from .test_metric_read_sql import CATALOG, JAZZ

pytestmark = pytest.mark.unit


_JAZZ = BoundSegment("interested_in", {"topic": JAZZ, "threshold": 0.5, "evidence": "observed"})
_BUYERS = BoundSegment("buyers")
_CUSTOMERS = BoundSegment("account_type_is", {"kind": "customer"})
_WIRE = {
    "jazz": {"segment": "interested_in", "params": {"topic": JAZZ}},
    "buyers": {"segment": "buyers"},
    "customers": {"segment": "account_type_is", "params": {"kind": "customer"}},
}
_HEAD = (
    "SELECT SUM(f.amount) AS sum_value, COUNT(f.amount) AS value_count, COUNT(*) AS row_count,"
    " COUNT(DISTINCT f.order_id) AS fact_count\nFROM suite_d_fm.orders f\nWHERE "
)
_ACCOUNTS = (
    "EXISTS (SELECT 1 FROM suite_d_fm.customers s{i} WHERE s{i}.customer_id = f.customer_id"
    " AND s{i}.account_type = 'customer')"
)
_ORDERS = "EXISTS (SELECT 1 FROM suite_d_fm.orders s{i} WHERE s{i}.customer_id = f.customer_id)"
_INTERESTS = (
    "EXISTS (SELECT 1 FROM suite_d_fm.interests s{i} WHERE s{i}.customer_id = f.customer_id"
    " AND s{i}.topic = 'https://example.test/suite-d/id/topic/jazz' AND s{i}.score >= {t}"
    " AND s{i}.evidence = 'observed')"
)


def _read(*segments: BoundSegment, logic: str = "AND", metric: str = "sum_amount", **kw) -> MetricRead:
    return MetricRead("customer", metric, segments, segment_logic=logic, **kw)


def _sql(read: MetricRead, catalog=CATALOG, dialect: str = "POSTGRESQL") -> str:
    compiled = compile_read(read, catalog)
    assert isinstance(compiled, CompiledRead), compiled
    assert measure_shape_error(compiled.sql, catalog, dialect=dialect) is None
    return compiled.sql


def _request(*names: str, **kw) -> dict:
    return {"entity": "customer", "segments": [_WIRE[n] for n in names], "metrics": ["sum_amount"], **kw}


async def _never(sql: str) -> list[dict[str, object]]:
    raise AssertionError(f"executed: {sql}")


# --- binding --------------------------------------------------------------------------------


@pytest.mark.parametrize(("logic", "expected"), [(None, "AND"), ("AND", "AND"), ("OR", "OR")])
def test_three_segments_bind_with_their_logic(logic: str | None, expected: str) -> None:
    request = _request("jazz", "buyers", "customers", **({"segmentLogic": logic} if logic else {}))
    bound = bind_metric_request(request, CATALOG)
    assert isinstance(bound, MetricRead), bound
    assert len(bound.segments) == 3 and bound.segment_logic == expected


# an out-of-enum string is not_in_enum on every layer; a non-string is invalid_type.
@pytest.mark.parametrize(
    ("logic", "reason"),
    [
        ("or", RefusalReason.NOT_IN_ENUM),
        ("XOR", RefusalReason.NOT_IN_ENUM),
        ("", RefusalReason.NOT_IN_ENUM),
        (1, RefusalReason.INVALID_TYPE),
    ],
)
def test_an_unknown_segment_logic_is_refused(logic: object, reason: RefusalReason) -> None:
    bound = bind_metric_request(_request("jazz", "buyers", segmentLogic=logic), CATALOG)
    assert isinstance(bound, ComposeRefusal) and bound.reason is reason, bound


@pytest.mark.parametrize("logic", [["OR"], {"logic": "OR"}])
def test_a_container_segment_logic_is_invalid_type(logic: object) -> None:
    bound = bind_metric_request(_request("jazz", "buyers", segmentLogic=logic), CATALOG)
    assert isinstance(bound, ComposeRefusal) and bound.reason is RefusalReason.INVALID_TYPE, bound


def test_a_null_segment_logic_is_and() -> None:
    bound = bind_metric_request(_request("jazz", "buyers", segmentLogic=None), CATALOG)
    assert isinstance(bound, MetricRead) and bound.segment_logic == "AND", bound
    assert bound == bind_metric_request(_request("jazz", "buyers"), CATALOG)


def test_eight_segments_bind_and_nine_refuse_with_zero_executions() -> None:
    assert isinstance(bind_metric_request(_request(*["buyers"] * 8, segmentLogic="OR"), CATALOG), MetricRead)
    nine = bind_metric_request(_request(*["buyers"] * 9, segmentLogic="OR"), CATALOG)
    assert isinstance(nine, ComposeRefusal) and nine.reason is RefusalReason.UNSUPPORTED_COMPOSITION
    assert "8" in nine.detail


@pytest.mark.asyncio
async def test_nine_segments_through_evaluate_have_zero_executions() -> None:
    result = await evaluate_metrics(_request(*["buyers"] * 9), CATALOG, _never, guard=lambda _s: None)
    assert result.refusal is not None and result.refusal.reason is RefusalReason.UNSUPPORTED_COMPOSITION
    assert result.answer_executions == 0


def test_the_ceiling_is_the_catalogs_configured_limit() -> None:
    three = dataclasses.replace(CATALOG, max_segments=3)
    assert isinstance(bind_metric_request(_request("jazz", "buyers", "customers"), three), MetricRead)
    four = bind_metric_request(_request("jazz", "buyers", "customers", "buyers"), three)
    assert isinstance(four, ComposeRefusal) and four.reason is RefusalReason.UNSUPPORTED_COMPOSITION
    assert isinstance(compile_read(_read(_JAZZ, _BUYERS, _CUSTOMERS, _BUYERS), three), ComposeRefusal)


# --- compile: golden SQL ----------------------------------------------------------------------


def test_three_segments_under_and_are_three_anded_exists() -> None:
    sql = _sql(_read(_JAZZ, _BUYERS, _CUSTOMERS))
    assert sql == _HEAD + " AND ".join([_ACCOUNTS.format(i=0), _ORDERS.format(i=1), _INTERESTS.format(i=2, t="0.5")])


def test_two_segments_under_or_are_one_parenthesised_group() -> None:
    sql = _sql(_read(_JAZZ, _BUYERS, logic="OR"))
    assert sql == _HEAD + f"({_ORDERS.format(i=0)} OR {_INTERESTS.format(i=1, t='0.5')})"


def test_three_segments_under_or_are_one_group() -> None:
    sql = _sql(_read(_JAZZ, _BUYERS, _CUSTOMERS, logic="OR"))
    group = " OR ".join([_ACCOUNTS.format(i=0), _ORDERS.format(i=1), _INTERESTS.format(i=2, t="0.5")])
    assert sql == _HEAD + f"({group})"


def test_trino_or_group_types_its_numbers_and_passes_the_trino_shape_check() -> None:
    sql = _sql(_read(_JAZZ, _BUYERS, logic="OR"), _trino(CATALOG), "TRINO")
    typed = "CAST('0.5' AS DECIMAL(1, 1))"
    assert sql == _HEAD + f"({_ORDERS.format(i=0)} OR {_INTERESTS.format(i=1, t=typed)})"


def test_one_segment_under_or_is_the_and_text() -> None:
    assert compile_read(MetricRead("customer", "sum_amount", (_JAZZ,)), CATALOG).sql == _HEAD + _INTERESTS.format(
        i=0, t="0.5"
    )


def test_mandatory_filters_stay_anded_outside_the_or_group() -> None:
    sql = _sql(_read(_JAZZ, _BUYERS, logic="OR", metric="revenue"))
    group = f"({_ORDERS.format(i=0)} OR {_INTERESTS.format(i=1, t='0.5')})"
    assert sql == _HEAD + f"f.order_kind = 'sale' AND {group} AND {_ACCOUNTS.format(i=2)}"


def test_a_member_count_or_group_counts_members_once() -> None:
    sql = _sql(_read(_JAZZ, _BUYERS, logic="OR", metric="member_count"))
    assert sql.startswith(
        "SELECT COUNT(DISTINCT f.customer_id) AS member_count\nFROM suite_d_fm.customers f\nWHERE (EXISTS"
    )
    assert sql.count(" OR ") == 1 and sql.count("EXISTS") == 2


def test_a_grouped_or_read_keeps_the_grouping_sets_statement() -> None:
    sql = _sql(_read(_JAZZ, _BUYERS, logic="OR", group_by="customers.region"))
    assert "WHERE (EXISTS" in sql and "GROUP BY GROUPING SETS ((j0.region), ())" in sql


# --- the guard registers exactly the one flat OR group ----------------------------------------


def _or_sql() -> str:
    compiled = compile_read(_read(_JAZZ, _BUYERS, logic="OR"), CATALOG)
    assert isinstance(compiled, CompiledRead), compiled
    return compiled.sql


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.replace(" OR EXISTS", " OR f.amount > 0 OR EXISTS"),  # a non-EXISTS member of the group
        lambda s: s.replace("WHERE (", "WHERE ((").replace(
            "'observed'))",
            "'observed')) OR EXISTS (SELECT 1 FROM suite_d_fm.orders s9 WHERE s9.customer_id = f.customer_id))",
        ),  # a nested group: ((A OR B) OR C)
        lambda s: s.replace("WHERE (EXISTS", "WHERE NOT (EXISTS"),  # a negated group
        lambda s: s.replace("WHERE (", "WHERE f.amount > 0 AND ").replace("'observed'))", "'observed')"),  # bare OR
    ],
    ids=["non_exists_member", "nested_group", "negated_group", "top_level_or"],
)
def test_the_guard_refuses_any_other_boolean_shape(mutate) -> None:
    sql = _or_sql()
    assert measure_shape_error(sql, CATALOG) is None
    assert measure_shape_error(mutate(sql), CATALOG) is not None


def test_the_guard_refuses_an_or_group_beyond_the_ceiling() -> None:
    sql = _sql(_read(*([_BUYERS] * 3), logic="OR"))
    assert measure_shape_error(sql, dataclasses.replace(CATALOG, max_segments=2)) is not None
