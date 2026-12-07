# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the shared SQL function allowlist policy."""

from __future__ import annotations

import coa_common.sql_safety as sql_safety
import pytest
import sqlglot
from coa_common.sql_safety import (
    allowed_sql_functions,
    dangerous_sql_functions,
    function_allowlist_enforced,
    function_not_in_allowlist,
    is_relation_source_node,
)
from sqlglot import exp
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

_DIALECTS = ["trino", "postgres", "redshift", "mysql", "snowflake", "tsql", "external_dialect"]

# PostgreSQL built-ins of the finding's class (SQL-text execution, file/large-object
# reads, remote connections, server/session admin): must never be in the allowlist.
_POSTGRES_DANGEROUS = [
    "pg_read_file",
    "pg_read_binary_file",
    "pg_ls_dir",
    "pg_sleep",
    "pg_stat_statements",
    "pg_stat_get_activity",
    "lo_import",
    "lo_export",
    "lo_get",
    "lo_put",
    "lo_create",
    "lowrite",
    "loread",
    "dblink",
    "dblink_exec",
    "dblink_send_query",
    "query_to_xml",
    "table_to_xml",
    "database_to_xml",
    "copy",
    "nextval",
    "setval",
    "pg_notify",
    "pg_advisory_lock",
    "pg_logical_emit_message",
    "set_config",
]


@pytest.mark.parametrize("dialect", _DIALECTS)
def test_allowlist_and_denylist_are_disjoint(dialect: str) -> None:
    # A name can never be both permitted and forbidden: the allowlist is built by
    # subtracting the full denylist union, so the two sets never overlap.
    assert allowed_sql_functions(dialect) & dangerous_sql_functions(dialect) == frozenset()


@pytest.mark.parametrize("name", _POSTGRES_DANGEROUS)
def test_postgres_dangerous_builtins_are_not_in_the_allowlist(name: str) -> None:
    assert name in dangerous_sql_functions("postgres")
    assert name not in allowed_sql_functions("postgres")
    # Also absent from the unknown-dialect (union) allowlist.
    assert name not in allowed_sql_functions("external_dialect")


@pytest.mark.parametrize("dialect", ["trino", "postgres", "redshift", "mysql", "snowflake", "tsql"])
def test_common_functions_are_allowlisted(dialect: str) -> None:
    allowed = allowed_sql_functions(dialect)
    # A representative slice of the families the finding requires: aggregate,
    # window, string, math, date/time, conditional, cast.
    assert {
        "count",
        "sum",
        "avg",
        "row_number",
        "rank",
        "lower",
        "substr",
        "coalesce",
        "cast",
        "round",
        "date_trunc",
        "extract",
    } <= allowed


def test_unknown_dialect_allows_the_union_but_still_excludes_dangerous() -> None:
    unknown = allowed_sql_functions("external_dialect")
    # A function legitimate in some dialect is still permitted on an unknown one…
    assert {"to_json", "curdate", "with_timezone", "julianday"} <= unknown
    # …but a dangerous name from any family is not.
    assert {"pg_read_file", "xp_cmdshell", "load_file", "system$wait"} & unknown == frozenset()


def _anon(sql: str, dialect: str = "trino") -> exp.Expression:
    parsed = sqlglot.parse_one(sql, read=dialect)
    return next(parsed.find_all(exp.Anonymous))


def test_function_not_in_allowlist_flags_unknown_anonymous_names() -> None:
    allowed = allowed_sql_functions("trino")
    assert function_not_in_allowlist(_anon("SELECT foo_bar(x) FROM t"), allowed) == "foo_bar"
    # A schema-qualified call keeps the bare name on the Anonymous node.
    assert function_not_in_allowlist(_anon("SELECT s.foo_bar(x) FROM t"), allowed) == "foo_bar"
    # A listed name is permitted.
    assert (
        function_not_in_allowlist(_anon("SELECT to_json(x) FROM t", "postgres"), allowed_sql_functions("postgres"))
        is None
    )


def test_typed_function_nodes_are_permitted_by_node_type() -> None:
    # COUNT/LOWER/CAST parse as typed Func nodes; the allowlist check never
    # refuses a typed node (identified by node type, not by name).
    parsed = sqlglot.parse_one("SELECT count(*), lower(name), cast(id AS varchar) FROM t", read="trino")
    allowed = allowed_sql_functions("trino")
    for func in parsed.find_all(exp.Func):
        if type(func).__name__ == "Anonymous":
            continue
        assert function_not_in_allowlist(func, allowed) is None


@pytest.mark.parametrize("node_type", [exp.AnonymousAggFunc, exp.CombinedAggFunc])
def test_generic_aggregate_without_a_fixed_function_identity_is_refused(node_type) -> None:
    statement = exp.select(node_type(this="count", expressions=[exp.Star()]))
    error = sql_safety.executable_select_shape_error(statement)
    assert error is not None and "Ambiguous SQL function" in error


def test_relation_source_node_detects_tsql_legacy_hint() -> None:
    # Exercise the relation-call shape emitted by older SQLGlot releases.
    # Current releases parse the same SQL as a table hint.
    relation = exp.Table(this=exp.Anonymous(this="orders", expressions=[exp.Var(this="NOLOCK")]))
    assert is_relation_source_node(relation.this) is True
    # A scalar call is not a relation source.
    assert is_relation_source_node(_anon("SELECT foo_bar(x) FROM t")) is False


def test_policy_mode_defaults_to_enforce_and_honours_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SQL_FUNCTION_POLICY", raising=False)
    assert function_allowlist_enforced() is True
    monkeypatch.setenv("SQL_FUNCTION_POLICY", "log")
    assert function_allowlist_enforced() is False
    monkeypatch.setenv("SQL_FUNCTION_POLICY", "LOG")
    assert function_allowlist_enforced() is False
    monkeypatch.setenv("SQL_FUNCTION_POLICY", "enforce")
    assert function_allowlist_enforced() is True
    # Any unrecognised value fails safe to enforce.
    monkeypatch.setenv("SQL_FUNCTION_POLICY", "something-else")
    assert function_allowlist_enforced() is True


_DIALECT_SET_NAMES = [
    "_TRINO_ALLOWED_FUNCTIONS",
    "_POSTGRES_ALLOWED_FUNCTIONS",
    "_REDSHIFT_ALLOWED_FUNCTIONS",
    "_MYSQL_ALLOWED_FUNCTIONS",
    "_SNOWFLAKE_ALLOWED_FUNCTIONS",
    "_TSQL_ALLOWED_FUNCTIONS",
]


@pytest.mark.parametrize("set_name", _DIALECT_SET_NAMES)
def test_dialect_sets_do_not_overlap_the_ansi_base(set_name: str) -> None:
    # Each per-dialect set holds only the names NOT already in the ANSI base it
    # is unioned with, so a name is written once; a duplicate added later fails
    # here, and a future ANSI removal cannot silently survive via a repeat.
    dialect_set = getattr(sql_safety, set_name)
    assert dialect_set & sql_safety._ANSI_ALLOWED_FUNCTIONS == frozenset()


def test_schema_qualified_call_is_refused_even_when_bare_name_is_listed() -> None:
    # ``evil.age(x)`` / ``evil.upper(x)`` borrow a listed bare name, but the
    # qualifier resolves the call to a function in the caller-chosen schema, not
    # the built-in — so the allowlist refuses it, naming the bare function.
    pg = allowed_sql_functions("postgres")
    tr = allowed_sql_functions("trino")
    assert function_not_in_allowlist(_anon("SELECT evil.age(x) FROM t", "postgres"), pg) == "age"
    assert function_not_in_allowlist(_anon("SELECT evil.upper(x) FROM t", "trino"), tr) == "upper"


def test_quoted_case_sensitive_identifier_is_refused() -> None:
    allowed = allowed_sql_functions("postgres")
    # A quoted identifier is case-sensitive on the engines this service targets,
    # so ``"Age"(x)`` names a user-defined function distinct from the built-in
    # ``age``; it is matched by exact text and refused.
    assert function_not_in_allowlist(_anon('SELECT "Age"(x) FROM t', "postgres"), allowed) == "Age"
    # An exactly-lower-case quoted name is the same identifier as the built-in.
    assert function_not_in_allowlist(_anon('SELECT "age"(x) FROM t', "postgres"), allowed) is None


_ALIAS_TO_TARGET = [
    ("postgresql", "postgres"),
    ("ansi_sql", "postgres"),
    ("mssql", "tsql"),
    ("sqlserver", "tsql"),
    ("mariadb", "mysql"),
    ("athena", "trino"),
    ("presto", "trino"),
]


@pytest.mark.parametrize(("alias", "target"), _ALIAS_TO_TARGET)
def test_dialect_alias_resolves_to_its_profile(alias: str, target: str) -> None:
    # athena/presto resolve to the Trino allowlist (not the broad union); the
    # documented aliases resolve to their family's profile.
    assert allowed_sql_functions(alias) == allowed_sql_functions(target)


def test_unspecified_dialect_uses_the_documented_union_fallback() -> None:
    union = sql_safety._ALL_ALLOWED_FUNCTIONS - sql_safety._ALL_KNOWN_BLOCKED_FUNCTIONS
    # None / '' (the generic / externally preserved OSI case) and any unknown
    # dialect get the union of every known allowlist, minus the full denylist.
    assert allowed_sql_functions(None) == union
    assert allowed_sql_functions("") == union
    assert allowed_sql_functions("external_dialect") == union
    # athena is NOT the union: it is pinned to the (narrower) Trino allowlist.
    assert allowed_sql_functions("athena") != union
    assert allowed_sql_functions("athena") == allowed_sql_functions("trino")


def test_unrecognised_policy_value_fails_safe_to_enforce_and_warns_once(monkeypatch: pytest.MonkeyPatch) -> None:
    sql_safety._SEEN_UNRECOGNISED_POLICY.clear()
    monkeypatch.setenv("SQL_FUNCTION_POLICY", "log-only")
    with capture_logs() as logs:
        assert function_allowlist_enforced() is True
        assert function_allowlist_enforced() is True  # read on every call…
    events = [e for e in logs if e.get("event") == "sql_function_policy_unrecognised"]
    assert len(events) == 1  # …but warned only once for the distinct value
    assert events[0]["value"] == "log-only"
    assert events[0]["effective"] == "enforce"
    # Recognised values (and unset) never warn.
    sql_safety._SEEN_UNRECOGNISED_POLICY.clear()
    for value in ("enforce", "log", "LOG"):
        monkeypatch.setenv("SQL_FUNCTION_POLICY", value)
        with capture_logs() as quiet:
            function_allowlist_enforced()
        assert not [e for e in quiet if e.get("event") == "sql_function_policy_unrecognised"]
    monkeypatch.delenv("SQL_FUNCTION_POLICY", raising=False)
    with capture_logs() as quiet:
        assert function_allowlist_enforced() is True
    assert not [e for e in quiet if e.get("event") == "sql_function_policy_unrecognised"]
