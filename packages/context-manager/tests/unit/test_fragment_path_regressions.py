# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regressions for known gaps in the SQL fragment path (composer, binding, matcher, serving).

Covered: exact decimals, supplied values that no filter reads, registration-order ties,
mixed member spaces in one serving group, TIME_WINDOW parameters, and the COUNT measure grain.

Each test states the required behavior without choosing a repair. Findings whose
behavior is not settled yet are strict xfails, so a repair turns them into a failure
that forces the marker off.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from coa_common.fragment_contract import structural_errors
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.fragment_serve import group_definitions
from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.matcher.spacy.binding import as_number
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, match
from coa_serve.tier1.metric_types import (
    Agg,
    ComposeOk,
    ComposeRefusal,
    Condition,
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricDefinition,
    MetricMeasure,
    MetricParameter,
    Op,
    ParamType,
    Read,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.values import MappingValueResolver

pytestmark = pytest.mark.unit

_SPACE = MemberSpace(source_table="scores_members", member_key="m.member_id")
_EXACT = "6.0000000000000000001"
# The composed text runs as is on Athena, which reads a bare decimal as DOUBLE, so it is typed.
_EXACT_TYPED = "CAST('6.0000000000000000001' AS DECIMAL(20, 19))"


def _scored(**param) -> FragmentMetric:
    return FragmentMetric(
        name="scored",
        joins=(Join("scores", "s", (JoinOn("s.member_id", "m.member_id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("s.score", Op.GTE, param="threshold"),),
        parameters={"threshold": MetricParameter("threshold", ParamType.NUMBER, **param)},
    )


def _compose(metric: FragmentMetric, params: dict) -> ComposeOk | ComposeRefusal:
    return compose(ResolvedCall(space=_SPACE, conditions=(Condition(metric, params=params),), read=Read.MEMBERS))


# --- exact decimals end to end, never float --------------------------------------


def test_supplied_decimal_renders_exactly() -> None:
    composed = _compose(_scored(), {"threshold": _EXACT})
    assert isinstance(composed, ComposeOk), composed
    assert f">= {_EXACT_TYPED}" in composed.sql


def test_default_decimal_renders_exactly() -> None:
    composed = _compose(_scored(default=_EXACT), {})
    assert isinstance(composed, ComposeOk), composed
    assert f">= {_EXACT_TYPED}" in composed.sql


def test_small_decimal_is_not_rendered_in_exponent_form() -> None:
    # Trino types an exponent literal as DOUBLE; a fixed-point literal stays DECIMAL.
    composed = _compose(_scored(), {"threshold": "0.0000001"})
    assert isinstance(composed, ComposeOk), composed
    assert ">= CAST('0.0000001' AS DECIMAL(7, 7))" in composed.sql


@pytest.mark.parametrize(
    ("value", "scale"), [("-0.0000001", "DECIMAL(7, 7)"), ("-6.0000000000000000001", "DECIMAL(20, 19)")]
)
def test_negative_decimal_renders_exactly(value: str, scale: str) -> None:
    composed = _compose(_scored(), {"threshold": value})
    assert isinstance(composed, ComposeOk), composed
    assert f">= CAST('{value}' AS {scale})" in composed.sql


@pytest.mark.parametrize(
    ("value", "scale"),
    [
        ("12345678901234567890123456789.123", "DECIMAL(32, 3)"),
        ("0.12345678901234567890123456789012345678", "DECIMAL(38, 38)"),
        ("-1234567890123456789012345678901234567.8", "DECIMAL(38, 1)"),
    ],
)
def test_long_decimal_is_not_rounded(value: str, scale: str) -> None:
    # Python's default Decimal context has 28 digits; Trino DECIMAL allows 38.
    composed = _compose(_scored(), {"threshold": value})
    assert isinstance(composed, ComposeOk), composed
    assert f">= CAST('{value}' AS {scale})" in composed.sql


def test_negative_stored_literal_renders_exactly() -> None:
    metric = FragmentMetric(name="above", filters=(Filter("m.score", Op.GT, value="-0.0000001"),))
    composed = _compose(metric, {})
    assert isinstance(composed, ComposeOk), composed
    assert "> CAST('-0.0000001' AS DECIMAL(7, 7))" in composed.sql


def test_matched_number_token_is_exact() -> None:
    assert as_number(_EXACT) == Decimal(_EXACT)


def test_contract_compares_default_and_bounds_exactly() -> None:
    fragment = {
        "memberKey": "m.member_id",
        "filters": [{"column": "m.score", "op": "GTE", "param": "threshold"}],
        "parameters": [{"name": "threshold", "type": "NUMBER", "defaultValue": _EXACT, "maximum": "6"}],
    }
    assert any("outside" in e for e in structural_errors(fragment))


# --- a supplied value the metric never consumes is refused ------------------------


def test_unconsumed_supplied_key_is_refused() -> None:
    composed = _compose(_scored(), {"threshold": "6", "treshold": "7"})
    assert isinstance(composed, ComposeRefusal)


def test_declared_but_unfiltered_key_is_refused() -> None:
    metric = _scored()
    metric = FragmentMetric(
        name=metric.name,
        joins=metric.joins,
        filters=metric.filters,
        parameters={**metric.parameters, "unused": MetricParameter("unused", ParamType.NUMBER)},
    )
    composed = _compose(metric, {"threshold": "6", "unused": "1"})
    assert isinstance(composed, ComposeRefusal)


def test_preset_binding_a_measure_parameter_still_composes() -> None:
    # The fragment contract admits preset keys that bind measure parameters; they do not
    # filter the cohort, so they must not make the preset unservable.
    metric = FragmentMetric(
        name="scored",
        joins=_scored().joins,
        filters=_scored().filters,
        parameters=_scored().parameters,
        measures={
            "spend": MetricMeasure(
                name="spend",
                agg=Agg.SUM,
                column="s.amount",
                parameters={"min_amount": MetricParameter("min_amount", ParamType.NUMBER)},
            )
        },
    )
    composed = _compose(metric, {"threshold": "9", "min_amount": "100"})
    assert isinstance(composed, ComposeOk), composed


# --- the matched metric must not depend on registration order ----------------------


def _bought_like(name: str) -> FragmentMetric:
    return FragmentMetric(
        name=name,
        joins=(Join("facts", "f", (JoinOn("f.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("f.category", Op.EQ, param="cat"),),
        parameters={"cat": MetricParameter("cat", ParamType.ENTITY, entity_class="category")},
    )


@pytest.mark.parametrize("names", [("bought", "returned"), ("returned", "bought")])
def test_equal_length_trigger_is_order_independent(names: tuple[str, str]) -> None:
    space = MemberSpace(source_table="members", member_key="m.id")

    def registry(first: str, second: str) -> MetricRegistry:
        reg = MetricRegistry(space, MappingValueResolver({"toys": "category"}))
        return reg.add(_bought_like(first), triggers=("got",)).add(_bought_like(second), triggers=("got",))

    question = "members who got toys"
    assert isinstance(match(question, registry(*names)), MatchDecline)


# --- one serving group never mixes different member-space declarations -------------


@pytest.mark.xfail(
    strict=True, raises=AssertionError, reason="open: rejecting or splitting a mixed group is not decided yet"
)
def test_group_members_share_one_member_space() -> None:
    def definition(name: str, city_column: str) -> MetricDefinition:
        space = MemberSpace(source_table="people", member_key="p.person_id", dimensions={"city": city_column})
        return MetricDefinition(
            metric_id=name,
            name=name,
            data_source_id="ds-1",
            fragment=_bought_like(name),
            member_space=space,
        )

    groups = group_definitions([definition("visited", "p.city"), definition("attended", "p.region")])
    assert all(d.member_space == group[0].member_space for group in groups for d in group)


# --- TIME_WINDOW has no declared semantics: refused, not passed through ------------


def test_time_window_parameter_is_refused() -> None:
    metric = FragmentMetric(
        name="recent_event",
        joins=(Join("events", "e", (JoinOn("e.person_id", "m.member_id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("e.occurred_at", Op.GTE, param="window"),),
        parameters={"window": MetricParameter("window", ParamType.TIME_WINDOW)},
    )
    assert isinstance(_compose(metric, {"window": "last 30 days"}), ComposeRefusal)


# --- COUNT measures count distinct members (pinned until the measure grain is named) --


def test_count_measure_counts_distinct_members_regardless_of_column() -> None:
    metric = FragmentMetric(
        name="ordered",
        measures={"orders": MetricMeasure(name="orders", agg=Agg.COUNT, column="o.order_id")},
    )
    call = ResolvedCall(space=_SPACE, conditions=(Condition(metric),), read=Read.COUNT, measure="orders")
    composed = compose(call)
    assert isinstance(composed, ComposeOk), composed
    assert "COUNT(DISTINCT m.member_id)" in composed.sql
