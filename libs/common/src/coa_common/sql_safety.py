# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared SQL side-effect policy for onboarding and serve-time validation.

The metric and serve packages own their sqlglot parsers, while shared pure
helpers here keep statement shape and dangerous-operation decisions identical.
This avoids a metric being accepted during onboarding and rejected (or
executed) by the serve firewall later.
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Mapping, Sequence
from functools import cache
from typing import Any

import structlog

from .sql_qualified_names import applies_to_dialect, folded_name, resolve_qualified_columns

_logger = structlog.get_logger(__name__)

# Dangerous in every dialect. Most are PostgreSQL names, but a data source can
# expose user-defined functions under the same names; treating them as safe in
# another dialect would make the security policy depend on catalog contents.
_ALWAYS_BLOCKED_FUNCTIONS = frozenset(
    {
        "copy",
        "dblink",
        "dblink_connect",
        "dblink_connect_u",
        "dblink_disconnect",
        "dblink_exec",
        "lo_close",
        "lo_creat",
        "lo_create",
        "lo_export",
        "lo_from_bytea",
        "lo_import",
        "lo_open",
        "lo_put",
        "lo_truncate",
        "lo_truncate64",
        "lo_unlink",
        "lowrite",
        "pg_ls_dir",
        "pg_read_binary_file",
        "pg_read_file",
        "pg_sleep",
        "pg_stat_file",
        # XML export family: each runs a query, or serializes a relation, schema
        # or whole database named in a text argument, and returns the result —
        # the table/column/scope checks read only the outer statement, never the
        # relation inside the call. ``query_to_*`` run arbitrary SQL;
        # ``table_/cursor_/schema_/database_to_*`` dump a relation, cursor,
        # schema or database the credential can read.
        "cursor_to_xml",
        "cursor_to_xmlschema",
        "database_to_xml",
        "database_to_xml_and_xmlschema",
        "database_to_xmlschema",
        "query_to_xml",
        "query_to_xml_and_xmlschema",
        "query_to_xmlschema",
        "schema_to_xml",
        "schema_to_xml_and_xmlschema",
        "schema_to_xmlschema",
        "table_to_xml",
        "table_to_xml_and_xmlschema",
        "table_to_xmlschema",
        # Full-text search over a query given as text: ``ts_stat`` runs the SQL
        # in its argument and tallies the lexemes of the rows it reads;
        # ``ts_rewrite``'s SELECT-string forms run the rewrite query too.
        # ``ts_rewrite`` is blocked by name, so the plain three-``tsquery`` form
        # is refused too — the firewall cannot tell the forms apart by name alone.
        "ts_rewrite",
        "ts_stat",
        # Large-object readers (the read counterparts of the ``lo_*`` writers
        # above): ``lo_get`` returns a large object's bytes, ``loread`` reads
        # from one opened with ``lo_open``.
        "lo_get",
        "loread",
        # dblink entrypoints that run or fetch a query on a remote server, the
        # same class as ``dblink``/``dblink_exec`` above: ``dblink_send_query``
        # and ``dblink_open`` transmit SQL, ``dblink_get_result``/``dblink_fetch``
        # return its rows.
        "dblink_fetch",
        "dblink_get_result",
        "dblink_open",
        "dblink_send_query",
        # Server-directory listers (siblings of ``pg_ls_dir`` above): each
        # enumerates a server-side directory the credential otherwise could not.
        "pg_ls_archive_statusdir",
        "pg_ls_logdir",
        "pg_ls_logicalmapdir",
        "pg_ls_logicalsnapdir",
        "pg_ls_replslotdir",
        "pg_ls_tmpdir",
        "pg_ls_waldir",
        # Activity-statistics functions that return other sessions' full
        # ``query`` text. Under a credential shared by several namespaces every
        # one runs as the same role, so a caller can read the SQL — and the
        # literal filter values in it — that other namespaces run at the same
        # moment; the outer-statement table/column/scope checks never see it.
        # ``pg_stat_statements`` and its ``_info`` companion need that extension.
        "pg_stat_get_activity",
        "pg_stat_statements",
        "pg_stat_statements_info",
    }
)

_POSTGRES_BLOCKED_FUNCTIONS = frozenset(
    {
        "nextval",
        "pg_advisory_lock",
        "pg_advisory_lock_shared",
        "pg_advisory_unlock",
        "pg_advisory_unlock_all",
        "pg_advisory_unlock_shared",
        "pg_advisory_xact_lock",
        "pg_advisory_xact_lock_shared",
        "pg_backup_start",
        "pg_backup_stop",
        "pg_cancel_backend",
        "pg_create_restore_point",
        "pg_log_backend_memory_contexts",
        "pg_logical_emit_message",
        "pg_notify",
        "pg_reload_conf",
        "pg_replication_origin_advance",
        "pg_replication_origin_session_reset",
        "pg_replication_origin_session_setup",
        "pg_replication_origin_xact_setup",
        "pg_rotate_logfile",
        "pg_switch_wal",
        "pg_terminate_backend",
        "pg_try_advisory_lock",
        "pg_try_advisory_lock_shared",
        "pg_try_advisory_xact_lock",
        "pg_try_advisory_xact_lock_shared",
        "pg_wal_replay_pause",
        "pg_wal_replay_resume",
        "set_config",
        "setval",
    }
)

_MYSQL_BLOCKED_FUNCTIONS = frozenset(
    {
        "benchmark",
        "get_lock",
        "is_free_lock",
        "is_used_lock",
        "last_insert_id",
        "load_file",
        "master_pos_wait",
        "release_all_locks",
        "release_lock",
        "sleep",
        "source_pos_wait",
        "sys_eval",
        "sys_exec",
        "wait_for_executed_gtid_set",
    }
)

_SNOWFLAKE_BLOCKED_FUNCTIONS = frozenset(
    {
        "system$abort_session",
        "system$cancel_query",
        "system$send_email",
        "system$send_snowflake_notification",
        "system$set_return_value",
        "system$wait",
    }
)

_TSQL_BLOCKED_FUNCTIONS = frozenset(
    {
        "opendatasource",
        "openquery",
        "openrowset",
        "xp_cmdshell",
    }
)

_DIALECT_ALIASES = {
    "postgresql": "postgres",
    "ansi_sql": "postgres",
    "mariadb": "mysql",
    "mssql": "tsql",
    "sqlserver": "tsql",
}

_DIALECT_BLOCKED_FUNCTIONS = {
    "postgres": _POSTGRES_BLOCKED_FUNCTIONS,
    "redshift": _POSTGRES_BLOCKED_FUNCTIONS,
    "mysql": _MYSQL_BLOCKED_FUNCTIONS,
    "snowflake": _SNOWFLAKE_BLOCKED_FUNCTIONS,
    "tsql": _TSQL_BLOCKED_FUNCTIONS,
}

_ALL_KNOWN_BLOCKED_FUNCTIONS = frozenset().union(
    _ALWAYS_BLOCKED_FUNCTIONS,
    _POSTGRES_BLOCKED_FUNCTIONS,
    _MYSQL_BLOCKED_FUNCTIONS,
    _SNOWFLAKE_BLOCKED_FUNCTIONS,
    _TSQL_BLOCKED_FUNCTIONS,
)

# sqlglot node names that are read-shaped but still mutate database/session
# state. Names rather than classes keep coa-common independent of sqlglot.
DANGEROUS_SQL_AST_NODE_NAMES = frozenset({"FunctionSpecification", "Lock", "NextValueFor"})

_DANGEROUS_TSQL_TABLE_HINTS = frozenset(
    {
        "holdlock",
        "paglock",
        "readcommittedlock",
        "repeatableread",
        "rowlock",
        "serializable",
        "tablock",
        "tablockx",
        "updlock",
        "xlock",
    }
)


def _normalize_dialect(dialect: Any) -> str:
    value = getattr(dialect, "value", dialect)
    normalized = str(value or "").strip().lower()
    return _DIALECT_ALIASES.get(normalized, normalized)


def _last_sql_word_before(sql: str, end: int) -> str:
    """Return the last non-comment, non-quoted SQL word before ``end``."""
    last_word = ""
    i = 0
    while i < end:
        if sql.startswith("--", i):
            newline = sql.find("\n", i + 2, end)
            i = end if newline < 0 else newline + 1
            continue
        if sql.startswith("/*", i):
            # T-SQL permits nested block comments. Stopping at the first
            # closing delimiter can expose words from the outer comment as
            # executable tokens (for example a fake ``AS`` before a legacy
            # table hint).
            depth = 1
            i += 2
            while i < end and depth:
                if sql.startswith("/*", i):
                    depth += 1
                    i += 2
                elif sql.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue

        char = sql[i]
        if char in {"'", '"', "`", "["}:
            closing = "]" if char == "[" else char
            i += 1
            while i < end:
                if sql[i] == closing:
                    # ``]]`` escapes a closing bracket in a T-SQL delimited
                    # identifier, just as doubled quotes escape quote-delimited
                    # identifiers and strings.
                    if i + 1 < end and sql[i + 1] == closing:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue

        if char.isalnum() or char in {"_", "$", "#", "@"}:
            start = i
            i += 1
            while i < end and (sql[i].isalnum() or sql[i] in {"_", "$", "#", "@"}):
                i += 1
            last_word = sql[start:i]
            continue

        i += 1

    return last_word.lower()


def is_trino_dialect(dialect: Any) -> bool:
    """Return whether a string or generated enum denotes the TRINO dialect."""
    return _normalize_dialect(dialect) == "trino"


def select_tier1_sql_expression(dialects: Sequence[Mapping[str, Any]]) -> str:
    """Select the expression Tier 1 will execute.

    Tier 1 consumes Trino SQL. It prefers an explicitly labelled TRINO entry
    and falls back to the first entry when one is absent.
    Onboarding uses this same helper so it validates the exact expression and
    ordering the resolver will later execute.
    """
    if not dialects:
        return ""
    for entry in dialects:
        if is_trino_dialect(entry.get("dialect", "")):
            return str(entry.get("expression") or "")
    return str(dialects[0].get("expression") or "")


@cache
def dangerous_sql_functions(dialect: str | None) -> frozenset[str]:
    """Return side-effecting function names blocked for ``dialect``.

    Known dialects get their family-specific list plus the universal baseline.
    Unknown or externally preserved OSI dialects get the union of every known
    dangerous function. That conservative fallback is intentional: accepting a
    dialect without a security profile must not weaken the write/serve gate.
    """
    normalized = _normalize_dialect(dialect)
    specific = _DIALECT_BLOCKED_FUNCTIONS.get(normalized)
    if specific is None:
        return _ALL_KNOWN_BLOCKED_FUNCTIONS
    return _ALWAYS_BLOCKED_FUNCTIONS | specific


def _function_candidate_names(node: Any) -> frozenset[str]:
    """Lower-cased name(s) a function-call node could be refused under.

    sqlglot parses a call two ways, and the name lives in a different place in
    each:

    * ``Anonymous`` — ``.name`` is the function's own name. A schema-qualified
      call (``pg_catalog.query_to_xml(...)``) keeps the qualifier in a
      surrounding ``Dot`` and leaves ``.name`` bare, so one lookup covers every
      qualification and letter case.
    * a typed ``Func`` — ``.name`` is instead its FIRST ARGUMENT (see
      ``_function_label``), never the function, so the name is read from the
      node type's registered SQL spellings (``sql_names()`` / ``sql_name()``).

    Using ``.name`` for a typed node would both miss the real function and risk
    matching an argument that happens to equal a blocked name, so the two shapes
    are handled apart.
    """
    if type(node).__name__ == "Anonymous":
        return frozenset({str(getattr(node, "name", "")).lower()})
    names: set[str] = set()
    class_sql_names = getattr(type(node), "sql_names", None)
    if callable(class_sql_names):
        # sqlglot's base ``Func.sql_names()`` raises NotImplementedError; a node
        # with no registered spelling just contributes no candidate name. Only
        # that specific error is suppressed — every other error propagates so
        # this security gate fails closed (the caller refuses the statement)
        # rather than returning an empty set that lets an unresolved call through.
        with contextlib.suppress(NotImplementedError):
            names.update(str(name).lower() for name in class_sql_names())
    instance_sql_name = getattr(node, "sql_name", None)
    if callable(instance_sql_name):
        with contextlib.suppress(NotImplementedError):
            names.add(str(instance_sql_name()).lower())
    names.discard("anonymous")
    return frozenset(name for name in names if name)


def blocked_function_name(node: Any, blocked_functions: frozenset[str]) -> str | None:
    """Return the name in ``blocked_functions`` that ``node`` calls, or None.

    Shared by the serve firewall and the metric-service validator so both refuse
    a blocked call however sqlglot parsed it — as an ``Anonymous`` node, as a
    typed node, schema-qualified, and in any letter case (see
    :func:`_function_candidate_names`). ``node`` is any ``Anonymous``/``Func``
    the caller walked.
    """
    for candidate in _function_candidate_names(node):
        if candidate in blocked_functions:
            return candidate
    return None


# ── Function allowlist ──────────────────────────────────────────────────────
#
# The allowlist is the primary function control; the denylists above stay as a
# belt-and-braces backstop (checked first, so a dangerous name is always
# refused regardless of policy mode).
#
# A SELECT may call only functions this policy recognises:
#
# * A common built-in SQL function (SUM, LOWER, CAST, DATE_TRUNC, COALESCE, a
#   window function, …) is parsed by sqlglot into a dedicated typed ``Func``
#   node. Every typed ``Func`` subclass OTHER THAN ``Anonymous`` is a built-in
#   sqlglot recognises; those are identified BY NODE TYPE and permitted. The
#   ``find_all(exp.Func)`` walk also yields ``Anonymous`` nodes, because
#   ``Anonymous`` is itself a ``Func`` subclass (``class Anonymous(Func)``) — it
#   is the catch-all for calls sqlglot does NOT model, handled in the next
#   bullet; :func:`function_not_in_allowlist` tells the two apart by node type,
#   not by an ``isinstance(node, exp.Func)`` shortcut, which would let every
#   unlisted call through. The typed built-ins span the common scalar /
#   aggregate / window / date-time / string / math / conditional / cast families.
# * A call sqlglot does NOT model parses as an ``Anonymous`` node (a
#   user-defined function, a vendor built-in sqlglot lacks, or an unknown name).
#   Those are permitted only when the name is in the per-dialect name allowlist
#   below. A schema-qualified call (``catalog.schema.fn(...)`` — an ``Anonymous``
#   under a ``Dot``) and a quoted, case-sensitive function identifier
#   (``"Age"(x)``) are ALWAYS refused here: the qualifier or the quoting names a
#   caller-chosen function in another schema/catalog, not the built-in whose bare
#   name it borrows. So an unrecognised function, a schema-qualified call and a
#   quoted-identifier call are all refused.
#
# EXCLUDED on purpose (never add to any list below): anything that runs SQL
# text, reads files or large objects, opens remote connections, or administers
# the server/session. Those are the denylists above, and :func:`allowed_sql_functions`
# subtracts the full denylist union from the result, so a dangerous name can
# never leak into the allowlist even by accident.

# Standard functions available in effectively every SQL dialect. Listed by
# their common spellings; sqlglot parses most of these into typed nodes, so the
# names here mainly cover dialects/versions that parse one as ``Anonymous`` and
# document the permitted surface.
_ANSI_ALLOWED_FUNCTIONS = frozenset(
    {
        # aggregate
        "count",
        "sum",
        "avg",
        "min",
        "max",
        "stddev",
        "stddev_pop",
        "stddev_samp",
        "var",
        "variance",
        "var_pop",
        "var_samp",
        "median",
        "mode",
        "every",
        "bool_and",
        "bool_or",
        "bit_and",
        "bit_or",
        "bit_xor",
        "array_agg",
        "string_agg",
        "group_concat",
        "listagg",
        "json_agg",
        "jsonb_agg",
        "json_object_agg",
        "json_arrayagg",
        "to_json",
        "row_to_json",
        "corr",
        "covar_pop",
        "covar_samp",
        "regr_slope",
        "regr_intercept",
        "regr_count",
        "regr_r2",
        "count_if",
        "countif",
        "any_value",
        "arbitrary",
        "max_by",
        "min_by",
        "approx_distinct",
        "approx_count_distinct",
        "approx_percentile",
        "approx_quantile",
        "percentile_cont",
        "percentile_disc",
        "histogram",
        "grouping",
        "grouping_id",
        # window
        "row_number",
        "rank",
        "dense_rank",
        "percent_rank",
        "cume_dist",
        "ntile",
        "lag",
        "lead",
        "first_value",
        "last_value",
        "nth_value",
        # string
        "lower",
        "upper",
        "lcase",
        "ucase",
        "length",
        "len",
        "char_length",
        "character_length",
        "octet_length",
        "bit_length",
        "substr",
        "substring",
        "substring_index",
        "left",
        "right",
        "mid",
        "trim",
        "ltrim",
        "rtrim",
        "btrim",
        "lpad",
        "rpad",
        "replace",
        "translate",
        "concat",
        "concat_ws",
        "split",
        "split_part",
        "string_split",
        "string_to_array",
        "position",
        "strpos",
        "instr",
        "locate",
        "charindex",
        "patindex",
        "ascii",
        "unicode",
        "chr",
        "char",
        "initcap",
        "reverse",
        "repeat",
        "replicate",
        "space",
        "format",
        "format_number",
        "regexp_replace",
        "regexp_extract",
        "regexp_extract_all",
        "regexp_like",
        "regexp_matches",
        "regexp_count",
        "regexp_substr",
        "regexp_instr",
        "regexp_split_to_array",
        "like",
        "ilike",
        "rlike",
        "startswith",
        "starts_with",
        "endswith",
        "ends_with",
        "contains",
        "overlay",
        "to_hex",
        "from_hex",
        "hex",
        "unhex",
        "md5",
        "sha",
        "sha1",
        "sha2",
        "sha256",
        "sha512",
        "crc32",
        "soundex",
        "difference",
        "levenshtein",
        "quote",
        "quote_literal",
        "quote_ident",
        "string",
        "to_utf8",
        "from_utf8",
        "normalize",
        "unaccent",
        "codepoint",
        "elt",
        "field",
        "parse_url",
        "url_encode",
        "url_decode",
        # math
        "abs",
        "ceil",
        "ceiling",
        "floor",
        "round",
        "trunc",
        "truncate",
        "mod",
        "power",
        "pow",
        "sqrt",
        "cbrt",
        "exp",
        "ln",
        "log",
        "log10",
        "log2",
        "log1p",
        "sign",
        "signum",
        "sin",
        "cos",
        "tan",
        "asin",
        "acos",
        "atan",
        "atan2",
        "sinh",
        "cosh",
        "tanh",
        "asinh",
        "acosh",
        "atanh",
        "cot",
        "csc",
        "sec",
        "degrees",
        "radians",
        "pi",
        "e",
        "rand",
        "random",
        "greatest",
        "least",
        "width_bucket",
        "gcd",
        "lcm",
        "factorial",
        "div",
        "safe_divide",
        "is_nan",
        "is_finite",
        "is_infinite",
        "bitwise_and",
        "bitwise_or",
        "bitwise_xor",
        "bitwise_not",
        "bitwise_left_shift",
        "bitwise_right_shift",
        "shiftleft",
        "shiftright",
        "bround",
        "bitcount",
        "bit_count",
        # date/time
        "now",
        "current_date",
        "current_time",
        "current_timestamp",
        "current_timezone",
        "localtime",
        "localtimestamp",
        "getdate",
        "getutcdate",
        "sysdate",
        "sysdatetime",
        "today",
        "date",
        "time",
        "timestamp",
        "datetime",
        "date_trunc",
        "timestamp_trunc",
        "datetrunc",
        "date_part",
        "datepart",
        "extract",
        "date_add",
        "dateadd",
        "adddate",
        "date_sub",
        "datesub",
        "subdate",
        "date_diff",
        "datediff",
        "timestampdiff",
        "timestampadd",
        "date_format",
        "formatdatetime",
        "format_datetime",
        "parse_datetime",
        "to_char",
        "to_date",
        "to_timestamp",
        "to_time",
        "str_to_date",
        "from_unixtime",
        "to_unixtime",
        "unix_timestamp",
        "from_iso8601_date",
        "from_iso8601_timestamp",
        "to_iso8601",
        "to_milliseconds",
        "make_date",
        "make_time",
        "make_timestamp",
        "make_interval",
        "day",
        "dayofmonth",
        "dayofweek",
        "dayofyear",
        "weekday",
        "week",
        "weekofyear",
        "isoweek",
        "month",
        "quarter",
        "year",
        "hour",
        "minute",
        "second",
        "millisecond",
        "microsecond",
        "epoch",
        "last_day",
        "next_day",
        "add_months",
        "months_between",
        "dayname",
        "monthname",
        "datename",
        "curdate",
        "curtime",
        "utc_date",
        "utc_time",
        "utc_timestamp",
        "from_days",
        "to_days",
        "julianday",
        "strftime",
        "unixepoch",
        "with_timezone",
        "at_timezone",
        "convert_timezone",
        "convert_tz",
        "timezone",
        "date_bin",
        "eomonth",
        "datefromparts",
        "date_from_parts",
        "time_from_parts",
        "timestamp_from_parts",
        # conditional / null / cast
        "coalesce",
        "nullif",
        "nvl",
        "nvl2",
        "ifnull",
        "isnull",
        "if",
        "iif",
        "iff",
        "ifelse",
        "case",
        "nanvl",
        "zeroifnull",
        "nullifzero",
        "try",
        "try_cast",
        "cast",
        "convert",
        "try_convert",
        "safe_cast",
        "typeof",
        "decode",
        "choose",
        # array / map / json / struct
        "array",
        "make_array",
        "unnest",
        "flatten",
        "explode",
        "posexplode",
        "cardinality",
        "array_length",
        "array_size",
        "size",
        "element_at",
        "get",
        "array_position",
        "array_contains",
        "arrays_overlap",
        "array_distinct",
        "array_sort",
        "array_reverse",
        "array_join",
        "array_to_string",
        "array_min",
        "array_max",
        "array_sum",
        "array_remove",
        "array_except",
        "array_intersect",
        "array_union",
        "array_cat",
        "array_concat",
        "slice",
        "sequence",
        "generate_series",
        "filter",
        "transform",
        "reduce",
        "zip",
        "zip_with",
        "map",
        "map_keys",
        "map_values",
        "map_entries",
        "map_from_entries",
        "map_concat",
        "json_extract",
        "json_extract_scalar",
        "json_extract_path",
        "json_extract_path_text",
        "json_value",
        "json_query",
        "json_exists",
        "json_parse",
        "json_format",
        "json_array_length",
        "json_size",
        "json_object",
        "json_array",
        "json_build_object",
        "json_build_array",
        "json_keys",
        "get_json_object",
        "json_tuple",
        "jsonb_extract_path",
        "jsonb_extract_path_text",
        "parse_json",
        "to_jsonb",
        "object_construct",
        "array_construct",
        "struct",
        "named_struct",
        "row",
        "contains_key",
        # misc (non-deterministic identifiers/hashes are safe: no I/O, no admin)
        "uuid",
        "uuid_string",
        "newid",
        "hash",
        "xxhash64",
        "farm_fingerprint",
        "murmur3",
        "to_base64",
        "from_base64",
        "base64",
    }
)

# Dialect additions on top of the ANSI base. Vendor functions that are safe
# reads but may parse as ``Anonymous`` in that dialect, or whose spelling is
# dialect-specific. Each set holds ONLY the names NOT already in
# ``_ANSI_ALLOWED_FUNCTIONS`` (they are unioned with it in
# ``_DIALECT_ALLOWED_FUNCTIONS``); a unit test asserts the sets stay disjoint
# from the ANSI base, so a name is written once and a later ANSI removal cannot
# silently survive in a dialect that repeated it.
_TRINO_ALLOWED_FUNCTIONS = frozenset(
    {
        "approx_set",
        "merge",
        "qdigest_agg",
        "numeric_histogram",
        "from_iso8601_timestamp_nanos",
        "url_extract_host",
        "url_extract_path",
    }
)
_POSTGRES_ALLOWED_FUNCTIONS = frozenset(
    {
        "jsonb_build_object",
        "jsonb_build_array",
        "age",
    }
)
_REDSHIFT_ALLOWED_FUNCTIONS = _POSTGRES_ALLOWED_FUNCTIONS | frozenset(
    {
        "ratio_to_report",
        "approximate",
    }
)
_MYSQL_ALLOWED_FUNCTIONS = frozenset(
    {
        "find_in_set",
        "json_unquote",
        "makedate",
        "period_diff",
        "sec_to_time",
        "time_to_sec",
    }
)
_SNOWFLAKE_ALLOWED_FUNCTIONS = frozenset(
    {
        "to_variant",
        "try_to_date",
        "try_to_number",
        "seq",
        "div0",
    }
)
_TSQL_ALLOWED_FUNCTIONS = frozenset(
    {
        "datalength",
        "stuff",
    }
)

_TRINO_ALLOWLIST = _ANSI_ALLOWED_FUNCTIONS | _TRINO_ALLOWED_FUNCTIONS

_DIALECT_ALLOWED_FUNCTIONS = {
    "trino": _TRINO_ALLOWLIST,
    # Athena and Presto are Trino-family SQL, so they resolve to the Trino
    # allowlist here rather than falling through to the broad unknown-dialect
    # union (``_ALL_ALLOWED_FUNCTIONS``) and accepting names from unrelated
    # engines. Scoped to the allowlist only: unlike a ``_DIALECT_ALIASES`` entry
    # this does not change ``is_trino_dialect`` or the per-dialect denylist.
    "athena": _TRINO_ALLOWLIST,
    "presto": _TRINO_ALLOWLIST,
    "postgres": _ANSI_ALLOWED_FUNCTIONS | _POSTGRES_ALLOWED_FUNCTIONS,
    "redshift": _ANSI_ALLOWED_FUNCTIONS | _REDSHIFT_ALLOWED_FUNCTIONS,
    "mysql": _ANSI_ALLOWED_FUNCTIONS | _MYSQL_ALLOWED_FUNCTIONS,
    "snowflake": _ANSI_ALLOWED_FUNCTIONS | _SNOWFLAKE_ALLOWED_FUNCTIONS,
    "tsql": _ANSI_ALLOWED_FUNCTIONS | _TSQL_ALLOWED_FUNCTIONS,
}

_ALL_ALLOWED_FUNCTIONS = frozenset().union(*(_DIALECT_ALLOWED_FUNCTIONS.values()))

# sqlglot parent-node types whose ``this`` child is a relation (FROM/JOIN item),
# not a scalar argument. A function call sitting there is governed by
# :func:`table_source_reason` (row generators and TSQL legacy ``FROM t (HINT)``
# hints pass; table functions and pass-through queries are refused), not by the
# function allowlist — the allowlist governs functions used as expressions.
_RELATION_SOURCE_PARENT_NODE_NAMES = frozenset({"Table", "From", "Join", "Lateral", "TableFromRows"})


@cache
def allowed_sql_functions(dialect: str | None) -> frozenset[str]:
    """Return the function names an ``Anonymous`` call may use for ``dialect``.

    Known dialects get the ANSI baseline plus their family-specific additions.
    ``athena`` and ``presto`` resolve to the Trino allowlist (they are
    Trino-family SQL). An unknown dialect, or an unspecified one (``None`` / the
    empty string, which this service uses for the generic/externally preserved
    OSI case), gets the union of every known allowlist, so a function that is
    legitimate in some dialect is not refused only because the dialect has no
    profile — while a truly unknown name is still refused. The full denylist
    union is subtracted either way, so a dangerous name can never be permitted
    here (allowlist and denylist stay disjoint).
    """
    normalized = _normalize_dialect(dialect)
    specific = _DIALECT_ALLOWED_FUNCTIONS.get(normalized)
    base = _ALL_ALLOWED_FUNCTIONS if specific is None else specific
    return base - _ALL_KNOWN_BLOCKED_FUNCTIONS


def is_relation_source_node(node: Any) -> bool:
    """Whether a function-call node sits in relation position (a FROM/JOIN source).

    Such a node is the ``this`` child of a ``Table``/``From``/``Join``/``Lateral``/
    ``TableFromRows``. It is governed by :func:`table_source_reason`, not by the
    function allowlist, so callers skip it when applying the allowlist — this is
    what keeps a legitimate read such as ``SELECT * FROM orders (NOLOCK)`` (whose
    legacy TSQL hint parses as an ``Anonymous`` relation source) from being
    refused as an unlisted function.
    """
    parent = getattr(node, "parent", None)
    if parent is None or type(parent).__name__ not in _RELATION_SOURCE_PARENT_NODE_NAMES:
        return False
    return getattr(parent, "args", {}).get("this") is node


def function_not_in_allowlist(node: Any, allowed_functions: frozenset[str]) -> str | None:
    """Return the name of a call the allowlist does not permit, or None.

    A typed sqlglot ``Func`` node is a recognised built-in SQL function,
    identified by its node type, and is permitted here (the denylist, applied
    separately by the caller, still refuses a dangerous built-in). Every other
    call is an ``Anonymous`` node — a user-defined function, a vendor built-in
    sqlglot lacks, or an unknown name — and is permitted only when its name is in
    ``allowed_functions``; otherwise its name is returned so the caller refuses it.

    Two shapes are refused even when their bare name is listed, because the
    engine would resolve them to a caller-chosen function rather than the
    built-in whose spelling they borrow:

    * A schema/catalog-qualified call (``evil.age(x)``), which sqlglot parses as
      an ``Anonymous`` sitting under a ``Dot``. The qualifier selects a function
      in that schema/catalog.
    * A quoted function identifier (``"Age"(x)``, ``"UPPER"(x)``). Quoted
      identifiers are case-sensitive on the engines this service targets, so a
      quoted name is matched by its EXACT text (never case-folded): only an
      already-lower-case quoted name can hit the lower-case allowlist.

    The caller must first skip relation-source nodes with
    :func:`is_relation_source_node`; those are not scalar function calls.
    """
    if type(node).__name__ != "Anonymous":
        return None
    raw = str(getattr(node, "name", ""))
    name = raw.lower()
    parent = getattr(node, "parent", None)
    if type(parent).__name__ == "Dot" and getattr(parent, "args", {}).get("expression") is node:
        # Schema/catalog-qualified: resolved in the caller's schema, not the
        # built-in. (A dangerous bare name under a ``Dot`` is already refused by
        # the separately-applied denylist.)
        return name or "<anonymous>"
    this = getattr(node, "args", {}).get("this")
    if type(this).__name__ == "Identifier" and getattr(this, "quoted", False):
        # Case-sensitive quoted identifier: match the exact text, never folded.
        return None if raw and raw in allowed_functions else (raw or "<anonymous>")
    if name and name in allowed_functions:
        return None
    return name or "<anonymous>"


_SEEN_UNRECOGNISED_POLICY: set[str] = set()


def function_allowlist_enforced() -> bool:
    """Whether the function allowlist refuses (``enforce``) or only logs (``log``).

    Read from the ``SQL_FUNCTION_POLICY`` environment variable: ``enforce``
    (the default when unset or any other value) refuses a call the allowlist
    does not permit; ``log`` lets the call through so an operator can run a
    log-only trial — collecting the names callers would refuse — before turning
    enforcement on. The mode governs ONLY the allowlist: the denylist above is a
    separate, always-enforced control, so a dangerous function is refused in
    either mode.

    A value that is neither ``enforce`` nor ``log`` (e.g. a typo such as
    ``logs`` or ``log-only``) fails safe to ``enforce`` and is logged ONCE per
    distinct value — otherwise an operator who meant to start the log-only trial
    would see unexplained refusals with no hint the setting was ignored.

    Read live (never cached) so an operator's change takes effect without a
    restart.
    """
    raw = os.environ.get("SQL_FUNCTION_POLICY", "enforce")
    value = raw.strip().lower()
    if value == "log":
        return False
    if value not in ("", "enforce") and value not in _SEEN_UNRECOGNISED_POLICY:
        _SEEN_UNRECOGNISED_POLICY.add(value)
        _logger.warning("sql_function_policy_unrecognised", value=raw, effective="enforce")
    return True


# Function nodes whose render writes an argument back as SQL rather than as the
# string literal the caller wrote, so a name inside that string reaches the engine
# as an identifier, a relation or part of a function name. Found by walking every
# function name the pinned sqlglot's Trino parser registers and rendering each for
# postgres, redshift, mysql, tsql and trino (the review's render walk); the walk is a
# unit test, so a sqlglot upgrade that adds one fails CI rather than shipping.
#
# Group 1: the whole point of the node is to build an identifier or a relation from
# its argument, so no argument shape is safe and the product's SQL never needs them.
_RENDER_WRITES_SQL_NODES = frozenset(
    {
        "DynamicIdentifier",  # renders its string as a bare column
        "GapFill",  # renders its string as ``TABLE "x"``
        "JSONTable",  # renders its schema argument unquoted
        "NetFunc",  # renders as ``NET.'x'``
        "SafeFunc",  # renders as ``SAFE.'x'``
        "XMLElement",  # renders its name argument as an identifier
        # ``STRUCT_EXTRACT(c, 'ssn')`` renders as the qualified column ``c.ssn`` in
        # every dialect, so a denied column named only inside the string becomes a
        # real column read that ``evaluate`` on the checked text cannot see. Found by
        # the step-6 walk, not listed on the finding. Ordinary dotted field access
        # (``c.address.city``) does not parse to this node and is unaffected.
        "StructExtract",
    }
)
# Group 2: a time function whose unit is a string renders that string as a bare unit
# keyword. Accepted only for a real unit name.
_UNIT_ARGUMENT_NODES = frozenset(
    {
        "DateAdd",
        "DateDiff",
        "DateSub",
        "DateTrunc",
        "DatetimeAdd",
        "DatetimeDiff",
        "DatetimeSub",
        "DatetimeTrunc",
        "DateBin",
        "TimeAdd",
        "TimeDiff",
        "TimeSub",
        "TimeTrunc",
        "TimeSlice",
        "TimestampAdd",
        "TimestampDiff",
        "TimestampSub",
        "TimestampTrunc",
        "TsOrDsAdd",
        "TsOrDsDiff",
    }
)
# Every real unit keyword, for every engine the executors render for. A unit name
# renders as a bare keyword in a function's unit position, where the engine expects
# one, so admitting a real unit admits no reference; the rule exists to refuse a
# NON-unit string (``DATE_TRUNC('ssn', col)``), which renders as an identifier.
#
# The abbreviations matter: SQL Server documents ``mi``/``n`` for minute,
# ``ss``/``s`` for second, ``ms``/``mcs``/``ns``, ``hh``, ``dy``/``y``, ``dw``/``w``
# and ``weekday``, and sqlglot's tsql parser keeps them as written rather than
# normalising to the long name. Omitting them refused 26 working shapes of
# DATEADD/DATEDIFF on a SQL Server source — a false refusal this list closes.
# Redshift's plural and short forms (``months``, ``mons``, ``mins``, ``hrs``) do not
# need listing: its parser normalises them before this check sees the node. A test
# asserts both facts so a sqlglot bump that stops normalising fails CI.
_TIME_UNIT_NAMES = frozenset(
    {
        # Long names, shared across engines.
        "nanosecond",
        "microsecond",
        "millisecond",
        "second",
        "minute",
        "hour",
        "day",
        "dayofweek",
        "dayofyear",
        "weekday",
        "week",
        "isoweek",
        "month",
        "quarter",
        "year",
        "isoyear",
        "decade",
        "century",
        "millennium",
        "epoch",
        "doy",
        "dow",
        # SQL Server datepart abbreviations (DATEADD/DATEDIFF).
        "ns",
        "mcs",
        "ms",
        "s",
        "ss",
        "n",
        "mi",
        "hh",
        "d",
        "dd",
        "dw",
        "w",
        "wk",
        "ww",
        "dy",
        "y",
        "m",
        "mm",
        "q",
        "qq",
        "yy",
        "yyyy",
    }
)
# Functions whose sqlglot ``unit`` arg is a misnomer: PostgreSQL's
# ``date_bin(stride, ts, origin)`` puts the ORIGIN there, and the form that works on
# the engine casts it (``TIMESTAMP '2024-01-01'``), which renders with its string
# argument still quoted.
#
# Scoped to these functions ON PURPOSE. Allowing ``Cast`` in ANY unit slot reopens
# the bypass this rule exists to close: ``date_add(CAST('day, x) FROM t --' AS
# VARCHAR), 1, ts)`` renders for Redshift as ``DATEADD(day, x) FROM t --...``, where
# the comment truncates the statement. A unit slot that really holds a unit never
# needs a cast, so nothing legitimate is lost by keeping this narrow.
_UNIT_VALUE_WRAPPER_NODES = frozenset({"DateBin"})
_UNIT_VALUE_WRAPPERS = frozenset({"Cast", "Interval"})

# Group 2b: a series generator's STEP renders as a bare ``INTERVAL`` expression, so a
# string there is written back as SQL. ``generate_series(1, 1, 'ssn')`` read as
# postgres parses to ``Interval(this=Column(ssn))`` and renders as
# ``INTERVAL ssn`` — the string has become an identifier. A real interval keeps a
# string literal with a unit (``INTERVAL '1 day'`` -> ``Interval(this=Literal('1'),
# unit=Var(DAY))``), and a numeric step is a plain Literal, so both stay accepted.
# Found by running the step-6 walk per READ dialect rather than Trino only, which is
# what this node needed: it exists in postgres/redshift and not in Trino.
_INTERVAL_STEP_NODES = frozenset({"ExplodingGenerateSeries", "GenerateSeries"})

# Group 3: the SHA2 length is rendered into the function NAME (``SHA256``), so a
# string there becomes part of the identifier. Accepted only for a real digest size.
_DIGEST_LENGTH_NODES = frozenset({"SHA2", "SHA2Digest"})
_DIGEST_LENGTHS = frozenset({"224", "256", "384", "512"})

RENDER_WRITES_SQL_MESSAGE = (
    "Function '{name}' writes an argument back as SQL when the statement is rendered for an engine, "
    "so a name inside that argument would reach the engine as an identifier. Not allowed."
)


def _string_literal_value(node: Any) -> str | None:
    """The text of a string literal, or None when ``node`` is not one."""
    if type(node).__name__ != "Literal" or not getattr(node, "args", {}).get("is_string"):
        return None
    return str(getattr(node, "this", "") or "")


def _display_function_name(node: Any) -> str:
    """The SQL spelling of a function node, for a message a caller can act on.

    sqlglot's class name is an implementation detail: a caller who wrote
    ``date_add`` should not be told about ``TsOrDsAdd``, nor ``struct_extract``
    about ``StructExtract``. ``sql_name()`` gives the SQL spelling; the class name
    is the fallback for a node that does not define one.
    """
    try:
        spelling = node.sql_name()
    except Exception:  # noqa: BLE001 - a node without sql_name(); the class name still informs
        return type(node).__name__
    return str(spelling) if spelling else type(node).__name__


# A unit spelled as a bare identifier-shaped word: letters and underscores only, no
# punctuation, no whitespace, no quotes. That shape cannot carry a statement fragment
# or a comment, which is why it is the ONE judgment here that may be downgraded to
# log-only -- an engine's datepart abbreviation missing from _TIME_UNIT_NAMES looks
# exactly like this, and refusing it breaks working SQL.
_IDENTIFIER_WORD = re.compile(r"[A-Za-z_]+")


def _render_writes_sql_detail(node: Any) -> tuple[str | None, bool]:
    """``(display name, may be downgraded to log-only)``, or ``(None, False)``.

    The split matters: ``SQL_FUNCTION_POLICY=log`` is the documented trial step, so
    anything log-able here is accepted on a stack an operator is trialling. Only the
    content judgment with false-refusal risk qualifies -- an identifier-shaped word
    that is not in the unit list, or a numeric digest size that is not a supported
    one. Every STRUCTURAL case is always refused, because none has a legitimate form:

    * an identifier or relation builder (no legitimate string argument at all);
    * an expression in a unit slot (its render emits that slot as SQL, which is how
      ``date_add(trim('day, 1, x) FROM t --'), ...)`` truncated a statement);
    * a unit string that is not identifier-shaped (it can carry punctuation, a nested
      call or a comment);
    * a digest length that is not a plain numeric literal;
    * an interval step that is not a string literal.

    An earlier version made the whole unit/digest/step groups log-able, which let the
    injection through under the trial an operator is told to run (raised in review).
    """
    name = type(node).__name__
    if name in _RENDER_WRITES_SQL_NODES:
        return _display_function_name(node), False
    args = getattr(node, "args", {})
    if name in _UNIT_ARGUMENT_NODES:
        unit_node = args.get("unit")
        unit = _string_literal_value(unit_node)
        if unit is None and type(unit_node).__name__ in ("Var", "Identifier"):
            unit = str(getattr(unit_node, "this", "") or "")
        if unit is not None:
            cleaned = unit.strip().strip('"')
            if cleaned.lower() not in _TIME_UNIT_NAMES:
                return _display_function_name(node), bool(_IDENTIFIER_WORD.fullmatch(cleaned))
        elif unit_node is not None and not (
            name in _UNIT_VALUE_WRAPPER_NODES and type(unit_node).__name__ in _UNIT_VALUE_WRAPPERS
        ):
            return _display_function_name(node), False
    if name in _INTERVAL_STEP_NODES:
        step = args.get("step")
        if type(step).__name__ == "Interval" and _string_literal_value(getattr(step, "this", None)) is None:
            return _display_function_name(node), False
    if name in _DIGEST_LENGTH_NODES:
        length = args.get("length")
        if length is not None:
            if type(length).__name__ != "Literal" or getattr(length, "args", {}).get("is_string"):
                return _display_function_name(node), False
            if str(getattr(length, "this", "")).strip() not in _DIGEST_LENGTHS:
                return _display_function_name(node), True
    return None, False


def render_writes_sql_is_always_enforced(node: Any) -> bool:
    """Whether this node's refusal ignores ``SQL_FUNCTION_POLICY=log``."""
    return not _render_writes_sql_detail(node)[1]


def render_writes_sql_reason(node: Any) -> str | None:
    """The name of a function node whose render would write an argument back as SQL."""
    return _render_writes_sql_detail(node)[0]


def dangerous_sql_ast_reason(node: Any, dialect: Any = None, sql: str = "") -> str | None:
    """Describe a dangerous sqlglot node without importing sqlglot here."""
    node_name = type(node).__name__
    if node_name in DANGEROUS_SQL_AST_NODE_NAMES:
        return node_name

    if node_name == "WithTableHint":
        hints = {
            str(getattr(expression, "name", "")).strip().lower()
            for expression in (getattr(node, "expressions", None) or [])
        }
        dangerous = sorted(hints & _DANGEROUS_TSQL_TABLE_HINTS)
        if dangerous:
            return f"WithTableHint({', '.join(dangerous)})"

    # SQL Server's legacy ``FROM table (TABLOCKX)`` syntax is parsed by
    # sqlglot as a table-valued function, not as WithTableHint. The even older
    # no-parentheses form is parsed as an alias. Inspect the Table wrapper so
    # both encodings share the same policy without regex-parsing SQL text.
    if node_name == "Table" and _normalize_dialect(dialect) == "tsql":
        table_args = getattr(node, "args", {})
        table_expression = table_args.get("this")
        legacy_hints: set[str] = set()
        if type(table_expression).__name__ == "Anonymous":
            for expression in getattr(table_expression, "expressions", None) or []:
                expression_name = type(expression).__name__
                expression_args = getattr(expression, "args", {})
                if expression_name == "Column":
                    identifier = expression_args.get("this")
                    if (
                        type(identifier).__name__ != "Identifier"
                        or bool(getattr(identifier, "args", {}).get("quoted"))
                        or any(expression_args.get(part) is not None for part in ("table", "db", "catalog"))
                    ):
                        continue
                elif expression_name != "Var":
                    # A real table-valued function can receive parameters,
                    # literals, calls, and arbitrary expressions. Only the
                    # simple unquoted identifier shape is ambiguous with
                    # SQL Server's legacy ``table (TABLOCKX)`` hint syntax.
                    continue
                legacy_hints.add(str(getattr(expression, "name", "")).strip().lower())
        alias = table_args.get("alias")
        if alias is not None:
            alias_identifier = getattr(alias, "args", {}).get("this")
            alias_meta = getattr(alias_identifier, "meta", {})
            alias_start = alias_meta.get("start")
            explicit_alias = bool(getattr(alias_identifier, "args", {}).get("quoted")) or (
                isinstance(alias_start, int) and _last_sql_word_before(sql, alias_start) == "as"
            )
            if not explicit_alias:
                legacy_hints.add(str(getattr(alias, "name", "")).strip().lower())
        dangerous = sorted(legacy_hints & _DANGEROUS_TSQL_TABLE_HINTS)
        if dangerous:
            return f"LegacyTableHint({', '.join(dangerous)})"

    return table_source_reason(node, dialect)


# Relation sources that only produce rows from their own arguments and read no
# stored table: ``generate_series(1, 10)``, ``UNNEST(ARRAY[...])`` and the
# explode family (Snowflake ``LATERAL FLATTEN`` parses as ``Explode``). A table
# read inside their arguments (a scalar subquery) is still an ordinary Table
# node, so the authorization checks see it.
_ROW_GENERATOR_NODE_NAMES = frozenset(
    {
        "Explode",
        "ExplodeOuter",
        "ExplodingGenerateSeries",
        "GenerateSeries",
        "Posexplode",
        "PosexplodeOuter",
        "Unnest",
    }
)
_ROW_GENERATOR_FUNCTION_NAMES = frozenset({"generate_series", "unnest"})

# Every SQL Server table hint the legacy ``FROM t (HINT)`` form can carry. Only
# this shape is read as a hint rather than as a call to a table-valued function.
_TSQL_TABLE_HINTS = _DANGEROUS_TSQL_TABLE_HINTS | frozenset(
    {
        "forcescan",
        "forceseek",
        "noexpand",
        "nolock",
        "nowait",
        "readcommitted",
        "readpast",
        "readuncommitted",
        "snapshot",
    }
)


def is_row_generator_source(node: Any) -> bool:
    """Whether a relation source only generates rows from its arguments (see ``_ROW_GENERATOR_NODE_NAMES``)."""
    node_name = type(node).__name__
    if node_name in _ROW_GENERATOR_NODE_NAMES:
        return True
    return node_name == "Anonymous" and str(getattr(node, "name", "")).lower() in _ROW_GENERATOR_FUNCTION_NAMES


def _is_tsql_legacy_hint_call(source: Any) -> bool:
    """``orders (NOLOCK)``: SQL Server's legacy hint syntax, which sqlglot parses as a call."""
    if type(source).__name__ != "Anonymous":
        return False
    expressions = list(getattr(source, "expressions", None) or [])
    if not expressions:
        return False
    for expression in expressions:
        expression_name = type(expression).__name__
        expression_args = getattr(expression, "args", {})
        if expression_name == "Column":
            identifier = expression_args.get("this")
            if (
                type(identifier).__name__ != "Identifier"
                or bool(getattr(identifier, "args", {}).get("quoted"))
                or any(expression_args.get(part) is not None for part in ("table", "db", "catalog"))
            ):
                return False
        elif expression_name != "Var":
            return False
        if str(getattr(expression, "name", "")).strip().lower() not in _TSQL_TABLE_HINTS:
            return False
    return True


def _function_label(node: Any) -> str:
    """A readable name for a function used as a relation (``pg.system.query``, ``TABLE``)."""
    node_name = type(node).__name__
    if node_name == "Dot":
        args = getattr(node, "args", {})
        return f"{_function_label(args.get('this'))}.{_function_label(args.get('expression'))}"
    name = getattr(node, "name", "") if node is not None else ""
    if node_name == "Anonymous" and str(name).lower() == "table":
        inner = list(getattr(node, "expressions", None) or [])
        return f"TABLE({_function_label(inner[0])})" if inner else "TABLE"
    if node_name != "Anonymous" and callable(getattr(node, "sql_name", None)):
        # A typed function's ``.name`` is its first argument, often a string literal:
        # label it by its sqlglot type (``JSONTable``), never by an argument.
        return node_name
    return str(name or node_name)


def _is_identifier_chain(node: Any) -> bool:
    """``a.b.c.d``: a dotted name made only of identifiers, not ``a.b.c.query(...)``."""
    node_name = type(node).__name__
    if node_name == "Identifier":
        return True
    args = getattr(node, "args", {})
    return (
        node_name == "Dot" and _is_identifier_chain(args.get("this")) and _is_identifier_chain(args.get("expression"))
    )


def table_source_reason(node: Any, dialect: Any = None) -> str | None:
    """Why ``node`` is a relation the firewall cannot attribute to stored tables, or None.

    A table-valued function hides what it reads. Trino and Athena pass-through
    functions (``TABLE(pg.system.query(query => 'SELECT ...'))``) hand a second
    statement to the source database as a string literal, and ``TABLE(...)``
    arguments (``system.fn(input => TABLE(t))``) do not parse as Table nodes.
    The same holds for ``OPENQUERY``, ``EXTERNAL_QUERY``, ``JSON_TABLE`` and any
    user-defined table function. So every relation source must be a named
    table, a subquery, or a row generator; anything else is refused, in every
    dialect. A name nested too deeply to inspect is refused too.
    """
    try:
        return _table_source_reason(node, dialect)
    except RecursionError:
        return "UnresolvedTableSource(too deeply nested)"


def _table_source_reason(node: Any, dialect: Any) -> str | None:
    """:func:`table_source_reason` without the recursion guard."""
    node_name = type(node).__name__
    args = getattr(node, "args", {})
    if node_name == "Anonymous" and str(getattr(node, "name", "")).lower() == "table":
        return f"TableFunction({_function_label(node)})"
    if node_name == "TableFromRows":
        return f"TableFunction(TABLE({_function_label(args.get('this'))}))"
    if node_name == "Table":
        source = args.get("this")
        source_name = type(source).__name__
        # A schema-qualified generator (``x.generate_series(...)``) may be a user-defined
        # table function, so only the bare built-in name is a row generator.
        qualified = any(getattr(node, part, "") for part in ("catalog", "db"))
        if _is_identifier_chain(source) or (is_row_generator_source(source) and not qualified):
            return None
        if _normalize_dialect(dialect) == "tsql" and _is_tsql_legacy_hint_call(source):
            return None
        # A call (``Anonymous``, a typed sqlglot ``Func``, which alone carries
        # ``sql_name``, or a dotted call ``a.b.c.query(...)``) is a table function;
        # anything else (a placeholder, a parameter, nothing) names no stored table either.
        if source_name in {"Anonymous", "Dot"} or callable(getattr(source, "sql_name", None)):
            qualifiers = [str(getattr(node, part, "") or "") for part in ("catalog", "db")]
            return f"TableFunction({'.'.join([q for q in qualifiers if q] + [_function_label(source)])})"
        return f"UnresolvedTableSource({source_name})"
    if node_name == "Lateral":
        source = args.get("this")
        if type(source).__name__ == "Subquery" or is_row_generator_source(source):
            return None
        return f"TableFunction(LATERAL {_function_label(source)})"
    return None


class SQLStatementCountError(ValueError):
    """A statement list did not contain exactly one executable statement."""


def parse_sql_for_validation(sqlglot: Any, sql: str, dialect: str | None) -> list[Any]:
    """Parse SQL using the caller's SQLGlot installation."""
    if _normalize_dialect(dialect) != "trino":
        return sqlglot.parse(sql, read=dialect)

    trino = sqlglot.Dialect.get_or_raise("trino")
    parser = trino.parser()
    build_element_at = parser.FUNCTIONS["ELEMENT_AT"]

    def checked_element_at(arguments: list[Any]) -> Any:
        # Check arity before SQLGlot lowers ELEMENT_AT to a subscript.
        if len(arguments) != 2:
            raise sqlglot.errors.ParseError("ELEMENT_AT requires exactly two arguments")
        return build_element_at(arguments)

    parser.FUNCTIONS = {**parser.FUNCTIONS, "ELEMENT_AT": checked_element_at}
    return parser.parse(trino.tokenize(sql), sql)


def single_sql_statement(statements: Sequence[Any]) -> Any:
    """Select the sole executable AST, ignoring empty separators and comment-only terminators."""
    executable = [statement for statement in statements if statement is not None and statement.key != "semicolon"]
    if len(executable) != 1:
        raise SQLStatementCountError("Expected a single SQL statement")
    return executable[0]


def _is_trino_subscript_result(node: Any) -> bool:
    indexes = node.expressions
    if node.this is None or len(indexes) != 1 or indexes[0] is None or type(indexes[0]).__name__ == "Slice":
        return False

    args = node.args
    options = args.keys() - {"this", "expressions"}
    # sqlglot represents [] without options and Trino's ELEMENT_AT as a
    # one-based, bounds-safe Bracket. Require either of those two shapes.
    return not options or (options == {"offset", "safe"} and args["offset"] == 1 and args["safe"] is True)


def _is_trino_computed_field(row: Any, field: Any) -> bool:
    while type(row).__name__ == "Paren":
        row = row.this
    if type(row).__name__ == "Bracket":
        return _is_trino_subscript_result(row)
    if type(row).__name__ != "Cast" or type(row.this).__name__ != "Struct":
        return False

    row_type = row.args.get("to")
    if type(row_type).__name__ != "DataType" or getattr(row_type.this, "name", None) != "STRUCT":
        return False

    return any(
        type(definition).__name__ == "ColumnDef" and definition.name.casefold() == field.name.casefold()
        for definition in row_type.expressions
    )


# Dialects whose dotted references on a computed value are checked. PostgreSQL
# and Redshift (derived from PostgreSQL) read ``(expr).name`` as the call
# ``name(expr)`` when the value has no field of that name; the Trino family and
# the unspecified dialect are re-rendered for those engines. MySQL and SQL Server
# have no such reading (a stored function call there needs an argument list).
_DOTTED_RULE_DIALECTS = frozenset({"", "postgres", "redshift", "trino", "athena", "presto"})
_TRINO_FAMILY_DIALECTS = frozenset({"trino", "athena", "presto"})


def _has_ambiguous_function_shape(node: Any, dialect: str) -> bool:
    node_type = type(node).__name__
    # These aggregate nodes have no fixed function identity.
    if node_type in {"AnonymousAggFunc", "CombinedAggFunc"}:
        return True
    if node_type != "Dot" or dialect not in _DOTTED_RULE_DIALECTS:
        return False
    row = node.args.get("this")
    field = node.args.get("expression")
    if type(field).__name__ != "Identifier" or type(row).__name__ in {"Column", "Dot", "Identifier"}:
        return False

    # PostgreSQL can interpret an attribute on a computed value as a function.
    if dialect not in _TRINO_FAMILY_DIALECTS:
        return True
    # Trino reads a field of a subscript result or a declared ROW field, but a
    # field spelled like a refused function is refused there too: the statement
    # can be re-rendered for an engine that reads it as a call.
    return not _is_trino_computed_field(row, field) or str(field.name).lower() in _ALL_KNOWN_BLOCKED_FUNCTIONS


STORED_NAME_BLOCKED_MESSAGE = (
    "Qualified name '{ref}' is a blocked function on this engine. A name on a stored table that "
    "is not one of its columns runs as a call on the row, so it is refused however the table is spelled."
)


def qualified_name_refusal(parsed: Any, dialect: Any = None) -> str | None:
    """The refusal for the first qualified name this policy rejects, or None.

    Two rules over one resolution pass, because both run on every request:

    * A name that is not a column of the non-stored relation its qualifier names
      (a CTE, derived table, ``LATERAL``, ``VALUES`` or row generator). On
      PostgreSQL and Redshift the engine would run it as a call on that relation's
      row or value.
    * A name on a STORED table that spells a function on the always-on dangerous
      denylist. ``SELECT c.pg_read_file FROM customers c`` is a column read only
      when ``customers`` has a column of that name; otherwise PostgreSQL runs
      ``pg_read_file(c)``. The firewall's stored-name rule decides that against
      the table's real columns, but only under a ``columnDenylist``, and the
      executors' live-column check only for restricted tables — so on an
      unrestricted table the attribute form would otherwise reach the engine
      where the call form is refused by name. No catalog lookup is needed: a
      stored table whose column is genuinely named ``dblink`` is refused too,
      which fails closed. An unlisted user-defined function taking a row type is
      NOT covered — telling it from a real column needs the table's columns, so
      that residual stays the stored-name rule's job under a denylist.
    """
    normalized = _normalize_dialect(dialect)
    if not applies_to_dialect(normalized):
        return None
    # A table function declares no columns, so every qualified name on it is
    # unresolved — but the caller's own table-source rule names the construct
    # ("TableFunction(TABLE(system.query))"), which tells an operator far more than
    # "t.id is not a column of its source". Both refuse; defer to that one.
    table_function = any(table_source_reason(node, normalized) is not None for node in parsed.walk())
    blocked = frozenset() if normalized in _TRINO_FAMILY_DIALECTS else dangerous_sql_functions(normalized)
    for ref in resolve_qualified_columns(parsed, normalized):
        if ref.error is not None:
            if table_function:
                return None
            return ref.error
        # Trino has no attribute-notation call; ``a.b`` there is a ROW field, and the
        # PostgreSQL-family render of the statement is checked in its own dialect.
        if ref.stored and folded_name(ref.name).lower() in blocked:
            label = ref.column.sql() if callable(getattr(ref.column, "sql", None)) else folded_name(ref.name)
            return STORED_NAME_BLOCKED_MESSAGE.format(ref=label)
    return None


def executable_select_shape_error(parsed: Any, *, dialect: Any = None) -> str | None:
    """Return an error for parsed SELECTs with invalid or ambiguous syntax.

    Uses sqlglot's public expression attributes through duck typing so the
    common package does not need to depend on sqlglot itself.
    """
    normalized_dialect = _normalize_dialect(dialect)
    has_table_function: bool | None = None
    for node in parsed.walk():
        if _has_ambiguous_function_shape(node, normalized_dialect):
            return "Ambiguous SQL function expression is not allowed."
        # Refused on the statement as written, in every dialect: the render that
        # turns the argument into an identifier happens later, on an engine the
        # input gate does not know yet.
        render_writes_sql = render_writes_sql_reason(node)
        if render_writes_sql is not None:
            if has_table_function is None:
                has_table_function = any(
                    table_source_reason(item, normalized_dialect) is not None for item in parsed.walk()
                )
            # One of these node types can also BE a FROM item (``JSON_TABLE(...) AS jt``).
            # The caller's table-source rule names that construct
            # ("TableFunction(JSONTable)"), which tells an operator more than this
            # message; both refuse, so defer to the more specific one.
            if not has_table_function:
                if render_writes_sql_is_always_enforced(node) or function_allowlist_enforced():
                    return RENDER_WRITES_SQL_MESSAGE.format(name=render_writes_sql)
                # Log-only trial: the content-judging sub-rules let the statement
                # through so an operator can collect what WOULD be refused.
                _logger.warning(
                    "render_writes_sql_log_only",
                    function=render_writes_sql,
                    dialect=normalized_dialect,
                    effective="log",
                )
        if type(node).__name__ != "Select":
            continue

        expressions = list(getattr(node, "expressions", None) or [])
        if not expressions:
            return "SELECT statement must include at least one projection."

        has_direct_star = False
        for expression in expressions:
            unalias = getattr(expression, "unalias", None)
            projection = unalias() if callable(unalias) else expression
            projection_name = type(projection).__name__
            projection_this = getattr(projection, "args", {}).get("this")
            if projection_name == "Star" or (projection_name == "Column" and type(projection_this).__name__ == "Star"):
                has_direct_star = True
                break

        if has_direct_star and not getattr(node, "args", {}).get("from_"):
            return (
                "SELECT * without a FROM source is not executable. "
                "Add 'FROM <source_table>' or select a scalar expression."
            )

    # A qualified name that is not a column of its source is a call on the
    # engines in ``sql_qualified_names``; it is resolved before any function check.
    return qualified_name_refusal(parsed, normalized_dialect)


def contains_mysql_executable_comment(sql: str, dialect: Any) -> bool:
    """Detect MySQL/MariaDB ``/*! ... */`` comments outside string literals."""
    if _normalize_dialect(dialect) != "mysql":
        return False

    quote = ""
    i = 0
    while i < len(sql):
        char = sql[i]
        if quote:
            # MySQL string literals accept backslash escapes, but backtick-
            # quoted identifiers escape an embedded backtick by doubling it.
            # Treating ``\``` as an escape would skip the identifier's real
            # closing delimiter and hide a following executable comment.
            if char == "\\" and quote != "`":
                i += 2
                continue
            if char == quote:
                if i + 1 < len(sql) and sql[i + 1] == quote:
                    i += 2
                    continue
                quote = ""
            i += 1
            continue

        if char in {"'", '"', "`"}:
            quote = char
            i += 1
            continue
        if sql.startswith("/*!", i):
            return True
        i += 1

    return False
