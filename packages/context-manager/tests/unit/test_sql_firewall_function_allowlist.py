# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the SQL firewall's function allowlist enforcement."""

from __future__ import annotations

import pytest
import sqlglot
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clear_policy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # The enforce-mode refusal tests rely on the default policy; a stray
    # ``SQL_FUNCTION_POLICY=log`` in a developer shell or CI job must not silently
    # turn enforcement off and make every refusal test fail for an unrelated reason.
    monkeypatch.delenv("SQL_FUNCTION_POLICY", raising=False)


_DIALECTS = ["trino", "postgres"]

# ``x`` / ``amount`` are columns of ``t`` (not relation references), so these are
# ordinary function calls, not PostgreSQL functional-notation whole-row reads.
_UNKNOWN_CALLS = [
    "SELECT foo_bar(x) FROM t",
    "SELECT myschema.foo_bar(x) FROM t",
]

# A grant with a table allowlist, and one with a column denylist: the allowlist
# refusal happens in the shared safety parse, before either profile check, so an
# unknown function is refused under both.
_TABLE_ALLOWLIST = {"tableAllowlist": ["t"]}
_COLUMN_DENYLIST = {"columnDenylist": {"t": ["secret"]}}

_POSTGRES_DANGEROUS_CALLS = [
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT pg_sleep(1)",
    "SELECT lo_import('/tmp/x')",
    "SELECT dblink('a', 'b')",
    "SELECT query_to_xml('SELECT 1', true, true, '')",
]


def _fw() -> SQLFirewall:
    # Pass NullCedarAuthorizer explicitly (rather than setting SCL_DISABLE_CEDAR)
    # so these structural tests stay independent of the policy layer WITHOUT
    # mutating process env — a leaked SCL_DISABLE_CEDAR would make every later
    # SQLFirewall() built without an authorizer allow-all, a run-order dependency.
    return SQLFirewall(NullCedarAuthorizer())


@pytest.mark.parametrize("dialect", _DIALECTS)
@pytest.mark.parametrize("policy", ["enforce", "log"])
def test_expression_field_requires_unambiguous_function_resolution(dialect, policy, monkeypatch):
    monkeypatch.setenv("SQL_FUNCTION_POLICY", policy)
    firewall = _fw()
    sql = "SELECT (ROW(t.amount, 2)).f1 FROM t"
    with pytest.raises(UnsafeSQLError, match="Ambiguous SQL function"):
        firewall.validate(sql, dialect=dialect)
    for profile in (_TABLE_ALLOWLIST, _COLUMN_DENYLIST):
        with pytest.raises(UnsafeSQLError, match="Ambiguous SQL function"):
            firewall.evaluate(sql, profile=profile, dialect=dialect)

    firewall.validate("SELECT SUM(t.amount) FROM t", dialect=dialect)


@pytest.mark.parametrize("aggregate_type", [sqlglot.exp.AnonymousAggFunc, sqlglot.exp.CombinedAggFunc])
@pytest.mark.parametrize("policy", ["enforce", "log"])
def test_generic_aggregate_nodes_require_unambiguous_function_resolution(aggregate_type, policy, monkeypatch):
    monkeypatch.setenv("SQL_FUNCTION_POLICY", policy)
    sql = "SELECT SUM(t.amount) FROM t"
    statement = sqlglot.parse_one(sql, read="postgres")
    statement.set("expressions", [aggregate_type(this="sum", expressions=[sqlglot.exp.column("amount", table="t")])])
    monkeypatch.setattr(sqlglot, "parse", lambda *args, **kwargs: [statement.copy()])

    firewall = _fw()
    with pytest.raises(UnsafeSQLError, match="Ambiguous SQL function"):
        firewall.validate(sql, dialect="postgres")
    for profile in (_TABLE_ALLOWLIST, _COLUMN_DENYLIST):
        with pytest.raises(UnsafeSQLError, match="Ambiguous SQL function"):
            firewall.evaluate(sql, profile=profile, dialect="postgres")


@pytest.mark.parametrize("lookup", ["t.items[t.position]", "ELEMENT_AT(t.items, t.position)"])
def test_trino_lookup_field_respects_the_source_and_index_column_grants(lookup):
    firewall = _fw()
    sql = f"SELECT {lookup}.quantity FROM t"
    firewall.validate(sql, dialect="trino")
    assert not firewall.evaluate(sql, profile=_TABLE_ALLOWLIST, dialect="trino").denied
    for column in ("items", "position"):
        assert firewall.evaluate(sql, profile={"columnDenylist": {"t": [column]}}, dialect="trino").denied


def test_trino_lookup_checks_nested_functions():
    sql = "SELECT ELEMENT_AT(t.items, fixture_index(t.position)).quantity FROM t"
    with pytest.raises(UnsafeSQLError, match="Function not allowed: fixture_index"):
        _fw().validate(sql, dialect="trino")


@pytest.mark.parametrize("policy", ["enforce", "log"])
def test_trino_rejects_an_inline_function_declaration_node(policy, monkeypatch):
    from coa_serve.tier2 import sql_firewall

    monkeypatch.setenv("SQL_FUNCTION_POLICY", policy)
    sql = "SELECT t.amount FROM t"
    statement = sqlglot.parse_one(sql, read="trino")
    declaration = sqlglot.exp.FunctionSpecification(this=sqlglot.exp.to_identifier("fixture_function"))
    statement.set("with_", sqlglot.exp.With(expressions=[declaration]))
    monkeypatch.setattr(sql_firewall, "parse_sql_for_validation", lambda *args: [statement.copy()])

    firewall = _fw()
    with pytest.raises(UnsafeSQLError, match="Unsafe operation 'FunctionSpecification'"):
        firewall.validate(sql, dialect="trino")
    with pytest.raises(UnsafeSQLError, match="Unsafe operation 'FunctionSpecification'"):
        firewall.evaluate(sql, profile=_TABLE_ALLOWLIST, dialect="trino")


class TestValidateRefusesUnlistedFunctions:
    @pytest.mark.parametrize("dialect", _DIALECTS)
    @pytest.mark.parametrize("sql", _UNKNOWN_CALLS)
    def test_validate_refuses_unknown_and_schema_qualified(self, dialect: str, sql: str) -> None:
        with pytest.raises(UnsafeSQLError, match="Function not allowed: foo_bar"):
            _fw().validate(sql, dialect=dialect)

    @pytest.mark.parametrize("dialect", _DIALECTS)
    @pytest.mark.parametrize("sql", _UNKNOWN_CALLS)
    def test_evaluate_refuses_under_table_allowlist(self, dialect: str, sql: str) -> None:
        with pytest.raises(UnsafeSQLError, match="Function not allowed: foo_bar"):
            _fw().evaluate(sql, profile=_TABLE_ALLOWLIST, dialect=dialect)

    @pytest.mark.parametrize("dialect", _DIALECTS)
    @pytest.mark.parametrize("sql", _UNKNOWN_CALLS)
    def test_evaluate_refuses_under_column_denylist(self, dialect: str, sql: str) -> None:
        with pytest.raises(UnsafeSQLError, match="Function not allowed: foo_bar"):
            _fw().evaluate(sql, profile=_COLUMN_DENYLIST, dialect=dialect)


class TestAllowlistKeepsExistingControls:
    @pytest.mark.parametrize("sql", _POSTGRES_DANGEROUS_CALLS)
    def test_dangerous_functions_still_refused(self, sql: str) -> None:
        with pytest.raises(UnsafeSQLError, match="Function not allowed"):
            _fw().validate(sql, dialect="postgres")

    @pytest.mark.parametrize("dialect", _DIALECTS)
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT COUNT(*), SUM(amount), AVG(amount) FROM t",
            "SELECT lower(name), substr(name, 1, 3), coalesce(name, 'x') FROM t",
            "SELECT ROW_NUMBER() OVER (ORDER BY id), RANK() OVER (ORDER BY id) FROM t",
            "SELECT CAST(id AS VARCHAR), round(amount, 2), date_trunc('day', ts) FROM t",
        ],
    )
    def test_common_functions_still_pass(self, dialect: str, sql: str) -> None:
        _fw().validate(sql, dialect=dialect)
        assert not _fw().evaluate(sql, profile=_TABLE_ALLOWLIST, dialect=dialect).denied

    def test_allowlisted_serializer_whole_row_still_column_governed(self) -> None:
        # ``to_json(c)`` is an allowlisted serializer: it passes the function
        # allowlist and is then governed by the whole-row column-authorization
        # rules, which deny it when the row carries a restricted column. The
        # allowlist does not pre-empt that for a listed serializer.
        for dialect in _DIALECTS:
            result = _fw().evaluate(
                "SELECT to_json(c) FROM customers c",
                profile={"columnDenylist": {"customers": ["ssn"]}},
                dialect=dialect,
            )
            assert result.denied
            assert "restricted columns" in (result.reason or "")

    def test_functional_notation_unlisted_name_is_refused(self) -> None:
        # ``ssn(c)`` reads column ``ssn`` in PostgreSQL functional notation, but
        # ``ssn`` is not an allowlisted function and the firewall cannot tell this
        # read from an ordinary call to an unlisted function against an aliased
        # table (``evil_udf(amount) FROM orders AS amount``), so it refuses the
        # call outright in every dialect rather than exempting it.
        for dialect in _DIALECTS:
            with pytest.raises(UnsafeSQLError, match="Function not allowed: ssn"):
                _fw().validate("SELECT ssn(c) FROM customers c", dialect=dialect)

    def test_tsql_legacy_nolock_hint_still_passes(self) -> None:
        # The legacy ``FROM orders (NOLOCK)`` hint parses as an Anonymous relation
        # source; it is governed by the table-source rules, not the allowlist.
        _fw().validate("SELECT * FROM orders (NOLOCK)", dialect="tsql")


class TestAllowlistBypassesAreClosed:
    # The whole-row/functional-notation exemption previously skipped the allowlist
    # for any one-argument call whose argument bound to a relation, which let an
    # unlisted UDF run by aliasing the table. The allowlist now applies to these.
    @pytest.mark.parametrize("dialect", _DIALECTS)
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT not_listed(amount) FROM orders AS amount",
            "SELECT not_listed(x) FROM (SELECT 1) x",
        ],
    )
    def test_aliased_table_whole_row_does_not_bypass_allowlist(self, dialect: str, sql: str) -> None:
        with pytest.raises(UnsafeSQLError, match="Function not allowed: not_listed"):
            _fw().validate(sql, dialect=dialect)

    @pytest.mark.parametrize("dialect", _DIALECTS)
    def test_schema_qualified_listed_name_is_refused(self, dialect: str) -> None:
        # ``evil.upper(c)`` borrows the listed bare name ``upper`` but the
        # qualifier resolves it to a function in the caller-chosen schema, so it
        # is refused even though ``upper`` is on the allowlist.
        with pytest.raises(UnsafeSQLError, match="Function not allowed: upper"):
            _fw().validate("SELECT evil.upper(c) FROM t", dialect=dialect)

    def test_quoted_case_sensitive_identifier_is_refused(self) -> None:
        # ``"Age"(c)`` is a case-sensitive identifier naming a user-defined
        # function distinct from the lower-case built-in ``age``; matched by its
        # exact text, it is not on the (lower-case) allowlist.
        for dialect in _DIALECTS:
            with pytest.raises(UnsafeSQLError, match="Function not allowed: Age"):
                _fw().validate('SELECT "Age"(c) FROM t', dialect=dialect)


class TestLogOnlyPolicyMode:
    def test_log_mode_lets_unlisted_function_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SQL_FUNCTION_POLICY", "log")
        # No refusal in log-only mode (operators' trial before enforcing), but the
        # call that WOULD be refused is logged so operators can collect it.
        with capture_logs() as logs:
            _fw().validate("SELECT foo_bar(x) FROM t", dialect="trino")
        events = [e for e in logs if e.get("event") == "sql_firewall_function_not_in_allowlist"]
        assert len(events) == 1, logs
        assert events[0]["function"] == "foo_bar"
        assert events[0]["policy"] == "log"

    def test_log_mode_still_refuses_dangerous_functions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SQL_FUNCTION_POLICY", "log")
        # The denylist is a separate control, enforced in either mode.
        with pytest.raises(UnsafeSQLError, match="Function not allowed"):
            _fw().validate("SELECT pg_read_file('/etc/passwd')", dialect="postgres")


class TestFunctionControlExitCriterion:
    """the review's function-control criterion, as one citable artifact.

    "``SQLFirewall.validate`` (dialects ``trino`` and ``postgres``) raises
    ``UnsafeSQLError`` and ``check_select_shape`` returns an error for a statement
    that calls any function outside the allowlist, including each PostgreSQL
    built-in of the class in step 3."

    Step 3's class is the functions that run a query, or read a relation, schema or
    database, named in a text argument: the whole XML-mapping family and the
    text-search function that takes an SQL query as text. Both halves of the
    criterion are asserted here together, because the finding's point was that one
    policy must hold on the serve gate AND on the metric write path.
    """

    # Every variant PostgreSQL documents in the XML-mapping family, plus the
    # text-search function that executes its text argument as SQL.
    STEP_3_CLASS = [
        "query_to_xml",
        "query_to_xmlschema",
        "query_to_xml_and_xmlschema",
        "table_to_xml",
        "table_to_xmlschema",
        "table_to_xml_and_xmlschema",
        "schema_to_xml",
        "schema_to_xmlschema",
        "schema_to_xml_and_xmlschema",
        "database_to_xml",
        "database_to_xmlschema",
        "database_to_xml_and_xmlschema",
        "cursor_to_xml",
        "cursor_to_xmlschema",
        "ts_stat",
    ]
    # Not of the class, but outside the allowlist: the criterion says "any function
    # outside the allowlist", so an unknown name must be refused by name alone.
    OUTSIDE_THE_ALLOWLIST = ["my_udf", "dblink", "pg_read_file", "lo_import", "pg_ls_dir", "unknown_vendor_fn"]

    @pytest.mark.parametrize("name", STEP_3_CLASS + OUTSIDE_THE_ALLOWLIST)
    @pytest.mark.parametrize("dialect", ["trino", "postgres"])
    def test_validate_refuses_in_both_named_dialects(self, name: str, dialect: str) -> None:
        from coa_serve.tier2.sql_firewall import UnsafeSQLError

        with pytest.raises(UnsafeSQLError):
            _fw().validate(f"SELECT {name}('x') AS v FROM customers", dialect=dialect)

    @pytest.mark.parametrize("name", STEP_3_CLASS + OUTSIDE_THE_ALLOWLIST)
    def test_the_metric_write_check_also_returns_an_error(self, name: str) -> None:
        from coa_metrics.validator import check_select_shape

        assert check_select_shape(f"SELECT {name}('x') AS v FROM customers"), (
            f"the metric write check accepted {name}, so a stored metric could carry it"
        )

    def test_the_controls_still_pass(self) -> None:
        """An ordinary read must not be caught by the allowlist."""
        from coa_metrics.validator import check_select_shape

        for sql in (
            "SELECT c.name, COUNT(*) AS n FROM customers c GROUP BY c.name",
            "SELECT LOWER(name), SUM(amount) FROM orders GROUP BY 1",
            "SELECT CAST(created AS DATE) FROM orders",
        ):
            for dialect in ("trino", "postgres"):
                _fw().validate(sql, dialect=dialect)
            assert not check_select_shape(sql), f"the metric write check refused ordinary SQL: {sql}"
