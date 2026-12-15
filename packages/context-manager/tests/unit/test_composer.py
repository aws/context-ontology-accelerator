# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the parameterized-metric composer (Part A, SQL, typed body)."""

from __future__ import annotations

from dataclasses import replace

import pytest
import sqlglot
from coa_serve.tier1.composer.sql.composer import compose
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
    MetricMeasure,
    MetricParameter,
    Op,
    ParamType,
    Polarity,
    Read,
    RefusalReason,
    Relationship,
    ResolvedCall,
)

pytestmark = pytest.mark.unit

# The shared member family all these metrics are defined over.
_SPACE = MemberSpace(source_table="members", member_key="m.id", dimensions={"region": "m.region"})


def _assert_parses(sql: str) -> None:
    """The emitted SQL must be a syntactically valid single statement."""
    parsed = sqlglot.parse(sql, read="trino")
    assert len(parsed) == 1 and parsed[0] is not None, f"not a valid single statement: {sql}"


def _affinity_to() -> FragmentMetric:
    return FragmentMetric(
        name="affinity_to",
        joins=(Join(table="affinities", alias="a", on=(JoinOn("a.member_id", "m.id"),)),),
        filters=(
            Filter(column="a.topic_id", op=Op.EQ, param="topic"),
            Filter(column="a.score", op=Op.GT, param="threshold"),
        ),
        parameters={
            "topic": MetricParameter("topic", ParamType.ENTITY),
            "threshold": MetricParameter("threshold", ParamType.NUMBER, default=0.5, minimum=0, maximum=1),
        },
        measures={
            "orders": MetricMeasure(
                name="orders",
                agg=Agg.COUNT,
                joins=(Join(table="orders", alias="o", on=(JoinOn("o.member_id", "m.id"),)),),
            )
        },
    )


def _soccerfans() -> FragmentMetric:
    return FragmentMetric(name="soccerfans", filters=(Filter(column="m.segment", op=Op.EQ, value="soccerfan"),))


def _one(metric: FragmentMetric, params=None, **kw) -> ResolvedCall:
    return ResolvedCall(space=_SPACE, conditions=(Condition(metric=metric, params=params or {}),), **kw)


def _call(*conditions: Condition, **kw) -> ResolvedCall:
    return ResolvedCall(space=_SPACE, conditions=conditions, **kw)


# --- happy paths ------------------------------------------------------------


def test_members_read_default_threshold() -> None:
    r = compose(_one(_affinity_to(), {"topic": "jazz"}))
    assert isinstance(r, ComposeOk)
    assert r.sql.startswith("SELECT DISTINCT m.id")
    assert "FROM members m" in r.sql
    # A condition is an existence check correlated on the member key.
    assert "EXISTS (SELECT 1 FROM affinities a_0 WHERE a_0.member_id = m.id" in r.sql
    assert "a_0.topic_id = 'jazz'" in r.sql
    assert "a_0.score > CAST('0.5' AS DECIMAL(1, 1))" in r.sql  # default, typed for Athena (ATH-1)


def test_count_read() -> None:
    r = compose(_one(_affinity_to(), {"topic": "jazz"}, read=Read.COUNT))
    assert isinstance(r, ComposeOk)
    assert r.sql.startswith("SELECT COUNT(DISTINCT m.id) AS n")


def test_threshold_override() -> None:
    r = compose(_one(_affinity_to(), {"topic": "jazz", "threshold": 0.8}))
    assert isinstance(r, ComposeOk)
    assert "a_0.score > CAST('0.8' AS DECIMAL(1, 1))" in r.sql


def test_number_supplied_as_string_renders_unquoted() -> None:
    # Values arrive from the wire/storage as strings; a NUMBER param must still
    # render as an unquoted SQL number, not a quoted string literal.
    r = compose(_one(_affinity_to(), {"topic": "jazz", "threshold": "0.8"}))
    assert isinstance(r, ComposeOk)
    assert "a_0.score > CAST('0.8' AS DECIMAL(1, 1))" in r.sql
    assert "> '0.8'" not in r.sql  # never a varchar comparison


def test_stored_numeric_literal_renders_unquoted_for_ordering_op() -> None:
    # A stored literal arrives as a String; an ordering comparison must render it as a
    # number (age > 18), not a lexical string compare (age > '18').
    m = FragmentMetric(name="over18", filters=(Filter(column="m.age", op=Op.GT, value="18"),))
    r = compose(_one(m))
    assert isinstance(r, ComposeOk)
    assert "m_k0.age > 18" in r.sql and "'18'" not in r.sql


def test_stored_equality_literal_stays_string() -> None:
    # An EQ literal keeps its string form so a varchar category (zip = '90210') is not
    # broken into an integer compare.
    m = FragmentMetric(name="zip", filters=(Filter(column="m.zip", op=Op.EQ, value="90210"),))
    r = compose(_one(m))
    assert isinstance(r, ComposeOk)
    assert "m_k0.zip = '90210'" in r.sql


def test_non_finite_number_param_refused() -> None:
    # Decimal("nan")/("inf") parse without raising; a NUMBER param must still refuse them.
    for bad in ("nan", "inf", "-inf"):
        r = compose(_one(_affinity_to(), {"topic": "jazz", "threshold": bad}))
        assert isinstance(r, ComposeRefusal), bad
        assert r.reason is RefusalReason.OUT_OF_BOUNDS


@pytest.mark.parametrize("bad", [" 0.6", "0.6\n", "0.6 ", "0.6_0", "0.0_1", "\t1"])
def test_number_param_string_must_be_a_plain_decimal_token(bad: str) -> None:
    # The matcher hands compose sentence tokens; a padded or underscored token is not a number.
    r = compose(_one(_affinity_to(), {"topic": "jazz", "threshold": bad}))
    assert isinstance(r, ComposeRefusal), bad
    assert r.reason is RefusalReason.OUT_OF_BOUNDS


def test_measure_filter_scopes_the_aggregate() -> None:
    # A measure's filters scope the aggregate: SUM(CASE WHEN status = 'returned' THEN amount END),
    # so a measure parameter actually does something.
    m = FragmentMetric(
        name="buyers",
        joins=(Join("orders", "o", (JoinOn("o.mid", "m.id"),)),),
        measures={
            "spend": MetricMeasure(
                name="spend",
                agg=Agg.SUM,
                joins=(Join("orders", "o", (JoinOn("o.mid", "m.id"),)),),
                column="o.amount",
                parameters={"status": MetricParameter("status", ParamType.ENUM, allowed_values=("returned",))},
                filters=(Filter("o.status", Op.EQ, param="status"),),
            )
        },
    )
    call = ResolvedCall(
        space=_SPACE, conditions=(Condition(m),), measure="spend", measure_params={"status": "returned"}
    )
    r = compose(call)
    assert isinstance(r, ComposeOk)
    # The measure aggregates its own `o` join; the condition's `o` is only an EXISTS check.
    assert "SUM(CASE WHEN o_m.status = 'returned' THEN o_m.amount END) AS spend" in r.sql
    assert "EXISTS (SELECT 1 FROM orders o_0 WHERE o_0.mid = m.id)" in r.sql
    _assert_parses(r.sql)


def test_sum_grouped_by_fanning_join_dimension_refused() -> None:
    # Grouping by a one-to-many join dimension fans the rowset, so a SUM over an anchor
    # column would double-count — must refuse, not silently over-count.
    space = MemberSpace(
        source_table="members",
        member_key="m.id",
        dimensions={"city": "w.city"},
        dimension_joins={"city": Join("workouts", "w", (JoinOn("w.member_id", "m.id"),), Relationship.ONE_TO_MANY)},
    )
    m = FragmentMetric(name="ltv", measures={"ltv": MetricMeasure(name="ltv", agg=Agg.SUM, column="m.lifetime_value")})
    r = compose(ResolvedCall(space=space, conditions=(Condition(m),), measure="ltv", group_by="city"))
    assert isinstance(r, ComposeRefusal)
    assert r.reason is RefusalReason.FAN_OUT_RISK


def test_measure_with_groupby() -> None:
    r = compose(_one(_affinity_to(), {"topic": "jazz"}, measure="orders", group_by="region"))
    assert isinstance(r, ComposeOk)
    assert r.sql.startswith("SELECT m.region, COUNT(DISTINCT m.id) AS orders")
    # Measure join aliases are always suffixed (_m) so they can't collide with a condition
    # join on the same table.
    assert "JOIN orders o_m ON o_m.member_id = m.id" in r.sql
    assert "GROUP BY m.region" in r.sql


# --- refusals ---------------------------------------------------------------


def test_out_of_bounds_refused() -> None:
    r = compose(_one(_affinity_to(), {"topic": "jazz", "threshold": 5}))
    assert isinstance(r, ComposeRefusal)
    assert r.reason is RefusalReason.OUT_OF_BOUNDS


def test_unbound_required_param_refused() -> None:
    r = compose(_one(_affinity_to(), {}))  # topic has no default
    assert isinstance(r, ComposeRefusal)
    assert r.reason is RefusalReason.UNBOUND_PARAMETER


def test_unknown_dimension_refused() -> None:
    r = compose(_one(_affinity_to(), {"topic": "jazz"}, group_by="age"))
    assert isinstance(r, ComposeRefusal)
    assert r.reason is RefusalReason.UNKNOWN_DIMENSION


def test_unknown_measure_refused() -> None:
    r = compose(_one(_affinity_to(), {"topic": "jazz"}, measure="revenue"))
    assert isinstance(r, ComposeRefusal)
    assert r.reason is RefusalReason.UNKNOWN_MEASURE


def test_not_in_enum_refused() -> None:
    m = FragmentMetric(
        name="by_evidence",
        filters=(Filter(column="m.evidence", op=Op.EQ, param="evidence"),),
        parameters={"evidence": MetricParameter("evidence", ParamType.ENUM, allowed_values=("observed", "modeled"))},
    )
    r = compose(_one(m, {"evidence": "guessed"}))
    assert isinstance(r, ComposeRefusal)
    assert r.reason is RefusalReason.NOT_IN_ENUM


def test_no_conditions_is_all_members() -> None:
    # Zero conditions = all members ("how many customers"), not a refusal.
    r = compose(ResolvedCall(space=_SPACE, conditions=(), read=Read.COUNT))
    assert isinstance(r, ComposeOk)
    assert r.sql == "SELECT COUNT(DISTINCT m.id) AS n\nFROM members m"
    _assert_parses(r.sql)


def test_sum_measure_without_column_refused() -> None:
    m = _affinity_to()
    m.measures["spend"] = MetricMeasure(name="spend", agg=Agg.SUM)
    r = compose(_one(m, {"topic": "jazz"}, measure="spend"))
    assert isinstance(r, ComposeRefusal)
    assert r.reason is RefusalReason.BAD_DEFINITION


# --- fixed demographic, literal filter, injection safety --------------------


def test_fixed_demographic_literal_filter() -> None:
    r = compose(_one(FragmentMetric(name="soccerfans", filters=(Filter(column="m.gender", op=Op.EQ, value="F"),))))
    assert isinstance(r, ComposeOk)
    assert r.sql.startswith("SELECT DISTINCT m.id")
    assert "m_k0.gender = 'F'" in r.sql


def test_value_is_escaped_not_spliced() -> None:
    r = compose(_one(_affinity_to(), {"topic": "x' OR '1'='1"}))
    assert isinstance(r, ComposeOk)
    assert "'x'' OR ''1''=''1'" in r.sql


# --- fan-out guard for additive measures -----------------------------------


def test_sum_over_fanned_column_is_allowed() -> None:
    # SUM of the fanned table's own column, one fan → each joined row counted once.
    m = FragmentMetric(
        name="spend",
        measures={
            "spend": MetricMeasure(
                name="spend",
                agg=Agg.SUM,
                column="o.amount",
                joins=(Join(table="orders", alias="o", on=(JoinOn("o.member_id", "m.id"),)),),
            )
        },
    )
    r = compose(_one(m, measure="spend"))
    assert isinstance(r, ComposeOk)
    assert "SUM(o_m.amount) AS spend" in r.sql  # measure join alias always suffixed


def test_sum_over_member_column_with_a_fanning_condition_is_allowed() -> None:
    # The one-to-many condition is an EXISTS check, so it no longer fans the member rows.
    m = _affinity_to()
    m.measures["ltv"] = MetricMeasure(name="ltv", agg=Agg.SUM, column="m.lifetime_value")
    r = compose(_one(m, {"topic": "jazz"}, measure="ltv"))
    assert isinstance(r, ComposeOk)
    assert r.sql.startswith("SELECT SUM(m.lifetime_value) AS ltv\nFROM members m\nWHERE EXISTS (")


def test_sum_with_a_fanning_condition_and_a_fanning_measure_is_allowed() -> None:
    # The condition (affinities) is an EXISTS check, so only the measure's own join fans.
    m = _affinity_to()
    m.measures["spend"] = MetricMeasure(
        name="spend",
        agg=Agg.SUM,
        column="o.amount",
        joins=(Join(table="orders", alias="o", on=(JoinOn("o.member_id", "m.id"),)),),
    )
    r = compose(_one(m, {"topic": "jazz"}, measure="spend"))
    assert isinstance(r, ComposeOk)
    assert "SUM(o_m.amount) AS spend" in r.sql


def test_sum_over_a_fanned_column_with_a_second_fanning_join_refused() -> None:
    # Two one-to-many joins on the measure itself still multiply each other.
    m = FragmentMetric(
        name="spend",
        measures={
            "spend": MetricMeasure(
                name="spend",
                agg=Agg.SUM,
                column="o.amount",
                joins=(
                    Join(table="orders", alias="o", on=(JoinOn("o.member_id", "m.id"),)),
                    Join(table="visits", alias="v", on=(JoinOn("v.member_id", "m.id"),)),
                ),
            )
        },
    )
    r = compose(_one(m, measure="spend"))
    assert isinstance(r, ComposeRefusal)
    assert r.reason is RefusalReason.FAN_OUT_RISK


def test_sum_over_many_to_one_join_is_allowed() -> None:
    # A many_to_one lookup join does not fan, so SUM of an anchor column is safe.
    m = FragmentMetric(
        name="plan_value",
        joins=(
            Join(
                table="plans",
                alias="p",
                on=(JoinOn("p.id", "m.plan_id"),),
                relationship=Relationship.MANY_TO_ONE,
            ),
        ),
        measures={"ltv": MetricMeasure(name="ltv", agg=Agg.SUM, column="m.lifetime_value")},
    )
    r = compose(_one(m, measure="ltv"))
    assert isinstance(r, ComposeOk)
    assert "SUM(m.lifetime_value) AS ltv" in r.sql


# --- polarity ---------------------------------------------------------------


def test_exclude_condition_uses_correlated_not_exists() -> None:
    m = FragmentMetric(
        name="news_watchers",
        joins=(Join(table="views", alias="v", on=(JoinOn("v.member_id", "m.id"),)),),
        filters=(Filter(column="v.genre", op=Op.EQ, value="news"),),
    )
    r = compose(_call(Condition(m, polarity=Polarity.EXCLUDE)))
    assert isinstance(r, ComposeOk)
    # The subquery must have a FROM and correlate back to the anchor member — the
    # earlier `SELECT 1 JOIN ...` form had no FROM and did not parse.
    assert "NOT EXISTS (SELECT 1 FROM views v_0 WHERE v_0.member_id = m.id AND v_0.genre = 'news')" in r.sql
    _assert_parses(r.sql)


def _cutoff_affinity() -> FragmentMetric:
    """``_affinity_to`` with its threshold marked as an assert-only cutoff."""
    m = _affinity_to()
    t = m.parameters["threshold"]
    return replace(m, parameters={**m.parameters, "threshold": replace(t, omit_when_negated=True)})


def test_exclude_without_qualifier_denies_a_marked_cutoff_at_every_level() -> None:
    # "doesn't use Netflix": no Netflix row at all — not "no row above the default 0.5",
    # which would keep the weak-affinity members in the segment.
    r = compose(_call(Condition(_cutoff_affinity(), params={"topic": "netflix"}, polarity=Polarity.EXCLUDE)))
    assert isinstance(r, ComposeOk)
    assert "NOT EXISTS (SELECT 1 FROM affinities a_0 WHERE a_0.member_id = m.id AND a_0.topic_id = 'netflix')" in r.sql
    _assert_parses(r.sql)


def test_exclude_with_explicit_threshold_keeps_it() -> None:
    # "not HEAVY Netflix users": the qualifier set the cutoff, so only heavy users are excluded.
    cond = Condition(_cutoff_affinity(), params={"topic": "netflix", "threshold": 0.8}, polarity=Polarity.EXCLUDE)
    r = compose(_call(cond))
    assert isinstance(r, ComposeOk)
    assert "a_0.topic_id = 'netflix' AND a_0.score > CAST('0.8' AS DECIMAL(1, 1)))" in r.sql


def test_exclude_keeps_a_default_that_is_the_metrics_meaning() -> None:
    # "not big spenders" is "no invoice above 100", not "no invoice at all".
    big = FragmentMetric(
        name="big_spenders",
        joins=(Join(table="invoices", alias="i", on=(JoinOn("i.member_id", "m.id"),)),),
        filters=(Filter(column="i.total", op=Op.GT, param="min_total"),),
        parameters={"min_total": MetricParameter("min_total", ParamType.NUMBER, default=100)},
    )
    r = compose(_call(Condition(big, polarity=Polarity.EXCLUDE)))
    assert isinstance(r, ComposeOk)
    assert "NOT EXISTS (SELECT 1 FROM invoices i_0 WHERE i_0.member_id = m.id AND i_0.total > 100)" in r.sql


def test_include_without_qualifier_keeps_the_default_cutoff() -> None:
    r = compose(_one(_affinity_to(), {"topic": "netflix"}))
    assert isinstance(r, ComposeOk)
    assert "score > CAST('0.5' AS DECIMAL(1, 1))" in r.sql


def test_exclude_without_join_is_null_safe_negated_filter() -> None:
    # Excluding by the member's own column is a NULL-safe negated main-query filter (IS NOT
    # TRUE, so a NULL-gender member is kept), not a subquery and not a bare NOT (...).
    m = FragmentMetric(name="men", filters=(Filter(column="m.gender", op=Op.EQ, value="M"),))
    r = compose(_call(Condition(m, polarity=Polarity.EXCLUDE)))
    assert isinstance(r, ComposeOk)
    # Member attributes are checked per member (any of its rows), negated: NULL-safe,
    # since a NULL predicate is never true inside EXISTS.
    assert "NOT EXISTS (SELECT 1 FROM members m_k0 WHERE m_k0.id = m.id AND m_k0.gender = 'M')" in r.sql
    _assert_parses(r.sql)


def test_members_read_with_group_by_refused() -> None:
    # m.id would be neither aggregated nor grouped → invalid SQL; refuse instead.
    r = compose(_one(_affinity_to(), {"topic": "jazz"}, group_by="region"))
    assert isinstance(r, ComposeRefusal)
    assert r.reason is RefusalReason.BAD_DEFINITION


def test_filter_without_param_or_value_refused() -> None:
    m = FragmentMetric(name="broken", filters=(Filter(column="m.flag", op=Op.EQ),))  # neither param nor value
    r = compose(_one(m))
    assert isinstance(r, ComposeRefusal)
    assert r.reason is RefusalReason.BAD_DEFINITION


# --- multi-condition composition --------------------------------------------


def test_two_include_conditions_join_on_member() -> None:
    # "soccerfans interested in jazz": a demographic AND an affinity, on the member.
    r = compose(_call(Condition(_soccerfans()), Condition(_affinity_to(), {"topic": "jazz"}), read=Read.COUNT))
    assert isinstance(r, ComposeOk)
    assert r.sql.startswith("SELECT COUNT(DISTINCT m.id) AS n")
    assert "m_k0.segment = 'soccerfan'" in r.sql
    assert "a_1.topic_id = 'jazz'" in r.sql  # affinity is condition 1 → alias suffixed
    _assert_parses(r.sql)


def test_colliding_aliases_are_uniquified() -> None:
    # Two metrics both using alias "a" for different tables must not clash.
    one = FragmentMetric(
        name="likes_jazz",
        joins=(Join(table="affinities", alias="a", on=(JoinOn("a.member_id", "m.id"),)),),
        filters=(Filter(column="a.topic_id", op=Op.EQ, value="jazz"),),
    )
    two = FragmentMetric(
        name="in_apac",
        joins=(Join(table="assignments", alias="a", on=(JoinOn("a.member_id", "m.id"),)),),
        filters=(Filter(column="a.region", op=Op.EQ, value="APAC"),),
    )
    r = compose(_call(Condition(one), Condition(two), read=Read.COUNT))
    assert isinstance(r, ComposeOk)
    # Distinct aliases per condition; both tables present; no "a" collision.
    assert "FROM affinities a_0 WHERE a_0.member_id = m.id" in r.sql
    assert "FROM assignments a_1 WHERE a_1.member_id = m.id" in r.sql
    assert "a_0.topic_id = 'jazz'" in r.sql
    assert "a_1.region = 'APAC'" in r.sql
    _assert_parses(r.sql)


def test_include_plus_exclude_conditions() -> None:
    # "soccerfans interested in jazz but not news-watchers"
    news = FragmentMetric(
        name="news_watchers",
        joins=(Join(table="views", alias="v", on=(JoinOn("v.member_id", "m.id"),)),),
        filters=(Filter(column="v.genre", op=Op.EQ, value="news"),),
    )
    r = compose(
        _call(
            Condition(_affinity_to(), {"topic": "jazz"}),
            Condition(news, polarity=Polarity.EXCLUDE),
            read=Read.COUNT,
        )
    )
    assert isinstance(r, ComposeOk)
    assert "a_0.topic_id = 'jazz'" in r.sql
    assert "NOT EXISTS (SELECT 1 FROM views v_1 WHERE v_1.member_id = m.id AND v_1.genre = 'news')" in r.sql
    _assert_parses(r.sql)


def test_group_by_resolves_against_space_without_declaring_metric() -> None:
    # region is a member-space dimension, so grouping works even when no present
    # metric "declares" it — the durable fix the member-space model gives us.
    r = compose(_call(Condition(_affinity_to(), {"topic": "jazz"}), read=Read.COUNT, group_by="region"))
    assert isinstance(r, ComposeOk)
    assert "GROUP BY m.region" in r.sql
    _assert_parses(r.sql)


def test_covered_shapes_emit_valid_sql() -> None:
    # Guard the happy paths against future SQL-shape regressions.
    for call in (
        _one(_affinity_to(), {"topic": "jazz"}),
        _one(_affinity_to(), {"topic": "jazz"}, read=Read.COUNT),
        _one(_affinity_to(), {"topic": "jazz"}, measure="orders", group_by="region"),
    ):
        r = compose(call)
        assert isinstance(r, ComposeOk)
        _assert_parses(r.sql)


def test_a_parameter_type_the_composer_cannot_check_is_refused() -> None:
    # TIME_WINDOW has no validation or rendering: refusing beats binding an unchecked literal.
    metric = FragmentMetric(
        name="active_in",
        filters=(Filter("m.active_window", Op.EQ, param="window"),),
        parameters={"window": MetricParameter("window", ParamType.TIME_WINDOW)},
    )
    r = compose(_one(metric, {"window": "last week'; DROP TABLE x; --"}))
    assert isinstance(r, ComposeRefusal) and r.reason is RefusalReason.BAD_DEFINITION
