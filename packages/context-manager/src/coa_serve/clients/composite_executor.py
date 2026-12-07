# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Composite Query Executor — single-vs-cross-source dispatch.

Implements the ``QueryExecutor`` protocol by routing each query to the
cheapest correct engine:

- **single-source, JDBC-backed** → ``SourceDBQueryExecutor`` (direct asyncpg,
  ~20-50ms p50)
- **cross-source / Glue-only / ambiguous** → ``AthenaQueryExecutor`` (federation,
  ~500-800ms p50)

The routing decision reuses the SQL Firewall's AST table extraction
(``SQLFirewall.extract_tables``) rather than re-parsing.

The direct-JDBC executor is optional: when it is not configured (no
``DATA_SOURCES_TABLE``, or it failed to build), the composite delegates every
query to Athena. Both underlying executors run the SQL Firewall ``validate()``
themselves, and data-level ``evaluate()`` already ran in the caller (Tier-1
orchestrator / Tier-2 VKGTranslator) before dispatch.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

import sqlglot
import sqlglot.errors
import structlog
from coa_common.constants import is_source_leaving

from ..tier2.sql_firewall import AWS_DATA_CATALOG, NamespaceSQLScopeError, SQLFirewall, UnsafeSQLError
from ..tier2.table_qualifier import QualificationError, qualifier_tables, real_tables
from .athena import AthenaQueryExecutor
from .base import QueryExecutor, QueryResult
from .db_adapters import get_adapter, is_direct_query_engine
from .redshift_data import RedshiftDataAPIExecutor
from .source_db import SourceDBQueryExecutor

logger = structlog.get_logger(__name__)


class SourceRouteError(RuntimeError):
    """The admitted source route could not be re-proven before dispatch."""


@dataclass(frozen=True)
class PreparedQueryPlan:
    """One immutable route-specific statement ready for final authorization."""

    sql: str
    dialect: str
    route: str
    data_source_id: str
    source_fingerprint: tuple[object, ...] | None = None


class CompositeQueryExecutor:
    """Routes SQL to a direct-JDBC or Athena executor by source cardinality."""

    def __init__(
        self,
        athena_executor: QueryExecutor,
        source_db_executor: QueryExecutor | None = None,
        firewall: SQLFirewall | None = None,
        sources_registry=None,
        redshift_executor: QueryExecutor | None = None,
    ):
        """Wire the Athena and optional JDBC executors and the routing helpers.

        Args:
            athena_executor: Cross-source / federation executor; always the fallback.
            source_db_executor: Optional single-source direct-JDBC executor.
            firewall: SQLFirewall used only for its AST helpers; defaults to a
                fresh instance.
            sources_registry: Optional registry used solely for the
                ``has_jdbc_endpoint`` routing gate.
            redshift_executor: Optional Redshift Serverless executor for Glue/Iceberg
                sources that opt into ``queryEngine=REDSHIFT``. When
                ``None``, such sources fall through to Athena.
        """
        self._athena = athena_executor
        self._source_db = source_db_executor
        self._firewall = firewall or SQLFirewall()
        # Optional registry used only for the has_jdbc_endpoint gate.
        self._sources = sources_registry
        self._redshift = redshift_executor

    async def prepare_metric_query(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str = "",
        max_rows: int = 1000,
        athena_sql: str | None = None,
    ) -> PreparedQueryPlan:
        """Seal the route-specific SQL bytes for a final policy decision.

        Tier-2 metric continuation supplies Athena SQL with every physical table
        pinned. Federated and table-free statements use Athena directly.
        """
        if athena_sql is not None and (not data_source_id or not SQLFirewall.referenced_tables(sql)):
            return self._prepare_athena_metric_query(athena_sql, data_source_id=data_source_id, max_rows=max_rows)
        resolved_source_id, jdbc_source = await self._resolve_jdbc_metric_route(
            sql,
            namespace=namespace,
            data_source_id=data_source_id,
        )
        if jdbc_source is not None and self._engine_has_direct_route(jdbc_source):
            return await self._prepare_jdbc_metric_query(
                sql,
                namespace=namespace,
                data_source_id=resolved_source_id,
                source=jdbc_source,
                max_rows=max_rows,
                athena_sql=athena_sql,
            )

        redshift_plan = await self._prepare_redshift_metric_query(
            sql,
            namespace=namespace,
            data_source_id=data_source_id,
            max_rows=max_rows,
        )
        if redshift_plan is not None:
            return redshift_plan
        return self._prepare_athena_metric_query(athena_sql or sql, data_source_id=data_source_id, max_rows=max_rows)

    async def _resolve_jdbc_metric_route(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Resolve the exact JDBC source record selected for a metric statement."""
        if self._source_db is None:
            return data_source_id, None
        if self._select_jdbc_candidate(sql, data_source_id):
            return data_source_id, await self._fetch_jdbc_source(namespace, data_source_id)
        if self._sources is None or (data_source_id and data_source_id != "default"):
            return data_source_id, None
        catalogs, has_bare_table = self._catalog_analysis(sql)
        if not has_bare_table or catalogs:
            return data_source_id, None
        source_id, source = await self._resolve_sole_jdbc_source(namespace)
        return source_id or data_source_id, source

    async def _prepare_redshift_metric_query(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str,
        max_rows: int,
    ) -> PreparedQueryPlan | None:
        """Return a sealed Redshift plan when the existing route selects it."""
        catalogs, has_bare_table = self._catalog_analysis(sql)
        redshift_addressable = (
            len(catalogs) < 2
            and not (has_bare_table and catalogs)
            and all(catalog.strip('"').lower() == AWS_DATA_CATALOG for catalog in catalogs)
        )
        if self._redshift is None or not redshift_addressable:
            return None
        redshift_source_id = await self._resolve_redshift_source(namespace, data_source_id)
        if not redshift_source_id:
            return None
        if self._sources is None:
            raise SourceRouteError("source route is unavailable")
        source = await self._sources.admission_source(namespace, redshift_source_id)
        if not source:
            raise SourceRouteError("source route is unavailable")
        database = self._redshift_database(source)
        if not database:
            raise SourceRouteError("Redshift source database is unavailable")
        prepared = RedshiftDataAPIExecutor.prepare_sql(sql, database, max_rows)
        if self._reference_signature(sql, "trino") != self._reference_signature(prepared, "redshift"):
            raise SourceRouteError("route preparation changed governed SQL references")
        return PreparedQueryPlan(
            sql=prepared,
            dialect="redshift",
            route="redshift",
            data_source_id=redshift_source_id,
            source_fingerprint=self._source_fingerprint(source, route="redshift"),
        )

    async def execute_metric_plan(
        self,
        plan: PreparedQueryPlan,
        *,
        namespace: str,
        params: dict[str, Any] | None = None,
        max_rows: int = 1000,
        timeout_seconds: int = 10,
    ) -> QueryResult:
        """Freshly re-prove and submit the exact previously authorized plan."""
        if plan.route == "jdbc":
            if self._source_db is None:
                raise SourceRouteError("sealed source route is unavailable")
            source = await self._fetch_jdbc_source(namespace, plan.data_source_id)
            if source is None or self._source_fingerprint(source, route="jdbc") != plan.source_fingerprint:
                raise SourceRouteError("sealed source route changed before submission")
            logger.info(
                "composite_dispatch",
                route="jdbc_direct",
                data_source_id=plan.data_source_id,
                target_dialect=plan.dialect,
            )
            if isinstance(self._source_db, SourceDBQueryExecutor):
                return await self._source_db._execute_admitted(
                    plan.sql,
                    namespace=namespace,
                    data_source_id=plan.data_source_id,
                    admitted_source=source,
                    source_fingerprint=plan.source_fingerprint,
                    params=params,
                    max_rows=max_rows,
                    timeout_seconds=timeout_seconds,
                )
            return await self._source_db.execute(
                plan.sql,
                namespace=namespace,
                data_source_id=plan.data_source_id,
                params=params,
                max_rows=max_rows,
                timeout_seconds=timeout_seconds,
            )
        if plan.route == "redshift":
            if self._redshift is None or self._sources is None:
                raise SourceRouteError("sealed source route is unavailable")
            source = await self._sources.admission_source(namespace, plan.data_source_id)
            if not source or self._source_fingerprint(source, route="redshift") != plan.source_fingerprint:
                raise SourceRouteError("sealed source route changed before submission")
            logger.info("composite_dispatch", route="redshift_serverless", data_source_id=plan.data_source_id)
            if isinstance(self._redshift, RedshiftDataAPIExecutor):
                # Submit the authorized plan text unchanged, as the Athena and JDBC
                # sealed routes do. ``execute`` would prepare it again, so the bytes
                # submitted would not be the bytes the plan's final ``evaluate`` read
                # (the review's sent-text requirement). ``execute_prepared`` re-runs the grant
                # and system-catalog checks on those exact bytes.
                workgroup, glue_database = self._redshift_execution_identity(source)
                return await self._redshift.execute_prepared(
                    plan.sql,
                    namespace=namespace,
                    data_source_id=plan.data_source_id,
                    workgroup=workgroup,
                    glue_database=glue_database,
                    params=params,
                    max_rows=max_rows,
                    timeout_seconds=timeout_seconds,
                )
            return await self._redshift.execute(
                plan.sql,
                namespace=namespace,
                data_source_id=plan.data_source_id,
                params=params,
                max_rows=max_rows,
                timeout_seconds=timeout_seconds,
            )
        if plan.route != "athena":
            raise SourceRouteError("sealed query route is unavailable")
        logger.info("composite_dispatch", route="athena_federation", data_source_id=plan.data_source_id)
        if isinstance(self._athena, AthenaQueryExecutor):
            # Submit the authorized plan text unchanged. ``execute`` would prepare it
            # again, and a second preparation can return a different text, so the bytes
            # submitted would not be the bytes the plan's final ``evaluate`` read
            # (the review's sent-text requirement). The JDBC and Redshift sealed routes already
            # submit their plan text unchanged; this makes Athena match them.
            return await self._athena.execute_prepared(
                plan.sql,
                namespace=namespace,
                data_source_id=plan.data_source_id,
                max_rows=max_rows,
                timeout_seconds=timeout_seconds,
            )
        return await self._athena.execute(
            plan.sql,
            namespace=namespace,
            data_source_id=plan.data_source_id,
            max_rows=max_rows,
            timeout_seconds=timeout_seconds,
        )

    async def _prepare_jdbc_metric_query(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str,
        source: dict[str, Any],
        max_rows: int,
        athena_sql: str | None,
    ) -> PreparedQueryPlan:
        """Transpile, scope, qualify, and cap a direct-engine statement."""
        target_dialect = self._target_dialect_for_source(source)
        try:
            transpiled_sql = sqlglot.transpile(sql, read="trino", write=target_dialect, identify=False)[0]
        except sqlglot.errors.SqlglotError as exc:
            logger.warning(
                "jdbc_trino_transpile_failed_fallback_athena",
                target_dialect=target_dialect,
                sql_len=len(sql),
                error_type=type(exc).__name__,
            )
            return self._prepare_athena_metric_query(
                athena_sql or sql, data_source_id=data_source_id, max_rows=max_rows
            )

        discovered = source.get("discoveredSchemas")
        discovered_list = discovered if isinstance(discovered, list) else []
        selected_schemas = frozenset(str(schema).lower() for schema in discovered_list if isinstance(schema, str))
        onboarded_schemas = tuple(
            {str(schema).lower(): str(schema) for schema in discovered_list if isinstance(schema, str)}.values()
        )
        self._firewall.reject_engine_system_references(sql, dialect=target_dialect)
        await self._authorize_qualified_references(sql, namespace, selected_schemas)
        executable_sql = self._qualify_bare_jdbc_tables(
            transpiled_sql,
            namespace=namespace,
            onboarded_schemas=onboarded_schemas,
            dialect=target_dialect,
        )
        adapter = get_adapter(self._source_engine(source))
        executable_sql = adapter.inject_limit(executable_sql, max_rows + 1)
        if self._reference_signature(sql, "trino") != self._reference_signature(executable_sql, target_dialect):
            raise SourceRouteError("route preparation changed governed SQL references")
        # The bare-name signature above cannot see a relation moved to ANOTHER schema
        # with the same table and column names, which is what the review's run of these
        # plan functions got through. Decide the namespace scope on the plan text, in
        # the engine dialect, so a qualifier the render introduced must belong to this
        # namespace's sources (the review's sealed-plan requirement).
        await self._authorize_qualified_references(executable_sql, namespace, selected_schemas, dialect=target_dialect)
        self._check_rendered_jdbc_sql(
            sql,
            executable_sql,
            dialect=target_dialect,
            namespace=namespace,
            data_source_id=data_source_id,
        )
        return PreparedQueryPlan(
            sql=executable_sql,
            dialect=target_dialect,
            route="jdbc",
            data_source_id=data_source_id,
            source_fingerprint=self._source_fingerprint(source, route="jdbc"),
        )

    @staticmethod
    def _prepare_athena_metric_query(
        sql: str,
        *,
        data_source_id: str,
        max_rows: int,
    ) -> PreparedQueryPlan:
        prepared = AthenaQueryExecutor.prepare_sql(sql, max_rows)
        if CompositeQueryExecutor._reference_signature(sql, "trino") != CompositeQueryExecutor._reference_signature(
            prepared, "trino"
        ):
            raise SourceRouteError("route preparation changed governed SQL references")
        return PreparedQueryPlan(
            sql=prepared,
            dialect="trino",
            route="athena",
            data_source_id=data_source_id,
        )

    def _source_engine(self, source: dict[str, Any]) -> str:
        if self._sources is None:
            return "POSTGRESQL"
        config = self._sources.parse_configuration(source)
        return str(config.get("engine", "")).upper() or "POSTGRESQL"

    def _redshift_database(self, source: dict[str, Any]) -> str:
        database = str(source.get("athenaDatabase") or source.get("glueDatabaseName") or "")
        if database or self._sources is None:
            return database
        config = self._sources.parse_configuration(source)
        return str(config.get("databaseName") or "")

    def _source_fingerprint(self, source: dict[str, Any], *, route: str) -> tuple[object, ...]:
        """Return the admitted route identity that must remain stable until dispatch."""
        discovered = source.get("discoveredSchemas")
        schemas = tuple(str(schema) for schema in discovered) if isinstance(discovered, list) else ()
        common_identity = (
            str(source.get("sourceId") or str(source.get("SK") or "").removeprefix("SRC#")),
            str(source.get("namespace") or source.get("namespaceName") or ""),
            str(source.get("queryEngine") or "").upper(),
            source.get("queryable") is True,
            str(source.get("status") or ""),
            str(source.get("athenaDataCatalogName") or ""),
            schemas,
            self._source_engine(source),
        )
        if route == "jdbc":
            return common_identity + self._jdbc_execution_identity(source)
        if route == "redshift":
            return common_identity + self._redshift_execution_identity(source)
        raise SourceRouteError("sealed query route is unavailable")

    def _jdbc_execution_identity(self, source: dict[str, Any]) -> tuple[object, ...]:
        """Canonicalize every source field consumed to select a JDBC connection."""
        config = self._sources.parse_configuration(source) if self._sources is not None else {}
        engine = self._source_engine(source)
        port = config.get("port") or get_adapter(engine).default_port
        try:
            canonical_port: object = int(port)
        except (TypeError, ValueError):
            canonical_port = str(port or "")
        discovered = source.get("discoveredSchemas")
        if engine not in {"POSTGRESQL", "REDSHIFT"}:
            search_path: object = ""
        elif isinstance(discovered, list) and discovered:
            search_path = tuple(str(schema) for schema in discovered)
        else:
            search_path = str(config.get("schemaFilter") or config.get("schemaName") or "public")
        return (
            str(config.get("host") or ""),
            canonical_port,
            str(config.get("databaseName") or ""),
            str(config.get("credentialSecretArn") or ""),
            search_path,
        )

    def _redshift_execution_identity(self, source: dict[str, Any]) -> tuple[str, str]:
        """Canonicalize the workgroup and Glue database consumed by Redshift."""
        return (
            str(source.get("redshiftWorkgroup") or ""),
            self._redshift_database(source),
        )

    @staticmethod
    def _reference_signature(sql: str, dialect: str) -> tuple[frozenset[str], frozenset[str]] | None:
        try:
            parsed = cast(sqlglot.exp.Expression, sqlglot.parse_one(sql, read=dialect))
            tables = frozenset(table.name.lower() for table in real_tables(parsed))
            columns = frozenset(column.name.lower() for column in parsed.find_all(sqlglot.exp.Column) if column.name)
        except (sqlglot.errors.SqlglotError, RecursionError):
            return None
        return tables, columns

    async def execute(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str = "",
        params: dict[str, Any] | None = None,
        max_rows: int = 1000,
        timeout_seconds: int = 10,
    ) -> QueryResult:
        """Dispatch to the JDBC or Athena executor based on source cardinality.

        Direct JDBC (fast path) is chosen when ALL hold: a JDBC executor exists,
        an explicit single ``data_source_id`` is supplied, the SQL targets a
        single source (either fully qualified or all-bare-table), AND that
        source is a JDBC-capable DATABASE source (``has_jdbc_endpoint``).

        NL-to-SQL provides ``data_source_id`` resolved from OpenSearch class
        metadata (all retrieved hits agree on one source) — its SQL uses bare
        table names, which are unambiguous when the source is known.

        Fallback: when no data_source_id is provided but the namespace has
        exactly one DATABASE source with queryEngine=JDBC, bare-table SQL is
        routed to JDBC (covers namespaces not yet re-ingested with the
        data_source_id field in OpenSearch).
        """
        # JDBC fast path requires BOTH: a structurally single-source query (cheap
        # AST check) AND a confirmed JDBC-capable source (registry lookup — only
        # performed when the cheap check passes).
        resolved_source_id = data_source_id
        is_jdbc_candidate = self._source_db is not None and self._select_jdbc_candidate(sql, data_source_id)

        # The source record backing the JDBC decision, fetched ONCE and reused for
        # dialect resolution so the fast path does a single get_source DDB lookup.
        jdbc_source: dict[str, Any] | None = None

        # Fallback: for bare-table SQL with no explicit data_source_id, try to
        # resolve the namespace's sole DATABASE source for JDBC routing.
        # Guard: only attempt if SQL is actually bare-table — qualified
        # catalog.schema.table SQL cannot run on a single Postgres source.
        sole_source_resolved = False
        if (
            not is_jdbc_candidate
            and self._source_db is not None
            and self._sources
            and (not data_source_id or data_source_id == "default")
        ):
            catalogs_check, has_bare_table = self._catalog_analysis(sql)
            if has_bare_table and not catalogs_check:
                sole_source, sole_source_record = await self._resolve_sole_jdbc_source(namespace)
                if sole_source:
                    resolved_source_id = sole_source
                    is_jdbc_candidate = True
                    sole_source_resolved = True
                    jdbc_source = sole_source_record

        # _resolve_sole_jdbc_source already validated queryEngine=JDBC + queryable=True
        # AND handed back the source record, so skip the redundant _fetch_jdbc_source
        # DDB round-trip for that path. Otherwise fetch (and reuse) the record once.
        if is_jdbc_candidate and not sole_source_resolved:
            jdbc_source = await self._fetch_jdbc_source(namespace, resolved_source_id)
        # A source whose engine has no direct adapter (Snowflake, Oracle) must NOT
        # take the direct route: get_adapter would hand back the PostgreSQL fail-safe
        # and we would transpile Trino->postgres and execute it against the wrong
        # engine. Athena federation speaks Trino natively and is the route these
        # sources already take (queryEngine is ATHENA for them), so this is a
        # belt-and-braces guard against a stale queryEngine value on the record.
        use_jdbc = is_jdbc_candidate and jdbc_source is not None and self._engine_has_direct_route(jdbc_source)
        if use_jdbc:
            # Re-transpile VKG's Trino SQL to the source engine's dialect (see
            # _target_dialect_for_source).
            target_dialect = self._target_dialect_for_source(jdbc_source)
            try:
                transpiled_sql = sqlglot.transpile(sql, read="trino", write=target_dialect, identify=False)[0]
            except sqlglot.errors.SqlglotError as exc:
                # Catch transpilation failures specifically; a genuine bug must
                # surface. `sql` is post-substitution (potential PII), so log its
                # length and the error type only. Never forward untranspiled Trino
                # SQL to the JDBC engine: fall back to Athena, which runs it natively.
                logger.warning(
                    "jdbc_trino_transpile_failed_fallback_athena",
                    target_dialect=target_dialect,
                    sql_len=len(sql),
                    error_type=type(exc).__name__,
                )
                logger.info("composite_dispatch", route="athena_federation", data_source_id=data_source_id or "")
                return await self._athena.execute(
                    sql,
                    namespace=namespace,
                    data_source_id=data_source_id,
                    max_rows=max_rows,
                    timeout_seconds=timeout_seconds,
                )
            logger.info(
                "composite_dispatch",
                route="jdbc_direct",
                data_source_id=resolved_source_id,
                target_dialect=target_dialect,
            )
            # Namespace-scope authorization for the direct-JDBC route. The Athena
            # and Redshift executors each run this check internally, but the
            # direct-JDBC executor (source_db.execute) does not — it only enforces
            # SELECT-only + dangerous-function rules. Without this, a statement that
            # the router sends to JDBC (a 2-part schema.table, or a mixed
            # bare/qualified join) could reference a schema OUTSIDE the namespace's
            # authorized scope and execute unauthorized on the source credential.
            # Checked on the pre-transpile Trino SQL, which carries the qualifiers.
            discovered_schemas = jdbc_source.get("discoveredSchemas")
            discovered_list = discovered_schemas if isinstance(discovered_schemas, list) else []
            selected_source_schemas = frozenset(
                str(schema).lower() for schema in discovered_list if isinstance(schema, str)
            )
            # Original-case onboarded schemas (deduped case-insensitively), for the
            # rewrite below: PostgreSQL/Redshift compare a quoted identifier
            # case-sensitively, so a lowercased schema would miss a mixed-case
            # onboarded schema ("Sales").
            onboarded_schemas = tuple(
                {str(schema).lower(): str(schema) for schema in discovered_list if isinstance(schema, str)}.values()
            )
            # Refuse references to the source engine's system catalog on the
            # direct-JDBC route (see SQLFirewall.reject_engine_system_references).
            # Log the denial like the namespace-scope sibling below, without the SQL
            # (it can carry PII), so an operator can see a catalog-probe attempt.
            try:
                self._firewall.reject_engine_system_references(sql, dialect=target_dialect)
            except NamespaceSQLScopeError as exc:
                logger.warning(
                    "namespace_scope_denied",
                    route="jdbc_direct",
                    check="engine_system_catalog",
                    namespace=namespace,
                    data_source_id=resolved_source_id,
                    target_dialect=target_dialect,
                    reason=str(exc),
                )
                raise
            await self._authorize_qualified_references(sql, namespace, selected_source_schemas)
            # requires_namespace_scope_check skips the check above for all-bare SQL;
            # qualify bare tables on the transpiled statement that actually runs.
            executable_sql = self._qualify_bare_jdbc_tables(
                transpiled_sql,
                namespace=namespace,
                onboarded_schemas=onboarded_schemas,
                dialect=target_dialect,
            )
            # The scope check above read the statement as written; the qualification
            # step rewrites qualifiers, so decide it again on the text that runs, read
            # in the engine dialect. A rewritten qualifier is checked for being IN the
            # namespace rather than for being unchanged, which is what lets a
            # legitimate re-qualification through (the review's sealed-plan requirement).
            await self._authorize_qualified_references(
                executable_sql, namespace, selected_source_schemas, dialect=target_dialect
            )
            self._check_rendered_jdbc_sql(
                sql,
                executable_sql,
                dialect=target_dialect,
                namespace=namespace,
                data_source_id=resolved_source_id,
            )
            return await self._source_db.execute(  # type: ignore[union-attr]
                executable_sql,
                namespace=namespace,
                data_source_id=resolved_source_id,
                params=params,
                max_rows=max_rows,
                timeout_seconds=timeout_seconds,
            )

        # Glue/Iceberg sources that opted into Redshift execution
        # (queryEngine=REDSHIFT) route to the Redshift Serverless executor instead
        # of Athena. Only attempted when a Redshift executor is wired AND the
        # target source is confirmed Redshift-capable — otherwise falls through to
        # Athena (deployed default). Uses the same data_source_id the Athena path
        # would; the Redshift executor rewrites to `awsdatacatalog` 3-part names.
        catalogs, has_bare_table = self._catalog_analysis(sql)
        # Keep off Redshift anything it cannot address: Spectrum sees only
        # awsdatacatalog, so >=2 distinct catalogs go to Athena, as does a bare
        # table mixed with a catalog-qualified one (ambiguous, as for the JDBC path).
        # A single non-root catalog (``fedcat.sales.orders``) goes to Athena too:
        # the Redshift rewriter refuses it rather than retarget it at a same-named
        # root Glue database.
        redshift_addressable = (
            len(catalogs) < 2
            and not (has_bare_table and catalogs)
            and all(catalog.strip('"').lower() == AWS_DATA_CATALOG for catalog in catalogs)
        )
        if self._redshift is not None and redshift_addressable:
            redshift_source_id = await self._resolve_redshift_source(namespace, data_source_id)
            if redshift_source_id:
                logger.info("composite_dispatch", route="redshift_serverless", data_source_id=redshift_source_id)
                return await self._redshift.execute(
                    sql,
                    namespace=namespace,
                    data_source_id=redshift_source_id,
                    params=params,
                    max_rows=max_rows,
                    timeout_seconds=timeout_seconds,
                )
        # AthenaQueryExecutor.execute() takes no ``params`` kwarg (federation SQL is
        # fully materialized).
        logger.info("composite_dispatch", route="athena_federation", data_source_id=data_source_id or "")
        return await self._athena.execute(
            sql,
            namespace=namespace,
            data_source_id=data_source_id,
            max_rows=max_rows,
            timeout_seconds=timeout_seconds,
        )

    def _check_rendered_jdbc_sql(
        self,
        checked_sql: str,
        executable_sql: str,
        *,
        dialect: str,
        namespace: str,
        data_source_id: str,
    ) -> None:
        """Re-prove the grant, scope and catalog decisions on the text sent to the engine.

        The caller's grant, the namespace scope and the system-catalog check were
        decided on ``checked_sql`` (Trino, as written). The transpile and the
        bare-table step render it again, and a render can write a string argument
        back as SQL. Refuse the statement unless the text that runs reads nothing
        the checked text did not, and run the catalog check again on that text in
        the engine's own dialect.
        """
        try:
            self._firewall.require_render_within_checked_references(
                checked_sql, executable_sql, rendered_dialect=dialect
            )
            self._firewall.reject_engine_system_references(executable_sql, dialect=dialect, read=dialect)
        except (UnsafeSQLError, NamespaceSQLScopeError) as exc:
            logger.warning(
                "rendered_sql_denied",
                route="jdbc_direct",
                namespace=namespace,
                data_source_id=data_source_id,
                target_dialect=dialect,
                reason=str(exc),
            )
            raise

    async def _authorize_qualified_references(
        self,
        sql: str,
        namespace: str,
        selected_source_schemas: frozenset[str],
        dialect: str = "trino",
    ) -> None:
        """Deny qualified references outside ``namespace`` before the JDBC route runs.

        Mirrors ``AthenaQueryExecutor._authorize_qualified_references`` /
        ``RedshiftDataQueryExecutor._authorize_qualified_references`` so all three
        executor routes enforce the same namespace-scope boundary. Bare-table SQL
        stays on the source-resolved context and needs no extra lookup; any
        dot-qualified reference or table function can escape that context, so it is
        fail-closed on an unavailable source inventory. Default catalog is
        ``awsdatacatalog`` — the same normalization the Redshift route uses —
        because a direct-JDBC single source carries one implicit catalog.
        """
        if self._sources is None:
            return
        if not self._firewall.requires_namespace_scope_check(sql):
            return
        scope = await self._sources.sql_namespace_scope(namespace)
        if scope is None:
            raise NamespaceSQLScopeError("Unable to verify SQL references for the requested namespace")
        try:
            self._firewall.validate_namespace_sql_scope(
                sql,
                native_databases=scope.native_databases,
                federated_catalog_schemas=scope.federated_catalog_schemas,
                default_catalog=AWS_DATA_CATALOG,
                # The direct-JDBC connection supplies the catalog, so a bare
                # "schema.table" is authorized only when that schema belongs to
                # the selected source whose credentials will execute the query.
                # An explicit 3-part name is still checked catalog-strict.
                schema_only=True,
                selected_source_schemas=selected_source_schemas,
                dialect=dialect,
            )
        except NamespaceSQLScopeError as exc:
            logger.warning(
                "namespace_scope_denied",
                route="jdbc_direct",
                namespace=namespace,
                read_dialect=dialect,
                reason=str(exc),
                native_databases=sorted(scope.native_databases),
                federated_catalog_schemas=sorted(f"{c}.{d}" for c, d in scope.federated_catalog_schemas),
            )
            raise

    def _qualify_bare_jdbc_tables(
        self,
        sql: str,
        *,
        namespace: str,
        onboarded_schemas: tuple[str, ...],
        dialect: str,
    ) -> str:
        """Qualify bare table names to the source's onboarded schema, or refuse.

        On the direct-JDBC route an unqualified, non-CTE table name reaches the
        source engine with no schema, so the engine's ``search_path``
        (PostgreSQL/Redshift) or default-schema fallback (SQL Server) decides what
        it reads — which can be a relation OUTSIDE the onboarded schemas, including
        the engine's system catalog. This rewrites each bare non-CTE table to the
        source's onboarded schema when that is unambiguous (exactly one onboarded
        schema) and raises ``NamespaceSQLScopeError`` when it cannot be placed
        (zero or several onboarded schemas, with no per-table schema to choose
        one). It then re-parses and refuses if any bare non-CTE table remains, so
        the statement handed to the executor carries no unqualified relation.

        The bare tables come from ``qualifier_tables`` rather than ``real_tables``:
        a reference whose CTE binding differs between engines — ``WITH Orders
        AS (...) SELECT * FROM ORDERS`` (Postgres folds ``ORDERS`` onto the CTE,
        the strict rule reads it as a stored table), or a forward reference under
        ``WITH RECURSIVE`` — is refused rather than silently rewritten to the
        stored table. Already-qualified onboarded tables keep running.

        The onboarded schema is written in its ORIGINAL case and quoted, because
        PostgreSQL/Redshift compare a quoted identifier case-sensitively, so a
        mixed-case schema ("Sales") must be emitted exactly, not lowercased.

        MySQL pins the active database on the connection (``databaseName``), so a
        bare name there cannot leave the onboarded database; such sources are left
        unchanged (``dialect == "mysql"``) and scoped by the connection instead.
        """
        if dialect == "mysql":
            return sql
        try:
            parsed = sqlglot.parse_one(sql, read=dialect)
        except (sqlglot.errors.SqlglotError, RecursionError) as exc:
            logger.warning(
                "jdbc_bare_table_scope_parse_failed",
                namespace=namespace,
                route="jdbc_direct",
                sql_len=len(sql),
                error_type=type(exc).__name__,
            )
            raise NamespaceSQLScopeError("Unable to verify SQL references for the requested namespace") from exc
        if parsed is None:
            logger.warning("jdbc_bare_table_parse_empty", namespace=namespace, route="jdbc_direct")
            raise NamespaceSQLScopeError("Unable to verify SQL references for the requested namespace")

        try:
            scoped_tables = qualifier_tables(parsed)
        except QualificationError as exc:
            logger.warning("jdbc_bare_table_cte_ambiguous", namespace=namespace, route="jdbc_direct")
            raise NamespaceSQLScopeError(
                "SQL reference is not available in the requested namespace: a bare table name differs "
                "from a common table expression of the same name only in case or quoting (or names a "
                "later WITH RECURSIVE sibling); spell it exactly as the WITH clause does"
            ) from exc
        bare_tables = [t for t in scoped_tables if not t.catalog and not t.db]
        if not bare_tables:
            return sql

        bare_names = sorted({t.name for t in bare_tables})
        if len(onboarded_schemas) != 1:
            # Zero onboarded schemas, or several with no per-table schema to pick
            # one: the bare name cannot be placed, so refuse rather than let the
            # engine resolve it. Name the tables so the caller (and the NL->SQL
            # loop) knows which references to qualify.
            logger.warning(
                "jdbc_bare_table_unplaceable",
                namespace=namespace,
                route="jdbc_direct",
                onboarded_schema_count=len(onboarded_schemas),
                tables=bare_names,
            )
            refs = ", ".join(f'"{name}" (unqualified)' for name in bare_names)
            raise NamespaceSQLScopeError(
                f"SQL reference is not available in the requested namespace: {refs}; the selected source "
                f"has {len(onboarded_schemas)} onboarded schemas, so an unqualified table cannot be placed "
                "in one — qualify each table with the schema it belongs to"
            )
        (schema,) = onboarded_schemas
        for table in bare_tables:
            table.set("db", sqlglot.exp.to_identifier(schema, quoted=True))
        return self._render_qualified_jdbc_tables(parsed, dialect=dialect, namespace=namespace)

    @staticmethod
    def _render_qualified_jdbc_tables(
        parsed: sqlglot.exp.Expression,
        *,
        dialect: str,
        namespace: str,
    ) -> str:
        """Render and re-prove that every stored table remains qualified."""
        try:
            rewritten = parsed.sql(dialect=dialect)
        except (sqlglot.errors.SqlglotError, RecursionError) as exc:
            logger.warning(
                "jdbc_bare_table_rewrite_failed",
                namespace=namespace,
                route="jdbc_direct",
                error_type=type(exc).__name__,
            )
            raise NamespaceSQLScopeError("Unable to verify SQL references for the requested namespace") from exc

        # Re-check: the statement that runs must carry no unqualified non-CTE table.
        try:
            reparsed = sqlglot.parse_one(rewritten, read=dialect)
        except (sqlglot.errors.SqlglotError, RecursionError) as exc:
            logger.warning(
                "jdbc_bare_table_reparse_failed",
                namespace=namespace,
                route="jdbc_direct",
                error_type=type(exc).__name__,
            )
            raise NamespaceSQLScopeError("Unable to verify SQL references for the requested namespace") from exc
        if reparsed is None or any(not t.catalog and not t.db for t in real_tables(reparsed)):
            logger.warning("jdbc_bare_table_still_unqualified", namespace=namespace, route="jdbc_direct")
            raise NamespaceSQLScopeError("SQL reference is not available in the requested namespace")
        return rewritten

    def _select_jdbc_candidate(self, sql: str, data_source_id: str) -> bool:
        """Return True if ``sql`` is a single-source candidate for the JDBC path.

        True when:
        1. an explicit, resolvable ``data_source_id`` is supplied (the JDBC
           executor needs it to locate credentials); AND
        2. the statement does not span more than one catalog and carries no bare
           reference that could belong to a different source. Concretely, with an
           explicit source, ALL of these route to JDBC:
           a) every table qualified to the SAME single catalog (3-part,
              one catalog) — unambiguous catalog routing;
           b) every table two-part ``schema.table`` — one implicit (default)
              catalog, possibly several schemas of the one source; this is the
              form the schema-restore pass emits for a single-source query and it
              MUST stay on JDBC (its whole reason to exist);
           c) all tables bare — bare tables belong to the explicit source (the
              NL-to-SQL path, where retrieval provides the source externally);
           d) any mix of the above that still resolves to ≤1 catalog and no bare
              table alongside a catalog-qualified one.

        Only genuinely ambiguous SQL — two or more distinct catalogs, or a bare
        table mixed with catalog-qualified ones — routes to Athena federation.
        """
        if not data_source_id or data_source_id == "default":
            return False
        try:
            parsed = sqlglot.parse_one(sql, read="trino")
        except (sqlglot.errors.SqlglotError, RecursionError):
            return False
        if parsed is None or not list(real_tables(parsed)):
            # A table-free statement has no source identity to justify the
            # executor's JDBC transpile/schema/limit rewrites. Keep it on
            # Athena, whose preparation is sealed before final authorization.
            return False
        catalogs, has_bare_table = self._catalog_analysis(sql)
        # ≥2 distinct catalogs is genuinely cross-catalog → Athena.
        if len(catalogs) >= 2:
            return False
        # A bare table is unambiguous ONLY when nothing is catalog-qualified
        # (all-bare, single source). Bare mixed with a catalog is ambiguous.
        if has_bare_table:
            return len(catalogs) == 0
        # No bare tables and ≤1 catalog: single-source, JDBC-eligible. This is the
        # 3-part-single-catalog case AND the 2-part schema.table case (catalogs is
        # empty for the latter, which must NOT disqualify it).
        return True

    async def _fetch_jdbc_source(self, namespace: str, data_source_id: str) -> dict[str, Any] | None:
        """Return the source record IFF it is direct-JDBC capable AND queryable, else None.

        Source records set ``sourceType=DATABASE`` for BOTH Glue-federated and
        direct-JDBC sources — so sourceType does NOT discriminate. The authoritative
        signal is ``queryEngine`` (set by the control plane's _resolve_query_engine:
        ``JDBC`` only when a direct dialect exists — PostgreSQL, Redshift, MySQL,
        and SQL Server today (``jdbc.py:DIRECT_QUERY_ENGINES``) —
        else ``ATHENA``). We additionally require ``queryable is True`` and a
        non-leaving lifecycle. A Glue/S3 or Athena-engine source returns None so
        Athena can serve it; a missing, unavailable, not-yet-queryable, or leaving
        explicit source is refused rather than rerouted.

        Returns the fetched source dict so the caller can reuse it (e.g. to resolve
        the transpile dialect) WITHOUT a second DDB point read on the JDBC fast
        path. With no registry wired, no direct route is selected.
        """
        if self._sources is None:
            return None
        try:
            source = await self._sources.admission_source(namespace, data_source_id)
        except Exception as exc:
            logger.warning(
                "jdbc_endpoint_check_failed",
                namespace=namespace,
                data_source_id=data_source_id,
                error=type(exc).__name__,
                error_msg=str(exc),
            )
            raise SourceRouteError("source route is unavailable") from exc
        if not source:
            raise SourceRouteError("source route is unavailable")
        # A source being deleted must not answer, even while its row lingers with
        # queryable still set (the worker clears the row last). Refuse before the
        # queryable/queryEngine checks.
        if source.get("queryable") is not True or is_source_leaving(source):
            logger.info(
                "jdbc_source_not_queryable",
                namespace=namespace,
                data_source_id=data_source_id,
                status=source.get("status"),
            )
            raise SourceRouteError("source route is not queryable")
        # queryEngine is a str-enum serialized as "JDBC"/"ATHENA"; compare uppercased.
        query_engine = str(source.get("queryEngine", "")).upper()
        if query_engine == "JDBC":
            return source
        return None

    def _engine_has_direct_route(self, source: dict[str, Any] | None) -> bool:
        """True when the source's engine may be executed over direct JDBC.

        Reads the engine from the ``configuration`` JSON blob (same place
        :meth:`_target_dialect_for_source` reads it) and defers the decision to
        ``db_adapters.is_direct_query_engine`` — so the route choice and the
        engine->dialect mapping can never disagree about which engines are enabled.
        A source with no parseable engine keeps the historical behavior (the
        PostgreSQL default), matching ``get_adapter(None)``. That default is load
        bearing: a legacy direct-JDBC record whose ``configuration`` predates the
        ``engine`` key must keep taking the direct route, so this cannot be
        tightened to "unknown engine → no direct route" without rerouting those
        sources to Athena.

        A connector-backed sub-type with no ``engine`` member would answer True,
        but never reaches here: ``_fetch_jdbc_source`` requires
        ``queryEngine == "JDBC"``, which those sub-types never carry (pinned by a
        test).
        """
        if not source or self._sources is None:
            return False
        config = self._sources.parse_configuration(source)
        engine = str(config.get("engine", "")).upper()
        # Absent engine == legacy PostgreSQL source; get_adapter defaults the same way.
        return is_direct_query_engine(engine or "POSTGRESQL")

    def _target_dialect_for_source(self, source: dict[str, Any] | None) -> str:
        """Return the sqlglot write-dialect for an already-fetched JDBC source.

        VKG emits Trino SQL that we re-transpile to the source engine's dialect
        before direct JDBC execution. Engines diverge on constructs sqlglot
        rewrites per target (e.g. ``DATE_ADD`` -> ``ts + INTERVAL '1 DAY'`` for
        postgres, ``DATEADD(DAY, 1, ts)`` for redshift, ``DATE_ADD(ts, INTERVAL 1
        DAY)`` for mysql; ``LIMIT`` -> ``TOP`` for tsql), so a wrong-target
        transpile raises at execution time.

        The dialect comes from the per-engine adapter registry (the SAME
        ``get_adapter`` the direct executor uses), so the composite and executor
        never drift on the engine->dialect mapping. The source engine lives in the
        ``configuration`` JSON blob under the ``engine`` key. FAILS SAFE to
        ``"postgres"`` (the PostgreSQL adapter) for a missing source or an unknown
        engine.
        """
        if not source or self._sources is None:
            return "postgres"
        config = self._sources.parse_configuration(source)
        engine = str(config.get("engine", "")).upper()
        return get_adapter(engine).sqlglot_dialect

    @staticmethod
    def _is_redshift_routed(source: dict[str, Any]) -> bool:
        """A source routes to Redshift only when it opted in AND is queryable.

        The defining gate of ``_resolve_redshift_source``: ``queryEngine=REDSHIFT``
        (the opt-in) plus ``queryable is True`` (approved for serving). Anything
        else stays on Athena.
        """
        return str(source.get("queryEngine", "")).upper() == "REDSHIFT" and source.get("queryable") is True

    async def _resolve_redshift_source(self, namespace: str, data_source_id: str) -> str:
        """Resolve a Redshift-execution source id, or "" if none applies.

        Returns the source id when the target Glue source is confirmed
        ``queryEngine=REDSHIFT`` AND ``queryable is True`` — either the explicit
        ``data_source_id``, or the namespace's sole DATABASE source when no id was
        supplied. An explicit source that is missing, unavailable, not queryable,
        or leaving is refused. A non-Redshift source, missing registry, or
        unresolved implicit sole-source lookup returns "" for Athena.
        """
        if self._sources is None:
            return ""
        explicit_source = bool(data_source_id and data_source_id != "default")
        try:
            if explicit_source:
                source = await self._sources.admission_source(namespace, data_source_id)
            else:
                source = await self._sources.find_sole_database_source(namespace)
        except Exception as exc:
            logger.warning(
                "redshift_endpoint_check_failed",
                namespace=namespace,
                data_source_id=data_source_id,
                error=type(exc).__name__,
                error_msg=str(exc),
            )
            if explicit_source:
                raise SourceRouteError("source route is unavailable") from exc
            return ""
        # The Redshift-routing gate (opted-in + queryable). Anything else → "" → Athena.
        if not source:
            if explicit_source:
                raise SourceRouteError("source route is unavailable")
            return ""
        if source.get("queryable") is not True or is_source_leaving(source):
            if explicit_source:
                raise SourceRouteError("source route is not queryable")
            return ""
        if not self._is_redshift_routed(source):
            return ""
        # Return the resolved sourceId; never echo back a "default"/empty caller
        # value (that would re-trigger the executor's weaker sole-source lookup).
        return source.get("sourceId", "")

    async def _resolve_sole_jdbc_source(self, namespace: str) -> tuple[str, dict[str, Any] | None]:
        """Resolve the namespace's sole JDBC source for bare-table SQL routing.

        Returns ``(source_id, source_record)`` only when exactly one DATABASE source
        exists in the namespace AND it has queryEngine=JDBC and queryable=True. Returns
        ``("", None)`` if zero, multiple, or non-JDBC sources — Athena handles it. The
        source record is returned alongside the id so the caller can reuse it for
        dialect resolution WITHOUT a second DDB lookup on the JDBC fast path.
        """
        try:
            source = await self._sources.find_sole_database_source(namespace)
        except Exception as exc:
            logger.warning(
                "sole_jdbc_resolve_failed",
                namespace=namespace,
                error=type(exc).__name__,
                error_msg=str(exc),
            )
            return "", None
        if not source:
            return "", None
        if str(source.get("queryEngine", "")).upper() != "JDBC":
            return "", None
        if source.get("queryable") is not True:
            return "", None
        source_id = source.get("sourceId", "")
        if source_id:
            logger.info(
                "composite_sole_jdbc_resolved",
                namespace=namespace,
                source_id=source_id,
            )
        return source_id, source

    def _catalog_analysis(self, sql: str) -> tuple[set[str], bool]:
        """Return (distinct catalog prefixes, any-bare-table-present) for ``sql``.

        Uses the same CTE-aware stored-table oracle as final route admission.

        Only a THREE-part ``catalog.schema.table`` name carries a catalog: its
        first segment is the Athena catalog and is counted. A TWO-part
        ``schema.table`` name does NOT — its first segment is a schema and the
        catalog is the pinned default, so counting it as a catalog would make a
        single-source, multi-schema query look cross-catalog and misroute it off
        the direct-JDBC path onto Athena federation (which is exactly what the
        two-part form exists to avoid). A bare one-part name cannot be attributed
        to a catalog, so its presence makes catalog routing ambiguous and forces
        the Athena path. A two-part name is therefore neither: it counts toward no
        catalog and is not bare.
        """
        catalogs: set[str] = set()
        has_bare_table = False
        try:
            parsed = sqlglot.parse_one(sql, read="trino")
        except (sqlglot.errors.SqlglotError, RecursionError):
            return catalogs, has_bare_table
        if parsed is None:
            return catalogs, has_bare_table
        for table in real_tables(parsed):
            if table.catalog:
                catalogs.add(table.catalog)
            elif not table.db:
                has_bare_table = True
            # schema.table has one implicit catalog: neither.
        return catalogs, has_bare_table

    async def resolve_target_dialect(self, namespace: str, data_source_id: str = "") -> str:
        """Resolve the sqlglot dialect for NL→SQL generation from the namespace sources.

        Returns the target SQL dialect that should be used for LLM SQL generation,
        matching the dialect the composite executor will use for execution.

        Args:
            namespace: The namespace to resolve sources for.
            data_source_id: Optional explicit source ID; when provided and resolvable,
                its engine's dialect is returned. When absent or unresolvable, falls
                back to sole-source resolution.

        Returns:
            A sqlglot dialect string (e.g. "postgresql", "athena"). Returns "athena"
            for cross-source/Glue/ambiguous cases, and the source engine's dialect
            when a single JDBC source is resolved.
        """
        if not self._sources:
            return "athena"

        if data_source_id and data_source_id != "default":
            source = await self._fetch_jdbc_source(namespace, data_source_id)
            if source:
                return self._target_dialect_for_source(source)

        _, sole_source = await self._resolve_sole_jdbc_source(namespace)
        if sole_source:
            return self._target_dialect_for_source(sole_source)

        return "athena"

    async def resolve_table_placements(
        self, namespace: str, table_sources: dict[str, str]
    ) -> dict[str, tuple[str, str]]:
        """Bare table name -> ``(source_id, Glue database)``, so NL→SQL can show and route it.

        Delegates to :meth:`SourcesRegistry.table_placements`; ``{}`` (prompt and
        routing unchanged) when no registry is wired or the namespace holds < 2
        Glue databases.
        """
        if not self._sources or not hasattr(self._sources, "table_placements"):
            return {}
        return await self._sources.table_placements(namespace, table_sources)

    async def resolve_same_name_databases(self, namespace: str, tables: list[str]) -> dict[str, dict[str, str]]:
        """Table name -> ``{Glue database: source_id}`` for names two or more of the namespace's databases hold.

        Delegates to :meth:`SourcesRegistry.same_name_databases`; ``{}`` (routing
        unchanged) when no registry is wired or the namespace holds < 2 Glue
        databases.
        """
        if not self._sources or not hasattr(self._sources, "same_name_databases"):
            return {}
        return await self._sources.same_name_databases(namespace, tables)

    async def health_check(self) -> dict[str, Any]:
        """Aggregate the Athena, JDBC and Redshift executor health into one dict."""
        athena_health = await self._athena.health_check()
        health: dict[str, Any] = {"status": athena_health.get("status", "unknown"), "athena": athena_health}
        if self._source_db is not None:
            health["source_db"] = await self._source_db.health_check()
        if self._redshift is not None:
            health["redshift"] = await self._redshift.health_check()
        return health

    async def close(self) -> None:
        """Close the wrapped executors, logging (not raising) any close errors."""
        for executor in (self._athena, self._source_db, self._redshift):
            close_fn = getattr(executor, "close", None)
            if close_fn and callable(close_fn):
                try:
                    await close_fn()
                except Exception:
                    logger.warning("composite_close_error", executor=type(executor).__name__)
