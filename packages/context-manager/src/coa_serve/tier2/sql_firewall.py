# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SQL Firewall — safety and authorization gate for SQL execution.

Validates and authorizes SQL statements before execution across all engines.
Used by both Tier 1 (pre-compiled metric SQL) and Tier 2 (VKG-generated SQL).

Safety checks (always enforced):
- Only SELECT statements allowed (DDL/DML rejected via sqlglot AST).
- Dangerous functions blocked (filesystem access, network, sleep).
- Table functions blocked: every relation must be a named table, a subquery or
  a row generator (``generate_series``, ``UNNEST``). A pass-through query such as
  ``TABLE(pg.system.query(query => '...'))`` hands the source database a second
  statement no check here can see, so it is refused in every dialect.

Authorization (table/column enforcement from the principal's grant profile):
- Table allowlist: every referenced table must appear in `tableAllowlist`.
- Column denylist: referenced columns are evaluated per table against
  `columnDenylist`; `SELECT *` over a restricted table is rejected since the
  denied columns cannot be proven excluded, and so is a whole-row reference
  (the table name or alias used as a value, e.g. ``SELECT to_json(c) FROM t c``).
- Fail-closed: queries that cannot be parsed/analyzed are denied. Namespace
  and action-level authorization is enforced upstream (API Gateway authorizer).
- Row-level filtering is not done here.

Uses sqlglot for AST-based validation and table/column extraction.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import sqlglot
import structlog
from coa_common.sql_qualified_names import (
    ROW_GENERATOR_FUNCTION_NAMES,
    folded_name,
    stored_column_references,
)
from coa_common.sql_safety import (
    SQLStatementCountError,
    allowed_sql_functions,
    blocked_function_name,
    contains_mysql_executable_comment,
    dangerous_sql_ast_reason,
    dangerous_sql_functions,
    executable_select_shape_error,
    function_allowlist_enforced,
    function_not_in_allowlist,
    is_relation_source_node,
    parse_sql_for_validation,
    single_sql_statement,
    table_source_reason,
)

from ..schema_visibility import request_schema_visibility
from .cedar_authorizer import CedarAuthorizer, NullCedarAuthorizer, RealCedarAuthorizer
from .strategy import is_bare_not_answerable_sql
from .table_columns import (
    TableColumns,
    denylisted_tables,
    request_restricted_columns,
    request_table_columns,
)
from .table_columns import default_catalog as default_table_columns
from .table_qualifier import identifiers_bind_everywhere, real_tables, resolves_to_cte

logger = structlog.get_logger(__name__)

_COMMENT_PATTERN = re.compile(r"/\*.*?\*/|--[^\n]*", re.DOTALL)
# What a log may keep of a rejected statement: its structure, not its values. Each
# becomes ``?``: an E'...' string (backslash escapes, as in Postgres), a plain
# single-quoted string (only '' escapes a quote, as in Trino and standard SQL, so a
# value ending in a backslash such as 'C:\' closes where the dialect closes it), a
# dollar-quoted string ($$...$$, $tag$...$tag$, closed only by its own tag), a
# comment, and a number (decimal, scientific or 0x hex). An unterminated string or
# comment masks to the end. Identifiers stay, so the rule that rejected the
# statement can be found: a double-quoted identifier is matched first and kept as it
# is, so a quote inside it ("it's") is never read as the start of a string. One
# left open (no closing quote) runs to the end and is masked like any literal, or
# the values after it would be kept as part of the "identifier".
_LOG_MASK = re.compile(
    r'"(?:[^"]|"")*(?:(?P<dq_close>")|$)'
    r"|\b[eE]'(?:[^'\\]|\\.|'')*(?:'|$)"
    r"|'(?:[^']|'')*(?:'|$)"
    r"|\$(?P<tag>\w*)\$.*?(?:\$(?P=tag)\$|$)"
    r"|/\*.*?(?:\*/|$)|--[^\n]*"
    r"|\b0[xX][0-9a-fA-F]+\b|\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b",
    re.DOTALL,
)
MASKED_SQL_LOG_CHARS = 2000
# An E'' string with a backslash in it: Postgres reads escapes there, Trino (no E''
# strings) reads the backslash as text, so where the string ends depends on the engine.
_E_STRING_WITH_BACKSLASH = re.compile(r"\b[eE]'(?:[^'\\]|'')*\\")


def _mask_token(match: re.Match[str]) -> str:
    """A closed double-quoted identifier as it is; anything else (a literal, a comment, an open quote) as ``?``."""
    return match.group(0) if match.group("dq_close") else "?"


def masked_sql(sql: str) -> str:
    """``sql`` for a log: its strings, numbers and comments replaced by ``?``, on one line.

    Uncut, so a hash of it tells long statements apart; cut it with
    :func:`truncate_for_log` for the log line.

    Works on SQL that does not parse, which is one of the rejections it is for.
    """
    # Where the engines disagree on what is a string, mask everything from that
    # point as one value: a double quote left open (which quotes pair up is then a
    # guess, and a "closed" identifier may span a string), and an E'' string with a
    # backslash in it (see _E_STRING_WITH_BACKSLASH).
    cut = len(sql)
    if sql.replace('""', "").count('"') % 2:
        cut = sql.index('"')
    if ambiguous := _E_STRING_WITH_BACKSLASH.search(sql):
        cut = min(cut, ambiguous.start())
    masked = " ".join(_LOG_MASK.sub(_mask_token, sql[:cut]).split())
    return masked if cut == len(sql) else f"{masked} ?".strip()


def truncate_for_log(text: str, limit: int = MASKED_SQL_LOG_CHARS) -> str:
    """``text`` cut to ``limit`` characters, the last one ``…`` when it was cut."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


_BLOCKED_STATEMENTS = re.compile(
    r"^\s*(MSCK\s+REPAIR|CREATE|DROP|ALTER|INSERT|DELETE|UPDATE|MERGE|UNLOAD|PREPARE|EXECUTE|EXPLAIN)\b",
    re.IGNORECASE,
)

# Allowlist: only these top-level AST node types pass validation.
# - Select: plain queries and CTE-wrapped queries
# - Union/Intersect/Except: set operations combining SELECT results
# Pattern from Apache Airflow common-ai sql_validation (allowlist > denylist).
_SAFE_STATEMENT_TYPES: tuple[type[sqlglot.exp.Expression], ...] = (
    sqlglot.exp.Select,
    sqlglot.exp.Union,
    sqlglot.exp.Intersect,
    sqlglot.exp.Except,
)

# Deep-scan denylist: data-modifying nodes that must not appear anywhere in
# the AST, even inside otherwise-safe set operations or CTEs. Catches bypass
# vectors like `WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d`.
_DATA_MODIFYING_NODES: tuple[type[sqlglot.exp.Expression], ...] = (
    sqlglot.exp.Insert,
    sqlglot.exp.Update,
    sqlglot.exp.Delete,
    sqlglot.exp.Merge,
    sqlglot.exp.Into,
    sqlglot.exp.Create,
    sqlglot.exp.Drop,
    sqlglot.exp.Alter,
)


# Grant profile keys carrying the principal's resolved data-access overrides.
# These mirror the ResourceRoleMapping fields written by the control-plane
# grant API (tableAllowlist: list[str], columnDenylist: dict[str, list[str]]).
_TABLE_ALLOWLIST_KEY = "tableAllowlist"
_COLUMN_DENYLIST_KEY = "columnDenylist"
# Emergency switch for the stored-name rule (:meth:`SQLFirewall.stored_name_rule_enabled`).
_STORED_NAME_RULE_ENV = "SCL_SQL_FIREWALL_STORED_NAME_RULE"


# Nodes whose presence makes a projection depend on the rows read (a column, a
# star, an aggregate or a window); a projection with none of them is a constant.
_DATA_DEPENDENT_NODES: tuple[type[sqlglot.exp.Expression], ...] = (
    sqlglot.exp.Column,
    sqlglot.exp.Star,
    sqlglot.exp.AggFunc,
    sqlglot.exp.Window,
)


def _references_a_table(parsed: sqlglot.exp.Expression | None) -> bool:
    """Whether ``parsed`` reads at least one real table.

    CTE references and row generators (``generate_series(...)``, ``UNNEST``)
    parse as ``Table`` nodes but read no stored data, so they do not count.
    Other table functions never reach this check: ``table_source_reason``
    refuses them in the safety check first.
    ``None`` (nothing parsed) returns False, so the caller refuses it.

    A reference counts as a CTE here when it binds to one on *any* engine
    (``on_any_engine``), the opposite of the table checks: Trino/Athena bind
    ``FROM x`` to ``WITH X``, so counting it as a stored table would skip this
    refusal for a statement that reads only its own constants.
    """
    if parsed is None:
        return False
    return any(
        table.name and not isinstance(table.this, sqlglot.exp.Func) and not resolves_to_cte(table, on_any_engine=True)
        for table in parsed.find_all(sqlglot.exp.Table)
    )


def _set_operation_branches(parsed: sqlglot.exp.Expression) -> list[sqlglot.exp.Expression]:
    """The SELECT branches of a top-level (possibly nested) UNION/INTERSECT/EXCEPT."""
    if isinstance(parsed, sqlglot.exp.SetOperation):
        return _set_operation_branches(parsed.left) + _set_operation_branches(parsed.right)
    if isinstance(parsed, sqlglot.exp.Subquery):
        return _set_operation_branches(parsed.this)
    return [parsed]


def _is_inert_constant(projection: sqlglot.exp.Expression) -> bool:
    """A bare number, boolean or NULL (optionally aliased): a constant that cannot spell a name."""
    node = projection.this if isinstance(projection, sqlglot.exp.Alias) else projection
    if isinstance(node, sqlglot.exp.Literal):
        return not node.is_string
    return isinstance(node, sqlglot.exp.Boolean | sqlglot.exp.Null)


def _projects_only_constants(parsed: sqlglot.exp.Expression) -> bool:
    """Whether any top-level (UNION) branch projects only constants, at least one text-capable.

    ``SELECT 'customer_id' AS c FROM orders`` reads a table but returns only
    text from the statement itself, so for a schema-blind caller it is the same
    echo channel as a FROM-less SELECT. A projection is data-dependent when it
    contains a column, star, aggregate or window; a constant that is a bare
    number/boolean/NULL (``SELECT 1 FROM t``) cannot carry a name and is not
    counted against the statement, but string literals and constant
    expressions (``CHR(99) || CHR(117)``) are. One such branch is enough: a
    UNION with a data branch still returns the constant branch's text.
    """
    return any(_branch_echoes_text(branch) for branch in _set_operation_branches(parsed))


def _branch_echoes_text(branch: sqlglot.exp.Expression) -> bool:
    if not isinstance(branch, sqlglot.exp.Select) or not branch.expressions:
        return False
    text_constant = False
    for projection in branch.expressions:
        if any(isinstance(node, _DATA_DEPENDENT_NODES) for node in projection.walk()):
            return False
        text_constant = text_constant or not _is_inert_constant(projection)
    return text_constant


def _schema_echo_reason(parsed: sqlglot.exp.Expression | None) -> str | None:
    """Why a statement can only echo text from its own SQL, or None when it reads data."""
    if not _references_a_table(parsed):
        return _NO_TABLE_REASON
    if parsed is not None and _projects_only_constants(parsed):
        return _CONSTANT_PROJECTION_REASON
    return None


_NO_TABLE_REASON = "Query must read from a data source"
_CONSTANT_PROJECTION_REASON = "Query must return data from a data source"


def _normalized_table_allowlist(allowlist_raw: list[Any] | tuple[Any, ...] | None) -> set[str] | None:
    """Lower-cased ``tableAllowlist``, or None when the grant sets no table constraint.

    The one place the allowlist is normalized, shared by :meth:`SQLFirewall.evaluate`
    and :func:`tables_visible_to` so the SQL gate and the trace filter cannot
    disagree about which tables a principal may see.

    SQL identifiers are case-insensitive for unquoted names, so the allowlist must
    not be bypassed by varying case (e.g. ``SELECT * FROM ORDERS``).

    ``is not None``, not truthiness: an ABSENT allowlist means "no table
    constraint", but an explicitly EMPTY one means "no tables permitted".

    Raises:
        TypeError: If a member does not name non-empty identifiers (callers fail closed).
    """
    if allowlist_raw is None:
        return None
    allowlist = {_grant_table_key(table) for table in allowlist_raw}
    if any(not _valid_grant_table_key(table) for table in allowlist):
        raise TypeError("table names must contain non-empty identifiers")
    return allowlist


# The root Glue Data Catalog, lower-cased: Athena's built-in ``AwsDataCatalog``
# and Redshift's Glue auto-mount external catalog. A ``database.table`` grant
# entry names a table in it, so ``awsdatacatalog.crm_db.customers`` is the same
# entry. Shared by the executors' routing and rewrite checks so they cannot drift.
AWS_DATA_CATALOG = "awsdatacatalog"


# Per-engine system catalog, for the direct-JDBC serve path. Keyed by the sqlglot
# target dialect the composite executor transpiles to (postgres / redshift / mysql
# / tsql). These mirror the ``system_schema_pattern`` values source discovery
# excludes (the coa_sources dialects), kept here as an independent serve-path copy
# so the query gate does not depend on the discovery package. Matched case-insensitively.
#
# ``_SYSTEM_SCHEMA_PATTERNS`` entries are refused as a table's SCHEMA qualifier (a
# qualified ``pg_catalog.pg_tables`` or ``sys.objects``). ``_SYSTEM_RELATION_PATTERNS``
# entries are refused as a BARE table name, because PostgreSQL and Redshift resolve an
# unqualified name against the system catalog through the default ``search_path``. MySQL
# pins the active database and SQL Server's bare names are first qualified to the
# onboarded schema, so neither carries a bare-relation pattern.
_SYSTEM_SCHEMA_PATTERNS: dict[str, re.Pattern[str]] = {
    "postgres": re.compile(r"^(pg_catalog|pg_toast.*|information_schema)$", re.IGNORECASE),
    "redshift": re.compile(r"^(pg_.*|information_schema|catalog_history)$", re.IGNORECASE),
    "mysql": re.compile(r"^(information_schema|mysql|performance_schema|sys)$", re.IGNORECASE),
    "tsql": re.compile(r"^(sys|information_schema|guest|db_.*)$", re.IGNORECASE),
}
_SYSTEM_RELATION_PATTERNS: dict[str, re.Pattern[str]] = {
    "postgres": re.compile(r"^pg_", re.IGNORECASE),
    # Redshift exposes pg_* plus svv_/stl_/stv_/svl_ system views and the SYS_*
    # monitoring views (sys_query_history …), all resolvable with no schema.
    "redshift": re.compile(r"^(pg_|svv_|stl_|stv_|svl_|sys_)", re.IGNORECASE),
}

# Catalog-introspection FUNCTIONS, for the direct-JDBC serve path. These read the
# engine's system catalog by function name rather than as a table reference, so the
# schema/relation patterns above — which only walk real table nodes — do not bound
# them, nor does the namespace table allowlist. ``pg_get_viewdef`` returns the full
# text of a view in any schema; ``to_regclass`` / ``has_table_privilege`` reveal
# whether a relation exists outside the onboarded schemas. ``dangerous_sql_functions``
# (shared with onboarding) blocks file / dblink / XML side-effecting functions, not
# metadata reads, so these are refused here, engine by engine, by the same
# ``blocked_function_name`` matching the dangerous-function gate uses (case- and
# qualifier-insensitive). PostgreSQL and Redshift share the pg_* catalog surface;
# MySQL has no such name-callable catalog functions (its catalog is the qualified
# ``information_schema`` / ``mysql`` schemas the pattern above already refuses).
_PG_CATALOG_FUNCTIONS: frozenset[str] = frozenset(
    {
        "pg_get_viewdef",
        "pg_get_functiondef",
        "pg_get_ruledef",
        "pg_get_indexdef",
        "pg_get_triggerdef",
        "pg_get_constraintdef",
        "pg_get_expr",
        "pg_get_tabledef",
        "pg_get_ddl",
        "pg_get_late_binding_view_cols",
        "to_regclass",
        "to_regproc",
        "to_regprocedure",
        "to_regoper",
        "to_regoperator",
        "to_regtype",
        "to_regnamespace",
        "to_regrole",
        "to_regcollation",
        "pg_table_is_visible",
        "pg_type_is_visible",
        "pg_function_is_visible",
        "obj_description",
        "col_description",
        "shobj_description",
        "has_table_privilege",
        "has_column_privilege",
        "has_any_column_privilege",
        "has_schema_privilege",
        "has_database_privilege",
        "has_sequence_privilege",
        "has_function_privilege",
        "has_foreign_data_wrapper_privilege",
        "has_language_privilege",
        "has_server_privilege",
        "has_tablespace_privilege",
        "has_type_privilege",
    }
)
_SYSTEM_FUNCTION_SETS: dict[str, frozenset[str]] = {
    "postgres": _PG_CATALOG_FUNCTIONS,
    "redshift": _PG_CATALOG_FUNCTIONS,
    "tsql": frozenset(
        {
            "object_definition",
            "object_id",
            "object_name",
            "object_schema_name",
            "col_name",
            "has_perms_by_name",
        }
    ),
}


def _grant_table_key(entry: Any) -> str:
    """One ``tableAllowlist`` / ``columnDenylist`` table entry, as references are matched against it.

    A bare entry (``customers``) is only lower-cased. A ``database.table`` entry
    is lower-cased with each part unquoted, and ``awsdatacatalog.database.table``
    reads as ``database.table``.
    """
    lowered = str(entry).lower().strip()
    parts = [part.strip().strip('"`[]') for part in lowered.split(".")]
    if len(parts) == 3 and parts[0] == AWS_DATA_CATALOG:
        parts = parts[1:]
    return ".".join(parts)


def _valid_grant_table_key(table: str) -> bool:
    """Whether a normalized grant entry names only non-empty identifiers."""
    return bool(table) and all(table.split("."))


def _normalized_column_denylist(denylist_raw: dict[Any, Any]) -> tuple[dict[str, set[str]], str | None]:
    """Lower-case a column denylist, returning a fail-closed reason for malformed entries."""
    denylist: dict[str, set[str]] = {}
    for table, columns in denylist_raw.items():
        if not isinstance(columns, (list, tuple, set, frozenset)):
            return {}, f"Invalid columnDenylist format for table '{table}': expected list"
        table_key = _grant_table_key(table)
        if not _valid_grant_table_key(table_key):
            return {}, f"Invalid columnDenylist table name: '{table}'"
        denylist[table_key] = {str(column).lower() for column in columns}
    return denylist, None


_AMBIGUOUS_TABLE_KEY = "\0"


def _table_reference_key(table: sqlglot.exp.Table) -> str:
    """Exact normalized spelling of a parsed table reference, across one to four parts."""
    if any("." in part.name for part in table.parts):
        return _AMBIGUOUS_TABLE_KEY
    return _grant_table_key(".".join(part.name for part in table.parts))


def _known_table_columns(table: sqlglot.exp.Table, known: TableColumns | None) -> frozenset[str] | None:
    """A stored table's real column names from ``known`` (keyed ``schema.table``), or None when absent.

    A schema-qualified reference uses only its own schema's list, so a column of
    ``public.customers`` never counts for ``s.customers``. A bare reference may
    resolve to any schema's table of that name, so only the names every such
    list has count.
    """
    if not known:
        return None
    name = table.name.lower()
    if table.db:
        return known.get(f"{table.db.lower()}.{name}")
    lists = [columns for key, columns in known.items() if key.rsplit(".", 1)[-1] == name]
    if not lists:
        return None
    return frozenset.intersection(*lists)


def _bare_table_name(name: str) -> str:
    """Last identifier component of a table name, unquoted and lower-cased.

    Mirrors how :meth:`SQLFirewall._analyze_refs` keys a referenced table
    (sqlglot's ``Table.name``, lower-cased), so ``db.Orders`` and ``"orders"``
    both match an allowlist entry ``orders`` — exactly the tables the firewall
    would let a query read.
    """
    last = str(name).strip().rsplit(".", 1)[-1]
    return last.strip().strip('"`[]').lower()


def tables_visible_to(tables: list[str] | None, profile: dict[str, Any] | None) -> list[str]:
    """Drop the table names the principal's ``tableAllowlist`` does not permit.

    Use on every table list that reaches the caller (trace step details, response
    metadata). The firewall already stops SQL against a table outside the
    allowlist; this keeps the NAMES of such tables — surfaced by retrieval or the
    FK walk, never queried — out of what the caller sees.

    No allowlist on the grant: the list is returned unchanged (as a new list). A
    malformed allowlist: nothing is returned (fails closed, as the firewall
    denies every query for such a grant).
    """
    names = list(tables or [])
    allowlist_raw = (profile or {}).get(_TABLE_ALLOWLIST_KEY)
    if allowlist_raw is None:
        return names
    if not isinstance(allowlist_raw, (list, tuple)):
        logger.warning("trace_table_filter_malformed_allowlist", reason="expected list")
        return []
    try:
        allowlist = _normalized_table_allowlist(allowlist_raw)
    except TypeError:
        logger.warning("trace_table_filter_malformed_allowlist", reason="invalid members")
        return []
    if allowlist is None:
        return names
    # A name that normalizes to nothing ("", ".", "db.") is not a table; never let
    # it match an empty-string allowlist entry.
    return [t for t in names if (bare := _bare_table_name(t)) and _name_allowed(t, bare, allowlist)]


def column_denylist_for(name: str, profile: dict[str, Any] | None) -> frozenset[str] | None:
    """The names the grant's ``columnDenylist`` denies on the table (or graph source) ``name``.

    Entries are matched like ``tableAllowlist`` entries (case-insensitive, by bare name);
    the denied names are returned as written. An empty set means no restriction; ``None``
    means the denylist is malformed (callers fail closed).
    """
    raw = (profile or {}).get(_COLUMN_DENYLIST_KEY)
    if raw is None:
        return frozenset()
    if not isinstance(raw, dict):
        return None
    bare = _bare_table_name(name)
    denied: set[str] = set()
    for table, columns in raw.items():
        if not _valid_grant_table_key(_grant_table_key(table)):
            return None
        if not _name_allowed(str(table), _bare_table_name(str(table)), {bare}):
            continue
        if not isinstance(columns, (list, tuple)):
            return None
        denied.update(str(c) for c in columns)
    return frozenset(denied)


def _name_allowed(name: str, bare: str, allowlist: set[str]) -> bool:
    """A listed table name passes a bare entry for its table or an exact qualified entry."""
    if bare in allowlist:
        return True
    exact = _grant_table_key(name)
    return bool(exact) and exact in allowlist


def _cedar_table_names(tables: list[str]) -> list[str]:
    """The referenced tables in one spelling per table, for the Cedar gate.

    Lower-cased, with the root Glue catalog dropped, as grant entries are read
    (`_grant_table_key`): ``crm_db.customers``, ``"CRM_DB".customers`` and
    ``AwsDataCatalog.crm_db.customers`` all name one table, so a table-scoped
    policy sees ``crm_db.customers`` for each. Order kept, duplicates dropped.
    """
    out: list[str] = []
    for table in tables:
        key = _grant_table_key(table)
        if key and key not in out:
            out.append(key)
    return out


class UnsafeSQLError(ValueError):
    """Raised when SQL fails safety validation (non-SELECT, dangerous functions, etc.)."""


class NamespaceSQLScopeError(ValueError):
    """Raised when SQL names an object outside the requested namespace's sources."""


def _row_generator_alias_columns(
    parsed: sqlglot.exp.Expression,
) -> dict[str, set[int]]:
    """Column names a statement declares on a row generator's alias (``AS t(x)``), lowercased.

    Maps each name to the ids of the SELECT scopes whose own FROM/JOIN items declare
    it, because the exemption is per scope: a name declared by an outer statement's
    row generator does not make a bare name of the same spelling safe inside a
    subquery that selects from a stored table.

    Only these names, never a relation or CTE alias name: a relation alias names a
    source, so a bare column of that name still binds to whichever relation in
    scope declares the column, and on PostgreSQL and Redshift that can be a stored
    table. A row generator's declared column, by contrast, is a value the caller's
    own text produced, and it is the only name a render moves from ``t.x`` to a
    bare ``x`` (see :meth:`SQLFirewall.require_render_within_checked_references`).
    """
    names: dict[str, set[int]] = {}
    for alias in parsed.find_all(sqlglot.exp.TableAlias):
        source = alias.parent
        if not isinstance(source, sqlglot.exp.Unnest) and not _is_row_generator_source(source):
            continue
        declared = {col.name.lower() for col in alias.columns if col.name}
        # ``WITH ORDINALITY AS u(x, n)``: sqlglot keeps the ordinality column as ``offset``.
        for node in (source, source.args.get("this")):
            offset = node.args.get("offset") if isinstance(node, sqlglot.exp.Expression) else None
            if isinstance(offset, sqlglot.exp.Identifier) and offset.name:
                declared.add(offset.name.lower())
        scope = _enclosing_select(source)
        for name in declared:
            names.setdefault(name, set()).add(id(scope) if scope is not None else 0)
    return names


def _enclosing_select(node: sqlglot.exp.Expression | None) -> sqlglot.exp.Select | None:
    """The nearest SELECT that encloses ``node``, or None."""
    current = node.parent if node is not None else None
    while current is not None:
        if isinstance(current, sqlglot.exp.Select):
            return current
        current = current.parent
    return None


def _bare_name_binds_outside_its_generator(
    parsed: sqlglot.exp.Expression, name: str, declaring_scopes: set[int]
) -> bool:
    """Whether any bare ``name`` in ``parsed`` sits in a scope that does not declare it.

    The engine resolves a bare column against the nearest FROM, so an occurrence
    inside a subquery or LATERAL whose own FROM is a stored table binds there, not
    to the outer row generator's column.
    """
    for column in parsed.find_all(sqlglot.exp.Column):
        if column.args.get("table") is not None:
            continue
        this = column.args.get("this")
        if not isinstance(this, sqlglot.exp.Identifier) or this.name.lower() != name:
            continue
        scope = _enclosing_select(column)
        if (id(scope) if scope is not None else 0) not in declaring_scopes:
            return True
    return False


def _is_row_generator_source(source: sqlglot.exp.Expression | None) -> bool:
    """Whether a FROM/JOIN item generates its rows from a value (``UNNEST``, ``generate_series``)."""
    if not isinstance(source, sqlglot.exp.Expression):
        return False
    inner = source.args.get("this") if isinstance(source, sqlglot.exp.Table) else source
    return isinstance(inner, sqlglot.exp.Unnest | sqlglot.exp.GenerateSeries | sqlglot.exp.Explode) or (
        isinstance(inner, sqlglot.exp.Anonymous) and str(inner.name or "").lower() in ROW_GENERATOR_FUNCTION_NAMES
    )


def _cte_names(parsed: sqlglot.exp.Expression) -> frozenset[str]:
    """Names a statement declares as CTEs (lowercased)."""
    return frozenset(cte.alias_or_name.lower() for cte in parsed.find_all(sqlglot.exp.CTE) if cte.alias_or_name)


def _star_reads_stored_table(parsed: sqlglot.exp.Expression, cte_names: frozenset[str]) -> bool:
    """Whether any unqualified ``*`` projection selects directly from a stored table.

    Fails closed: a star whose SELECT has a source other than a derived table or a
    CTE reference counts as reading a stored table.
    """
    for star in parsed.find_all(sqlglot.exp.Star):
        select = star.parent
        if not isinstance(select, sqlglot.exp.Select):
            continue  # COUNT(*) and similar: not a projection
        sources: list[sqlglot.exp.Expression] = []
        from_ = select.args.get("from_") or select.args.get("from")
        if from_ is not None and from_.this is not None:
            sources.append(from_.this)
        sources.extend(join.this for join in select.args.get("joins") or [] if join.this is not None)
        if not sources:
            return True
        for source in sources:
            if isinstance(source, sqlglot.exp.Subquery):
                continue
            if isinstance(source, sqlglot.exp.Table) and not source.db and source.name.lower() in cte_names:
                continue
            return True
    return False


def _parse_for_scope(sql: str, *, read: str) -> sqlglot.exp.Expression:
    """Parse ``sql`` for a scope check, failing closed on any parse problem.

    Both scope gates — :meth:`SQLFirewall.validate_namespace_sql_scope` and
    :meth:`SQLFirewall.reject_engine_system_references` — turn an unparseable or
    too-deep statement into a denial rather than a raw exception (the same set
    :meth:`SQLFirewall.requires_namespace_scope_check` routes to the first of
    them), so a token error, a recursion-depth failure, and a ``None`` parse all
    map to one ``NamespaceSQLScopeError`` denial shared by both.
    """
    try:
        parsed = sqlglot.parse_one(sql, read=read)
    except (sqlglot.errors.SqlglotError, RecursionError) as exc:
        raise NamespaceSQLScopeError("Unable to verify SQL references") from exc
    if parsed is None:
        raise NamespaceSQLScopeError("Unable to verify SQL references")
    return parsed


def _relation_sources(select: sqlglot.exp.Select) -> list[sqlglot.exp.Expression]:
    """The FROM and JOIN items of one SELECT (its own scope, not nested queries)."""
    # sqlglot renamed "from" to "from_"; read both under the >=25 floor.
    from_ = select.args.get("from_") or select.args.get("from")
    sources = [from_.this] if from_ is not None else []
    return sources + [join.this for join in select.args.get("joins") or []]


def _identifier(node: sqlglot.exp.Expression) -> sqlglot.exp.Identifier:
    """A column's name or qualifier as an Identifier, quoting kept."""
    return node if isinstance(node, sqlglot.exp.Identifier) else sqlglot.exp.to_identifier(node.name)


def _is_misparsed_table_statement(table: sqlglot.exp.Table) -> bool:
    """``(TABLE customers)``: sqlglot reads a table named ``TABLE`` aliased ``customers``.

    The engine reads the stored table ``customers``. Unquoted ``TABLE`` is a
    reserved word on every engine, so it is never a real table name; a statement
    holding it is refused as unparsable rather than checked against the wrong table.
    """
    ident = table.this
    return isinstance(ident, sqlglot.exp.Identifier) and not ident.quoted and ident.this.upper() == "TABLE"


def _parenthesized_tables(source: sqlglot.exp.Expression) -> set[str] | None:
    """Stored tables a parenthesized table reference reads, or None when it is not one.

    ``FROM (customers) c`` and ``FROM ((customers JOIN orders ON ...)) c`` parse as
    a Subquery wrapping a Table: the alias names those stored tables, not a row
    built by a SELECT. A wrapped CTE reference reads only what the CTE projected.
    """
    body = source
    while isinstance(body, (sqlglot.exp.Subquery, sqlglot.exp.Paren)):
        body = body.this
    if body is source or isinstance(body, sqlglot.exp.Query):
        return None
    return {t.name.lower() for t in real_tables(body)}


def _relation_names(source: sqlglot.exp.Expression) -> list[sqlglot.exp.Identifier]:
    """The names a FROM/JOIN item declares, quoting kept: its alias first, then a stored table's own name."""
    names = []
    alias = source.args.get("alias")
    if isinstance(alias, sqlglot.exp.TableAlias) and isinstance(alias.this, sqlglot.exp.Identifier):
        names.append(alias.this)
    if isinstance(source, sqlglot.exp.Table) and isinstance(source.this, sqlglot.exp.Identifier):
        names.append(source.this)
    return names


def _source_tables(source: sqlglot.exp.Expression) -> set[str]:
    """Stored tables a FROM/JOIN item reads directly; none for a CTE or derived query."""
    if isinstance(source, sqlglot.exp.Table):
        return set() if resolves_to_cte(source) else {source.name.lower()}
    return _parenthesized_tables(source) or set()


def _bind_relation(node: sqlglot.exp.Expression, ref: sqlglot.exp.Identifier) -> set[str] | None:
    """Resolve ``ref`` (a table name or alias) as SQL does from ``node``.

    Walks outward through the enclosing SELECTs to the first whose FROM/JOIN
    items declare the name on every engine (``identifiers_bind_everywhere``) and
    returns the stored tables it binds to there: several when ambiguous, none for
    a CTE or derived table. A declaration matching only case-insensitively
    (``"C"`` for ``c``) binds on Trino but not on Postgres, so its tables are
    added and the walk goes on. Returns None when no scope declares the name on
    every engine; the caller falls back to every table of that name or alias.
    A non-LATERAL derived table cannot see its sibling FROM items, so a reference
    inside one binds further out.
    """
    folded = ref.this.lower()
    candidates: set[str] = set()
    item: sqlglot.exp.Expression | None = None
    child: sqlglot.exp.Expression = node
    scope = node.parent
    while scope is not None:
        inside_derived_table = (
            isinstance(child, (sqlglot.exp.From, sqlglot.exp.Join))
            and item is child.this
            and isinstance(item, sqlglot.exp.Subquery)
        )
        if isinstance(scope, sqlglot.exp.Select) and not inside_derived_table:
            exact = False
            for source in _relation_sources(scope):
                names = _relation_names(source)
                if not any(name.this.lower() == folded for name in names):
                    continue
                candidates |= _source_tables(source)
                # An alias hides a stored table's own name (``orders`` in ``FROM orders o``
                # binds further out), so only the first name, the alias when there is one,
                # stops the walk; the own name still charges its table.
                exact = exact or identifiers_bind_everywhere(names[0], ref)
            if exact:
                return candidates
        item, child, scope = child, scope, scope.parent
    return None


def _unattributed_relation(parsed: sqlglot.exp.Expression) -> str | None:
    """The first relation in ``parsed`` that names no stored table, or None.

    Table functions (``TABLE(pg.system.query(query => '...'))``, ``OPENQUERY``,
    a user-defined function in FROM) read tables the statement does not name,
    so no table or column check can see them. The safety check refuses them in
    every dialect (``coa_common.sql_safety.table_source_reason``); the
    authorization and namespace-scope checks refuse them too, rather than
    skipping a nameless Table node.
    """
    for node in parsed.walk():
        reason = table_source_reason(node)
        if reason is not None:
            return reason
    return None


@dataclass(frozen=True)
class _QueryRefs:
    """Table and column references extracted from a SQL statement.

    All table names are bare (last identifier component) to match the
    grant profile's allowlist/denylist keys. Columns are grouped by their
    resolved table; unqualified columns are tracked separately because they
    may belong to any in-scope table (evaluated fail-closed).
    """

    tables: frozenset[str]
    columns_by_table: dict[str, set[str]]
    unqualified_columns: frozenset[str]
    star_tables: frozenset[str]
    bare_star: bool
    # One ``(bare, exact)`` pair per distinct real-table reference. ``exact`` is
    # its normalized one- to four-part spelling; the root Glue catalog is omitted.
    table_refs: frozenset[tuple[str, str]] = frozenset()
    # Tables whose name or alias is used as a value (a whole-row reference such as
    # ``SELECT c FROM customers c``); like ``c.*``, it exposes every column.
    whole_row_tables: frozenset[str] = frozenset()
    # Tables given a column alias list (``customers AS x(id, s)``), which renames
    # their columns by position, so a denied column can be read under another name.
    renamed_tables: frozenset[str] = frozenset()
    # Set when a relation names no stored table (a table function or pass-through
    # query): the label from ``table_source_reason``, and every other field is empty.
    unattributed_relation: str | None = None
    # Set when any NATURAL join in the statement (CTEs and subqueries included) compares
    # columns the statement never names; statement-wide on purpose, like unqualified columns.
    natural_join: bool = False


@dataclass(frozen=True)
class FirewallResult:
    """Outcome of a SQL firewall evaluation.

    Attributes:
        denied: True if the query was blocked by the firewall.
        authorized_sql: The (possibly rewritten) SQL authorized for execution.
            Same as input when no rewriting is applied.
        reason: Human-readable denial reason, or None if allowed.
    """

    denied: bool
    authorized_sql: str
    reason: str | None = None


def _parse_one_statement(sql: str, dialect: str) -> sqlglot.exp.Expression:
    try:
        return single_sql_statement(parse_sql_for_validation(sqlglot, sql, dialect))
    except SQLStatementCountError as exc:
        raise UnsafeSQLError(str(exc)) from exc
    except (sqlglot.errors.SqlglotError, RecursionError) as exc:
        raise UnsafeSQLError("Failed to parse SQL statement") from exc


class SQLFirewall:
    """Safety and authorization gate for SQL execution.

    Safety checks are always enforced (statement type, dangerous functions).
    Authorization enforces table/column access from the caller's grant profile
    (``tableAllowlist`` / ``columnDenylist``) and fails closed on parse errors.

    A ``CedarAuthorizer`` adds a namespace-level policy gate that runs
    AFTER the structural checks pass (an additional deny, never a relaxation).
    The default is the REAL ``cedarpy``-backed ``RealCedarAuthorizer`` (evaluates
    ``query`` on the namespace vs the caller's Roles-table role policies, and
    denies when none is available); set ``SCL_DISABLE_CEDAR=true`` to swap in
    ``NullCedarAuthorizer`` (opt-out of the policy layer only — structural checks
    still apply).
    """

    def __init__(self, cedar_authorizer: CedarAuthorizer | None = None):
        """Select the Cedar authorizer used for the namespace policy gate.

        Args:
            cedar_authorizer: Explicit authorizer to use. When None, a
                ``NullCedarAuthorizer`` is used if ``SCL_DISABLE_CEDAR`` is set,
                otherwise the real ``cedarpy``-backed authorizer.
        """
        if cedar_authorizer is not None:
            self._cedar: CedarAuthorizer = cedar_authorizer
        elif os.environ.get("SCL_DISABLE_CEDAR", "").lower() == "true":
            self._cedar = NullCedarAuthorizer()
        else:
            self._cedar = RealCedarAuthorizer()

    @staticmethod
    def check_statement_type(sql: str) -> None:
        """Cheap, dialect-independent safety gate: reject blocked statement types.

        Matches leading DDL/DML keywords (DROP/INSERT/UPDATE/DELETE/…) via regex
        WITHOUT parsing, so it can run before any dialect is known (e.g. before a
        source lookup on the direct-JDBC path). ``validate`` calls this first; it is
        also exposed so callers that must fail-fast on a dangerous statement before
        resolving the engine/dialect can gate cheaply.

        Raises:
            UnsafeSQLError: If the statement type is not allowed.
        """
        stripped = _COMMENT_PATTERN.sub(" ", sql).strip()
        if _BLOCKED_STATEMENTS.match(stripped):
            raise UnsafeSQLError("Statement type not allowed")

    def validate(self, sql: str, dialect: str = "trino") -> None:
        """Validate SQL safety: only SELECT/set-operations allowed, no dangerous functions.

        Uses an allowlist approach (safer than denylist): only explicitly permitted
        statement types pass. Additionally walks the full AST to reject data-modifying
        nodes hidden inside CTEs or subqueries (defense-in-depth).

        ``dialect`` is the sqlglot read-dialect for parsing. It defaults to ``"trino"``
        (the VKG/NL-generated SQL the firewall usually sees). Callers that validate SQL
        already transpiled to an engine dialect (e.g. the direct-JDBC path, which
        re-transpiles to postgres/redshift before execution) must pass the
        matching dialect so a valid engine statement isn't rejected as unparseable.

        Raises:
            UnsafeSQLError: If SQL is not a safe read-only statement.
        """
        self._parse_validated(sql, dialect, self.check_statement_type)

    @staticmethod
    def _parse_validated(sql: str, dialect: str, check_statement_type: Callable[[str], None]) -> sqlglot.exp.Expression:
        """Run every :meth:`validate` check and return the parsed statement."""
        check_statement_type(sql)
        if contains_mysql_executable_comment(sql, dialect):
            raise UnsafeSQLError("MySQL executable comments are not allowed")

        parsed = _parse_one_statement(sql, dialect)
        if not isinstance(parsed, _SAFE_STATEMENT_TYPES):
            raise UnsafeSQLError(f"Only SELECT statements are allowed, got: {type(parsed).__name__}")

        shape_error = executable_select_shape_error(parsed, dialect=dialect)
        if shape_error:
            raise UnsafeSQLError(shape_error)

        # Deep scan: reject data-modifying nodes hidden anywhere in the AST
        # (e.g. data-modifying CTEs, SELECT INTO, DML inside subqueries).
        for node in parsed.walk():
            if isinstance(node, _DATA_MODIFYING_NODES):
                raise UnsafeSQLError(f"Data-modifying operation '{type(node).__name__}' found inside statement")
            dangerous_reason = dangerous_sql_ast_reason(node, dialect, sql)
            if dangerous_reason:
                raise UnsafeSQLError(f"Unsafe operation '{dangerous_reason}' found inside statement")

        blocked_functions = dangerous_sql_functions(dialect)
        allowed_functions = allowed_sql_functions(dialect)
        enforce_allowlist = function_allowlist_enforced()
        for func in parsed.find_all(sqlglot.exp.Anonymous, sqlglot.exp.Func):
            blocked = blocked_function_name(func, blocked_functions)
            if blocked:
                raise UnsafeSQLError(f"Function not allowed: {blocked}")
            # Relation-source calls (row generators, TSQL legacy FROM-hints) are
            # governed by the table-source rules, not the function allowlist.
            # Every other call — including a one-argument call whose argument is a
            # relation alias (``f(c) FROM t AS c``) — is subject to the allowlist:
            # the engine resolves such a call to a scalar function whenever the
            # relation has no column of that name, so exempting it would let any
            # unlisted UDF run by aliasing a table. A genuine PostgreSQL
            # functional-notation whole-row read uses a listed serializer
            # (``to_json(c)`` / ``row_to_json(c)``), which passes here and is then
            # governed by the whole-row column-authorization rules in
            # ``_refs_from_ast`` exactly as before.
            if is_relation_source_node(func):
                continue
            unlisted = function_not_in_allowlist(func, allowed_functions)
            if unlisted is not None:
                if enforce_allowlist:
                    raise UnsafeSQLError(f"Function not allowed: {unlisted}")
                logger.warning(
                    "sql_firewall_function_not_in_allowlist",
                    function=unlisted,
                    dialect=dialect,
                    policy="log",
                )
        return parsed

    @classmethod
    def definition_tables(cls, sql: str, dialect: str) -> frozenset[str] | None:
        """Tables read by one validated metric statement, or None if its sources cannot be determined."""
        try:
            refs = cls._refs_from_ast(cls._parse_validated(sql, dialect, cls.check_statement_type))
        except (UnsafeSQLError, RecursionError):
            return None
        return refs.tables if refs is not None and refs.unattributed_relation is None else None

    def evaluate(
        self,
        sql: str,
        profile: dict[str, Any] | None = None,
        namespace: str = "",
        dialect: str = "trino",
        *,
        known_columns: TableColumns | None = None,
        column_rules_only: bool = False,
    ) -> FirewallResult:
        """Validate safety, then enforce table/column authorization.

        Evaluates each referenced table against the caller's grant profile:
        every table must be in ``tableAllowlist`` (when set), and no referenced
        column may appear in ``columnDenylist`` for its table. When the profile
        carries no data-access restrictions the query is allowed (namespace and
        action authorization is enforced upstream at the API Gateway authorizer).

        Comparisons are case-insensitive (see ``_normalized_table_allowlist``).

        Args:
            sql: The SQL statement to evaluate.
            profile: Caller's authorization profile. Recognized keys:
                ``tableAllowlist`` (list[str]) and ``columnDenylist``
                (dict[str, list[str]]).
            namespace: Namespace evaluated by the Cedar policy gate.
            dialect: sqlglot read-dialect used to parse ``sql``, and so the
                reading that is authorized: run the authorized SQL only where it
                is read in this dialect. Defaults to ``"trino"``, the dialect
                every executor reads NL/VKG SQL in.
            column_rules_only: Decide only the column rules - the column denylist,
                the whole-row rule and the stored-name rules - whose names survive a
                render unchanged. Skips the source-visibility rule and the table
                allowlist, which are decided once per request on the statement as
                written, in the namespace's logical table vocabulary. Used by the
                executors' final check of the text they send
                (``clients/sent_text.py``), where an ADDED table is caught by
                :meth:`require_render_within_checked_references` instead.
            known_columns: Real column names of stored tables, keyed by
                lower-cased ``schema.table`` (see :mod:`.table_columns`). Used
                only under a ``columnDenylist``: a qualified name on a
                restricted table must be one of its columns, or it is a
                whole-row reference and denied; a restricted table with no
                list is denied. Defaults to the lists published for the
                request (:func:`.table_columns.request_table_columns`).

        Returns:
            FirewallResult indicating whether the query is allowed.

        Raises:
            UnsafeSQLError: If SQL fails safety validation (incl. parse errors).
        """
        # One parse feeds every check below (safety, allowlist, denylist, Cedar):
        # a second parse in another dialect could read a construct such as a
        # nested block comment differently and hide a table or column from them.
        parsed = self._parse_validated(sql, dialect, self.check_statement_type)
        profile = profile or {}
        # A statement that reads no table (``SELECT 'a' UNION ALL SELECT 'b'``),
        # or projects only constants (``SELECT 'customer_id' FROM orders``),
        # answers no data question; for a schema-blind caller it is only a way to
        # return schema names from the generation prompt as row values. Refused unless the caller
        # holds viewSource — checked first, so a source viewer pays nothing.
        # The one exception is the writer's NOT_ANSWERABLE refusal row, matched
        # by its exact statement shape: its message is a constant result column,
        # so the response scrub redacts any schema name in it for this caller.
        # ``column_rules_only``: decide ONLY the column rules - the column denylist,
        # the whole-row rule and the stored-name rules. The schema-echo rule below is
        # a source-VISIBILITY decision, taken once per request on the statement the
        # caller wrote and with that request's visibility scope; re-taking it on a
        # rendered text would refuse legitimate statements such as ``SELECT 1`` whose
        # visibility was already settled upstream, and a render cannot turn a table
        # read into a constant-only statement.
        if (
            not column_rules_only
            and not is_bare_not_answerable_sql(sql)
            and not self._source_visible(namespace, profile)
        ):
            echo_reason = _schema_echo_reason(parsed)
            if echo_reason is not None:
                return self._deny(echo_reason)
        allowlist_raw = profile.get(_TABLE_ALLOWLIST_KEY)
        denylist_raw = profile.get(_COLUMN_DENYLIST_KEY)

        # Fail-closed type validation — malformed grant profiles must not silently
        # iterate over characters of a string or raise AttributeError downstream.
        if allowlist_raw is not None and not isinstance(allowlist_raw, (list, tuple)):
            return self._deny("Invalid tableAllowlist format: expected list")
        if denylist_raw is not None and not isinstance(denylist_raw, dict):
            return self._deny("Invalid columnDenylist format: expected mapping")

        try:
            allowlist = _normalized_table_allowlist(allowlist_raw)
        except TypeError:
            return self._deny("Invalid tableAllowlist format: invalid table name")

        denylist, denylist_error = _normalized_column_denylist(denylist_raw or {})
        if denylist_error is not None:
            return self._deny(denylist_error)

        refs = self._refs_from_ast(parsed)
        if refs is None or any(qualified == _AMBIGUOUS_TABLE_KEY for _, qualified in refs.table_refs):
            return self._deny("Query could not be parsed for authorization")

        # No table/column restrictions on this grant (an empty allowlist is a
        # restriction); the Cedar gate below still runs.
        if allowlist is None and not denylist:
            logger.info("sql_firewall_evaluate", decision="allow", restricted=False)
            return self._apply_cedar(sql, namespace, profile, parsed)

        if refs.unattributed_relation is not None:
            # The label names the construct (``TableFunction(TABLE(system.query))``),
            # never the SQL text.
            logger.warning("sql_firewall_unattributed_relation", reason=refs.unattributed_relation)
            return self._deny(
                f"Query reads a relation the firewall cannot attribute to stored tables: {refs.unattributed_relation}"
            )

        # Table allowlist — every referenced table must be permitted, by a bare
        # entry for its name (which covers every table of that name, in any
        # database) or by an exact qualified entry. Two databases or catalogs
        # can hold a table of the same name, and only the qualified entry tells
        # them apart. Both sides are lower-cased.
        # Skipped under ``column_rules_only``: the grant names tables in the
        # namespace's LOGICAL vocabulary (``sales.orders``) while a rendered text
        # carries the physical one a catalog rewrite produced
        # (``"orders_catalog"."sales".orders``), so this comparison would deny every
        # cross-source statement. Whether the render ADDED a table is decided by
        # require_render_within_checked_references, which compares bare names and is
        # therefore unaffected by re-qualification.
        if allowlist is not None and not column_rules_only:
            unauthorized = {
                qualified if qualified.count(".") == 1 else bare
                for bare, qualified in refs.table_refs
                if bare not in allowlist and qualified not in allowlist
            }
            if unauthorized:
                return self._deny(f"Access denied to table(s): {', '.join(sorted(unauthorized))}")

        # Column denylist — per-table evaluation of referenced columns
        # (keys/values lower-cased to match refs). A bare key applies to every
        # reference of that name; a qualified key only to that exact reference.
        # Columns are grouped by bare table, so with both same-named tables in
        # one statement a qualified key is checked against the columns of
        # either (fails closed).
        qualified_refs = {qualified for _, qualified in refs.table_refs if "." in qualified}

        # A qualified key must also match a reference that a CATALOG rewrite has
        # prefixed. Only ``awsdatacatalog`` was normalised away upstream, so a
        # federated rewrite to ``"orders_catalog"."sales".customers`` escaped a
        # ``sales.customers`` key while the logical ``sales.customers`` was denied
        # (raised in review of this MR). The key is the trailing part of the name, so
        # it is matched as a suffix on component boundaries; a longer key still has
        # to match in full, so this only ever adds denials.
        def _suffix_matches(key: str) -> bool:
            if key in qualified_refs:
                return True
            return any(ref.endswith("." + key) for ref in qualified_refs)

        for table_lc, denied_columns in denylist.items():
            if "." in table_lc:
                if not _suffix_matches(table_lc):
                    continue
                bare_lc = table_lc.rsplit(".", 1)[-1]
            elif table_lc in refs.tables:
                bare_lc = table_lc
            else:
                continue
            reason = self._evaluate_columns(bare_lc, denied_columns, refs)
            if reason:
                return self._deny(reason)

        if denylist:

            def columns() -> TableColumns | None:
                # The caller's lists, else the request's, else a cached load from the scan.
                if known_columns is not None:
                    return known_columns
                published = request_table_columns(namespace)
                if published is not None:
                    return published
                return default_table_columns().load_blocking(namespace, denylisted_tables(profile))

            reason = self._evaluate_stored_names(parsed, denylist, columns, dialect)
            if reason:
                return self._deny(reason)

        logger.info("sql_firewall_evaluate", tables=sorted(refs.tables), decision="allow", restricted=True)
        return self._apply_cedar(sql, namespace, profile, parsed)

    def authorize_namespace(self, namespace: str, profile: dict[str, Any] | None = None) -> FirewallResult:
        """Coarse namespace admission gate (Cedar only), independent of any SQL.

        Answers "may this principal query in this namespace at all?" — the same
        ``SCL::Action::"query"`` decision the SQL path applies, but for retrieval
        surfaces that never build SQL and so never reach :meth:`evaluate`: the
        isolated ``kbSearch`` / ``graphTraverse`` / ``translate`` actions and the
        Tier-3 retrieval/synthesis path. This is their ONLY namespace
        authorization point; without it any authenticated IdP user could read any
        namespace's chunks, graph and synthesized answers (CWE-862).

        Fails CLOSED: an evaluator error denies, and (in prod) a caller with no
        resolved roles denies — the posture is owned by the ``CedarAuthorizer``.
        ``authorized_sql`` is empty because there is no SQL on this path.
        """
        ns = namespace or str((profile or {}).get("namespace", ""))
        reason = self._cedar_gate(ns, profile or {}, tables=[])
        if reason is not None:
            logger.warning("namespace_authorize_denied", namespace=ns, reason=reason)
            return FirewallResult(denied=True, authorized_sql="", reason=reason)
        return FirewallResult(denied=False, authorized_sql="")

    def can_view_source(self, namespace: str, profile: dict[str, Any] | None = None) -> bool:
        """Whether the principal holds ``viewSource`` (gates the SQL artifact)."""
        # A lambda so a missing method surfaces inside the probe (and fails closed).
        return self._probe_view(
            lambda **kw: self._cedar.can_view_source(**kw), "cedar_view_source_error", namespace, profile
        )

    def can_view_ontology(self, namespace: str, profile: dict[str, Any] | None = None) -> bool:
        """Whether the principal holds ``viewOntology`` (gates the SPARQL artifact)."""
        return self._probe_view(
            lambda **kw: self._cedar.can_view_ontology(**kw), "cedar_view_ontology_error", namespace, profile
        )

    def _source_visible(self, namespace: str, profile: dict[str, Any]) -> bool:
        """``viewSource`` for this request: the entrypoint's resolved decision, else a fail-closed probe."""
        ns = namespace or str(profile.get("namespace", ""))
        vis = request_schema_visibility(ns)
        return vis.source if vis is not None else self.can_view_source(ns, profile)

    def _probe_view(
        self, probe: Callable[..., bool], error_event: str, namespace: str, profile: dict[str, Any] | None
    ) -> bool:
        """Ask the single ``CedarAuthorizer`` a schema-view question, failing CLOSED.

        Shares the query gate's policy source. The namespace falls back to the
        profile's when not passed. Any evaluator error returns False, so the
        artifact is withheld on error rather than leaked.
        """
        ns = namespace or str((profile or {}).get("namespace", ""))
        try:
            return bool(probe(namespace=ns, profile=profile or {}))
        except Exception as exc:
            logger.warning(
                error_event,
                namespace=ns,
                error=type(exc).__name__,
                error_msg=str(exc),
                exc_info=True,
            )
            return False

    def _apply_cedar(
        self, sql: str, namespace: str, profile: dict[str, Any], parsed: sqlglot.exp.Expression
    ) -> FirewallResult:
        """Apply the Cedar policy gate as a final authorization step.

        Runs AFTER structural checks pass. Fails CLOSED: any evaluator exception
        denies (never silently allows). ``parsed`` is the statement
        :meth:`evaluate` already validated.
        """
        ns = namespace or str(profile.get("namespace", ""))
        reason = self._cedar_gate(ns, profile, tables=_cedar_table_names(self._tables_from_ast(parsed)))
        if reason is not None:
            return self._deny(reason)
        return FirewallResult(denied=False, authorized_sql=sql)

    def _cedar_gate(self, namespace: str, profile: dict[str, Any], tables: list[str]) -> str | None:
        """Run the Cedar policy decision. Returns a deny REASON, or None if allowed.

        Shared by :meth:`_apply_cedar` and :meth:`authorize_namespace`; fails
        closed on evaluator error.
        """
        try:
            decision = self._cedar.authorize(namespace=namespace, profile=profile, tables=tables)
        except Exception as exc:
            # Security-critical path: log full diagnostics server-side (the deny
            # reason returned to the caller stays generic).
            logger.warning(
                "cedar_authorize_error",
                namespace=namespace,
                table_count=len(tables),
                error=type(exc).__name__,
                error_msg=str(exc),
                exc_info=True,
            )
            return "Authorization policy evaluation failed"
        if not decision.allowed:
            return decision.reason or "Access denied by policy"
        return None

    @staticmethod
    def _deny(reason: str) -> FirewallResult:
        """Build a denial result and log it at WARN level."""
        logger.warning("sql_firewall_evaluate", decision="deny", reason=reason)
        return FirewallResult(denied=True, authorized_sql="", reason=reason)

    @staticmethod
    def stored_name_rule_enabled() -> bool:
        """Whether the stored-name rule runs (``SCL_SQL_FIREWALL_STORED_NAME_RULE``, default on).

        The emergency switch an operator turns off when the rule denies legitimate
        traffic across a tenant: a ``columnDenylist`` table the scan has not
        recorded yet, or a DataZone, SSM or STS outage, denies every qualified name
        on that table until the columns can be read. Turning it off restores the
        base behaviour, under which ``c.row_to_json`` on PostgreSQL and Redshift can
        read denied columns, so it is for an incident and not a steady state.

        The rule is not scoped by dialect: ``evaluate`` reads NL and VKG SQL in
        ``trino`` for every route, and the PostgreSQL and Redshift executors
        transpile only afterwards, so a dialect check here would turn the rule off
        exactly where it is needed.
        """
        return os.environ.get(_STORED_NAME_RULE_ENV, "on").strip().lower() not in {"off", "false", "0"}

    @staticmethod
    def _evaluate_stored_names(
        parsed: sqlglot.exp.Expression,
        denylist: dict[str, set[str]],
        resolve_columns: Callable[[], TableColumns | None],
        dialect: str = "trino",
    ) -> str | None:
        """Deny a qualified name on a restricted stored table that is not one of its columns.

        ``c.row_to_json`` on ``FROM customers c`` reads as a column only when
        ``customers`` has a column ``row_to_json``; otherwise PostgreSQL calls
        ``row_to_json(c)`` and returns the whole row, denied columns included. So
        under a ``columnDenylist`` entry for the table, every qualified name on it
        is looked up in the table's real columns (``known``, keyed by
        ``schema.table``): a name that is not a column is a whole-row reference,
        and a table with no list is denied, since the name cannot be decided.
        Names follow PostgreSQL folding: unquoted names lower-cased, quoted ones exact.
        ``resolve_columns`` is called only when a restricted table needs its list.

        Each denial is logged with a ``rule`` code (``columns_unavailable``,
        ``whole_row``, ``not_a_column``) so an operator can tell a tenant whose
        scan is missing from a caller probing for whole-row reads.
        """
        if not SQLFirewall.stored_name_rule_enabled():
            logger.warning("sql_firewall_stored_name_rule_disabled")
            return None
        resolved = False
        known: TableColumns | None = None
        for ref in stored_column_references(parsed, dialect):
            name = folded_name(ref.name)
            for table in ref.stored:
                bare = table.name.lower()
                key = _table_reference_key(table)
                denied_columns = denylist.get(bare) or (denylist.get(key) if "." in key else None)
                if not denied_columns:
                    continue
                if name in denied_columns:
                    # A denied column read through a qualified name the reference model
                    # charges to a relation rather than to the table: Trino's
                    # ``ssn.area`` over an unaliased ``customers`` is a field of the
                    # denied column ``ssn``, which ``_evaluate_columns`` does not see.
                    logger.warning("sql_firewall_stored_name_denied", rule="denied_column", table=bare)
                    return f"Access denied to column(s): {bare}.{name}"
                if ref.whole_row:
                    logger.warning("sql_firewall_stored_name_denied", rule="whole_row", table=bare)
                    return f"Access denied: whole-row reference may expose restricted columns of '{bare}'"
                if not resolved:
                    known, resolved = resolve_columns(), True
                columns = _known_table_columns(table, known)
                if columns is None:
                    logger.warning("sql_firewall_stored_name_denied", rule="columns_unavailable", table=bare)
                    return (
                        f"Access denied: the columns of '{bare}' are not available, so the qualified name "
                        f"'{ref.column.sql()}' cannot be checked"
                    )
                if name not in columns:
                    logger.warning("sql_firewall_stored_name_denied", rule="not_a_column", table=bare)
                    return (
                        f"Access denied: '{ref.column.sql()}' is not a column of '{bare}' and reads as a "
                        f"whole-row reference, which may expose restricted columns of '{bare}'"
                    )
        return None

    @staticmethod
    def _evaluate_columns(table: str, denied: set[str], refs: _QueryRefs) -> str | None:
        """Return a denial reason if the query exposes denied columns of ``table``.

        Fail-closed on ``SELECT *`` / ``table.*``, on a whole-row reference to
        ``table``, on a column alias list over it and on a NATURAL join (cannot
        prove denied columns are excluded), and treats unqualified and USING
        columns as potentially belonging to any in-scope table.
        """
        if not denied:
            return None
        if refs.bare_star or table in refs.star_tables:
            return f"Access denied: SELECT * may expose restricted columns of '{table}'"
        if table in refs.whole_row_tables:
            return f"Access denied: whole-row reference may expose restricted columns of '{table}'"
        if table in refs.renamed_tables:
            return f"Access denied: column alias list may rename restricted columns of '{table}'"
        if refs.natural_join:
            return f"Access denied: NATURAL JOIN is not allowed in a query over '{table}', which has restricted columns"
        blocked = (refs.columns_by_table.get(table, set()) | set(refs.unqualified_columns)) & denied
        if blocked:
            cols = ", ".join(f"{table}.{c}" for c in sorted(blocked))
            return f"Access denied to column(s): {cols}"
        return None

    @staticmethod
    def validate_namespace_sql_scope(
        sql: str,
        *,
        native_databases: frozenset[str],
        federated_catalog_schemas: frozenset[tuple[str, str]],
        default_catalog: str,
        schema_only: bool = False,
        selected_source_schemas: frozenset[str] = frozenset(),
        dialect: str = "trino",
    ) -> bool:
        """Authorize qualified table references against one namespace's sources.

        Returns ``True`` when the query contained at least one reference this
        check had to decide (a catalog/database qualifier, or — under
        ``schema_only`` — a bare table it placed in the selected source's single
        onboarded schema), ``False`` only for a statement with no such reference.

        A qualifier can override the executor's namespace-scoped query context, so
        it is authorized against the namespace's sources here. Under
        ``schema_only`` (the direct-JDBC route) a bare, non-CTE table is also
        authorized: the source engine's ``search_path`` / default schema would
        otherwise resolve it outside the onboarded schemas, so it is allowed only
        when the selected source has exactly one onboarded schema (which the
        executor qualifies it to) and refused otherwise. Without ``schema_only``
        the pinned query context supplies a bare name's catalog + database, so it
        still needs no lookup here.

        ``information_schema`` is denied rather than treated as a normal schema:
        querying it under ``AwsDataCatalog`` can enumerate every Glue database the
        shared runtime role can see, including other namespaces' sources.

        ``dialect`` is the sqlglot read-dialect. It defaults to ``"trino"`` (the
        generation dialect); an executor that rewrites SQL into an engine dialect
        re-checks the final statement with that dialect, so the statement that
        runs is the statement that was authorized.

        Raises:
            NamespaceSQLScopeError: if a reference names a source outside the
                namespace, or a bare table cannot be placed in a single onboarded
                schema under ``schema_only``.
        """
        # Fails closed on a token error, a too-deep statement, or a ``None`` parse
        # (the same set requires_namespace_scope_check routes here). Shared with
        # reject_engine_system_references so both gates deny with one message.
        parsed = _parse_for_scope(sql, read=dialect)

        unattributed = _unattributed_relation(parsed)
        if unattributed is not None:
            # A pass-through query names its catalog in the function call
            # (``pg.system.query``), not as a table qualifier this check can pin,
            # and no namespace configuration makes it checkable.
            raise NamespaceSQLScopeError(
                f"Table functions and pass-through queries are not permitted: {unattributed}. "
                "Read from named source tables instead."
            )

        checked = False
        default_catalog_lc = (default_catalog or "AwsDataCatalog").lower()
        # A direct-JDBC two-part name is resolved by the selected connection, so
        # it must be authorized against that source's schemas — not the union of
        # schemas registered to other sources in the namespace. Three-part names
        # still use the namespace-wide catalog-pinned checks below.
        selected_source_schema_scope = {schema.lower() for schema in selected_source_schemas}

        for table in real_tables(parsed):
            catalog = (table.catalog or "").lower()
            database = (table.db or "").lower()
            if not catalog and not database:
                # A bare, non-CTE relation. Scoped only under ``schema_only`` (the
                # direct-JDBC route, where the engine's search_path / default schema
                # would otherwise place it outside the onboarded schemas); without
                # it the pinned query context supplies the catalog + database — see
                # the method docstring.
                if schema_only:
                    checked = True
                    if len(selected_source_schema_scope) != 1:
                        raise NamespaceSQLScopeError(
                            "SQL reference is not available in the requested namespace: "
                            f'"{table.name.lower()}" (unqualified)'
                        )
                continue
            checked = True

            if database == "information_schema":
                raise NamespaceSQLScopeError("SQL reference is not available in the requested namespace")

            if schema_only and not catalog:
                # JDBC route, unqualified catalog: the selected connection supplies
                # the catalog, so authorize only schemas registered to that source.
                allowed = bool(database) and database in selected_source_schema_scope
            else:
                effective_catalog = catalog or default_catalog_lc
                if effective_catalog == AWS_DATA_CATALOG:
                    allowed = bool(database) and database in native_databases
                else:
                    allowed = bool(database) and (effective_catalog, database) in federated_catalog_schemas
            if not allowed:
                # Name the rejected reference so the denial is diagnosable.
                rejected = (
                    f'"{database}"."{table.name.lower()}"'
                    if schema_only and not catalog
                    else f'"{catalog or default_catalog_lc}"."{database}"."{table.name.lower()}"'
                )
                raise NamespaceSQLScopeError(f"SQL reference is not available in the requested namespace: {rejected}")

        return checked

    @staticmethod
    def reject_engine_system_references(sql: str, *, dialect: str, read: str = "trino") -> None:
        """Refuse any reference to the source engine's system catalog on the direct-JDBC route.

        Runs on every statement the composite executor sends to a direct-JDBC
        source, beside :meth:`validate_namespace_sql_scope`. It refuses three forms:

        * a reference whose schema qualifier is an engine system schema
          (``pg_catalog``, ``information_schema``, ``sys``, ``mysql``,
          ``performance_schema`` …);
        * a BARE relation whose name is an engine system relation (PostgreSQL
          ``pg_*``; Redshift ``pg_*`` / ``svv_*`` / ``stl_*`` / ``stv_*`` /
          ``svl_*``), which the engine resolves against its system catalog through
          the default ``search_path`` with no schema qualifier;
        * a call to a catalog-introspection function (PostgreSQL/Redshift
          ``pg_get_viewdef``, ``to_regclass``, ``has_table_privilege`` …; SQL
          Server ``OBJECT_DEFINITION``, ``OBJECT_ID`` …) that reads the catalog by
          name rather than as a table reference.

        A qualified system-schema reference is ALSO refused by
        :meth:`validate_namespace_sql_scope` when that schema is not onboarded, so
        for those this check is defence-in-depth — but it is engine-aware and so
        still refuses a system schema that happens to appear in ``discoveredSchemas``.
        For the bare system relations and catalog functions it is the only guard:
        all-bare SQL skips the namespace-scope check, and a function call names no
        table for it to weigh.

        The source login can read these relations whatever table grants it holds —
        on PostgreSQL/Redshift object names stay visible in the system catalog
        regardless of the login's privileges — so the namespace table allowlist
        does not bound them. The bare-name qualify step would otherwise rewrite a
        bare ``pg_class`` to ``<onboarded>.pg_class`` and leave the engine to error
        on it; refusing here keeps the denial explicit and auditable.

        ``dialect`` is the sqlglot dialect of the target engine (``postgres`` /
        ``redshift`` / ``mysql`` / ``tsql``). An engine with no patterns and no
        function set is a no-op. CTE references are not system relations
        (``real_tables`` excludes them). The statement is parsed as ``read``: Trino
        by default, the form the composite passes pre-transpile, where a parse
        failure fails closed (a cast to a ``reg*`` catalog type, which is not valid
        Trino, is refused this way). The executors call it a second time with
        ``read`` set to the engine dialect, on the exact text they send.

        Raises:
            NamespaceSQLScopeError: if the statement names an engine system schema,
                a bare engine system relation, or a catalog-introspection function.
        """
        schema_pattern = _SYSTEM_SCHEMA_PATTERNS.get(dialect)
        relation_pattern = _SYSTEM_RELATION_PATTERNS.get(dialect)
        function_set = _SYSTEM_FUNCTION_SETS.get(dialect)
        if schema_pattern is None and relation_pattern is None and function_set is None:
            return
        # Fails closed on an unparseable or too-deep statement. Shared with
        # validate_namespace_sql_scope so both gates deny with one message.
        parsed = _parse_for_scope(sql, read=read)
        for table in real_tables(parsed):
            schema = (table.db or "").lower()
            if schema and schema_pattern is not None and schema_pattern.match(schema):
                raise NamespaceSQLScopeError(
                    f'SQL reference is not available in the requested namespace: system schema "{schema}"'
                )
            name = table.name.lower()
            if not table.db and not table.catalog and relation_pattern is not None and relation_pattern.match(name):
                raise NamespaceSQLScopeError(
                    f'SQL reference is not available in the requested namespace: system relation "{name}"'
                )
        if function_set is not None:
            # A catalog function reads the system catalog without a table node, so
            # real_tables never sees it. Match it however sqlglot parsed the call
            # (Anonymous or typed Func, qualified or bare, any case), the same way
            # the dangerous-function gate does.
            for node in parsed.find_all(sqlglot.exp.Anonymous, sqlglot.exp.Func):
                blocked = blocked_function_name(node, function_set)
                if blocked is not None:
                    raise NamespaceSQLScopeError(
                        f'SQL reference is not available in the requested namespace: system function "{blocked}"'
                    )

    @staticmethod
    def require_render_within_checked_references(
        checked_sql: str,
        rendered_sql: str,
        *,
        rendered_dialect: str,
        checked_dialect: str = "trino",
    ) -> None:
        """Refuse a rendered statement that reads anything the checked one did not.

        The grant (:meth:`evaluate`), namespace-scope and system-catalog decisions
        are taken on the statement as the caller wrote it. An executor then renders
        it again for its engine (transpile, bare-table qualification, row limit,
        alias renames), and sqlglot writes the string argument of some typed
        functions back as SQL: ``DYNAMIC_IDENTIFIER('ssn')`` renders as the column
        ``ssn``. A table or column named only inside such a string is invisible to
        those decisions but read by the engine.

        This compares the firewall's own reference model of both texts, the same
        one :meth:`evaluate` decides on. Every table, every column charged to a
        table, every unqualified column, every star or whole-row read and every
        column-renaming alias in ``rendered_sql`` must already be in
        ``checked_sql``, so each grant, scope and catalog decision taken on the
        checked text still holds for the text that runs. Bare table names are
        compared, so the schema qualification an executor adds is not a change.
        Rendering may drop a reference, never add one.

        Raises:
            UnsafeSQLError: if either text does not parse, its references cannot be
                attributed, or the rendered text adds a reference.
        """
        refs: list[_QueryRefs] = []
        parsed_texts: list[sqlglot.exp.Expression] = []
        for text, dialect in ((checked_sql, checked_dialect), (rendered_sql, rendered_dialect)):
            try:
                parsed = sqlglot.parse_one(text, read=dialect)
            except (sqlglot.errors.SqlglotError, RecursionError, ValueError, TypeError) as exc:
                # sqlglot's dialect builders can raise ValueError (e.g. an empty date
                # unit); any parse failure is a refusal, never an unchecked send.
                raise UnsafeSQLError("Unable to verify the statement sent to the engine") from exc
            found = SQLFirewall._refs_from_ast(parsed) if parsed is not None else None
            if found is None:
                raise UnsafeSQLError("Unable to verify the statement sent to the engine")
            refs.append(found)
            parsed_texts.append(parsed)
        checked, rendered = refs
        if rendered.unattributed_relation is not None and checked.unattributed_relation is None:
            raise UnsafeSQLError("The statement sent to the engine reads a relation the checked statement did not")
        # A render can move a row generator's column alias (Trino ``UNNEST(...) AS t(x)``
        # renders for Redshift as a source aliased ``x``), so ``t.x`` arrives as a bare
        # ``x``. That is the only move that turns a qualified name into a bare one, so
        # only a row generator's declared column is exempt, and only when both texts
        # declare it that way. A relation or CTE alias name is NOT exempt: a bare column
        # of that name still binds to whichever relation in scope has the column, so
        # naming a derived table or CTE ``ssn`` would otherwise let a render add a read
        # of ``customers.ssn``.
        #
        # Two further conditions, because the engine resolves a bare name against the
        # nearest FROM rather than against the statement as a whole:
        #  * the name must not be a column of a table the request restricts, or the
        #    bare name could bind to that column instead of to the generator's value;
        #  * every bare occurrence must sit in a scope whose own FROM declares it, so
        #    an outer ``AS t(ssn)`` cannot exempt a bare ``ssn`` inside a subquery or
        #    LATERAL that selects from a stored table.
        checked_aliases = _row_generator_alias_columns(parsed_texts[0])
        rendered_aliases = _row_generator_alias_columns(parsed_texts[1])
        restricted_columns = request_restricted_columns()
        if restricted_columns is None:
            # A restricted table's columns could not be read, so no name can be shown
            # not to collide with one: exempt nothing rather than fail open.
            logger.warning("render_exemption_unavailable_columns")
            alias_names: frozenset[str] = frozenset()
        else:
            alias_names = frozenset(
                name
                for name in checked_aliases.keys() & rendered_aliases.keys()
                if name not in restricted_columns
                and not _bare_name_binds_outside_its_generator(parsed_texts[1], name, rendered_aliases[name])
            )
        # SQL Server has no RECURSIVE keyword, so its render of a recursive CTE parses
        # the CTE's self-reference as a stored table; a name both texts declare as a CTE
        # is that CTE, which shadows any stored table of the same name in the engine.
        cte_names = _cte_names(parsed_texts[0]) & _cte_names(parsed_texts[1])
        added: list[str] = sorted(f"table {t}" for t in rendered.tables - checked.tables if t not in cte_names)
        for table, columns in rendered.columns_by_table.items():
            allowed = checked.columns_by_table.get(table, set())
            added.extend(f"column {table}.{c}" for c in sorted(columns - allowed))
        added.extend(
            f"column {c}"
            for c in sorted(rendered.unqualified_columns - checked.unqualified_columns)
            if c not in alias_names
        )
        added.extend(f"{t}.*" for t in sorted(rendered.star_tables - checked.star_tables))
        # The SQL Server render wraps some statements as ``SELECT * FROM (<checked>)``;
        # a star over derived tables exposes only their checked projections.
        if rendered.bare_star and not checked.bare_star and _star_reads_stored_table(parsed_texts[1], cte_names):
            added.append("*")
        # A whole-row read exposes stored columns only on a stored table.
        added.extend(
            f"whole row of {t}"
            for t in sorted(rendered.whole_row_tables - checked.whole_row_tables)
            if t in rendered.tables
        )
        added.extend(f"renamed columns of {t}" for t in sorted(rendered.renamed_tables - checked.renamed_tables))
        if added:
            logger.warning("render_added_references", count=len(added), dialect=rendered_dialect)
            raise UnsafeSQLError(
                "The statement sent to the engine reads references the checked statement did not: " + ", ".join(added)
            )

    @staticmethod
    def requires_namespace_scope_check(sql: str) -> bool:
        """Whether an executor must run :meth:`validate_namespace_sql_scope` on ``sql``.

        True for a dot-qualified table reference, which can override the
        namespace's resolved catalog, and for a relation that names no stored
        table (a table function or pass-through query), which the scope check
        refuses. True as well when the statement does not parse, so the check
        fails closed. Only plain bare-table SQL skips the source lookup.
        """
        try:
            parsed = sqlglot.parse_one(sql, read="trino")
        except (sqlglot.errors.SqlglotError, RecursionError):
            return True
        if parsed is None or _unattributed_relation(parsed) is not None:
            return True
        # Same test as a dot in an ``extract_tables`` entry, on the tree already parsed.
        return any(sum(1 for part in (t.catalog, t.db, t.name) if part) > 1 for t in parsed.find_all(sqlglot.exp.Table))

    @staticmethod
    def referenced_tables(sql: str, dialect: str = "trino") -> list[str]:
        """Bare, lower-cased names of the source tables ``sql`` reads, sorted.

        Reads the statement the way the allowlist check does: CTE references are
        excluded and catalog/schema qualifiers are dropped. It parses with
        ``dialect`` first (Trino, the safety check's default), then with sqlglot's
        default dialect, so Trino-only syntax such as ``CAST(ROW(...) AS ROW(...))``
        still lists its tables. Returns an empty list when neither parse works.
        For reporting only (trace step details) — never use it to authorize, since
        an empty list there would read as "nothing to check".
        """
        if not sql:
            return []
        for read in (dialect, None):
            try:
                refs = SQLFirewall._analyze_refs(sql, dialect=read, log_parse_error=False)
            except (sqlglot.errors.SqlglotError, RecursionError):
                # e.g. a TokenError on an unterminated literal. A trace detail must
                # not fail the request; the firewall's own checks reject such SQL.
                refs = None
            if refs is not None and refs.unattributed_relation is None:
                return sorted(refs.tables)
        # Not the firewall's parse-error event: nothing was authorized here.
        logger.info("referenced_tables_unparsed", sql_len=len(sql))
        return []

    @staticmethod
    def _analyze_refs(sql: str, dialect: str | None = None, *, log_parse_error: bool = True) -> _QueryRefs | None:
        """Parse ``sql`` and extract its table/column references.

        Returns None when the statement cannot be parsed.
        References that bind to a CTE (see ``table_qualifier.resolves_to_cte``)
        are excluded so they are not mistaken for source tables; a qualified or
        out-of-scope reference sharing a CTE's name is still a source table.

        All identifiers are normalized to lower-case so comparisons with the
        grant profile are case-insensitive.

        Args:
            sql: The statement to analyze.
            dialect: sqlglot read-dialect; ``None`` uses sqlglot's default dialect.
                ``evaluate`` does not come through here: it reads the references
                off the statement it already parsed (``_refs_from_ast``).
            log_parse_error: Log ``sql_firewall_parse_error`` when parsing fails.
                ``referenced_tables`` turns it off, since its fallback parse may
                still succeed.
        """
        try:
            parsed = sqlglot.parse_one(sql, read=dialect) if dialect else sqlglot.parse_one(sql)
        except sqlglot.errors.ParseError:
            if log_parse_error:
                # SQL may carry caller-supplied literal values (potential PII); log length only.
                logger.warning("sql_firewall_parse_error", sql_len=len(sql))
            return None
        if parsed is None:
            return None
        return SQLFirewall._refs_from_ast(parsed)

    @staticmethod
    def _refs_from_ast(parsed: sqlglot.exp.Expression) -> _QueryRefs | None:
        """Extract the table/column references of an already-parsed statement (see :meth:`_analyze_refs`).

        Returns None for a statement sqlglot misreads (``_is_misparsed_table_statement``).
        """
        if any(_is_misparsed_table_statement(t) for t in parsed.find_all(sqlglot.exp.Table)):
            return None
        unattributed = _unattributed_relation(parsed)
        if unattributed is not None:
            # A table function or pass-through query reads tables it does not
            # name, so its columns cannot be charged to any table (fail closed).
            return _QueryRefs(
                tables=frozenset(),
                columns_by_table={},
                unqualified_columns=frozenset(),
                star_tables=frozenset(),
                bare_star=False,
                unattributed_relation=unattributed,
            )

        # Only for the fallback in charged_tables below; references resolve by scope.
        declared_cte_names = {cte.alias_or_name.lower() for cte in parsed.find_all(sqlglot.exp.CTE)}

        # alias/table-name (lowercased) -> every bare table name (lowercased) it
        # names anywhere in the statement. An alias can be reused in another
        # scope (``... FROM customers x UNION ALL ... FROM orders x``), so this is
        # only the fail-closed fallback; references resolve by scope first.
        alias_map: dict[str, set[str]] = {}
        tables: set[str] = set()
        table_refs: set[tuple[str, str]] = set()
        renamed_tables: set[str] = set()
        for tbl in real_tables(parsed):
            name_lc = tbl.name.lower()
            tables.add(name_lc)
            table_alias = tbl.args.get("alias")
            if isinstance(table_alias, sqlglot.exp.TableAlias) and table_alias.columns:
                renamed_tables.add(name_lc)
            table_refs.add((name_lc, _table_reference_key(tbl)))
            alias_map.setdefault(name_lc, set()).add(name_lc)
            if tbl.alias:
                alias_map.setdefault(tbl.alias.lower(), set()).add(name_lc)
        # ``(customers) AS c(id, s)``: the alias and its column list belong to the
        # parenthesized stored table, not to a derived query.
        for wrapped in parsed.find_all(sqlglot.exp.Subquery):
            wrapped_tables = _parenthesized_tables(wrapped)
            if not wrapped_tables:
                continue
            wrapped_alias = wrapped.args.get("alias")
            if isinstance(wrapped_alias, sqlglot.exp.TableAlias) and wrapped_alias.columns:
                renamed_tables |= wrapped_tables
            if wrapped.alias:
                alias_map.setdefault(wrapped.alias.lower(), set()).update(wrapped_tables)

        def charged_tables(bound: set[str] | None, ref: sqlglot.exp.Identifier) -> set[str]:
            """Stored tables a relation name may denote: its binding, else every table of that name (fail closed)."""
            if bound is not None:
                return bound
            relation = ref.this.lower()
            # No enclosing SELECT declares the name, so in SQL it cannot be a row
            # variable at all. A stored table or alias of that name anywhere is
            # charged (fail closed); a name that is only a CTE's is skipped,
            # because a CTE row is reachable only through a FROM item, which the
            # scope walk would have found. Anything else is charged as a table.
            return alias_map.get(relation, {relation} if relation not in declared_cte_names else set())

        star_tables: set[str] = set()
        bare_star = False
        for star in parsed.find_all(sqlglot.exp.Star):
            parent = star.parent
            if isinstance(parent, sqlglot.exp.Column) and parent.table:
                star_ref = _identifier(parent.args["table"])
                star_tables.update(charged_tables(_bind_relation(parent, star_ref), star_ref))
            elif isinstance(parent, sqlglot.exp.Select):
                bare_star = True  # SELECT * — exposes every column of in-scope tables

        columns_by_table: dict[str, set[str]] = {}
        unqualified: set[str] = set()
        whole_row_tables: set[str] = set()
        for col in parsed.find_all(sqlglot.exp.Column):
            if isinstance(col.this, sqlglot.exp.Star):
                continue  # handled above
            name = col.name
            if not name:
                continue
            name_lc = name.lower()
            qualifier = _identifier(col.args["table"]) if col.table else None
            qualifier_bound = _bind_relation(col, qualifier) if qualifier is not None else None
            if qualifier_bound is None:
                # Unqualified, or the qualifier names no relation (a schema, as in public.customers): a name
                # that denotes a stored table is a whole-row reference; a real column of that name fails closed.
                row_bound = _bind_relation(col, _identifier(col.this))
                whole_row_tables.update(row_bound if row_bound is not None else alias_map.get(name_lc, set()))
            if qualifier is not None:
                for table in charged_tables(qualifier_bound, qualifier):
                    columns_by_table.setdefault(table, set()).add(name_lc)
            else:
                unqualified.add(name_lc)
        # A USING column is a bare Identifier read from both sides, so charge it like an unqualified column.
        joins = list(parsed.find_all(sqlglot.exp.Join))
        for join in joins:
            for ident in join.args.get("using") or []:
                if ident.name:
                    unqualified.add(ident.name.lower())

        return _QueryRefs(
            tables=frozenset(tables),
            columns_by_table=columns_by_table,
            unqualified_columns=frozenset(unqualified),
            star_tables=frozenset(star_tables),
            bare_star=bare_star,
            table_refs=frozenset(table_refs),
            whole_row_tables=frozenset(whole_row_tables),
            renamed_tables=frozenset(renamed_tables),
            natural_join=any(join.method == "NATURAL" for join in joins),
        )

    @staticmethod
    def extract_tables(sql: str) -> list[str]:
        """Extract table names referenced in a SQL statement via AST parsing.

        Returns a deduplicated list of fully-qualified table names (schema.table
        or just table depending on the SQL).

        Falls back to an empty list if parsing fails — never raises.
        """
        try:
            parsed = sqlglot.parse_one(sql, read="trino")
        except sqlglot.errors.ParseError:
            # SQL may carry caller-supplied literal values (potential PII); log length only.
            logger.warning("sql_firewall_parse_error", sql_len=len(sql))
            return []
        return SQLFirewall._tables_from_ast(parsed)

    @staticmethod
    def _tables_from_ast(parsed: sqlglot.exp.Expression) -> list[str]:
        """Qualified table names of an already-parsed statement (see :meth:`extract_tables`)."""
        tables: list[str] = []
        seen: set[str] = set()
        for table_node in parsed.find_all(sqlglot.exp.Table):
            parts = []
            if table_node.catalog:
                parts.append(table_node.catalog)
            if table_node.db:
                parts.append(table_node.db)
            if table_node.name:
                parts.append(table_node.name)
            if not parts:
                continue
            qualified = ".".join(parts)
            if qualified not in seen:
                seen.add(qualified)
                tables.append(qualified)

        return tables
