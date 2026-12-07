# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Re-check qualified names on restricted tables against the engine's live columns.

PostgreSQL and Redshift read ``c.name`` as a column only when ``c`` has a column
``name`` at the time the statement runs; otherwise it is the call ``name(c)``
on the whole row. The firewall checks the name against the columns the source
scan recorded, which can be stale: after ``DROP COLUMN count``, ``o.count`` is
no longer a column read but ``count(o)``. So before a statement runs on a
PostgreSQL-family engine, every qualified name on a table the caller's
``columnDenylist`` restricts is looked up in the engine's own catalog, on the
executor's own connection. A name that is not a live column, a restricted table
the catalog does not list, or a failed lookup refuses the statement.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Sequence

import sqlglot
import structlog
from coa_common.sql_qualified_names import folded_name, stored_column_references

from ..tier2.sql_firewall import UnsafeSQLError
from ..tier2.table_columns import request_restricted_tables

logger = structlog.get_logger(__name__)

# (schema or "", table) pairs -> rows of (schema, table, column)
ColumnFetcher = Callable[[list[tuple[str, str]]], Awaitable[Iterable[tuple[str, str, str]]]]
# The engine's own schema search order (``current_schemas``), for a connection that sets none.
SearchPathFetcher = Callable[[], Awaitable[Sequence[str] | str]]

SEARCH_PATH_QUERY = "SELECT current_schemas(false)"


class LiveColumnCheckError(UnsafeSQLError):
    """A qualified name on a restricted table is not one of the table's live columns."""


def _checks(sql: str, dialect: str, restricted: frozenset[str]) -> list[tuple[str, str, str, str]]:
    """(schema, table, folded name, label) for each qualified name on a restricted stored table.

    Schema and table are folded as the engine folds an identifier — a quoted name
    exact, an unquoted one lower-cased — so ``orders`` and ``"Orders"``, two distinct
    PostgreSQL tables, do not share a column list. Only membership in ``restricted``
    (the denylist's own lower-cased bare names) is compared case-insensitively.
    """
    try:
        parsed = sqlglot.parse_one(sql, read=dialect)
    except (sqlglot.errors.SqlglotError, RecursionError) as exc:
        raise LiveColumnCheckError("Unable to verify column references") from exc
    if parsed is None:
        raise LiveColumnCheckError("Unable to verify column references")
    checks = []
    for ref in stored_column_references(parsed, dialect):
        name = folded_name(ref.name)
        for table in ref.stored:
            if table.name.lower() not in restricted:
                continue
            if ref.whole_row:
                raise LiveColumnCheckError(
                    f"Access denied: whole-row reference may expose restricted columns of '{table.name.lower()}'"
                )
            schema = table.args.get("db")
            checks.append(
                (
                    folded_name(schema) if schema is not None else "",
                    folded_name(table.args.get("this")),
                    name,
                    ref.column.sql(),
                )
            )
    return checks


def parse_search_path(value: Sequence[str] | str) -> list[str]:
    """Schema names from a ``current_schemas`` result (a list, or ``{a,b}`` text); a quoted name is refused."""
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("{") and text.endswith("}"):
            text = text[1:-1]
        names = [part.strip() for part in text.split(",")]
    else:
        names = [str(part).strip() for part in value]
    if any('"' in name or "'" in name for name in names):
        raise LiveColumnCheckError("Access denied: the engine's schema search path could not be read")
    return [name.lower() for name in names if name]


def _candidates(schema: str, search_path: list[str]) -> list[str]:
    """The schemas a table name can resolve in: its own schema, else the search path in order."""
    return [schema] if schema else search_path


async def check_live_columns(
    sql: str,
    *,
    dialect: str,
    search_path: str,
    fetch: ColumnFetcher,
    fetch_search_path: SearchPathFetcher | None = None,
    restricted: frozenset[str] | None = None,
) -> None:
    """Refuse ``sql`` when a qualified name on a restricted table is not a live column of it.

    ``restricted`` defaults to the tables the request's ``columnDenylist``
    restricts; with none, nothing is fetched. ``search_path`` is the
    comma-separated schema list the connection sets: a bare table name is read
    from the first of those schemas that has the table, as the engine resolves
    it. With an empty ``search_path`` the order comes from ``fetch_search_path``
    (the engine's ``current_schemas``); when that is unavailable the bare name
    is refused. ``fetch`` runs the engine's catalog query on the executor's
    connection.
    """
    restricted = request_restricted_tables() if restricted is None else restricted
    if not restricted:
        return
    checks = _checks(sql, dialect, restricted)
    if not checks:
        return
    schemas = [part.strip().lower() for part in (search_path or "").split(",") if part.strip()]
    if not schemas and any(not schema for schema, _, _, _ in checks):
        if fetch_search_path is None:
            raise LiveColumnCheckError("Access denied: the engine's schema search path could not be read")
        try:
            schemas = parse_search_path(await fetch_search_path())
        except LiveColumnCheckError:
            raise
        except Exception as exc:
            logger.warning("live_columns_search_path_failed", error=type(exc).__name__)
            raise LiveColumnCheckError("Access denied: the engine's schema search path could not be read") from exc
    wanted = sorted(
        {(candidate, table) for schema, table, _, _ in checks for candidate in ([schema] if schema else schemas)}
    )
    if not wanted:
        raise LiveColumnCheckError("Access denied: the engine's schema search path is empty")
    try:
        rows = await fetch(wanted)
    except Exception as exc:
        logger.warning("live_columns_lookup_failed", tables=len(wanted), error=type(exc).__name__)
        raise LiveColumnCheckError("Access denied: the live columns of a restricted table could not be read") from exc
    # Keyed on the engine's own spelling, which is what a folded reference names: a
    # table stored as ``Orders`` is reached only by ``"Orders"``, never by ``orders``.
    live: dict[tuple[str, str], set[str]] = {}
    for schema, table, column in rows:
        live.setdefault((str(schema), str(table)), set()).add(str(column))
    for schema, table, name, label in checks:
        columns = next(
            (live[(candidate, table)] for candidate in _candidates(schema, schemas) if (candidate, table) in live),
            None,
        )
        if columns is None:
            logger.warning("live_columns_table_missing", table=table)
            raise LiveColumnCheckError(
                f"Access denied: the columns of '{table}' could not be read, so '{label}' cannot be checked"
            )
        if name not in columns:
            logger.warning("live_columns_not_a_column", table=table)
            raise LiveColumnCheckError(
                f"Access denied: '{label}' is not a column of '{table}' and reads as a whole-row reference, "
                f"which may expose restricted columns of '{table}'"
            )


def information_schema_query(tables: list[tuple[str, str]]) -> tuple[str, dict[str, str]]:
    """A parameterized ``information_schema.columns`` query for these (schema, table) pairs."""
    clauses = []
    params: dict[str, str] = {}
    for index, (schema, table) in enumerate(tables):
        params[f"s{index}"] = schema
        params[f"t{index}"] = table
        clauses.append(f"(lower(table_schema) = :s{index} AND lower(table_name) = :t{index})")
    sql = "SELECT table_schema, table_name, column_name FROM information_schema.columns WHERE " + " OR ".join(clauses)
    return sql, params
