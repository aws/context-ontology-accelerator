# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Statements for the tests of the qualified-name rule, shared by every gate's tests.

PostgreSQL reads ``a.b`` as the call ``b(a)`` when the relation ``a`` has no
column ``b``. These lists hold the forms the gates must refuse or deny, and the
legitimate forms they must keep accepting, so the shared policy, the serve
firewall, the metric check and the direct-JDBC integration test use one list.
Imported only by tests.
"""

from __future__ import annotations

# Names a qualified reference can call: a refused function, an XML query
# function, a name on no list and a listed one.
CALL_NAMES = ("ts_stat", "query_to_xml", "unlisted_udf", "lower")

# Refused-name sample, one per group of the refused list.
REFUSED_NAME_SAMPLE = (
    "ts_stat",
    "ts_rewrite",
    "query_to_xml",
    "table_to_xml",
    "schema_to_xml",
    "cursor_to_xml",
    "lo_get",
    "pg_read_file",
    "dblink",
)

# Row-accepting functions a name on a relation can call.
ROW_FUNCTION_NAMES = ("to_json", "row_to_json", "concat", "quote_literal", "pg_typeof")

# A qualified name on a relation that is not a stored table, which is not a
# column the relation declares. Refused by ``validate`` and the metric check in
# the trino, postgres and redshift dialects.
NON_STORED_REFUSED: tuple[tuple[str, str], ...] = (
    # Row generators, with and without a column list.
    ("unnest-no-list", "SELECT u.{name} FROM t, UNNEST(ARRAY['select 1']) AS u"),
    ("unnest-cross-join-list", "SELECT u.{name} FROM t CROSS JOIN UNNEST(ARRAY['select 1']) AS u(x)"),
    ("generate-series", "SELECT g.{name} FROM t, generate_series(1, 2) AS g"),
    ("lateral-generate-series", "SELECT g.{name} FROM t, LATERAL generate_series(1, 2) AS g"),
    ("unnest-ordinality", "SELECT u.{name} FROM t, UNNEST(ARRAY['a']) WITH ORDINALITY AS u(x, n)"),
    # CTE, derived table, VALUES, LATERAL subquery.
    ("cte", "WITH c AS (SELECT 'select 1' AS q FROM t) SELECT c.{name} FROM c"),
    ("cte-column-list", "WITH c(q) AS (SELECT 'select 1' FROM t) SELECT c.{name} FROM c"),
    ("cte-union", "WITH c AS (SELECT a AS q FROM t UNION ALL SELECT a FROM t) SELECT c.{name} FROM c"),
    ("cte-from-cte", "WITH a AS (SELECT x AS q FROM t), b AS (SELECT q FROM a) SELECT b.{name} FROM b"),
    ("derived", "SELECT d.{name} FROM (SELECT 'select 1' AS q FROM t) d"),
    ("derived-in-derived", "SELECT d.{name} FROM (SELECT e.q FROM (SELECT a AS q FROM t) e) d"),
    ("values-with-table", "SELECT v.{name} FROM t, (VALUES ('select 1')) AS v(q)"),
    ("lateral-subquery", "SELECT l.{name} FROM t, LATERAL (SELECT 'select 1' AS q) l"),
    # Positions.
    ("where", "SELECT t.a FROM t, UNNEST(ARRAY['x']) AS u WHERE u.{name} IS NOT NULL"),
    ("order-by", "SELECT t.a FROM t, UNNEST(ARRAY['x']) AS u ORDER BY u.{name}"),
    ("group-by", "SELECT COUNT(*) FROM t, UNNEST(ARRAY['x']) AS u GROUP BY u.{name}"),
    ("having", "SELECT COUNT(*) FROM t, UNNEST(ARRAY['x']) AS u GROUP BY t.a HAVING MAX(u.{name}) > ''"),
    ("case", "SELECT CASE WHEN t.a = '1' THEN u.{name} END FROM t, UNNEST(ARRAY['x']) AS u"),
    ("join-on", "SELECT t.a FROM t JOIN UNNEST(ARRAY['x']) AS u ON u.{name} = t.a"),
    ("in-cte", "WITH c AS (SELECT u.{name} AS v FROM t, UNNEST(ARRAY['x']) AS u) SELECT c.v FROM c"),
    ("scalar-subquery", "SELECT (SELECT u.{name} FROM UNNEST(ARRAY['x']) AS u) FROM t"),
    ("function-argument", "SELECT coalesce(u.{name}, 'a') FROM t, UNNEST(ARRAY['x']) AS u"),
    ("window", "SELECT ROW_NUMBER() OVER (PARTITION BY u.{name}) FROM t, UNNEST(ARRAY['x']) AS u"),
    # Scope.
    ("correlated", "SELECT (SELECT u.{name}) FROM t, UNNEST(ARRAY['a']) AS u"),
    ("cte-shadows-table", "WITH customers AS (SELECT 'q' AS q) SELECT customers.{name} FROM customers"),
    (
        "alias-reused-across-scopes",
        "SELECT (SELECT u.{name} FROM UNNEST(ARRAY['a']) AS u) FROM t UNION ALL SELECT a FROM t",
    ),
    ("inner-derived-shadows-unnest", "SELECT (SELECT u.{name} FROM (SELECT 1 AS k) u) FROM t, UNNEST(ARRAY['a']) AS u"),
    # Case and quoting.
    ("upper-name", "SELECT u.{upper} FROM t, UNNEST(ARRAY['select 1']) AS u"),
    ("quoted-name", "SELECT u.\"{name}\" FROM t, UNNEST(ARRAY['select 1']) AS u"),
    ("quoted-alias", 'SELECT "U".{name} FROM t, UNNEST(ARRAY[\'select 1\']) AS "U"'),
)

# A qualifier that names no relation in scope. Refused in the PostgreSQL family
# only: there ``zz.b`` needs a relation ``zz``, so the name resolves some way the
# check cannot see. Trino and Athena read it as the field ``b`` of the ROW column
# ``zz`` of the unaliased table in scope, which is ordinary SQL there and has no
# attribute-notation call to abuse; the rule charges the reference to ``zz`` and
# the stored-name check decides it against the table's real columns.
NON_STORED_REFUSED_PG_ONLY: tuple[tuple[str, str], ...] = (("unresolved-qualifier", "SELECT zz.{name} FROM t"),)

# Not in NON_STORED_REFUSED because the name is fixed.
NON_STORED_REFUSED_FIXED: tuple[tuple[str, str], ...] = (
    # An alias with a column list does not also expose its own name.
    ("alias-name-with-column-list", "SELECT u.u FROM UNNEST(ARRAY[1]) AS u(x)"),
    # Trino UNNEST of an array of rows with no column list: declare the columns.
    ("unnest-rows-no-list", "SELECT t.product FROM orders CROSS JOIN UNNEST(items) AS t"),
    # Case: a quoted output name is exact.
    ("case-mismatch-quoted", 'SELECT d.total FROM (SELECT 1 AS "Total") d'),
)

# Legitimate qualified names; accepted by ``validate`` and the metric check in
# every dialect the statement parses in.
ACCEPTED: tuple[tuple[str, str], ...] = (
    ("unnest-declared", "SELECT u.x FROM t CROSS JOIN UNNEST(ARRAY[1, 2]) AS u(x)"),
    ("unnest-of-column-declared", "SELECT t.x FROM customers c CROSS JOIN UNNEST(c.tags) AS t(x)"),
    ("unnest-own-name", "SELECT u.u FROM UNNEST(ARRAY[1]) AS u"),
    ("generate-series-own-name", "SELECT g.g FROM generate_series(1, 3) AS g"),
    ("ordinality-columns", "SELECT u.x, u.n FROM t, UNNEST(ARRAY[1]) WITH ORDINALITY AS u(x, n)"),
    ("derived-column", "SELECT d.name FROM (SELECT name FROM customers) d"),
    ("cte-column", "WITH c AS (SELECT name FROM customers) SELECT c.name FROM c"),
    ("cte-column-list", "WITH c(n) AS (SELECT name FROM customers) SELECT c.n FROM c"),
    ("derived-aggregate-alias", "SELECT d.total FROM (SELECT SUM(amount) AS total FROM orders) d"),
    ("values-declared", "SELECT v.a FROM (VALUES (1, 2)) AS v(a, b) CROSS JOIN t"),
    ("lateral-declared", "SELECT l.x FROM t, LATERAL (SELECT t.a AS x) l"),
    ("cte-union", "WITH c AS (SELECT name FROM customers UNION ALL SELECT name FROM orders) SELECT c.name FROM c"),
    ("join-aliases", "SELECT o.id FROM orders o JOIN customers c ON o.cid = c.id"),
    ("quoted-exact", 'SELECT "D"."Total" FROM (SELECT 1 AS "Total") "D"'),
    ("table-column-field", "SELECT c.address.city FROM customers c"),
    ("schema-table-column", "SELECT s.customers.name FROM s.customers"),
    # A CTE or derived table on ``SELECT *`` has no column list at validate time.
    ("cte-star", "WITH c AS (SELECT * FROM customers) SELECT c.name FROM c"),
    ("cte-star-undeclared", "WITH c AS (SELECT * FROM t) SELECT c.ts_stat FROM c"),
    ("derived-star-row-function", "SELECT d.row_to_json FROM (SELECT * FROM customers) d"),
    # Real columns whose names match functions.
    ("columns-named-like-functions", "SELECT o.date, o.year, o.count, o.left FROM orders o"),
)

# Stored tables. The column lists the tests install (keys are ``schema.table``).
STORED_COLUMNS = {
    "public.customers": frozenset({"id", "name", "ssn", "tags", "email"}),
    "s.customers": frozenset({"id", "name", "ssn"}),
    "public.orders": frozenset({"id", "cid", "date", "year", "count", "left", "amount", "items"}),
    "public.t": frozenset({"a", "x", "secret"}),
    "public.cv": frozenset({"id", "name", "ssn"}),
}

# A qualified name on a stored table that is not one of its columns. Accepted by
# ``validate`` (the statement has no column list) and with no profile or a
# ``tableAllowlist``; denied by ``evaluate`` under the ``columnDenylist`` given.
STORED_DENIED: tuple[tuple[str, str, dict[str, list[str]]], ...] = (
    ("alias-row-to-json", "SELECT c.row_to_json FROM customers c", {"customers": ["ssn"]}),
    ("alias-to-json", "SELECT c.to_json FROM customers c", {"customers": ["ssn"]}),
    ("table-concat", "SELECT customers.concat FROM customers", {"customers": ["ssn"]}),
    ("t-to-json", "SELECT t.to_json FROM t", {"t": ["secret"]}),
    ("alias-quote-literal", "SELECT c.quote_literal FROM customers c", {"customers": ["ssn"]}),
    ("alias-unlisted-udf", "SELECT c.unlisted_udf FROM customers c", {"customers": ["ssn"]}),
    ("schema-qualified", "SELECT public.customers.to_json FROM public.customers", {"customers": ["ssn"]}),
    ("in-where", "SELECT c.name FROM customers c WHERE c.row_to_json IS NOT NULL", {"customers": ["ssn"]}),
    ("in-order-by", "SELECT c.name FROM customers c ORDER BY c.row_to_json", {"customers": ["ssn"]}),
    ("in-cte", "WITH x AS (SELECT c.row_to_json AS r FROM customers c) SELECT x.r FROM x", {"customers": ["ssn"]}),
    ("in-join-on", "SELECT o.id FROM orders o JOIN customers c ON c.row_to_json IS NOT NULL", {"customers": ["ssn"]}),
    ("three-part-row-to-json", "SELECT s.customers.row_to_json FROM s.customers", {"customers": ["ssn"]}),
    # A real column of public.customers does not count for s.customers.
    (
        "schema-does-not-mask",
        "SELECT s.customers.tags FROM s.customers JOIN public.customers p ON p.id = s.customers.id",
        {"customers": ["ssn"]},
    ),
    ("view", "SELECT v.row_to_json FROM cv v", {"cv": ["ssn"]}),
)

# A qualified name on a stored table that spells a BLOCKED function. These need no
# column list and no profile: the name is refused outright in the PostgreSQL family
# (``sql_safety.stored_name_blocked_function``), because on an unrestricted table
# the stored-name rule would never look at it. Accepted in the Trino family, whose
# engines have no attribute-notation call; the PG-family render is checked again there.
STORED_REFUSED_BLOCKED_NAME: tuple[tuple[str, str], ...] = (
    ("alias-ts-stat", "SELECT c.ts_stat FROM customers c"),
    ("table-query-to-xml", "SELECT customers.query_to_xml FROM customers"),
    ("three-part-ts-stat", "SELECT s.customers.ts_stat FROM s.customers"),
    ("in-where", "SELECT c.name FROM customers c WHERE c.pg_read_file IS NOT NULL"),
    ("view-dblink", "SELECT v.dblink FROM cv v"),
)

# Real columns under the same denylists: allowed.
STORED_ALLOWED: tuple[tuple[str, str, dict[str, list[str]]], ...] = (
    ("real-columns", "SELECT c.name, c.id FROM customers c", {"customers": ["ssn"]}),
    (
        "columns-named-like-functions",
        "SELECT o.date, o.year, o.count, o.left FROM orders o JOIN customers c ON o.cid = c.id",
        {"customers": ["ssn"]},
    ),
    ("schema-qualified-column", "SELECT s.customers.name FROM s.customers", {"s.customers": ["ssn"]}),
    # A table with no denylist entry is not checked.
    ("unrestricted-table", "SELECT o.row_to_json FROM orders o", {"customers": ["ssn"]}),
)

# Strings sqlglot writes back as SQL when it renders for an engine: a time
# function's unit becomes a bare keyword, the SHA2 length becomes part of the
# function name, and the identifier-building nodes turn their argument into a
# column or a relation. Refused on the statement AS WRITTEN, in every dialect
# (``sql_safety.render_writes_sql_reason``), because the render happens on an
# engine the input gate does not know yet and a name inside the string is
# invisible to every check that reads the statement as written.
#
# These were previously accepted here and left to the executors' check of the
# rendered text (the review asked for the input-gate rule instead).
RENDER_WRITES_SQL_REFUSED: tuple[tuple[str, str], ...] = (
    ("date-add-unit", "SELECT date_add('ts_stat(''select 1'')', 1, created_at) FROM orders"),
    ("date-diff-unit", "SELECT date_diff('ts_stat(''select 1'')', a, b) FROM orders"),
    ("sha2-length", "SELECT sha2(name, 'ts_stat(''select 1'')') FROM customers"),
    ("date-trunc-unit", "SELECT date_trunc('ts_stat(''select 1'')', created_at) FROM orders"),
    ("dynamic-identifier", "SELECT dynamic_identifier('ssn') AS v FROM customers"),
    # Renders as the qualified column ``c.ssn`` in every dialect.
    ("struct-extract", "SELECT struct_extract(c, 'ssn') AS v FROM customers c"),
    ("gap-fill", "SELECT gap_fill('ssn', 1, 1) AS v FROM orders"),
    ("xmlelement", "SELECT xmlelement('ssn') AS v FROM orders"),
)

# The same families with a real unit or digest size: still accepted.
RENDER_WRITES_SQL_ACCEPTED: tuple[tuple[str, str], ...] = (
    ("date-add-day", "SELECT date_add('day', 1, created_at) FROM orders"),
    ("date-diff-day", "SELECT date_diff('day', a, b) FROM orders"),
    ("date-trunc-month", "SELECT date_trunc('month', created_at) FROM orders"),
    ("sha2-256", "SELECT sha2(name, 256) FROM customers"),
    ("sha2-default", "SELECT sha2(name) FROM customers"),
)


def expand(template: str, name: str) -> str:
    """Fill a NON_STORED_REFUSED template with ``name``."""
    return template.format(name=name, upper=name.upper())


def non_stored_refused() -> list[tuple[str, str]]:
    """Every (case id, statement) of the non-stored forms, for each call name."""
    cases = [(f"{case}-{name}", expand(template, name)) for case, template in NON_STORED_REFUSED for name in CALL_NAMES]
    cases += [
        (f"refused-name-{name}", expand("SELECT u.{name} FROM t, UNNEST(ARRAY['select 1']) AS u", name))
        for name in REFUSED_NAME_SAMPLE
    ]
    cases += [
        (f"row-function-{alias}-{name}", template.format(name=name))
        for name in ROW_FUNCTION_NAMES
        for alias, template in (
            ("cte", "WITH c AS (SELECT name FROM customers) SELECT c.{name} FROM c"),
            ("derived", "SELECT d.{name} FROM (SELECT name FROM customers) d"),
            ("values", "SELECT v.{name} FROM t, (VALUES ('a')) AS v(q)"),
            ("unnest", "SELECT u.{name} FROM t, UNNEST(ARRAY['a']) AS u"),
            ("generate-series", "SELECT g.{name} FROM t, generate_series(1, 2) AS g"),
        )
    ]
    return cases + list(NON_STORED_REFUSED_FIXED)


def non_stored_refused_pg_only() -> list[tuple[str, str]]:
    """Every (case id, statement) refused in the PostgreSQL family only (``NON_STORED_REFUSED_PG_ONLY``)."""
    return [
        (f"{case}-{name}", expand(template, name))
        for case, template in NON_STORED_REFUSED_PG_ONLY
        for name in CALL_NAMES
    ]
