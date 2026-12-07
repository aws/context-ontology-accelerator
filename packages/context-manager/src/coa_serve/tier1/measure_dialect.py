# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The SQL dialects a metric read renders in.

PostgreSQL and Trino (Athena, which maps Glue, custom-connector and local-upload
sources to) share the statement shape: GROUPING SETS, GROUPING(), NULLS LAST, LIMIT and
correlated EXISTS. Trino differs in time expressions, in GROUPING() (columns only, so a time
key is projected by a derived table) and in coercion (none from varchar, so literals are typed).
Trino text needs Athena engine v3 or later: engine v2 (Presto 0.217) has no WITH_TIMEZONE.
Any other dialect is refused as unsupported_kind; nothing is rendered for an engine it was not
written for.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

import sqlglot
from sqlglot import TokenType, exp

from coa_serve.tier1.composer.sql.composer import (
    MAX_DECIMAL_PRECISION,
    exact_literal,
    render_literal,
    too_many_digits,
    too_many_fraction_digits,
)
from coa_serve.tier1.measure_time import GRAIN_FORMATS
from coa_serve.tier1.metric_types import ComposeRefusal, Dataset, RefusalReason


@dataclass(frozen=True)
class SqlDialect:
    """How one engine spells the time expressions of a metric read."""

    name: str
    sqlglot: str
    format_function: str
    grain_formats: dict[str, str]
    instant_type: str
    instant_separator: str
    stored_template: str
    functions: frozenset[str]  # the dialect-specific functions it renders, which the shape check admits
    grouping_by_expression: bool = True  # GROUPING() takes an expression, not only a column reference
    typed_literals: bool = False  # comparisons need a literal of the column's type (no varchar coercion)
    max_decimal_digits: int | None = None
    reserved: frozenset[str] = frozenset()  # words the engine refuses as an identifier, even after a dot

    def instant_literal(self, instant: datetime) -> str:
        """A fixed instant as this engine's timestamp-with-time-zone literal."""
        return f"CAST('{instant.isoformat(sep=self.instant_separator)}' AS {self.instant_type})"

    def in_zone(self, value: str, tz: str) -> str:
        """An instant as local time in ``tz``."""
        return f"{value} AT TIME ZONE {render_literal(tz)}"

    def stored(self, column: str, tz: str) -> str:
        """An offset-less column read as an instant in its stored zone ``tz``."""
        return self.stored_template.format(column=column, zone=render_literal(tz))

    def grain_key(self, local: str, grain: str) -> str | ComposeRefusal:
        """A local time formatted as its ``grain`` key, or unsupported_kind when this engine has no format."""
        fmt = self.grain_formats.get(grain)
        if fmt is None:
            return ComposeRefusal(RefusalReason.UNSUPPORTED_KIND, f"{self.name} has no {grain} key format")
        return f"{self.format_function}({local}, {render_literal(fmt)})"


POSTGRESQL = SqlDialect(
    "POSTGRESQL",
    "postgres",
    "TO_CHAR",
    GRAIN_FORMATS,
    "TIMESTAMPTZ",
    "T",
    "({column} AT TIME ZONE {zone})",
    frozenset({"TO_CHAR"}),
)
# Trino's reserved keywords: its documentation's list less EXECUTE, which Trino 484 accepts as a column
# (tools/trino_check.py checks each one against the local engine). PostgreSQL needs none: it accepts any
# keyword after a dot, as every column here is.
TRINO_RESERVED = frozenset(
    {
        "ALTER",
        "AND",
        "AS",
        "BETWEEN",
        "BY",
        "CASE",
        "CAST",
        "CONSTRAINT",
        "CREATE",
        "CROSS",
        "CUBE",
        "CURRENT_CATALOG",
        "CURRENT_DATE",
        "CURRENT_PATH",
        "CURRENT_ROLE",
        "CURRENT_SCHEMA",
        "CURRENT_TIME",
        "CURRENT_TIMESTAMP",
        "CURRENT_USER",
        "DEALLOCATE",
        "DELETE",
        "DESCRIBE",
        "DISTINCT",
        "DROP",
        "ELSE",
        "END",
        "ESCAPE",
        "EXCEPT",
        "EXISTS",
        "EXTRACT",
        "FALSE",
        "FOR",
        "FROM",
        "FULL",
        "GROUP",
        "GROUPING",
        "HAVING",
        "IN",
        "INNER",
        "INSERT",
        "INTERSECT",
        "INTO",
        "IS",
        "JOIN",
        "JSON_ARRAY",
        "JSON_EXISTS",
        "JSON_OBJECT",
        "JSON_QUERY",
        "JSON_TABLE",
        "JSON_VALUE",
        "LEFT",
        "LIKE",
        "LISTAGG",
        "LOCALTIME",
        "LOCALTIMESTAMP",
        "NATURAL",
        "NORMALIZE",
        "NOT",
        "NULL",
        "ON",
        "OR",
        "ORDER",
        "OUTER",
        "PREPARE",
        "RECURSIVE",
        "RIGHT",
        "ROLLUP",
        "SELECT",
        "SKIP",
        "TABLE",
        "THEN",
        "TRIM",
        "TRUE",
        "UESCAPE",
        "UNION",
        "UNNEST",
        "USING",
        "VALUES",
        "WHEN",
        "WHERE",
        "WITH",
    }
)
TRINO = SqlDialect(
    "TRINO",
    "trino",
    "DATE_FORMAT",
    # date_format has no quarter specifier, so QUARTER keys are refused.
    {"DAY": "%Y-%m-%d", "WEEK": "%x-W%v", "MONTH": "%Y-%m", "YEAR": "%Y"},
    "TIMESTAMP WITH TIME ZONE",
    " ",
    "WITH_TIMEZONE({column}, {zone})",
    frozenset({"DATE_FORMAT", "WITH_TIMEZONE"}),
    grouping_by_expression=False,  # Trino's grammar: GROUPING(qualifiedName, ...)
    typed_literals=True,
    max_decimal_digits=38,
    reserved=TRINO_RESERVED,
)
DIALECTS = {d.name: d for d in (POSTGRESQL, TRINO)}


def dialect_of(dataset: Dataset) -> SqlDialect | ComposeRefusal:
    """The dialect ``dataset``'s source is rendered in, or unsupported_kind."""
    found = DIALECTS.get(dataset.dialect)
    if found is None:
        return ComposeRefusal(RefusalReason.UNSUPPORTED_KIND, f"SQL dialect {dataset.dialect!r} is not rendered")
    return found


def same_dialect(base: Dataset, other: Dataset) -> ComposeRefusal | None:
    """Refuse a read that would reach a dataset of another dialect from ``base``."""
    if other.dialect == base.dialect:
        return None
    return ComposeRefusal(
        RefusalReason.UNSUPPORTED_KIND, f"{other.name!r} is {other.dialect}, not {base.name!r}'s {base.dialect}"
    )


NUMERIC_DATATYPES = frozenset({"integer", "decimal", "double", "float", "real"})
_PLAIN_NUMBER = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _invalid(value: object, datatype: str) -> ComposeRefusal:
    return ComposeRefusal(RefusalReason.INVALID_TYPE, f"{value!r} does not fit a {datatype} field")


def _number_literal(value: object, dialect: SqlDialect) -> str | ComposeRefusal:
    number: object = value
    if isinstance(value, str) and _PLAIN_NUMBER.fullmatch(value):
        number = Decimal(value) if "." in value else int(value)
    if isinstance(number, bool) or not isinstance(number, (int, Decimal)):
        return _invalid(value, "numeric")
    if isinstance(number, Decimal) and not number.is_finite():
        return _invalid(value, "numeric")
    if too_many_digits(number) or too_many_fraction_digits(number):  # refused before formatting expands it
        return ComposeRefusal(RefusalReason.UNSUPPORTED_KIND, f"literals hold at most {MAX_DECIMAL_PRECISION} digits")
    # copy_abs, unlike abs, does not round to the 28-digit default context.
    digits = len(format(Decimal(number).copy_abs(), "f").replace(".", "").lstrip("0")) or 1
    if dialect.max_decimal_digits is not None and digits > dialect.max_decimal_digits:
        return ComposeRefusal(
            RefusalReason.UNSUPPORTED_KIND, f"{dialect.name} literals hold at most {dialect.max_decimal_digits} digits"
        )
    return exact_literal(number)  # an untyped decimal is DOUBLE on Athena (ATH-1)


def _boolean_literal(value: object) -> str | ComposeRefusal:
    flag = value if isinstance(value, bool) else {"true": True, "false": False}.get(str(value).lower())
    return _invalid(value, "boolean") if flag is None else render_literal(flag)


def _temporal_literal(datatype: str, value: object, dialect: SqlDialect) -> str | ComposeRefusal:
    if not isinstance(value, str):
        return _invalid(value, datatype)
    if datatype == "date":
        try:
            day = date.fromisoformat(value) if _ISO_DATE.fullmatch(value) else None
        except ValueError:
            day = None
        return _invalid(value, datatype) if day is None else f"CAST('{day.isoformat()}' AS DATE)"
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return _invalid(value, datatype)
    if (moment.tzinfo is not None) != (datatype == "dateTimeStamp"):
        return _invalid(value, datatype)  # an offset only on a dateTimeStamp, never on an offset-less value
    if datatype == "dateTimeStamp":
        return dialect.instant_literal(moment)
    return f"CAST('{moment.isoformat(sep=' ')}' AS TIMESTAMP)"


def typed_literal(datatype: str | None, value: object, dialect: SqlDialect) -> str | ComposeRefusal:
    """``value`` as a literal of the column's own type, for engines that coerce no varchar."""
    if datatype in NUMERIC_DATATYPES:
        return _number_literal(value, dialect)
    if datatype == "boolean":
        return _boolean_literal(value)
    if datatype in ("date", "dateTime", "dateTimeStamp"):
        return _temporal_literal(datatype, value, dialect)
    if datatype in ("string", "iri"):
        return render_literal(value) if isinstance(value, str) else _invalid(value, datatype)
    return ComposeRefusal(RefusalReason.UNSUPPORTED_KIND, f"no {dialect.name} literal for a {datatype} field")


def _dotted_names(sql: str, dialect: SqlDialect) -> list[str]:
    """Words next to a dot: qualified names, even where sqlglot reads one as a keyword (f.true, f.select).

    A quoted identifier is never reserved, so it is left out.
    """
    try:
        tokens = sqlglot.tokenize(sql, read=dialect.sqlglot)
    except sqlglot.errors.SqlglotError:
        return []
    dots = {i for i, t in enumerate(tokens) if t.token_type is TokenType.DOT}
    return [
        t.text
        for i, t in enumerate(tokens)
        if t.token_type is not TokenType.IDENTIFIER and (i - 1 in dots or i + 1 in dots)
    ]


def _parsed_names(sql: str, dialect: SqlDialect) -> list[str]:
    """Column and table names from the parse; none when sqlglot cannot parse ``sql`` (f.select, f.not)."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect.sqlglot)
    except sqlglot.errors.SqlglotError:
        return []
    names = [c.name for c in tree.find_all(exp.Column)]
    return names + [part for t in tree.find_all(exp.Table) for part in (t.name, t.db, t.catalog) if part]


def reserved_identifier(sql: str, dialect: SqlDialect) -> str | None:
    """The first table or column name in ``sql`` that ``dialect`` reserves, or None."""
    if not dialect.reserved:
        return None
    names = _dotted_names(sql, dialect) + _parsed_names(sql, dialect)
    return next((n for n in names if n.upper() in dialect.reserved), None)
