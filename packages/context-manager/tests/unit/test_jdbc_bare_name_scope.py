# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Direct-JDBC bare (unqualified) relation scoping.

Regression tests for the finding "Serve direct-JDBC route: namespace schema-scope
check skips unqualified relation names in LLM-written SQL that can resolve outside
onboarded schemas".

The firewall's ``evaluate`` makes no per-relation decision for a grant with no
``tableAllowlist`` (or a denylist-only grant), and ``validate_namespace_sql_scope``
used to skip unqualified names, so a bare table name reached the source database
and the engine's ``search_path`` / default schema decided what it read. These
tests assert the gap exists at ``evaluate`` (so enforcement cannot be assumed
there) and that ``CompositeQueryExecutor.execute`` now never hands the direct-JDBC
executor a statement with an unqualified non-CTE table: it either refuses with
``NamespaceSQLScopeError`` or qualifies the name to the source's onboarded schema.
"""

from __future__ import annotations

import json

import pytest
import sqlglot
from coa_serve.clients.base import QueryResult
from coa_serve.clients.composite_executor import CompositeQueryExecutor
from coa_serve.clients.sources_registry import SourcesRegistry, SQLNamespaceScope
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import NamespaceSQLScopeError, SQLFirewall
from coa_serve.tier2.table_qualifier import real_tables
from structlog.testing import capture_logs

# engine token -> sqlglot dialect the composite transpiles to / re-parses with.
_DIRECT_ENGINES = {
    "POSTGRESQL": "postgres",
    "REDSHIFT": "redshift",
    "SQLSERVER": "tsql",
}


class _RecordingJdbc:
    """Direct-JDBC executor stub recording every statement it is handed."""

    def __init__(self) -> None:
        self.received: list[str] = []

    async def execute(self, sql, *, namespace, data_source_id="", params=None, max_rows=1000, timeout_seconds=10):
        self.received.append(sql)
        return QueryResult(rows=[], columns=[], row_count=0, truncated=False, duration_ms=1)

    async def health_check(self):
        return {"status": "ok"}


class _Athena:
    def __init__(self) -> None:
        self.received: list[str] = []

    async def execute(self, sql, *, namespace, data_source_id="", database="", max_rows=1000, timeout_seconds=120):
        self.received.append(sql)
        return QueryResult(rows=[{"engine": "athena"}], columns=["engine"], row_count=1, truncated=False, duration_ms=1)

    async def health_check(self):
        return {"status": "ok"}


class _Registry:
    """Minimal async source registry for a single direct-JDBC source."""

    parse_configuration = staticmethod(SourcesRegistry.parse_configuration)

    def __init__(self, engine: str, schemas: list[str]):
        self._record = {
            "sourceType": "DATABASE",
            "queryEngine": "JDBC",
            "queryable": True,
            "sourceId": "src",
            "configuration": json.dumps({"engine": engine}),
            "discoveredSchemas": list(schemas),
        }

    async def admission_source(self, namespace, data_source_id):
        return self._record

    async def find_sole_database_source(self, namespace):
        return self._record

    async def sql_namespace_scope(self, namespace):
        # Not consulted for all-bare SQL (requires_namespace_scope_check is False);
        # present so a qualified reference could still be authorized.
        schemas = frozenset(str(s).lower() for s in self._record["discoveredSchemas"])
        return SQLNamespaceScope(native_databases=schemas, federated_catalog_schemas=frozenset())


def _composite(engine: str, schemas: list[str]):
    jdbc = _RecordingJdbc()
    athena = _Athena()
    comp = CompositeQueryExecutor(
        athena_executor=athena, source_db_executor=jdbc, sources_registry=_Registry(engine, schemas)
    )
    return comp, jdbc, athena


def _no_bare_non_cte_table(sql: str, dialect: str) -> bool:
    parsed = sqlglot.parse_one(sql, read=dialect)
    return all(table.db or table.catalog for table in real_tables(parsed))


@pytest.mark.unit
class TestEvaluateDoesNotScopeBareNames:
    """``SQLFirewall.evaluate`` must not be relied on to scope bare names: for the
    default grant shapes it makes no per-relation decision, which is the gap the
    composite now closes."""

    def _firewall(self) -> SQLFirewall:
        return SQLFirewall(cedar_authorizer=NullCedarAuthorizer())

    def test_no_table_allowlist_allows_bare_out_of_scope_name(self):
        result = self._firewall().evaluate("SELECT * FROM pg_shadow", profile={}, namespace="ns", dialect="postgres")
        assert result.denied is False

    def test_denylist_only_grant_allows_bare_out_of_scope_name(self):
        # A denylist that names only `orders` makes no decision about `pg_shadow`.
        result = self._firewall().evaluate(
            "SELECT * FROM pg_shadow",
            profile={"columnDenylist": {"orders": ["ssn"]}},
            namespace="ns",
            dialect="postgres",
        )
        assert result.denied is False


@pytest.mark.unit
class TestCompositeQualifiesBareNamesPerEngine:
    """On every direct engine, a bare name is qualified to the sole onboarded
    schema or refused — the JDBC executor never sees an unqualified non-CTE table."""

    @pytest.mark.parametrize("engine,dialect", list(_DIRECT_ENGINES.items()))
    async def test_single_schema_qualifies_bare_name(self, engine, dialect):
        comp, jdbc, _ = _composite(engine, ["app"])
        await comp.execute("SELECT id FROM orders", namespace="ns", data_source_id="src")
        assert len(jdbc.received) == 1
        received = jdbc.received[0]
        assert _no_bare_non_cte_table(received, dialect)
        # Not just "app appears somewhere": the bare table was qualified to `app`.
        parsed = sqlglot.parse_one(received, read=dialect)
        assert [t.db for t in real_tables(parsed)] == ["app"]

    @pytest.mark.parametrize("engine,dialect", list(_DIRECT_ENGINES.items()))
    async def test_multiple_schemas_refuse_unplaceable_bare_name(self, engine, dialect):
        comp, jdbc, athena = _composite(engine, ["app", "reporting"])
        with pytest.raises(NamespaceSQLScopeError):
            await comp.execute("SELECT ssn FROM salaries", namespace="ns", data_source_id="src")
        assert jdbc.received == []
        assert athena.received == []

    @pytest.mark.parametrize("engine,dialect", list(_DIRECT_ENGINES.items()))
    async def test_zero_schemas_refuse_bare_name(self, engine, dialect):
        comp, jdbc, _ = _composite(engine, [])
        with pytest.raises(NamespaceSQLScopeError):
            await comp.execute("SELECT ssn FROM salaries", namespace="ns", data_source_id="src")
        assert jdbc.received == []

    @pytest.mark.parametrize("engine,dialect", list(_DIRECT_ENGINES.items()))
    async def test_denylist_only_grant_still_refused_on_jdbc(self, engine, dialect):
        # The caller-side firewall allowed this bare name (see TestEvaluate...);
        # the composite still refuses it on a multi-schema source.
        comp, jdbc, _ = _composite(engine, ["app", "reporting"])
        with pytest.raises(NamespaceSQLScopeError):
            await comp.execute("SELECT * FROM pg_shadow", namespace="ns", data_source_id="src")
        assert jdbc.received == []

    @pytest.mark.parametrize("engine,dialect", list(_DIRECT_ENGINES.items()))
    async def test_cte_names_are_not_qualified(self, engine, dialect):
        comp, jdbc, _ = _composite(engine, ["app"])
        await comp.execute(
            "WITH recent AS (SELECT id FROM orders) SELECT id FROM recent",
            namespace="ns",
            data_source_id="src",
        )
        assert len(jdbc.received) == 1
        received = jdbc.received[0]
        # The real table inside the CTE is qualified; the CTE reference is not.
        parsed = sqlglot.parse_one(received, read=dialect)
        reals = real_tables(parsed)
        assert reals and all(t.db or t.catalog for t in reals)
        # `recent` is a CTE reference, so it must not have been given a schema.
        assert "app.recent" not in received.lower().replace('"', "")

    @pytest.mark.parametrize("engine,dialect", list(_DIRECT_ENGINES.items()))
    async def test_already_qualified_onboarded_table_still_runs(self, engine, dialect):
        comp, jdbc, _ = _composite(engine, ["app"])
        await comp.execute("SELECT id FROM app.orders", namespace="ns", data_source_id="src")
        assert len(jdbc.received) == 1
        assert _no_bare_non_cte_table(jdbc.received[0], dialect)

    @pytest.mark.parametrize("engine,dialect", list(_DIRECT_ENGINES.items()))
    async def test_several_bare_tables_all_qualified(self, engine, dialect):
        """A JOIN of several bare tables qualifies every one to the sole schema."""
        comp, jdbc, _ = _composite(engine, ["app"])
        await comp.execute(
            "SELECT o.id FROM orders o JOIN customers c ON o.cid = c.id",
            namespace="ns",
            data_source_id="src",
        )
        assert len(jdbc.received) == 1
        parsed = sqlglot.parse_one(jdbc.received[0], read=dialect)
        assert sorted(t.db for t in real_tables(parsed)) == ["app", "app"]

    @pytest.mark.parametrize("engine,dialect", list(_DIRECT_ENGINES.items()))
    async def test_mixed_bare_and_qualified_refused_multi_schema(self, engine, dialect):
        """A bare table joined to a qualified one, on a multi-schema source, is
        refused (the qualified ref makes the firewall run, and the bare one cannot
        be placed) — nothing reaches the executor."""
        comp, jdbc, athena = _composite(engine, ["app", "reporting"])
        with pytest.raises(NamespaceSQLScopeError):
            await comp.execute(
                "SELECT * FROM app.orders JOIN salaries ON TRUE",
                namespace="ns",
                data_source_id="src",
            )
        assert jdbc.received == []
        assert athena.received == []

    @pytest.mark.parametrize("engine,dialect", list(_DIRECT_ENGINES.items()))
    async def test_cte_case_mismatch_is_refused(self, engine, dialect):
        """`ORDERS` differs from the CTE `Orders` only in case. PostgreSQL/Redshift
        fold it onto the CTE; the strict rule reads it as a stored table. The
        readings disagree, so the statement is refused rather than rewritten to
        `"<schema>".ORDERS` (which would drop the CTE and read the stored table)."""
        comp, jdbc, _ = _composite(engine, ["app"])
        with pytest.raises(NamespaceSQLScopeError):
            await comp.execute(
                "WITH Orders AS (SELECT 1 AS id) SELECT * FROM ORDERS",
                namespace="ns",
                data_source_id="src",
            )
        assert jdbc.received == []

    @pytest.mark.parametrize("engine,dialect", list(_DIRECT_ENGINES.items()))
    async def test_mixed_case_schema_qualified_in_original_case(self, engine, dialect):
        """The onboarded schema `Sales` is mixed-case. A quoted identifier is
        case-sensitive on PostgreSQL/Redshift, so the rewrite must emit `Sales`
        exactly — a lowercased `sales` would fail with 'relation does not exist'."""
        comp, jdbc, _ = _composite(engine, ["Sales"])
        await comp.execute("SELECT id FROM orders", namespace="ns", data_source_id="src")
        assert len(jdbc.received) == 1
        parsed = sqlglot.parse_one(jdbc.received[0], read=dialect)
        assert [t.db for t in real_tables(parsed)] == ["Sales"]


@pytest.mark.unit
class TestMysqlScopedByConnection:
    """MySQL pins the active database on the connection, so a bare name cannot
    leave the onboarded database; the composite leaves such SQL unchanged."""

    async def test_bare_name_passes_through_for_mysql(self):
        comp, jdbc, _ = _composite("MYSQL", ["app"])
        await comp.execute("SELECT id FROM orders", namespace="ns", data_source_id="src")
        assert len(jdbc.received) == 1
        # Unchanged: no schema injected (MySQL's connection database scopes it).
        assert "app" not in jdbc.received[0].lower()


@pytest.mark.unit
class TestQualifyBareJdbcTablesFailClosed:
    """Every parse problem in the qualify step fails closed with a log event, and
    no unverified statement reaches the JDBC executor."""

    def _comp(self) -> CompositeQueryExecutor:
        return CompositeQueryExecutor(
            athena_executor=_Athena(),
            source_db_executor=_RecordingJdbc(),
            sources_registry=_Registry("POSTGRESQL", ["app"]),
        )

    def test_initial_parse_failure_refuses_and_logs(self, monkeypatch):
        import coa_serve.clients.composite_executor as mod

        def boom(_sql, read=None, **_kwargs):
            raise sqlglot.errors.ParseError("boom")

        monkeypatch.setattr(mod.sqlglot, "parse_one", boom)
        with capture_logs() as logs, pytest.raises(NamespaceSQLScopeError):
            self._comp()._qualify_bare_jdbc_tables(
                "SELECT id FROM orders", namespace="ns", onboarded_schemas=("app",), dialect="postgres"
            )
        assert any(e["event"] == "jdbc_bare_table_scope_parse_failed" for e in logs)

    def test_none_parse_refuses_and_logs(self, monkeypatch):
        import coa_serve.clients.composite_executor as mod

        monkeypatch.setattr(mod.sqlglot, "parse_one", lambda *_a, **_k: None)
        with capture_logs() as logs, pytest.raises(NamespaceSQLScopeError):
            self._comp()._qualify_bare_jdbc_tables(
                "SELECT id FROM orders", namespace="ns", onboarded_schemas=("app",), dialect="postgres"
            )
        assert any(e["event"] == "jdbc_bare_table_parse_empty" for e in logs)

    def test_reparse_failure_refuses_and_logs(self, monkeypatch):
        import coa_serve.clients.composite_executor as mod

        real = sqlglot.parse_one
        calls = {"n": 0}

        def flaky(sql, read=None, **_kwargs):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise sqlglot.errors.ParseError("reparse boom")
            return real(sql, read=read)

        monkeypatch.setattr(mod.sqlglot, "parse_one", flaky)
        with capture_logs() as logs, pytest.raises(NamespaceSQLScopeError):
            self._comp()._qualify_bare_jdbc_tables(
                "SELECT id FROM orders", namespace="ns", onboarded_schemas=("app",), dialect="postgres"
            )
        assert any(e["event"] == "jdbc_bare_table_reparse_failed" for e in logs)

    async def test_parse_failure_through_execute_runs_nothing(self, monkeypatch):
        import coa_serve.clients.composite_executor as mod

        comp, jdbc, athena = _composite("POSTGRESQL", ["app"])
        real = mod.sqlglot.parse_one

        def fake(sql, read=None, **_kwargs):
            if read == "postgres":
                raise sqlglot.errors.ParseError("boom")
            return real(sql, read=read)

        monkeypatch.setattr(mod.sqlglot, "parse_one", fake)
        with pytest.raises(NamespaceSQLScopeError):
            await comp.execute("SELECT id FROM orders", namespace="ns", data_source_id="src")
        assert jdbc.received == []
        assert athena.received == []
