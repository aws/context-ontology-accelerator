# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Support for correcting a Tier-2 query whose COUNT/aggregate came back all-zero.

A plain ``SELECT ... WHERE`` that matches nothing returns zero rows, which the
NL->SQL strategy already treats as a self-correction trigger. An aggregate such
as ``COUNT(*)`` over the same non-matching filter instead returns ONE row whose
value is ``0``, so the zero-row trigger never fires and a label the model guessed
(``acft_category = 'Helicopter'`` for data stored as ``HELI``) comes back as a
confident ``0``.

This module provides the two pieces the strategy needs to close that gap without
loosening the existing guards:

* :func:`is_zero_aggregate_result` recognises an aggregate-only result that means
  "nothing matched" — every aggregate ``NULL``, or every projection a ``COUNT`` of
  ``0`` — so it can be treated as empty for the purpose of the correction shot. A
  ``SUM``/``AVG``/``MIN``/``MAX`` of ``0`` is a real value and is left alone.
* :func:`filtered_string_literals` extracts the ``column = 'literal'`` /
  ``column IN ('a', ...)`` string filters from the statement, which the strategy
  probes (through the SAME firewall/Cedar/executor path) for their actual stored
  values. Those values become concrete correction feedback so the model can pick
  the stored code, and a user term that sits on a bounded enum column may be
  remapped to its stored form without the result being discarded.

Both helpers are pure and parse with :mod:`sqlglot`; a parse failure returns the
conservative answer (not a zero aggregate / no extractable literal) so the caller
falls back to its prior behaviour rather than acting on a half-parse.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import sqlglot
import structlog
from sqlglot import exp

logger = structlog.get_logger(__name__)

# NL->SQL dialect names to their sqlglot equivalents (mirrors aggregate_aliases).
_SQLGLOT_DIALECTS = {"athena": "trino", "postgresql": "postgres"}

# Shortest literal worth probing; matches the strategy's _MIN_USER_LITERAL_LEN so
# single-character noise is ignored on both sides.
_MIN_LITERAL_LEN = 2


@dataclass(frozen=True)
class FilterLiteral:
    """One ``column <op> 'value'`` string filter found in a statement.

    Attributes:
        table: The base table the column resolves to (alias expanded), qualified as
            written (``catalog.schema.table``), or "" when it cannot be attributed
            to exactly one real table (ambiguous, a subquery or a CTE).
        column: The bare column name (no table qualifier).
        value: The literal as written, original case.
        table_expr: The table as written, alias removed, so a probe reads the same
            catalog/schema/table with the same quoting; None when ``table`` is "".
        column_quoted: Whether the column was written quoted.
    """

    table: str
    column: str
    value: str
    table_expr: exp.Table | None = None
    column_quoted: bool = False


def _sqlglot_dialect(dialect: str) -> str:
    return _SQLGLOT_DIALECTS.get(dialect, dialect)


def _parse_select(sql: str, dialect: str) -> exp.Select | None:
    """Parse ``sql`` to a single ``SELECT`` expression, or None when it is not one."""
    if not sql:
        return None
    try:
        parsed = sqlglot.parse_one(sql, read=_sqlglot_dialect(dialect))
    except (sqlglot.errors.SqlglotError, ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, exp.Select) else None


def _is_zero_count(value: object) -> bool:
    """True when a ``COUNT`` cell is a numeric zero (ints, floats, Decimals, '0')."""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float, Decimal)):
        return value == 0
    if isinstance(value, str):
        # Athena/Trino return aggregate scalars as strings over the wire ("0").
        try:
            return Decimal(value.strip()) == 0
        except (InvalidOperation, ValueError):
            return False
    return False


def is_zero_aggregate_result(rows: list, sql: str, dialect: str) -> bool:
    """True when ``rows`` is one aggregate-only row that means "nothing matched".

    "Aggregate-only" means a single ``SELECT`` with no ``GROUP BY`` whose every
    projection is an aggregate function (``COUNT``, ``SUM``, ``AVG``, ...). Such a
    query returns exactly one row even when the filter matched nothing, so that one
    row can stand in for zero rows — but only in the two shapes that genuinely mean
    "no match":

    * every aggregate is ``NULL`` (``SUM``/``AVG``/``MIN``/``MAX`` over no rows), or
    * every projection is a ``COUNT`` and every ``COUNT`` is ``0``.

    A ``0`` from a ``SUM``/``AVG``/``MIN``/``MAX`` is a REAL value, not emptiness, so
    it is not treated as empty. A ``GROUP BY`` query, or any projection that is a
    plain column, is also excluded: a real ``0`` grouped alongside data must never
    be mistaken for "empty". A literal projection (such as a note column) is left
    out of both checks. When the projections and the row values cannot be lined
    up one-to-one, we cannot tell which ``0`` came from a ``COUNT``, so we do not
    treat ``0`` as empty.
    """
    if len(rows or []) != 1:
        return False
    select = _parse_select(sql, dialect)
    if select is None or select.args.get("group"):
        return False
    projections = select.expressions
    aggregates: list[exp.AggFunc] = []
    kept: list[int] = []
    for idx, projection in enumerate(projections):
        inner = projection.this if isinstance(projection, exp.Alias) else projection
        if isinstance(inner, exp.Literal):
            continue
        if not isinstance(inner, exp.AggFunc):
            return False
        aggregates.append(inner)
        kept.append(idx)
    if not aggregates:
        return False
    row = rows[0]
    values = list(row.values()) if isinstance(row, dict) else list(row)
    if not values:
        return False
    if len(kept) != len(projections):
        if len(values) != len(projections):
            return False
        values = [values[idx] for idx in kept]
    if all(v is None for v in values):
        return True
    if len(aggregates) != len(values):
        return False
    return all(isinstance(agg, exp.Count) and _is_zero_count(v) for agg, v in zip(aggregates, values, strict=True))


def _alias_map(select: exp.Select) -> dict[str, exp.Table]:
    """Map every table alias (and bare table name) to its base table, alias removed, lower-cased keys.

    Only real tables are mapped: a CTE name is skipped (it is not a stored table),
    and a subquery alias never appears (it is not an ``exp.Table``), so a column
    qualified by either resolves to no table and is not probed.
    """
    ctes = {cte.alias_or_name.lower() for cte in select.find_all(exp.CTE)}
    mapping: dict[str, exp.Table] = {}
    for table in select.find_all(exp.Table):
        name = table.name
        if not name or (not table.db and name.lower() in ctes):
            continue
        base = table.copy()
        base.set("alias", None)
        mapping[name.lower()] = base
        if table.alias:
            mapping[table.alias.lower()] = base
    return mapping


def _resolve_table(column: exp.Column, alias_map: dict[str, exp.Table], tables: list[exp.Table]) -> exp.Table | None:
    """Resolve a column reference to its base table, or None when it is ambiguous or not a real table."""
    qualifier = column.table
    if qualifier:
        return alias_map.get(qualifier.lower())
    # Unqualified column: safe only when the statement reads exactly one table.
    return tables[0] if len(tables) == 1 else None


def filtered_string_literals(sql: str, dialect: str) -> list[FilterLiteral]:
    """Extract ``column = 'literal'`` / ``column IN ('a', ...)`` string filters.

    Only equality and ``IN`` predicates whose operand is a bare column compared
    to string literals are returned — the shapes a categorical/proper-noun filter
    takes. Numeric literals, ``LIKE`` patterns and function calls are ignored.
    Order is preserved and duplicates by ``(table, column, value)`` are removed,
    so the caller can bound how many columns it probes.
    """
    select = _parse_select(sql, dialect)
    if select is None:
        return []
    alias_map = _alias_map(select)
    tables = list({id(t): t for t in alias_map.values()}.values())

    out: list[FilterLiteral] = []
    seen: set[tuple[str, str, str]] = set()

    def add(column: exp.Column, literal: exp.Expression) -> None:
        if not isinstance(literal, exp.Literal) or not literal.is_string:
            return
        value = literal.this
        if not value or len(value) < _MIN_LITERAL_LEN:
            return
        table_expr = _resolve_table(column, alias_map, tables)
        table = table_expr.sql() if table_expr is not None else ""
        key = (table.lower(), column.name.lower(), value.lower())
        if key in seen:
            return
        seen.add(key)
        quoted = bool(column.this.args.get("quoted")) if isinstance(column.this, exp.Identifier) else False
        out.append(
            FilterLiteral(table=table, column=column.name, value=value, table_expr=table_expr, column_quoted=quoted)
        )

    for eq in select.find_all(exp.EQ):
        left, right = eq.this, eq.expression
        if isinstance(left, exp.Column) and isinstance(right, exp.Literal):
            add(left, right)
        elif isinstance(right, exp.Column) and isinstance(left, exp.Literal):
            add(right, left)

    for in_expr in select.find_all(exp.In):
        column = in_expr.this
        if isinstance(column, exp.Column):
            for item in in_expr.expressions:
                add(column, item)

    return out


def has_unchecked_filters(sql: str, dialect: str) -> bool:
    """Whether the statement could have emptied its result through anything a stored-value probe cannot vouch for.

    False only for one table, no subquery, and a WHERE that is an AND of string
    ``column = 'value'`` / ``column IN ('a', ...)`` tests on bare columns: then,
    when every value is stored, the filters are not what emptied the result.
    Everything else is True, because it could be what emptied the result: a join
    (its key), a second FROM table, a subquery or CTE, ``HAVING``, ``OR``,
    ``NOT``, ``IS``, a range, pattern or inequality, a non-string comparison, and
    a test on a function or expression rather than a bare column
    (``year(dt) = 2020``, ``lower(name) = 'acme'``). An unparseable statement
    counts as True (nothing is proved).
    """
    select = _parse_select(sql, dialect)
    if select is None:
        return True
    if select.args.get("joins") or select.args.get("having") or select.args.get("with"):
        return True
    if any(node is not select for node in select.find_all(exp.Select)):
        return True  # a subquery, in FROM or in a filter
    if len(list(select.find_all(exp.Table))) != 1:
        return True
    where = select.args.get("where")
    return where is not None and not _only_string_tests(where.this)


def _only_string_tests(node: exp.Expression) -> bool:
    """Whether ``node`` is an AND of string ``=`` / ``IN`` tests on bare columns."""
    if isinstance(node, exp.Paren):
        return _only_string_tests(node.this)
    if isinstance(node, exp.And):
        return _only_string_tests(node.this) and _only_string_tests(node.expression)
    if isinstance(node, exp.EQ):
        left, right = node.this, node.expression
        column, literal = (left, right) if isinstance(left, exp.Column) else (right, left)
        return isinstance(column, exp.Column) and isinstance(literal, exp.Literal) and literal.is_string
    if isinstance(node, exp.In):
        values = node.expressions
        return (
            isinstance(node.this, exp.Column)
            and not node.args.get("query")
            and bool(values)
            and all(isinstance(v, exp.Literal) and v.is_string for v in values)
        )
    return False


def build_domain_probe_sql(
    table: str | exp.Table, column: str, dialect: str, *, limit: int, column_quoted: bool | None = None
) -> str:
    """``SELECT DISTINCT <column> FROM <table> WHERE <column> IS NOT NULL LIMIT <limit>``.

    Rendered through sqlglot for the target dialect so identifier quoting matches
    the engine. The table is parsed into its catalog/schema/table parts by the
    sqlglot AST (never split on ``.``) and rebuilt as quoted identifiers, so a
    schema-qualified or reserved-word name is quoted correctly rather than
    mis-parsed. ``limit`` is set to one more than the enum ceiling so the caller
    can tell a bounded enum (<= ceiling distinct values) from a high-cardinality
    column that must NOT be offered for remapping.
    """
    sqlglot_dialect = _sqlglot_dialect(dialect)
    if isinstance(table, exp.Table):
        # The table as the statement wrote it (catalog/schema/table and quoting), so
        # the probe reads the same table the failed query did. The column keeps its
        # own written quoting, so the two are resolved the same way by the engine.
        table_expr = table.copy()
        col = exp.column(exp.to_identifier(column, quoted=bool(column_quoted)))
    else:
        col = exp.column(exp.to_identifier(column, quoted=True) if column_quoted else column)
        parsed = exp.to_table(table, dialect=sqlglot_dialect)
        table_expr = exp.Table(
            this=exp.to_identifier(parsed.name, quoted=True),
            db=exp.to_identifier(parsed.db, quoted=True) if parsed.db else None,
            catalog=exp.to_identifier(parsed.catalog, quoted=True) if parsed.catalog else None,
        )
    statement = (
        exp.select(exp.alias_(col.copy(), "probe_val"))
        .distinct()
        .from_(table_expr)
        .where(exp.Not(this=exp.Is(this=col.copy(), expression=exp.Null())))
        .limit(limit)
    )
    return statement.sql(dialect=sqlglot_dialect)


def format_domain_feedback(base_feedback: str, domains: dict[str, list[str]]) -> str:
    """Append the probed stored values of each filtered column to ``base_feedback``.

    ``domains`` maps a ``table.column`` label to its actual stored values. Empty ``domains``
    returns ``base_feedback`` unchanged, so a probe that found nothing (or was
    skipped) leaves the correction prompt byte-identical to the baseline.
    """
    if not domains:
        return base_feedback
    lines = [f"- {column}: stored values are [{', '.join(values)}]" for column, values in domains.items()]
    return (
        f"{base_feedback}\n\n"
        "A filter below may have matched no rows because its written value is not how the data stores it. "
        "Use the matching STORED value from each column's actual values, keeping the user's intent "
        "(e.g. the user's category maps to its stored code):\n" + "\n".join(lines)
    )
