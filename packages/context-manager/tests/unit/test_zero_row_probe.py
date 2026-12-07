# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the zero-row/zero-aggregate correction helpers."""

from __future__ import annotations

from decimal import Decimal

import pytest
from coa_serve.tier2.nl_to_sql.zero_row_probe import (
    build_domain_probe_sql,
    filtered_string_literals,
    format_domain_feedback,
    is_zero_aggregate_result,
)

_HELI = (
    "SELECT COUNT(DISTINCT a.ev_id) AS count_ev_id FROM aircraft a "
    "JOIN events e ON a.ev_id = e.ev_id "
    "WHERE a.acft_category = 'Helicopter' AND e.ev_type = 'Accident'"
)


@pytest.mark.unit
class TestIsZeroAggregateResult:
    def test_count_zero_single_row_is_zero_aggregate(self):
        # COUNT(*) = 0 is one row whose only value is 0 — the aggregate form of empty.
        assert is_zero_aggregate_result([{"count_ev_id": "0"}], _HELI, "athena") is True

    def test_numeric_and_decimal_zero_count_as_zero(self):
        assert is_zero_aggregate_result([{"c": 0}], "SELECT COUNT(*) AS c FROM t", "athena") is True
        assert is_zero_aggregate_result([{"c": Decimal("0")}], "SELECT COUNT(*) AS c FROM t", "athena") is True

    def test_nonzero_aggregate_is_not_empty(self):
        assert is_zero_aggregate_result([{"count_ev_id": "171"}], _HELI, "athena") is False

    def test_all_null_aggregate_row_is_empty(self):
        # SUM/AVG over no rows come back NULL; that is still "nothing matched".
        assert is_zero_aggregate_result([{"s": None}], "SELECT SUM(x) AS s FROM t", "athena") is True

    def test_sum_of_zero_is_a_real_value_not_empty(self):
        # A SUM/AVG/MIN/MAX of 0 is a genuine figure, not "no match"; only a COUNT
        # of 0 (or an all-NULL row) means empty. Fails before the fix, which treated
        # any all-zero aggregate row as empty and over-triggered the domain probe.
        assert is_zero_aggregate_result([{"s": 0}], "SELECT SUM(x) AS s FROM t", "athena") is False
        assert is_zero_aggregate_result([{"m": 0}], "SELECT MIN(x) AS m FROM t", "athena") is False

    def test_sum_null_is_empty_but_count_zero_alongside_a_sum_is_not(self):
        # Every aggregate NULL is empty; a COUNT=0 mixed with a non-NULL SUM is not
        # the all-COUNT shape, so it is left as a real result.
        assert (
            is_zero_aggregate_result([{"c": None, "s": None}], "SELECT COUNT(*) c, SUM(x) s FROM t", "athena") is True
        )
        assert is_zero_aggregate_result([{"c": 0, "s": 0}], "SELECT COUNT(*) c, SUM(x) s FROM t", "athena") is False

    def test_count_of_zero_is_empty(self):
        assert is_zero_aggregate_result([{"c": 0}], "SELECT COUNT(*) AS c FROM t", "athena") is True

    def test_group_by_zero_is_not_treated_as_empty(self):
        # A real 0 grouped alongside data must never be mistaken for empty.
        sql = "SELECT acft_category, COUNT(*) c FROM aircraft GROUP BY acft_category"
        assert is_zero_aggregate_result([{"acft_category": "HELI", "c": 0}], sql, "athena") is False

    def test_plain_column_projection_is_not_zero_aggregate(self):
        sql = "SELECT name FROM schools WHERE city = 'moon'"
        assert is_zero_aggregate_result([{"name": "0"}], sql, "athena") is False

    def test_aggregate_mixed_with_plain_column_is_not_zero_aggregate(self):
        sql = "SELECT region, SUM(total) s FROM orders"
        assert is_zero_aggregate_result([{"region": None, "s": 0}], sql, "athena") is False

    @pytest.mark.parametrize("dialect", ["postgresql", "athena"])
    def test_a_literal_note_column_does_not_hide_an_empty_aggregate(self, dialect):
        note = "'2026-07 is outside the data; sales covers 2026-01 to 2026-06' AS note"
        text = "2026-07 is outside the data; sales covers 2026-01 to 2026-06"
        sum_sql = f"SELECT SUM(amount) AS s, {note} FROM sales WHERE region = 'Nowhere'"
        count_sql = f"SELECT COUNT(*) AS c, {note} FROM sales WHERE region = 'Nowhere'"
        assert is_zero_aggregate_result([{"s": None, "note": text}], sum_sql, dialect) is True
        assert is_zero_aggregate_result([{"c": 0, "note": text}], count_sql, dialect) is True
        assert is_zero_aggregate_result([{"s": 210, "note": text}], sum_sql, dialect) is False

    def test_a_literal_alone_is_not_an_aggregate(self):
        sql = "SELECT 'NOT_ANSWERABLE_RANGE: x is outside the data; t covers y' AS answer"
        assert is_zero_aggregate_result([{"answer": "NOT_ANSWERABLE_RANGE: x"}], sql, "athena") is False

    def test_multiple_rows_is_never_zero_aggregate(self):
        assert is_zero_aggregate_result([{"c": 0}, {"c": 0}], "SELECT COUNT(*) c FROM t", "athena") is False

    def test_unparseable_sql_is_conservative_false(self):
        assert is_zero_aggregate_result([{"c": 0}], "NOT SQL AT ALL ((", "athena") is False


@pytest.mark.unit
class TestFilteredStringLiterals:
    def test_resolves_alias_to_base_table(self):
        lits = filtered_string_literals(_HELI, "athena")
        pairs = {(lit.table, lit.column, lit.value) for lit in lits}
        assert ("aircraft", "acft_category", "Helicopter") in pairs
        assert ("events", "ev_type", "Accident") in pairs

    def test_in_list_expands_to_each_value_on_one_column(self):
        sql = "SELECT COUNT(*) c FROM events WHERE wx_cond_basic IN ('IFR', 'LIFR')"
        lits = filtered_string_literals(sql, "athena")
        assert {(lit.column, lit.value) for lit in lits} == {
            ("wx_cond_basic", "IFR"),
            ("wx_cond_basic", "LIFR"),
        }

    def test_numeric_literals_are_ignored(self):
        sql = "SELECT COUNT(*) c FROM events WHERE ev_year = 1850 AND ev_state = 'CA'"
        pairs = {(lit.column, lit.value) for lit in filtered_string_literals(sql, "athena")}
        assert pairs == {("ev_state", "CA")}

    def test_unqualified_column_resolves_only_with_single_table(self):
        single = filtered_string_literals("SELECT COUNT(*) c FROM aircraft WHERE damage = 'DEST'", "athena")
        assert single[0].table == "aircraft"
        # Two tables + an unqualified column → table cannot be attributed.
        ambiguous = filtered_string_literals(
            "SELECT COUNT(*) c FROM aircraft a JOIN events e ON a.ev_id = e.ev_id WHERE damage = 'DEST'",
            "athena",
        )
        assert ambiguous[0].table == ""

    def test_schema_qualified_table_is_kept_for_the_probe(self):
        lits = filtered_string_literals("SELECT COUNT(*) c FROM analytics.events e WHERE e.state = 'CA'", "athena")
        assert lits[0].table == "analytics.events"
        probe = build_domain_probe_sql(lits[0].table_expr, lits[0].column, "athena", limit=26)
        assert "analytics" in probe and "events" in probe

    def test_subquery_and_cte_qualifiers_are_not_probed(self):
        sub = filtered_string_literals("SELECT COUNT(*) c FROM (SELECT * FROM events) s WHERE s.state = 'CA'", "athena")
        assert sub[0].table == ""
        cte = filtered_string_literals(
            "WITH x AS (SELECT * FROM events) SELECT COUNT(*) c FROM x WHERE x.state = 'CA'", "athena"
        )
        assert cte[0].table == ""

    def test_probe_quotes_the_column_as_written(self):
        unquoted = filtered_string_literals("SELECT COUNT(*) c FROM Events WHERE state = 'CA'", "postgres")[0]
        probe = build_domain_probe_sql(
            unquoted.table_expr, unquoted.column, "postgres", limit=26, column_quoted=unquoted.column_quoted
        )
        assert "FROM Events" in probe and '"state"' not in probe

    def test_single_character_literal_skipped(self):
        assert filtered_string_literals("SELECT COUNT(*) c FROM t WHERE code = 'x'", "athena") == []


@pytest.mark.unit
class TestProbeSqlAndFeedback:
    def test_build_domain_probe_sql_is_distinct_bounded_non_null(self):
        sql = build_domain_probe_sql("aircraft", "acft_category", "athena", limit=26)
        assert "DISTINCT" in sql
        assert "acft_category" in sql
        assert "aircraft" in sql
        assert "26" in sql
        assert "NULL" in sql.upper()

    def test_build_domain_probe_sql_quotes_a_schema_qualified_table(self):
        # Split on the AST, not on '.', and quote each part, so a schema-qualified
        # name is rendered as "schema"."table" rather than mis-parsed.
        sql = build_domain_probe_sql("myschema.events", "ev_type", "athena", limit=26)
        assert '"myschema"."events"' in sql

    def test_format_domain_feedback_empty_leaves_base_unchanged(self):
        assert format_domain_feedback("BASE", {}) == "BASE"

    def test_format_domain_feedback_appends_stored_values(self):
        out = format_domain_feedback("BASE", {"acft_category": ["HELI", "AIR"], "ev_type": ["ACC", "INC"]})
        assert out.startswith("BASE")
        assert "acft_category: stored values are [HELI, AIR]" in out
        assert "ev_type: stored values are [ACC, INC]" in out


@pytest.mark.unit
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT COUNT(*) FROM t WHERE a = 'x' AND b IN ('y', 'z')", False),
        ("SELECT COUNT(*) FROM t WHERE a = 'x' AND n >= 3", True),
        ("SELECT COUNT(*) FROM t WHERE a = 'x' AND d BETWEEN '2020-01-01' AND '2021-01-01'", True),
        ("SELECT COUNT(*) FROM t WHERE a LIKE '%x%'", True),
        ("SELECT COUNT(*) FROM t WHERE a = 'x' AND n = 3", True),
        ("SELECT COUNT(*) FROM t WHERE a <> 'x'", True),
        ("not sql at all", True),
        ("SELECT COUNT(*) FROM t", False),
        ("SELECT COUNT(*) FROM t WHERE (a = 'x')", False),
        # A join key, a second table or a subquery could be what emptied the result.
        ("SELECT COUNT(*) FROM a JOIN b ON a.id = b.wrong_key WHERE a.status = 'ACTIVE'", True),
        ("SELECT COUNT(*) FROM a, b WHERE a.id = b.aid AND a.status = 'ACTIVE'", True),
        ("SELECT COUNT(*) FROM t WHERE a IN (SELECT a FROM u)", True),
        ("SELECT COUNT(*) FROM (SELECT * FROM t) s WHERE s.a = 'x'", True),
        # A test on a function or expression, not on a bare column.
        ("SELECT COUNT(*) FROM t WHERE year(dt) = 2020", True),
        ("SELECT COUNT(*) FROM t WHERE lower(name) = 'acme'", True),
        # NOT, IS, OR and HAVING.
        ("SELECT COUNT(*) FROM t WHERE a NOT IN ('x', 'y')", True),
        ("SELECT COUNT(*) FROM t WHERE a IS NULL", True),
        ("SELECT COUNT(*) FROM t WHERE a = 'x' OR b = 'y'", True),
        ("SELECT a, COUNT(*) FROM t WHERE a = 'x' GROUP BY a HAVING COUNT(*) > 1", True),
    ],
)
def test_has_unchecked_filters(sql, expected):
    from coa_serve.tier2.nl_to_sql.zero_row_probe import has_unchecked_filters

    assert has_unchecked_filters(sql, "athena") is expected
