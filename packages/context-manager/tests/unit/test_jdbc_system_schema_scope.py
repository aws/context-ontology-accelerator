# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A data-analyst cannot read the source engine's system catalog over direct JDBC.

On the direct-JDBC serve path the source login can read the engine's system
catalog whatever table grants it holds, so the namespace table allowlist does not
bound it. These tests pin that the serve path refuses every form that reaches the
catalog:

* a QUALIFIED system schema (``pg_catalog.pg_tables``, ``sys.objects``,
  ``information_schema.tables``);
* a BARE system relation PostgreSQL/Redshift resolve through ``search_path``
  (``pg_class``, ``svv_tables``, ``stl_query``, ``sys_query_history``);
* a catalog-introspection FUNCTION that reads the catalog by name rather than as a
  table (``pg_get_viewdef``, ``to_regclass``, ``has_table_privilege``;
  ``OBJECT_DEFINITION``, ``OBJECT_ID``).

Two layers are covered: ``SQLFirewall.reject_engine_system_references`` per dialect,
and that ``CompositeQueryExecutor.execute`` runs it on the direct-JDBC route so
nothing reaches the JDBC (or Athena) executor, while an onboarded table still runs.
"""

from __future__ import annotations

import json

import pytest
from coa_serve.clients.base import QueryResult
from coa_serve.clients.composite_executor import CompositeQueryExecutor
from coa_serve.clients.sources_registry import SourcesRegistry, SQLNamespaceScope
from coa_serve.tier2.sql_firewall import NamespaceSQLScopeError, SQLFirewall

pytestmark = pytest.mark.unit

# engine token -> sqlglot dialect the composite transpiles to / re-parses with.
_DIRECT_ENGINES = {
    "POSTGRESQL": "postgres",
    "REDSHIFT": "redshift",
    "SQLSERVER": "tsql",
    "MYSQL": "mysql",
}

# Qualified references into the engine's system catalog. Each must be refused on
# the direct-JDBC route regardless of the caller's grants.
_QUALIFIED_SYSTEM: dict[str, list[str]] = {
    "postgres": ["pg_catalog.pg_tables", "information_schema.tables"],
    "redshift": ["pg_catalog.pg_class", "information_schema.columns", "catalog_history.foo"],
    "mysql": ["mysql.user", "information_schema.tables", "performance_schema.accounts", "sys.version"],
    "tsql": ["sys.objects", "information_schema.tables"],
}

# Bare relations the engine resolves against its system catalog through the
# default search_path (PostgreSQL/Redshift only). MySQL pins the active database
# and SQL Server first qualifies a bare name to the onboarded schema, so neither
# has a bare system-relation path.
_BARE_SYSTEM: dict[str, list[str]] = {
    "postgres": ["pg_class", "pg_shadow", "pg_user"],
    "redshift": ["svv_tables", "stl_query", "stv_recents", "svl_qlog", "sys_query_history", "pg_class"],
    "mysql": [],
    "tsql": [],
}

# Catalog-introspection functions: read the catalog by name, so no table node
# carries the reference. PostgreSQL/Redshift share the pg_* surface; SQL Server has
# OBJECT_*; MySQL has no such name-callable catalog function (its catalog is the
# qualified information_schema / mysql schemas covered above).
_CATALOG_FUNCTIONS: dict[str, list[str]] = {
    "postgres": ["pg_get_viewdef(1)", "to_regclass('hr.salaries')", "has_table_privilege('hr.t', 'select')"],
    "redshift": ["pg_get_viewdef(1)", "to_regclass('hr.salaries')", "has_schema_privilege('hr', 'usage')"],
    "tsql": ["object_definition(1)", "object_id('dbo.v')"],
    "mysql": [],
}

# Flattened (dialect, ref) pairs so each reference gets its own test id and a
# failure names the exact reference, not just the dialect.
_QUALIFIED_PAIRS = [(d, r) for d, refs in _QUALIFIED_SYSTEM.items() for r in refs]
_BARE_PAIRS = [(d, r) for d, refs in _BARE_SYSTEM.items() for r in refs]
_FUNCTION_PAIRS = [(d, r) for d, refs in _CATALOG_FUNCTIONS.items() for r in refs]

# Engines with / without a bare system-relation path (drives the composite tests
# without any pytest.skip).
_BARE_ENGINES = [(e, d) for e, d in _DIRECT_ENGINES.items() if _BARE_SYSTEM[d]]
_NO_BARE_ENGINES = [(e, d) for e, d in _DIRECT_ENGINES.items() if not _BARE_SYSTEM[d]]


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
        schemas = frozenset(str(s).lower() for s in self._record["discoveredSchemas"])
        return SQLNamespaceScope(native_databases=schemas, federated_catalog_schemas=frozenset())


def _composite(engine: str, schemas: list[str]):
    jdbc = _RecordingJdbc()
    athena = _Athena()
    comp = CompositeQueryExecutor(
        athena_executor=athena, source_db_executor=jdbc, sources_registry=_Registry(engine, schemas)
    )
    return comp, jdbc, athena


@pytest.mark.unit
class TestRejectEngineSystemReferences:
    """The firewall helper refuses system schemas (qualified), system relations
    (bare) and catalog functions per dialect, and leaves onboarded references alone."""

    @pytest.mark.parametrize("dialect,ref", _QUALIFIED_PAIRS)
    def test_qualified_system_schema_is_refused(self, dialect, ref):
        with pytest.raises(NamespaceSQLScopeError):
            SQLFirewall.reject_engine_system_references(f"SELECT * FROM {ref}", dialect=dialect)

    @pytest.mark.parametrize("dialect,ref", _BARE_PAIRS)
    def test_bare_system_relation_is_refused(self, dialect, ref):
        with pytest.raises(NamespaceSQLScopeError):
            SQLFirewall.reject_engine_system_references(f"SELECT * FROM {ref}", dialect=dialect)

    @pytest.mark.parametrize("dialect,call", _FUNCTION_PAIRS)
    def test_catalog_function_is_refused(self, dialect, call):
        # A catalog function reads the system catalog without a table node, so the
        # schema/relation checks never see it; it is refused by name. The onboarded
        # table in FROM is what makes this distinct from a no-table query.
        with pytest.raises(NamespaceSQLScopeError):
            SQLFirewall.reject_engine_system_references(f"SELECT {call} FROM app.orders", dialect=dialect)

    @pytest.mark.parametrize("dialect", sorted(set(_DIRECT_ENGINES.values())))
    def test_onboarded_references_are_allowed(self, dialect):
        # A qualified onboarded table and a bare user table both pass (no raise).
        SQLFirewall.reject_engine_system_references("SELECT id FROM app.orders", dialect=dialect)
        SQLFirewall.reject_engine_system_references("SELECT id FROM orders", dialect=dialect)

    @pytest.mark.parametrize("dialect", sorted(set(_DIRECT_ENGINES.values())))
    def test_benign_function_is_allowed(self, dialect):
        # An ordinary aggregate is not a catalog function: it must not be refused.
        SQLFirewall.reject_engine_system_references("SELECT COUNT(*) FROM app.orders", dialect=dialect)

    @pytest.mark.parametrize("dialect", sorted(set(_DIRECT_ENGINES.values())))
    def test_cte_named_like_a_system_relation_is_allowed(self, dialect):
        # A CTE shadowing a system name reads no catalog; real_tables excludes it.
        SQLFirewall.reject_engine_system_references(
            "WITH pg_class AS (SELECT 1 AS id) SELECT id FROM pg_class", dialect=dialect
        )

    @pytest.mark.parametrize("dialect", sorted({d for d in _DIRECT_ENGINES.values() if not _BARE_SYSTEM[d]}))
    def test_bare_name_passes_where_no_bare_pattern(self, dialect):
        # MySQL/SQL Server have no bare system-relation path (the connection scopes
        # a bare name), so a bare name that looks system-ish is NOT refused here.
        SQLFirewall.reject_engine_system_references("SELECT * FROM user", dialect=dialect)
        SQLFirewall.reject_engine_system_references("SELECT * FROM objects", dialect=dialect)

    @pytest.mark.parametrize("dialect", ["postgres", "redshift"])
    def test_mixed_bare_system_relation_in_join_is_refused(self, dialect):
        # A bare system relation joined to an onboarded qualified table: the
        # qualified side passes the namespace-scope check, so the bare side is left
        # to this gate alone. This is the main way around the control.
        with pytest.raises(NamespaceSQLScopeError):
            SQLFirewall.reject_engine_system_references(
                "SELECT * FROM app.orders o JOIN pg_class c ON true", dialect=dialect
            )

    @pytest.mark.parametrize("dialect", ["postgres", "redshift"])
    def test_mixed_bare_system_relation_in_subquery_is_refused(self, dialect):
        with pytest.raises(NamespaceSQLScopeError):
            SQLFirewall.reject_engine_system_references(
                "SELECT * FROM app.orders WHERE id IN (SELECT oid FROM pg_class)", dialect=dialect
            )

    def test_unknown_dialect_is_a_noop(self):
        # Athena/Trino are not direct-JDBC engines: no patterns, so no refusal.
        SQLFirewall.reject_engine_system_references("SELECT * FROM pg_catalog.pg_tables", dialect="athena")

    def test_unknown_dialect_returns_before_parsing(self):
        # The no-pattern no-op returns before the parse, so even unparseable SQL on
        # an unknown dialect does not raise.
        SQLFirewall.reject_engine_system_references("SELECT * FROM (", dialect="athena")

    def test_unparseable_sql_fails_closed(self):
        # A dialect WITH patterns must fail closed on SQL that does not parse —
        # unparseable input is a known way to slip past a SQL gate.
        with pytest.raises(NamespaceSQLScopeError):
            SQLFirewall.reject_engine_system_references("SELECT * FROM (", dialect="postgres")

    def test_postgres_does_not_refuse_redshift_only_relations(self):
        # svv_/stl_/stv_ are Redshift system views, not PostgreSQL ones: a Postgres
        # source must not refuse a bare user table that only shares that family name
        # on Redshift.
        SQLFirewall.reject_engine_system_references("SELECT * FROM svv_tables", dialect="postgres")


@pytest.mark.unit
class TestCompositeRunsSystemRefusalOnJdbc:
    """``CompositeQueryExecutor.execute`` runs the refusal on the direct-JDBC route.

    The BARE system relation is the case only this refusal catches: all-bare SQL
    skips ``_authorize_qualified_references`` and the bare-name qualify step would
    otherwise rewrite ``pg_class`` to ``app.pg_class``. (A qualified system schema
    is already refused at this layer by ``validate_namespace_sql_scope`` because it
    is not an onboarded schema, so it is exercised directly against the firewall
    helper above rather than re-asserted here.)
    """

    @pytest.mark.parametrize("engine,dialect", _BARE_ENGINES)
    async def test_bare_system_relation_refused_before_dispatch(self, engine, dialect):
        bare = _BARE_SYSTEM[dialect]
        comp, jdbc, athena = _composite(engine, ["app"])
        with pytest.raises(NamespaceSQLScopeError):
            await comp.execute(f"SELECT * FROM {bare[0]}", namespace="ns", data_source_id="src")
        assert jdbc.received == []
        assert athena.received == []

    @pytest.mark.parametrize("engine,dialect", _BARE_ENGINES)
    async def test_bare_in_join_refused_before_dispatch(self, engine, dialect):
        comp, jdbc, athena = _composite(engine, ["app"])
        with pytest.raises(NamespaceSQLScopeError):
            await comp.execute(
                "SELECT * FROM app.orders o JOIN pg_class c ON true", namespace="ns", data_source_id="src"
            )
        assert jdbc.received == []
        assert athena.received == []

    @pytest.mark.parametrize("engine,dialect", _BARE_ENGINES)
    async def test_bare_in_subquery_refused_before_dispatch(self, engine, dialect):
        comp, jdbc, athena = _composite(engine, ["app"])
        with pytest.raises(NamespaceSQLScopeError):
            await comp.execute(
                "SELECT * FROM app.orders WHERE id IN (SELECT oid FROM pg_class)",
                namespace="ns",
                data_source_id="src",
            )
        assert jdbc.received == []
        assert athena.received == []

    @pytest.mark.parametrize("engine,dialect", [(e, d) for e, d in _DIRECT_ENGINES.items() if _CATALOG_FUNCTIONS[d]])
    async def test_catalog_function_refused_before_dispatch(self, engine, dialect):
        comp, jdbc, athena = _composite(engine, ["app"])
        call = _CATALOG_FUNCTIONS[dialect][0]
        with pytest.raises(NamespaceSQLScopeError):
            await comp.execute(f"SELECT {call} FROM app.orders", namespace="ns", data_source_id="src")
        assert jdbc.received == []
        assert athena.received == []

    @pytest.mark.parametrize("engine,dialect", list(_DIRECT_ENGINES.items()))
    async def test_onboarded_table_still_runs(self, engine, dialect):
        comp, jdbc, _ = _composite(engine, ["app"])
        await comp.execute("SELECT id FROM app.orders", namespace="ns", data_source_id="src")
        assert len(jdbc.received) == 1


@pytest.mark.unit
class TestServePatternsTrackDiscovery:
    """The serve-path system-schema patterns must classify schemas the same way the
    discovery-side ``system_schema_pattern`` does, so the serve gate cannot silently
    stay narrower than what source discovery excludes.

    ``_SYSTEM_SCHEMA_PATTERNS`` is an independent copy of the ``coa_sources``
    discovery dialects' regexes (so the query gate does not depend on the discovery
    package). This pins the two together behaviourally: if a system schema is added
    on the discovery side and not here, this fails.
    """

    # System schemas across every direct engine, plus ordinary user schemas, to
    # exercise both widening and narrowing drift.
    _PROBE_SCHEMAS = [
        "pg_catalog",
        "pg_toast",
        "pg_toast_temp_1",
        "pg_temp_1",
        "pg_internal",
        "information_schema",
        "INFORMATION_SCHEMA",
        "catalog_history",
        "mysql",
        "performance_schema",
        "sys",
        "guest",
        "db_owner",
        "db_datareader",
        "public",
        "app",
        "sales",
        "orders",
    ]

    @pytest.mark.parametrize("engine,dialect", list(_DIRECT_ENGINES.items()))
    def test_serve_schema_pattern_matches_discovery(self, engine, dialect):
        import re

        from coa_serve.tier2.sql_firewall import _SYSTEM_SCHEMA_PATTERNS
        from coa_sources.database.connectors.dialects import get_dialect

        discovery = get_dialect(engine)
        assert discovery is not None, f"no discovery dialect for {engine}"
        # Compare case-insensitively: the serve copy is IGNORECASE and SQL
        # identifiers are case-insensitive, so the two differ only if one regex
        # names a system schema the other does not.
        discovery_re = re.compile(discovery.system_schema_pattern, re.IGNORECASE)
        serve_re = _SYSTEM_SCHEMA_PATTERNS[dialect]
        for schema in self._PROBE_SCHEMAS:
            assert bool(serve_re.match(schema)) == bool(discovery_re.match(schema)), (
                f"{engine}: serve and discovery disagree on {schema!r} "
                f"(serve={bool(serve_re.match(schema))}, discovery={bool(discovery_re.match(schema))})"
            )
