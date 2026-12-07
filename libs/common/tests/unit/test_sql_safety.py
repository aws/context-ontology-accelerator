# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the shared SQL side-effect policy."""

from __future__ import annotations

from enum import Enum

import pytest
from coa_common.sql_safety import (
    DANGEROUS_SQL_AST_NODE_NAMES,
    blocked_function_name,
    contains_mysql_executable_comment,
    dangerous_sql_functions,
    is_trino_dialect,
    select_tier1_sql_expression,
)


@pytest.mark.unit
def test_postgres_policy_blocks_state_changes_and_locks() -> None:
    blocked = dangerous_sql_functions("POSTGRESQL")

    assert {
        "setval",
        "nextval",
        "pg_advisory_lock",
        "pg_logical_emit_message",
        "pg_notify",
        "pg_read_file",
        "lo_create",
        "lo_from_bytea",
        "lo_put",
        "lowrite",
    } <= blocked
    assert {"Lock", "NextValueFor"} <= DANGEROUS_SQL_AST_NODE_NAMES


@pytest.mark.unit
def test_mysql_policy_blocks_delay_file_and_lock_functions() -> None:
    blocked = dangerous_sql_functions("mysql")

    assert {"sleep", "benchmark", "load_file", "get_lock"} <= blocked


@pytest.mark.unit
def test_unknown_dialect_fails_closed_over_known_function_sets() -> None:
    blocked = dangerous_sql_functions("external_dialect")

    assert {"setval", "sleep", "system$wait", "pg_read_file", "opendatasource"} <= blocked


@pytest.mark.unit
def test_mysql_executable_comment_detection_ignores_string_literals() -> None:
    assert contains_mysql_executable_comment("SELECT /*!50000 SLEEP(10), */ 1", "MYSQL")
    assert contains_mysql_executable_comment("SELECT /*! STRAIGHT_JOIN */ * FROM orders", "mariadb")
    assert contains_mysql_executable_comment(
        "SELECT `metric\\` /*!50000 , SLEEP(10) */ FROM `orders`",
        "MYSQL",
    )
    assert not contains_mysql_executable_comment("SELECT '/*!50000 SLEEP(10) */'", "MYSQL")
    assert not contains_mysql_executable_comment(
        "SELECT `metric``/*!50000 SLEEP(10) */` FROM `orders`",
        "MYSQL",
    )
    assert not contains_mysql_executable_comment("SELECT /*!50000 SLEEP(10) */ 1", "POSTGRESQL")


@pytest.mark.unit
def test_tier1_expression_prefers_trino_then_falls_back_to_first() -> None:
    class _Dialect(Enum):
        TRINO = "TRINO"

    dialects = [
        {"dialect": "SNOWFLAKE", "expression": "SNOWFLAKE_EXPR"},
        {"dialect": _Dialect.TRINO, "expression": "TRINO_EXPR"},
    ]

    assert is_trino_dialect(_Dialect.TRINO)
    assert select_tier1_sql_expression(dialects) == "TRINO_EXPR"
    assert select_tier1_sql_expression(dialects[:1]) == "SNOWFLAKE_EXPR"
    assert select_tier1_sql_expression([]) == ""


# The PostgreSQL built-ins this policy blocks because they run a query, or read
# a relation/schema/database/large object/server directory/concurrent session
# query text, that the outer-statement table/column/scope checks never see.
# This is the single source of truth: the parametrised copies in the serve and
# metric-service suites must stay a subset of it, and it must stay a subset of
# the always-blocked baseline, so a name dropped from the source fails here.
_QUERY_TEXT_AND_EXPORT_FUNCTIONS = frozenset(
    {
        # XML export family.
        "query_to_xml",
        "query_to_xml_and_xmlschema",
        "query_to_xmlschema",
        "table_to_xml",
        "table_to_xml_and_xmlschema",
        "table_to_xmlschema",
        "cursor_to_xml",
        "cursor_to_xmlschema",
        "schema_to_xml",
        "schema_to_xml_and_xmlschema",
        "schema_to_xmlschema",
        "database_to_xml",
        "database_to_xml_and_xmlschema",
        "database_to_xmlschema",
        # Full-text search over a query given as text.
        "ts_stat",
        "ts_rewrite",
        # Large-object readers.
        "lo_get",
        "loread",
        # Server-directory listers.
        "pg_ls_logdir",
        "pg_ls_waldir",
        "pg_ls_tmpdir",
        "pg_ls_archive_statusdir",
        "pg_ls_logicalmapdir",
        "pg_ls_logicalsnapdir",
        "pg_ls_replslotdir",
        # dblink entrypoints that run or fetch a remote query.
        "dblink_send_query",
        "dblink_get_result",
        "dblink_open",
        "dblink_fetch",
        # Activity-statistics functions that return other sessions' query text.
        "pg_stat_get_activity",
        "pg_stat_statements",
        "pg_stat_statements_info",
    }
)


@pytest.mark.unit
def test_query_text_and_export_functions_are_all_blocked() -> None:
    """Every name in the shared group resolves through the dangerous-function policy.

    Guards against the serve/metric-service test copies drifting from the
    source: if a name is removed from the always-blocked baseline, it stops
    being a member of ``dangerous_sql_functions(None)`` and this fails.
    """
    blocked = dangerous_sql_functions(None)
    missing = sorted(_QUERY_TEXT_AND_EXPORT_FUNCTIONS - blocked)
    assert not missing, f"not blocked: {missing}"
    # The same names must be active on a concrete PostgreSQL profile, the route
    # the direct-JDBC executor validates under.
    assert _QUERY_TEXT_AND_EXPORT_FUNCTIONS.issubset(dangerous_sql_functions("postgres"))


class _Anonymous:
    """Duck type of sqlglot's ``Anonymous`` node (``type(node).__name__`` matches)."""

    def __init__(self, name: str) -> None:
        self.name = name


_Anonymous.__name__ = "Anonymous"


class _TypedFunc:
    """Duck type of a typed sqlglot ``Func`` whose registered SQL spelling is its name.

    ``sql_names`` is a classmethod and ``sql_name`` an instance method, exactly
    as sqlglot exposes them and as :func:`blocked_function_name` reads them.
    """

    _spellings: tuple[str, ...] = ()

    @classmethod
    def sql_names(cls) -> list[str]:
        return list(cls._spellings)

    def sql_name(self) -> str:
        return self._spellings[0]


class _Upper(_TypedFunc):
    _spellings = ("UPPER", "UCASE")


class _RaisingFunc:
    """A typed node whose name lookup raises something other than NotImplementedError."""

    @classmethod
    def sql_names(cls) -> list[str]:
        raise RuntimeError("sqlglot classmethod signature changed")

    def sql_name(self) -> str:
        raise RuntimeError("sqlglot classmethod signature changed")


class _BaseFuncLike:
    """Stand-in for sqlglot's abstract ``Func``, whose ``sql_names`` raises NotImplementedError."""

    @classmethod
    def sql_names(cls) -> list[str]:
        raise NotImplementedError

    def sql_name(self) -> str:
        raise NotImplementedError


@pytest.mark.unit
def test_blocked_function_name_matches_anonymous_by_bare_lowercase_name() -> None:
    # Letter case and a schema qualifier do not change the bare name sqlglot
    # leaves on an Anonymous node.
    assert blocked_function_name(_Anonymous("QUERY_TO_XML"), frozenset({"query_to_xml"})) == "query_to_xml"
    assert blocked_function_name(_Anonymous("query_to_xml"), frozenset({"query_to_xml"})) == "query_to_xml"


@pytest.mark.unit
def test_blocked_function_name_matches_typed_func_by_registered_spelling() -> None:
    # A typed node is identified by its own SQL name, not by its first argument.
    assert blocked_function_name(_Upper(), frozenset({"upper"})) == "upper"
    assert blocked_function_name(_Upper(), frozenset({"ucase"})) == "ucase"


@pytest.mark.unit
def test_blocked_function_name_is_none_when_nothing_matches() -> None:
    assert blocked_function_name(_Anonymous("coalesce"), frozenset({"query_to_xml"})) is None
    assert blocked_function_name(_Upper(), frozenset({"query_to_xml"})) is None


@pytest.mark.unit
def test_blocked_function_name_fails_closed_on_unexpected_lookup_error() -> None:
    # A blanket suppress here would return an empty name set and let the call
    # through; an unexpected error must instead propagate so the caller refuses.
    with pytest.raises(RuntimeError):
        blocked_function_name(_RaisingFunc(), frozenset({"query_to_xml"}))


@pytest.mark.unit
def test_blocked_function_name_tolerates_base_func_without_registered_name() -> None:
    # The abstract base raises NotImplementedError; it carries no name to match,
    # so it is simply not blocked (and does not error).
    assert blocked_function_name(_BaseFuncLike(), frozenset({"query_to_xml"})) is None
