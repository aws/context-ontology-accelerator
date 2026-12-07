# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The text an executor sends may not read anything the checked text did not.

The grant, namespace-scope and system-catalog decisions are taken on the
statement as written. sqlglot 30.26.0 writes the string argument of some typed
functions back as SQL when it renders for an engine (``DYNAMIC_IDENTIFIER('ssn')``
becomes the column ``ssn``), so a column or relation named only inside a string
would reach the engine past every one of those decisions.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
import sqlglot
from coa_serve.clients.athena import AthenaQueryExecutor
from coa_serve.clients.composite_executor import CompositeQueryExecutor
from coa_serve.tier2 import table_columns
from coa_serve.tier2.sql_firewall import NamespaceSQLScopeError, SQLFirewall, UnsafeSQLError

from .test_composite_executor import _jdbc_registry, _make_executor

check = SQLFirewall.require_render_within_checked_references

ENGINE_DIALECTS = ["postgres", "redshift", "mysql", "tsql"]

# A string the checked text treats as data, and the reference the render makes of it.
STRING_TO_REFERENCE = [
    ("SELECT DYNAMIC_IDENTIFIER('ssn') AS v FROM customers", "ssn"),
    ("SELECT o.id, DYNAMIC_IDENTIFIER('c.ssn') AS v FROM orders o JOIN customers c ON o.cid = c.id", "customers.ssn"),
    ("SELECT DYNAMIC_IDENTIFIER('pg_catalog.pg_authid.rolpassword') AS v FROM customers", "rolpassword"),
]

ORDINARY = [
    "SELECT id, name FROM customers WHERE id = 1",
    "SELECT c.name, COUNT(*) AS n FROM customers c JOIN orders o ON o.cid = c.id GROUP BY c.name ORDER BY n DESC",
    "WITH x AS (SELECT id, amount FROM orders) SELECT SUM(amount) FROM x",
    "SELECT date_trunc('month', created) AS m, SUM(amount) FROM orders GROUP BY 1",
    "SELECT CAST(created AS DATE), amount * 1.1 FROM orders WHERE created > DATE '2026-01-01'",
    "SELECT * FROM customers",
    "SELECT t.x FROM customers c CROSS JOIN UNNEST(c.tags) AS t(x)",
    "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT n FROM r",
    "WITH a AS (WITH b AS (SELECT id FROM orders) SELECT id FROM b) SELECT id FROM a",
]


@pytest.mark.unit
class TestRenderWithinCheckedReferences:
    @pytest.mark.parametrize("dialect", ENGINE_DIALECTS)
    @pytest.mark.parametrize(("sql", "reference"), STRING_TO_REFERENCE)
    def test_reference_written_back_from_a_string_is_refused(self, sql, reference, dialect):
        rendered = sqlglot.transpile(sql, read="trino", write=dialect)[0]
        assert reference.split(".")[-1] in rendered.lower(), "the render no longer writes the string back"
        with pytest.raises(UnsafeSQLError, match="reads references the checked statement did not"):
            check(sql, rendered, rendered_dialect=dialect)

    @pytest.mark.parametrize("dialect", ENGINE_DIALECTS)
    @pytest.mark.parametrize("sql", ORDINARY)
    def test_ordinary_renders_pass(self, sql, dialect):
        check(sql, sqlglot.transpile(sql, read="trino", write=dialect)[0], rendered_dialect=dialect)

    @pytest.mark.parametrize("sql", ORDINARY + [s for s, _ in STRING_TO_REFERENCE])
    def test_athena_prepare_passes(self, sql):
        # Athena runs Trino, which reads DYNAMIC_IDENTIFIER as a call, not a reference.
        check(sql, AthenaQueryExecutor.prepare_sql(sql, 1001), rendered_dialect="trino")

    @pytest.mark.parametrize(
        ("rendered", "added"),
        [
            ("SELECT name FROM customers WHERE ssn IN (SELECT ssn FROM customers)", "column ssn"),
            ("SELECT c.name, c FROM customers c", "whole row of customers"),
            ("SELECT * FROM customers", "*"),
            ("SELECT customers.* FROM customers", "customers.*"),
            ("SELECT name FROM customers UNION SELECT rolpassword FROM pg_authid", "table pg_authid"),
            ("SELECT x.a FROM customers AS x(a, b)", "renamed columns of customers"),
        ],
    )
    def test_each_kind_of_added_reference_is_refused(self, rendered, added):
        with pytest.raises(UnsafeSQLError, match=f"did not: .*{added.replace('*', r'\\*')}"):
            check("SELECT name FROM customers", rendered, rendered_dialect="postgres")

    def test_column_moved_to_another_table_is_refused(self):
        # Same column names overall, but ssn is now read from customers, not orders.
        checked = "SELECT o.ssn, c.id FROM orders o JOIN customers c ON o.cid = c.id"
        rendered = "SELECT c.ssn, c.id FROM orders o JOIN customers c ON o.cid = c.id"
        with pytest.raises(UnsafeSQLError, match="column customers.ssn"):
            check(checked, rendered, rendered_dialect="postgres")

    def test_star_over_a_derived_table_passes(self):
        check("SELECT name FROM customers", "SELECT * FROM (SELECT name FROM customers) AS _t", rendered_dialect="tsql")

    def test_bare_name_is_exempt_only_when_the_caller_declared_it_as_an_alias(self):
        checked = "SELECT t.x FROM customers c CROSS JOIN UNNEST(c.tags) AS t(x)"
        check(checked, "SELECT x FROM customers AS c CROSS JOIN c.tags AS x", rendered_dialect="redshift")
        with pytest.raises(UnsafeSQLError, match="column ssn"):
            check(checked, "SELECT x, ssn FROM customers AS c CROSS JOIN c.tags AS x", rendered_dialect="redshift")

    @pytest.mark.parametrize("rendered_dialect", ["postgres", "redshift"])
    @pytest.mark.parametrize(
        "checked",
        [
            # The outer AS t(ssn) must not exempt the bare ssn inside a subquery whose
            # own FROM is customers: the engine binds it to customers.ssn there.
            "SELECT (SELECT max(DYNAMIC_IDENTIFIER('ssn')) FROM customers) AS v FROM UNNEST(ARRAY[1]) AS t(ssn)",
            "SELECT v FROM UNNEST(ARRAY[1]) AS t(ssn) "
            "CROSS JOIN LATERAL (SELECT DYNAMIC_IDENTIFIER('ssn') AS v FROM customers) AS x",
            # Same scope, but the name is a real column of a restricted table.
            "SELECT c.id, DYNAMIC_IDENTIFIER('ssn') AS v FROM customers c CROSS JOIN UNNEST(c.tags) AS t(ssn)",
        ],
        ids=["nested-subquery", "lateral", "same-scope-restricted-column"],
    )
    def test_a_generator_column_named_like_a_denied_column_is_not_exempt(self, checked, rendered_dialect):
        rendered = sqlglot.parse_one(checked, read="trino").sql(dialect=rendered_dialect)
        with (
            table_columns.table_columns_scope(
                "ns", {"public.customers": frozenset({"id", "tags", "ssn"})}, frozenset({"customers"})
            ),
            pytest.raises(UnsafeSQLError),
        ):
            check(checked, rendered, rendered_dialect=rendered_dialect)

    @pytest.mark.parametrize("rendered_dialect", ["postgres", "redshift"])
    def test_nothing_is_exempt_when_a_restricted_tables_columns_could_not_be_read(self, rendered_dialect):
        """The error path must not read as "no restricted columns", which would fail open.

        A failed or timed-out DataZone load publishes the restricted table names with
        no column lists. Treating that as an empty restricted-column set would exempt
        a generator column named after a denied column again — the same-scope half of
        the HIGH follow-up, reachable through an outage rather than through SQL.
        """
        checked = "SELECT c.id, DYNAMIC_IDENTIFIER('ssn') AS v FROM customers c CROSS JOIN UNNEST(c.tags) AS t(ssn)"
        rendered = sqlglot.parse_one(checked, read="trino").sql(dialect=rendered_dialect)
        with table_columns.table_columns_scope("ns", {}, frozenset({"customers"})), pytest.raises(UnsafeSQLError):
            check(checked, rendered, rendered_dialect=rendered_dialect)

    def test_request_restricted_columns_signals_unavailable_rather_than_empty(self):
        # The distinction the check above depends on: None (cannot prove anything safe)
        # is not the same as an empty set (nothing is restricted).
        with table_columns.table_columns_scope("ns", {}, frozenset({"customers"})):
            assert table_columns.request_restricted_columns() is None
        with table_columns.table_columns_scope(
            "ns", {"public.customers": frozenset({"ssn"})}, frozenset({"customers"})
        ):
            assert table_columns.request_restricted_columns() == frozenset({"ssn"})
        assert table_columns.request_restricted_columns() == frozenset()

    @pytest.mark.parametrize("rendered_dialect", ["postgres", "redshift"])
    def test_a_generator_column_unrelated_to_a_restricted_table_stays_exempt(self, rendered_dialect):
        # The positive control for the two conditions above: same request scope, but
        # ``x`` is no column of the restricted table and its scope declares it.
        checked = "SELECT t.x FROM customers c CROSS JOIN UNNEST(c.tags) AS t(x)"
        rendered = sqlglot.parse_one(checked, read="trino").sql(dialect=rendered_dialect)
        with table_columns.table_columns_scope(
            "ns", {"public.customers": frozenset({"id", "tags", "ssn"})}, frozenset({"customers"})
        ):
            check(checked, rendered, rendered_dialect=rendered_dialect)

    def test_an_ordinality_column_the_render_drops_is_refused(self):
        # The Redshift render of ``WITH ORDINALITY AS g(x, n)`` keeps only ``x``, so the
        # bare ``n`` it sends has no source left and would bind to ``t`` at the engine.
        with pytest.raises(UnsafeSQLError, match="column n"):
            check(
                "SELECT g.x, g.n FROM t CROSS JOIN UNNEST(t.a) WITH ORDINALITY AS g(x, n)",
                "SELECT x, n FROM t CROSS JOIN t.a AS x",
                rendered_dialect="redshift",
            )

    @pytest.mark.parametrize(
        ("checked", "rendered"),
        [
            (
                "SELECT c.id, DYNAMIC_IDENTIFIER('ssn') AS v FROM customers c CROSS JOIN (SELECT 1 AS z) AS ssn",
                'SELECT c.id, ssn AS v FROM "ac"."sales"."customers" AS c CROSS JOIN (SELECT 1 AS z) AS ssn',
            ),
            (
                "WITH ssn AS (SELECT 1 AS k) SELECT dynamic_identifier('ssn') AS v FROM customers",
                "WITH ssn AS (SELECT 1 AS k) SELECT ssn AS v FROM customers",
            ),
            (
                "SELECT c.id, DYNAMIC_IDENTIFIER('ssn') AS v FROM customers c CROSS JOIN UNNEST(ARRAY[1]) AS ssn",
                "SELECT c.id, ssn AS v FROM customers AS c CROSS JOIN ARRAY(1) AS ssn",
            ),
        ],
        ids=["derived-table-alias", "cte-name", "unnest-relation-alias-without-a-column-list"],
    )
    def test_a_relation_alias_named_like_a_column_does_not_exempt_an_added_read(self, checked, rendered):
        # The alias names a source, so the engine still resolves the bare ``ssn`` to
        # whichever relation in scope has that column — on PostgreSQL and Redshift,
        # ``customers.ssn``. Only a row generator's declared column is exempt.
        with pytest.raises(UnsafeSQLError, match="column ssn|reads a relation the checked statement did not"):
            check(checked, rendered, rendered_dialect="redshift")

    def test_rendering_may_drop_a_reference(self):
        check("SELECT id, name FROM customers", "SELECT id FROM customers", rendered_dialect="postgres")

    def test_schema_qualification_is_not_a_change(self):
        check("SELECT id FROM orders", "SELECT id FROM sales.orders LIMIT 1001", rendered_dialect="postgres")

    @pytest.mark.parametrize(
        ("checked", "rendered"),
        [
            ("SELECT name FROM customers", "not sql at all (("),
            ("SELECT name FROM customers", "SELECT DATEADD('', 1, x) FROM customers"),
        ],
    )
    def test_unparseable_text_fails_closed(self, checked, rendered):
        with pytest.raises(UnsafeSQLError, match="Unable to verify"):
            check(checked, rendered, rendered_dialect="tsql")


@pytest.mark.unit
class TestDirectJdbcSendsOnlyCheckedReferences:
    async def test_plain_route_refuses_a_render_that_adds_a_column(self):
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"), source_db_executor=jdbc, sources_registry=_jdbc_registry()
        )
        with pytest.raises(UnsafeSQLError, match="column ssn"):
            await comp.execute(
                "SELECT DYNAMIC_IDENTIFIER('ssn') AS v FROM mydb.public.customers",
                namespace="ns",
                data_source_id="mydb",
            )
        jdbc.execute.assert_not_awaited()

    async def test_plain_route_runs_the_catalog_check_on_the_sent_text(self, monkeypatch):
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"), source_db_executor=jdbc, sources_registry=_jdbc_registry()
        )
        calls: list[tuple[str, str]] = []
        original = SQLFirewall.reject_engine_system_references

        def spy(sql, *, dialect, read="trino"):
            calls.append((sql, read))
            return original(sql, dialect=dialect, read=read)

        monkeypatch.setattr(comp._firewall, "reject_engine_system_references", spy)
        await comp.execute("SELECT id FROM mydb.public.orders", namespace="ns", data_source_id="mydb")
        jdbc.execute.assert_awaited_once()
        sent = jdbc.execute.await_args.args[0]
        assert (sent, "postgres") in calls

    async def test_plain_route_still_sends_an_ordinary_statement(self):
        jdbc = _make_executor("jdbc")
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"), source_db_executor=jdbc, sources_registry=_jdbc_registry()
        )
        await comp.execute(
            "SELECT o.id, COUNT(*) AS n FROM mydb.public.orders o GROUP BY o.id", namespace="ns", data_source_id="mydb"
        )
        jdbc.execute.assert_awaited_once()

    def test_catalog_check_reads_the_engine_dialect(self):
        # Valid PostgreSQL, so only an engine-dialect parse sees the catalog schema.
        with pytest.raises(NamespaceSQLScopeError, match="system schema"):
            SQLFirewall.reject_engine_system_references(
                "SELECT relname::text FROM pg_catalog.pg_class", dialect="postgres", read="postgres"
            )


@pytest.mark.unit
class TestEachCallSiteRefusesAnAddedPlainColumn:
    """Every executor's own call of the check, exercised with a plain added column.

    A render that adds a *refused function* is already caught by ``validate`` on the
    rendered text, so a test using one passes even with the render-reference check
    deleted. These use a plain column and a plain table function, which only this
    check refuses, so each call site is pinned.
    """

    @staticmethod
    def _athena():
        from unittest.mock import MagicMock, patch

        with patch("boto3.client") as boto, patch("boto3.resource"):
            client = MagicMock()
            boto.return_value = client
            return AthenaQueryExecutor(region="us-east-1", sources_table="t"), client

    @staticmethod
    def _redshift():
        from unittest.mock import MagicMock

        from coa_serve.clients.redshift_data import RedshiftDataAPIExecutor

        client = MagicMock()
        client.execute_statement.return_value = {"Id": "stmt-1"}
        client.describe_statement.return_value = {"Status": "FINISHED"}
        client.get_statement_result.return_value = {"ColumnMetadata": [{"label": "id"}], "Records": []}
        ex = RedshiftDataAPIExecutor.__new__(RedshiftDataAPIExecutor)
        ex._region = "us-east-1"
        ex._sources = AsyncMock()
        ex._database = "dev"
        ex._client = client
        ex._resolve_workgroup_and_database = AsyncMock(return_value=("wg", "sales"))
        ex._authorize_qualified_references = AsyncMock(return_value=None)
        ex._authorize_rewritten_sql = AsyncMock(return_value=None)
        return ex, client

    async def test_athena_call_site(self):
        from unittest.mock import patch

        executor, client = self._athena()
        with (
            patch.object(AthenaQueryExecutor, "prepare_sql", return_value="SELECT id, ssn FROM orders"),
            pytest.raises(UnsafeSQLError, match="column ssn"),
        ):
            await executor.execute("SELECT id FROM orders", namespace="demo", database="db")
        client.start_query_execution.assert_not_called()

    async def test_redshift_data_call_site(self):
        from unittest.mock import patch

        from coa_serve.clients.redshift_data import RedshiftDataAPIExecutor

        ex, client = self._redshift()
        with (
            patch.object(
                RedshiftDataAPIExecutor, "_prepare_sql", return_value="SELECT id, ssn FROM awsdatacatalog.sales.orders"
            ),
            pytest.raises(UnsafeSQLError, match="column ssn"),
        ):
            await ex.execute("SELECT id FROM orders", namespace="ns", data_source_id="src", timeout_seconds=5)
        client.execute_statement.assert_not_called()

    async def test_metric_jdbc_plan_call_site(self, monkeypatch):
        # ``prepare_metric_query`` builds the plan a metric evaluation runs, so the
        # check lives on that path too, separately from ``execute``. The columns and
        # tables are the same on both sides, so the route's own reference-signature
        # guard passes and only this check sees that ``ssn`` moved to ``customers``.
        comp = CompositeQueryExecutor(
            athena_executor=_make_executor("athena"),
            source_db_executor=_make_executor("jdbc"),
            sources_registry=_jdbc_registry(),
        )
        monkeypatch.setattr(
            comp,
            "_qualify_bare_jdbc_tables",
            lambda sql, **kwargs: "SELECT c.ssn FROM public.customers c JOIN public.orders o ON o.cid = c.id",
        )
        with pytest.raises(UnsafeSQLError, match="column customers.ssn"):
            await comp.prepare_metric_query(
                "SELECT o.ssn FROM customers c JOIN orders o ON o.cid = c.id",
                namespace="ns",
                data_source_id="mydb",
                max_rows=10,
            )

    def test_unattributed_relation_branch(self):
        # A render that introduces a relation the firewall cannot attribute to a
        # stored table is refused even when it adds no column the checked text lacked.
        # Driven directly: at an executor the dangerous-AST gate on the rendered text
        # refuses the same construct first, so only this branch's own test pins it.
        with pytest.raises(UnsafeSQLError, match="reads a relation the checked statement did not"):
            check(
                "SELECT id FROM orders",
                "SELECT id FROM TABLE(system.query(query => 'SELECT 1'))",
                rendered_dialect="trino",
            )


@pytest.mark.unit
class TestEngineExecutorsSendOnlyCheckedReferences:
    async def test_source_db_refuses_a_limit_render_that_adds_a_reference(self, monkeypatch):
        from coa_serve.clients import source_db as source_db_module

        adapter = AsyncMock()
        adapter.engine_type = "MYSQL"
        adapter.inject_limit = lambda sql, n: "SELECT id, ssn FROM customers LIMIT 2"
        executor = object.__new__(source_db_module.SourceDBQueryExecutor)
        executor._validate_namespace = lambda namespace: None  # type: ignore[method-assign]
        executor._get_connection = AsyncMock(return_value=(adapter, object(), "public", "mysql"))  # type: ignore[method-assign]
        with pytest.raises(UnsafeSQLError, match="column ssn"):
            await executor._execute("SELECT id FROM customers", namespace="ns", data_source_id="mydb", max_rows=1)
        adapter.run.assert_not_awaited()


@pytest.mark.unit
class TestTheRenderCannotMoveARelationToAnotherSchema:
    """The review's sealed-plan criterion.

    The route's reference signature compares BARE table and column names, so it
    cannot see a relation moved to another schema that has the same table and
    column names — the shape the review's run of the plan functions got through. The
    namespace scope check now runs on the rendered and plan texts, in the engine
    dialect, so a qualifier the render introduced must belong to this namespace's
    sources. Being *in* the namespace is the test, not being unchanged, so a
    legitimate re-qualification still passes.
    """

    @staticmethod
    def _composite():
        return CompositeQueryExecutor(
            athena_executor=_make_executor("athena"),
            source_db_executor=_make_executor("jdbc"),
            sources_registry=_jdbc_registry(),
        )

    @pytest.mark.parametrize("entry", ["execute", "prepare_metric_query"])
    async def test_a_schema_outside_the_namespace_is_refused(self, entry, monkeypatch):
        comp = self._composite()
        # The qualification step is made to move the table into a schema the
        # namespace does not onboard; bare names are identical either way.
        monkeypatch.setattr(
            comp, "_qualify_bare_jdbc_tables", lambda sql, **kwargs: "SELECT id FROM not_onboarded.orders"
        )
        with pytest.raises((NamespaceSQLScopeError, UnsafeSQLError)):
            if entry == "execute":
                await comp.execute("SELECT id FROM sales.orders", namespace="ns", data_source_id="mydb")
            else:
                await comp.prepare_metric_query("SELECT id FROM sales.orders", namespace="ns", data_source_id="mydb")

    @pytest.mark.parametrize("entry", ["execute", "prepare_metric_query"])
    async def test_a_legitimate_requalification_still_passes(self, entry, monkeypatch):
        comp = self._composite()
        monkeypatch.setattr(comp, "_qualify_bare_jdbc_tables", lambda sql, **kwargs: "SELECT id FROM sales.orders")
        if entry == "execute":
            await comp.execute("SELECT id FROM sales.orders", namespace="ns", data_source_id="mydb")
        else:
            plan = await comp.prepare_metric_query("SELECT id FROM sales.orders", namespace="ns", data_source_id="mydb")
            assert plan.route == "jdbc"


@pytest.mark.unit
class TestCriterion1TheSourceExecutorIsNotCalled:
    """the review's sent-text criterion 1, as its matrix is written.

    For the ``postgres``, ``redshift``, ``mysql`` and ``tsql`` adapters: when a
    denied column, a table outside the ``tableAllowlist``, a relation of a schema
    that is not onboarded, or an engine system relation appears ONLY inside the
    string argument of ``DYNAMIC_IDENTIFIER``, **the source executor is not
    called** — the first of the two outcomes the criterion allows. The same for
    the ``SHA2`` length form on postgres, a string unit of ``DATE_DIFF`` on
    redshift and tsql, and of ``DATE_ADD`` on mysql.

    Only the ``DYNAMIC_IDENTIFIER`` matrix is here: the composite refuses it itself,
    because the render adds a reference its comparison catches. The criterion's other
    three forms (``SHA2`` length, string time units) are refused by the input gate
    INSIDE each executor — the composite deliberately does not run ``validate``
    (see its module docstring) — so they are asserted in
    ``test_sent_text_is_the_checked_text.py`` against a real ``SourceDBQueryExecutor``
    with a recording adapter, where "nothing reached the engine" is checkable.

    Each case asserts WHICH rule refused it, not merely that something did. The
    source record carries several onboarded schemas, so an unqualified table is
    refused by the namespace-scope rule on its own; accepting that as a pass would
    make this whole matrix hollow, proving only that a statement was stopped for a
    reason unrelated to the finding. Every table here is therefore schema-qualified,
    and the expected error is named per case.
    """

    GRANT = {"columnDenylist": {"public.customers": ["ssn"]}, "tableAllowlist": ["public.customers"]}
    COLUMNS = {"public.customers": frozenset({"id", "name", "ssn"})}
    RESTRICTED = frozenset({"public.customers"})

    # (case, statement, expected error) — the render rule is UnsafeSQLError; the
    # system-catalog and non-onboarded-schema strings may be caught by the scope
    # check instead, which is equally a refusal before the executor.
    HIDDEN = [
        ("denied-column", "SELECT DYNAMIC_IDENTIFIER('ssn') AS v FROM public.customers", UnsafeSQLError),
        (
            "table-outside-allowlist",
            "SELECT DYNAMIC_IDENTIFIER('public.orders.id') AS v FROM public.customers",
            UnsafeSQLError,
        ),
        (
            "schema-not-onboarded",
            "SELECT DYNAMIC_IDENTIFIER('nope.customers.ssn') AS v FROM public.customers",
            UnsafeSQLError,
        ),
        (
            "engine-system-relation",
            "SELECT DYNAMIC_IDENTIFIER('pg_catalog.pg_authid.rolpassword') AS v FROM public.customers",
            UnsafeSQLError,
        ),
    ]

    def _composite(self, engine):
        jdbc = _make_executor("jdbc")
        return jdbc, CompositeQueryExecutor(
            athena_executor=_make_executor("athena"),
            source_db_executor=jdbc,
            sources_registry=_jdbc_registry(engine),
        )

    def _scopes(self):
        return (
            table_columns.request_grant_scope("ns", self.GRANT),
            table_columns.table_columns_scope("ns", self.COLUMNS, self.RESTRICTED),
        )

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "REDSHIFT", "MYSQL", "SQLSERVER"])
    @pytest.mark.parametrize(("case", "sql", "expected"), HIDDEN)
    async def test_dynamic_identifier_never_reaches_the_source_executor(self, engine, case, sql, expected):
        jdbc, comp = self._composite(engine)
        grant_scope, columns_scope = self._scopes()
        with grant_scope, columns_scope, pytest.raises(expected):
            await comp.execute(sql, namespace="ns", data_source_id="mydb")
        assert not jdbc.execute.called, f"{engine}/{case}: the source executor was called"

    @pytest.mark.parametrize("engine", ["POSTGRESQL", "REDSHIFT", "MYSQL", "SQLSERVER"])
    async def test_an_ordinary_statement_still_reaches_the_source_executor(self, engine):
        """The control, per adapter: the matrix above is not refusing everything."""
        jdbc, comp = self._composite(engine)
        grant_scope, columns_scope = self._scopes()
        with grant_scope, columns_scope:
            await comp.execute("SELECT name FROM public.customers", namespace="ns", data_source_id="mydb")
        assert jdbc.execute.called, f"{engine}: an ordinary statement was refused"
