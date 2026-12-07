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


def _soccermoms() -> FragmentMetric:
    return FragmentMetric(name="soccermoms", filters=(Filter(column="m.segment", op=Op.EQ, value="soccermom"),))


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


def test_measure_with_groupby() -> None:
    r = compose(_one(_affinity_to(), {"topic": "jazz"}, measure="orders", group_by="region"))
    assert isinstance(r, ComposeOk)
    assert r.sql.startswith("SELECT m.region, COUNT(DISTINCT m.id) AS orders")
    # Measure join aliases are always suffixed (_m) so they can't collide with a condition
    # join on the same table.
    assert "JOIN orders o_m ON o_m.member_id = m.id" in r.sql
    assert "GROUP BY m.region" in r.sql


def test_no_conditions_is_all_members() -> None:
    # Zero conditions = all members ("how many customers"), not a refusal.
    r = compose(ResolvedCall(space=_SPACE, conditions=(), read=Read.COUNT))
    assert isinstance(r, ComposeOk)
    assert r.sql == "SELECT COUNT(DISTINCT m.id) AS n\nFROM members m"
    _assert_parses(r.sql)


def test_fixed_demographic_literal_filter() -> None:
    r = compose(_one(FragmentMetric(name="soccermoms", filters=(Filter(column="m.gender", op=Op.EQ, value="F"),))))
    assert isinstance(r, ComposeOk)
    assert r.sql.startswith("SELECT DISTINCT m.id")
    assert "m_k0.gender = 'F'" in r.sql


def test_sum_over_member_column_with_a_fanning_condition_is_allowed() -> None:
    # The one-to-many condition is an EXISTS check, so it no longer fans the member rows.
    m = _affinity_to()
    m.measures["ltv"] = MetricMeasure(name="ltv", agg=Agg.SUM, column="m.lifetime_value")
    r = compose(_one(m, {"topic": "jazz"}, measure="ltv"))
    assert isinstance(r, ComposeOk)
    assert r.sql.startswith("SELECT SUM(m.lifetime_value) AS ltv\nFROM members m\nWHERE EXISTS (")


def test_two_include_conditions_join_on_member() -> None:
    # "soccermoms interested in jazz": a demographic AND an affinity, on the member.
    r = compose(_call(Condition(_soccermoms()), Condition(_affinity_to(), {"topic": "jazz"}), read=Read.COUNT))
    assert isinstance(r, ComposeOk)
    assert r.sql.startswith("SELECT COUNT(DISTINCT m.id) AS n")
    assert "m_k0.segment = 'soccermom'" in r.sql
    assert "a_1.topic_id = 'jazz'" in r.sql  # affinity is condition 1 → alias suffixed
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


# --- composed shapes and refusals -----------------------------------------


_NEWS = FragmentMetric(
    name="news_watchers",
    joins=(Join(table="views", alias="v", on=(JoinOn("v.member_id", "m.id"),)),),
    filters=(Filter(column="v.genre", op=Op.EQ, value="news"),),
)
_ORDERS = Join(table="orders", alias="o", on=(JoinOn("o.member_id", "m.id"),))
_SPEND = MetricMeasure(name="spend", agg=Agg.SUM, column="o.amount", joins=(_ORDERS,))
_LTV = MetricMeasure(name="ltv", agg=Agg.SUM, column="m.lifetime_value")


def _with_measure(metric: FragmentMetric, measure: MetricMeasure) -> FragmentMetric:
    return replace(metric, measures={**metric.measures, measure.name: measure})


def _cutoff_affinity() -> FragmentMetric:
    """``_affinity_to`` with its threshold marked as an assert-only cutoff."""
    m = _affinity_to()
    t = m.parameters["threshold"]
    return replace(m, parameters={**m.parameters, "threshold": replace(t, omit_when_negated=True)})


@pytest.mark.parametrize(
    ("call", "present", "absent"),
    [
        pytest.param(
            _one(_affinity_to(), {"topic": "jazz", "threshold": 0.8}),
            ["a_0.score > CAST('0.8' AS DECIMAL(1, 1))"],
            [],
            id="threshold-override",
        ),
        # Values arrive from the wire/storage as strings; a NUMBER param still renders as a number, never a varchar.
        pytest.param(
            _one(_affinity_to(), {"topic": "jazz", "threshold": "0.8"}),
            ["a_0.score > CAST('0.8' AS DECIMAL(1, 1))"],
            ["> '0.8'"],
            id="number-supplied-as-string-renders-unquoted",
        ),
        # A stored literal is a String; an ordering comparison renders it as a number (age > 18), not age > '18'.
        pytest.param(
            _one(FragmentMetric(name="over18", filters=(Filter(column="m.age", op=Op.GT, value="18"),))),
            ["m_k0.age > 18"],
            ["'18'"],
            id="stored-numeric-literal-renders-unquoted-for-ordering-op",
        ),
        # An EQ literal keeps its string form so a varchar category (zip = '90210') is not an integer compare.
        pytest.param(
            _one(FragmentMetric(name="zip", filters=(Filter(column="m.zip", op=Op.EQ, value="90210"),))),
            ["m_k0.zip = '90210'"],
            [],
            id="stored-equality-literal-stays-string",
        ),
        pytest.param(
            _one(_affinity_to(), {"topic": "x' OR '1'='1"}),
            ["'x'' OR ''1''=''1'"],
            [],
            id="value-is-escaped-not-spliced",
        ),
        # SUM of the fanned table's own column, one fan: each joined row counted once (measure alias suffixed).
        pytest.param(
            _one(FragmentMetric(name="spend", measures={"spend": _SPEND}), measure="spend"),
            ["SUM(o_m.amount) AS spend"],
            [],
            id="sum-over-fanned-column-is-allowed",
        ),
        # The condition (affinities) is an EXISTS check, so only the measure's own join fans.
        pytest.param(
            _one(_with_measure(_affinity_to(), _SPEND), {"topic": "jazz"}, measure="spend"),
            ["SUM(o_m.amount) AS spend"],
            [],
            id="sum-with-a-fanning-condition-and-a-fanning-measure-is-allowed",
        ),
        # A many_to_one lookup join does not fan, so SUM of an anchor column is safe.
        pytest.param(
            _one(
                FragmentMetric(
                    name="plan_value",
                    joins=(Join("plans", "p", (JoinOn("p.id", "m.plan_id"),), Relationship.MANY_TO_ONE),),
                    measures={"ltv": _LTV},
                ),
                measure="ltv",
            ),
            ["SUM(m.lifetime_value) AS ltv"],
            [],
            id="sum-over-many-to-one-join-is-allowed",
        ),
        # The subquery has a FROM and correlates back to the anchor member (the old `SELECT 1 JOIN ...` did not parse).
        pytest.param(
            _call(Condition(_NEWS, polarity=Polarity.EXCLUDE)),
            ["NOT EXISTS (SELECT 1 FROM views v_0 WHERE v_0.member_id = m.id AND v_0.genre = 'news')"],
            [],
            id="exclude-condition-uses-correlated-not-exists",
        ),
        # "doesn't use Netflix": no Netflix row at all, not "no row above the default 0.5".
        pytest.param(
            _call(Condition(_cutoff_affinity(), params={"topic": "netflix"}, polarity=Polarity.EXCLUDE)),
            ["NOT EXISTS (SELECT 1 FROM affinities a_0 WHERE a_0.member_id = m.id AND a_0.topic_id = 'netflix')"],
            [],
            id="exclude-without-qualifier-denies-a-marked-cutoff-at-every-level",
        ),
        # "not HEAVY Netflix users": the qualifier set the cutoff, so only heavy users are excluded.
        pytest.param(
            _call(
                Condition(_cutoff_affinity(), params={"topic": "netflix", "threshold": 0.8}, polarity=Polarity.EXCLUDE)
            ),
            ["a_0.topic_id = 'netflix' AND a_0.score > CAST('0.8' AS DECIMAL(1, 1)))"],
            [],
            id="exclude-with-explicit-threshold-keeps-it",
        ),
        # "not big spenders" is "no invoice above 100", not "no invoice at all".
        pytest.param(
            _call(
                Condition(
                    FragmentMetric(
                        name="big_spenders",
                        joins=(Join(table="invoices", alias="i", on=(JoinOn("i.member_id", "m.id"),)),),
                        filters=(Filter(column="i.total", op=Op.GT, param="min_total"),),
                        parameters={"min_total": MetricParameter("min_total", ParamType.NUMBER, default=100)},
                    ),
                    polarity=Polarity.EXCLUDE,
                )
            ),
            ["NOT EXISTS (SELECT 1 FROM invoices i_0 WHERE i_0.member_id = m.id AND i_0.total > 100)"],
            [],
            id="exclude-keeps-a-default-that-is-the-metrics-meaning",
        ),
        pytest.param(
            _one(_affinity_to(), {"topic": "netflix"}),
            ["score > CAST('0.5' AS DECIMAL(1, 1))"],
            [],
            id="include-without-qualifier-keeps-the-default-cutoff",
        ),
        # A member's own column is checked per member, negated: NULL-safe (a NULL-gender member is kept).
        pytest.param(
            _call(
                Condition(
                    FragmentMetric(name="men", filters=(Filter(column="m.gender", op=Op.EQ, value="M"),)),
                    polarity=Polarity.EXCLUDE,
                )
            ),
            ["NOT EXISTS (SELECT 1 FROM members m_k0 WHERE m_k0.id = m.id AND m_k0.gender = 'M')"],
            [],
            id="exclude-without-join-is-null-safe-negated-filter",
        ),
        # Two metrics both using alias "a" for different tables get distinct aliases per condition.
        pytest.param(
            _call(
                Condition(
                    FragmentMetric(
                        name="likes_jazz",
                        joins=(Join(table="affinities", alias="a", on=(JoinOn("a.member_id", "m.id"),)),),
                        filters=(Filter(column="a.topic_id", op=Op.EQ, value="jazz"),),
                    )
                ),
                Condition(
                    FragmentMetric(
                        name="in_apac",
                        joins=(Join(table="assignments", alias="a", on=(JoinOn("a.member_id", "m.id"),)),),
                        filters=(Filter(column="a.region", op=Op.EQ, value="APAC"),),
                    )
                ),
                read=Read.COUNT,
            ),
            [
                "FROM affinities a_0 WHERE a_0.member_id = m.id",
                "FROM assignments a_1 WHERE a_1.member_id = m.id",
                "a_0.topic_id = 'jazz'",
                "a_1.region = 'APAC'",
            ],
            [],
            id="colliding-aliases-are-uniquified",
        ),
        # "soccermoms interested in jazz but not news-watchers"
        pytest.param(
            _call(
                Condition(_affinity_to(), {"topic": "jazz"}),
                Condition(_NEWS, polarity=Polarity.EXCLUDE),
                read=Read.COUNT,
            ),
            [
                "a_0.topic_id = 'jazz'",
                "NOT EXISTS (SELECT 1 FROM views v_1 WHERE v_1.member_id = m.id AND v_1.genre = 'news')",
            ],
            [],
            id="include-plus-exclude-conditions",
        ),
        # region is a member-space dimension, so grouping works even when no present metric declares it.
        pytest.param(
            _call(Condition(_affinity_to(), {"topic": "jazz"}), read=Read.COUNT, group_by="region"),
            ["GROUP BY m.region"],
            [],
            id="group-by-resolves-against-space-without-declaring-metric",
        ),
    ],
)
def test_composes_to(call: ResolvedCall, present: list[str], absent: list[str]) -> None:
    """The composed SQL is one valid statement with these terms and none of the absent ones."""
    r = compose(call)
    assert isinstance(r, ComposeOk)
    for term in present:
        assert term in r.sql
    for term in absent:
        assert term not in r.sql
    _assert_parses(r.sql)


@pytest.mark.parametrize(
    ("call", "reason"),
    [
        # Out of bounds, non-finite (Decimal("nan") parses without raising), or a padded or underscored token.
        *[
            pytest.param(
                _one(_affinity_to(), {"topic": "jazz", "threshold": bad}),
                RefusalReason.OUT_OF_BOUNDS,
                id=f"threshold-{bad!r}",
            )
            for bad in (5, "nan", "inf", "-inf", " 0.6", "0.6\n", "0.6 ", "0.6_0", "0.0_1", "\t1")
        ],
        pytest.param(_one(_affinity_to(), {}), RefusalReason.UNBOUND_PARAMETER, id="unbound-required-param"),
        pytest.param(
            _one(_affinity_to(), {"topic": "jazz"}, group_by="age"),
            RefusalReason.UNKNOWN_DIMENSION,
            id="unknown-dimension",
        ),
        pytest.param(
            _one(_affinity_to(), {"topic": "jazz"}, measure="revenue"),
            RefusalReason.UNKNOWN_MEASURE,
            id="unknown-measure",
        ),
        pytest.param(
            _one(
                FragmentMetric(
                    name="by_evidence",
                    filters=(Filter(column="m.evidence", op=Op.EQ, param="evidence"),),
                    parameters={
                        "evidence": MetricParameter("evidence", ParamType.ENUM, allowed_values=("observed", "modeled"))
                    },
                ),
                {"evidence": "guessed"},
            ),
            RefusalReason.NOT_IN_ENUM,
            id="not-in-enum",
        ),
        pytest.param(
            _one(
                _with_measure(_affinity_to(), MetricMeasure(name="spend", agg=Agg.SUM)),
                {"topic": "jazz"},
                measure="spend",
            ),
            RefusalReason.BAD_DEFINITION,
            id="sum-measure-without-column",
        ),
        # m.id would be neither aggregated nor grouped: invalid SQL.
        pytest.param(
            _one(_affinity_to(), {"topic": "jazz"}, group_by="region"),
            RefusalReason.BAD_DEFINITION,
            id="members-read-with-group-by",
        ),
        pytest.param(
            _one(FragmentMetric(name="broken", filters=(Filter(column="m.flag", op=Op.EQ),))),
            RefusalReason.BAD_DEFINITION,
            id="filter-without-param-or-value",
        ),
        # TIME_WINDOW has no validation or rendering: refusing beats binding an unchecked literal.
        pytest.param(
            _one(
                FragmentMetric(
                    name="active_in",
                    filters=(Filter("m.active_window", Op.EQ, param="window"),),
                    parameters={"window": MetricParameter("window", ParamType.TIME_WINDOW)},
                ),
                {"window": "last week'; DROP TABLE x; --"},
            ),
            RefusalReason.BAD_DEFINITION,
            id="a-parameter-type-the-composer-cannot-check",
        ),
        # Grouping by a one-to-many join dimension fans the rowset, so a SUM over an anchor column would double-count.
        pytest.param(
            ResolvedCall(
                space=MemberSpace(
                    source_table="members",
                    member_key="m.id",
                    dimensions={"city": "w.city"},
                    dimension_joins={
                        "city": Join("workouts", "w", (JoinOn("w.member_id", "m.id"),), Relationship.ONE_TO_MANY)
                    },
                ),
                conditions=(Condition(FragmentMetric(name="ltv", measures={"ltv": _LTV})),),
                measure="ltv",
                group_by="city",
            ),
            RefusalReason.FAN_OUT_RISK,
            id="sum-grouped-by-fanning-join-dimension",
        ),
        # Two one-to-many joins on the measure itself still multiply each other.
        pytest.param(
            _one(
                FragmentMetric(
                    name="spend",
                    measures={
                        "spend": replace(
                            _SPEND,
                            joins=(_ORDERS, Join(table="visits", alias="v", on=(JoinOn("v.member_id", "m.id"),))),
                        )
                    },
                ),
                measure="spend",
            ),
            RefusalReason.FAN_OUT_RISK,
            id="sum-over-a-fanned-column-with-a-second-fanning-join",
        ),
    ],
)
def test_refused(call: ResolvedCall, reason: RefusalReason) -> None:
    r = compose(call)
    assert isinstance(r, ComposeRefusal), call
    assert r.reason is reason


@pytest.mark.parametrize(
    "table",
    [
        "members; DROP TABLE members",
        "members) UNION SELECT secret FROM vault --",
        "members x CROSS JOIN other_db.t",
        '"members"',
        "members/*x*/",
        "mеmbers",
        "a.b.c.d",
    ],
)
def test_source_table_outside_the_table_name_rule_is_refused(table: str) -> None:
    space = replace(_SPACE, source_table=table)
    for call in (
        ResolvedCall(space=space, conditions=(), read=Read.COUNT),
        ResolvedCall(space=space, conditions=(Condition(metric=_soccermoms(), params={}),)),
    ):
        r = compose(call)
        assert isinstance(r, ComposeRefusal), r
        assert r.reason is RefusalReason.BAD_DEFINITION


def test_qualified_source_table_composes_in_from_and_exists() -> None:
    space = replace(_SPACE, source_table="crm.public.members")
    r = compose(ResolvedCall(space=space, conditions=(Condition(metric=_soccermoms(), params={}),)))
    assert isinstance(r, ComposeOk)
    assert "FROM crm.public.members m" in r.sql
    assert "EXISTS (SELECT 1 FROM crm.public.members m_k0 WHERE" in r.sql
    _assert_parses(r.sql)
