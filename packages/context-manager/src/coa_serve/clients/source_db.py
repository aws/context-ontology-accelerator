# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Source database query executor — QueryExecutor implementation.

Executes authorized SQL against source databases on the direct-JDBC path.
- Single-source queries → direct JDBC (per-engine adapter)
- Cross-source queries → Athena federation (handled by the composite executor)

Engine support is pluggable: every engine-specific decision (driver, sqlglot
dialect, session settings, row-limit idiom) lives in a per-engine adapter under
``clients/db_adapters/``. This module owns only the engine-agnostic
orchestration — credential resolution, connection cache, firewall gating, and
result assembly. It resolves ONE adapter via ``get_adapter(engine_type)`` and
delegates; there are no engine ``if`` branches here. Supported engines today:
PostgreSQL + Redshift (asyncpg), MySQL (aiomysql), SQL Server (python-tds).

Credentials resolved from Secrets Manager via data source config in DynamoDB.

Error handling: Protocol methods raise on failure. Only health_check()
is exception-safe and returns a status dict.

Security:
- Only SELECT statements allowed (DDL/DML rejected via sqlglot AST check).
- Dangerous functions blocked by the SQL firewall.
- Secret ARN validated against expected pattern before fetching.
- Statement timeout validated (1-300s max, default 10s) and enforced per engine.
- Namespace validation enforced at entry point.

Authorization contract:
- Cedar authorization / namespace access checks are the responsibility of the
  orchestration layer BEFORE calling execute() (see step_ids T1_AUTHORIZE /
  T2_SQL_AUTHORIZE). This module enforces SQL-level safety only.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import boto3
import structlog
from coa_common import resolve_region, sync_boto_config
from coa_common.secret_binding import check_secret_namespace_binding

from ..tier2.sql_firewall import SQLFirewall
from .base import QueryResult, instrumented
from .db_adapters import DBCredentials, EngineAdapter, get_adapter
from .db_adapters.base import ConnHandle
from .live_columns import SEARCH_PATH_QUERY, check_live_columns, information_schema_query
from .sent_text import check_sent_text
from .sources_registry import SourcesRegistry

logger = structlog.get_logger(__name__)


# Upper bound for per-query statement_timeout (seconds); prevents runaway queries
MAX_TIMEOUT_SECONDS = 300
# Max cached connection handles (LRU eviction); one per namespace:data_source pair.
# The value is an opaque handle (a SQLAlchemy engine for asyncpg/aiomysql, resolved
# credentials for python-tds), so it is a connection cache, not strictly engines.
MAX_CONN_CACHE_SIZE = 20
# Max age (seconds) of a cached connection handle before it is re-resolved. A
# renewal re-runs the namespace→secret binding check in _resolve_credentials, so
# removing this namespace from the secret's `<prefix>:namespace` tag stops its
# direct-JDBC queries within this window even in an AgentCore session that had
# already connected (a cache hit otherwise skips the check until the session
# ends). A new session re-resolves from the first query, so it is refused at once.
_CONN_CACHE_TTL_S = float(os.environ.get("SERVE_JDBC_CONN_CACHE_TTL_S", "300") or "300")
# Engines that read ``alias.name`` as a call on the row when it is not a column.
_LIVE_COLUMN_ENGINES = frozenset({"POSTGRESQL", "REDSHIFT"})


# Thread pool size for running synchronous DB/secrets calls off the async event loop
_DB_THREAD_POOL_SIZE = 5

_EXECUTOR = ThreadPoolExecutor(max_workers=_DB_THREAD_POOL_SIZE, thread_name_prefix="source-db")

# Validates Secrets Manager ARN format before fetching credentials
_SECRET_ARN_PATTERN = re.compile(r"^arn:aws:secretsmanager:[a-z0-9-]+:\d{12}:secret:.+")

# Allowed characters for namespace identifiers (alphanumeric, hyphens, underscores)
_NAMESPACE_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")

# Valid unquoted PostgreSQL/Redshift identifier, used to validate a schema token
# before it is interpolated into the search_path resolution below (defense in
# depth — the identifier is interpolated into a non-parameterizable SET inside the
# PostgreSQL adapter).
_SCHEMA_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

_firewall = SQLFirewall()


def _resolve_search_path(item: dict[str, Any], config: dict[str, Any], engine_type: str) -> str:
    """Resolve the search_path schema(s) for a JDBC source (PostgreSQL/Redshift).

    Engines without a search_path concept receive an empty value and do not
    apply PostgreSQL identifier rules to their metadata.

    Priority:
      1. ``discoveredSchemas`` (authoritative — the schemas the scan found and
         ingested; a plain identifier list). Multiple schemas are joined so
         unqualified names resolve across all of them.
      2. ``schemaFilter``, else ``schemaName`` — returned as configured (an
         adapter rejects a glob).
      3. ``public`` — default.

    Every discovered schema must be a valid identifier. Reject corrupted or
    partially valid metadata instead of silently changing the authoritative
    search path.
    """
    if engine_type not in {"POSTGRESQL", "REDSHIFT"}:
        return ""

    discovered = item.get("discoveredSchemas")
    if discovered is not None and not isinstance(discovered, list):
        raise ValueError("discoveredSchemas must be a list of schema identifiers")
    discovered = discovered or []
    if discovered:
        if any(not isinstance(schema, str) or not _SCHEMA_IDENTIFIER_PATTERN.match(schema) for schema in discovered):
            raise ValueError("discoveredSchemas contains an invalid schema identifier")
        return ", ".join(discovered)
    fallback = config.get("schemaFilter") or config.get("schemaName") or "public"
    if not isinstance(fallback, str):
        raise ValueError("configured schema must be a string")
    return fallback


class SourceDBQueryExecutor:
    """Direct-JDBC query executor: engine-agnostic orchestration over adapters.

    Requires a DynamoDB table (data_sources_table) that stores connection configs
    (JDBC endpoint, secret ARN) keyed by namespace and data source ID. Per-engine
    connection/dialect/session behavior is delegated to an ``EngineAdapter``.
    """

    def __init__(
        self,
        data_sources_table: str | None = None,
        region: str | None = None,
        sources_registry: SourcesRegistry | None = None,
    ):
        """Configure the data-sources table, region, and sources registry.

        Args:
            data_sources_table: DynamoDB table with per-namespace connection
                configs. Defaults to the ``DATA_SOURCES_TABLE`` env var.
            region: AWS region. Defaults to the resolved region.
            sources_registry: Pre-built registry; created from the table name when omitted.

        Raises:
            ValueError: If no data-sources table is provided via arg or env var.
        """
        self._table_name = data_sources_table or os.environ.get("DATA_SOURCES_TABLE", "")
        self._region = region or resolve_region()
        if not self._table_name:
            raise ValueError("data_sources_table must be provided via constructor arg or DATA_SOURCES_TABLE env var")
        self._sources = sources_registry or SourcesRegistry(
            table_name=self._table_name, region=self._region, executor=_EXECUTOR
        )
        self._secrets = boto3.client("secretsmanager", region_name=self._region, config=sync_boto_config())
        # Cached connection handle per "namespace:data_source" key. The value is
        # whatever the engine's adapter returns from open_connection (a SQLAlchemy
        # AsyncEngine for asyncpg/aiomysql, the resolved credentials for SQL
        # Server); the executor treats it as opaque and only ever hands it back to
        # the same adapter (tracked in _adapter_cache).
        self._conn_cache: OrderedDict[str, ConnHandle] = OrderedDict()
        # Adapter per cache key, in lockstep with _conn_cache — decides how the
        # handle is used and disposed.
        self._adapter_cache: dict[str, EngineAdapter] = {}
        # search_path schema per cache key (in lockstep with _conn_cache).
        self._schema_cache: dict[str, str] = {}
        # sqlglot read-dialect per cache key (in lockstep with _conn_cache). Used to
        # parse the already-transpiled SQL for firewall re-validation and limit
        # injection with the engine's own dialect.
        self._dialect_cache: dict[str, str] = {}
        self._source_fingerprint_cache: dict[str, tuple[object, ...]] = {}
        # Monotonic creation time per cache key (in lockstep with _conn_cache), for
        # the _CONN_CACHE_TTL_S expiry that forces a binding re-check on renewal.
        self._conn_created_at: dict[str, float] = {}
        self._cache_lock = asyncio.Lock()

    async def close(self) -> None:
        """Dispose all cached connections and release resources."""
        async with self._cache_lock:
            for key, conn in self._conn_cache.items():
                adapter = self._adapter_cache.get(key)
                if adapter is not None:
                    # Continue closing every connection even if one close() raises,
                    # so a single failure can't leak the remaining pooled engines.
                    try:
                        await adapter.close(conn)
                    except Exception as exc:
                        logger.warning("source_db_close_failed", cache_key=key, error=str(exc))
            self._conn_cache.clear()
            self._adapter_cache.clear()
            self._schema_cache.clear()
            self._dialect_cache.clear()
            self._source_fingerprint_cache.clear()
            self._conn_created_at.clear()

    @instrumented("source_db")
    async def execute(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str,
        params: dict[str, Any] | None = None,
        max_rows: int = 1000,
        timeout_seconds: int = 10,
    ) -> QueryResult:
        """Execute read-only SQL against the source's direct-JDBC connection.

        Validates the namespace and SQL, resolves the engine's adapter, injects a
        dialect-aware row cap, and runs the query via that adapter (asyncpg for
        PostgreSQL/Redshift, aiomysql for MySQL, python-tds for SQL Server).

        Raises:
            ValueError: If ``timeout_seconds`` is out of range or namespace is invalid.
            UnsafeSQLError: If the SQL fails firewall validation.
        """
        return await self._execute(
            sql,
            namespace=namespace,
            data_source_id=data_source_id,
            params=params,
            max_rows=max_rows,
            timeout_seconds=timeout_seconds,
        )

    @instrumented("source_db")
    async def _execute_admitted(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str,
        admitted_source: dict[str, Any],
        source_fingerprint: tuple[object, ...] | None,
        params: dict[str, Any] | None = None,
        max_rows: int = 1000,
        timeout_seconds: int = 10,
    ) -> QueryResult:
        """Execute using the exact source record admitted by the final route check."""
        return await self._execute(
            sql,
            namespace=namespace,
            data_source_id=data_source_id,
            admitted_source=admitted_source,
            source_fingerprint=source_fingerprint,
            params=params,
            max_rows=max_rows,
            timeout_seconds=timeout_seconds,
        )

    async def _execute(
        self,
        sql: str,
        *,
        namespace: str,
        data_source_id: str,
        admitted_source: dict[str, Any] | None = None,
        source_fingerprint: tuple[object, ...] | None = None,
        params: dict[str, Any] | None = None,
        max_rows: int = 1000,
        timeout_seconds: int = 10,
    ) -> QueryResult:
        """Shared execution body for ordinary and route-sealed JDBC calls."""
        start = time.perf_counter()

        if not isinstance(timeout_seconds, int) or timeout_seconds <= 0 or timeout_seconds > MAX_TIMEOUT_SECONDS:
            raise ValueError(f"timeout_seconds must be 1-{MAX_TIMEOUT_SECONDS}, got {timeout_seconds}")

        self._validate_namespace(namespace)

        # Fast, dialect-independent safety gate FIRST: reject non-SELECT / blocked
        # statement types before any DDB/engine work, so a dangerous statement never
        # triggers a source lookup (preserves fail-fast + avoids wasted round-trips).
        _firewall.check_statement_type(sql)

        # Resolve the connection + adapter + dialect atomically so a concurrent
        # close()/eviction can't leave us with a connection but a missing
        # schema/dialect. The SQL arriving here was already transpiled to the
        # engine's dialect by the composite executor, so the deeper parse-based
        # firewall checks and limit injection parse with that same dialect.
        adapter, conn, schema, dialect = await self._get_connection(
            namespace,
            data_source_id,
            admitted_source=admitted_source,
            source_fingerprint=source_fingerprint,
        )

        _firewall.validate(sql, dialect=dialect)

        # Cap at max_rows + 1 so a result of EXACTLY max_rows is distinguishable
        # from a truly truncated one: only > max_rows means rows were dropped. A
        limited_sql = adapter.inject_limit(sql, max_rows + 1)
        if limited_sql != sql:
            _firewall.validate(limited_sql, dialect=dialect)
            _firewall.require_render_within_checked_references(
                sql, limited_sql, checked_dialect=dialect, rendered_dialect=dialect
            )

        if adapter.engine_type in _LIVE_COLUMN_ENGINES:
            # PostgreSQL and Redshift read ``alias.name`` as a call on the row when the
            # table has no such column; check names on restricted tables against the
            # engine's live columns, on this connection, right before the statement runs.
            async def fetch(tables: list[tuple[str, str]]) -> list[tuple[str, str, str]]:
                catalog_sql, catalog_params = information_schema_query(tables)
                found, _ = await adapter.run(conn, catalog_sql, catalog_params, timeout_seconds, schema)
                return [(row["table_schema"], row["table_name"], row["column_name"]) for row in found]

            async def fetch_search_path() -> Any:
                found, _ = await adapter.run(conn, SEARCH_PATH_QUERY, None, timeout_seconds, schema)
                return next(iter(found[0].values())) if found else []

            await check_live_columns(
                limited_sql, dialect=dialect, search_path=schema, fetch=fetch, fetch_search_path=fetch_search_path
            )

        # The LAST grant and system-catalog decisions, on the exact bytes handed to
        # the adapter below. Everything above this line decided on a text that a
        # later render could still change: the transpile upstream, and the row cap
        # just above. This is the review's sent-text requirement: the text the final
        # checks read IS the text that runs.
        check_sent_text(
            limited_sql, dialect=dialect, namespace=namespace, route="jdbc_direct", data_source_id=data_source_id
        )

        rows, columns = await adapter.run(conn, limited_sql, params, timeout_seconds, schema)

        truncated = len(rows) > max_rows
        capped_rows = rows[:max_rows]
        duration_ms = int((time.perf_counter() - start) * 1000)

        logger.info(
            "query_executed",
            namespace=namespace,
            data_source_id=data_source_id,
            engine=adapter.engine_type,
            duration_ms=duration_ms,
            row_count=len(capped_rows),
            truncated=truncated,
        )

        return QueryResult(
            rows=capped_rows,
            columns=columns,
            row_count=len(capped_rows),
            truncated=truncated,
            duration_ms=duration_ms,
            sql=limited_sql,
        )

    async def health_check(self) -> dict[str, Any]:
        """Probe DynamoDB sources-table connectivity; returns a status dict, never raises."""
        if not self._sources.available:
            return {"status": "error", "detail": "Sources table not configured"}
        try:
            await self._sources.lookup_source("health-check", "ping")
            return {"status": "ok", "table": self._table_name}
        except Exception:
            return {"status": "error", "detail": "DDB connectivity check failed"}

    def _validate_namespace(self, namespace: str) -> None:
        if not _NAMESPACE_PATTERN.fullmatch(namespace):
            raise ValueError(f"Invalid namespace format: {namespace!r}")

    async def _get_connection(
        self,
        namespace: str,
        data_source_id: str,
        *,
        admitted_source: dict[str, Any] | None = None,
        source_fingerprint: tuple[object, ...] | None = None,
    ) -> tuple[EngineAdapter, ConnHandle, str, str]:
        """Return the cached ``(adapter, connection, schema, sqlglot_dialect)``.

        All four are returned together (never via a second cache lookup) so a
        concurrent close()/eviction cannot leave the caller with a connection but
        a missing adapter/schema/dialect. The engine's adapter owns connection
        creation, so this method is engine-agnostic.
        """
        cache_key = f"{namespace}:{data_source_id}"

        if (
            cache_key in self._conn_cache
            and self._conn_fresh(cache_key)
            and self._cache_matches_fingerprint(cache_key, source_fingerprint)
        ):
            self._conn_cache.move_to_end(cache_key)
            return (
                self._adapter_cache[cache_key],
                self._conn_cache[cache_key],
                self._schema_cache.get(cache_key, ""),
                self._dialect_cache.get(cache_key, "postgres"),
            )

        async with self._cache_lock:
            if (
                cache_key in self._conn_cache
                and self._conn_fresh(cache_key)
                and self._cache_matches_fingerprint(cache_key, source_fingerprint)
            ):
                self._conn_cache.move_to_end(cache_key)
                return (
                    self._adapter_cache[cache_key],
                    self._conn_cache[cache_key],
                    self._schema_cache.get(cache_key, ""),
                    self._dialect_cache.get(cache_key, "postgres"),
                )

            # A stale entry (past _CONN_CACHE_TTL_S) is disposed and re-resolved,
            # so the binding check in _resolve_credentials runs again on renewal.
            if cache_key in self._conn_cache:
                await self._dispose_cache_entry(cache_key)

            creds = (
                await self._resolve_credentials(namespace, data_source_id, admitted_source)
                if admitted_source is not None
                else await self._resolve_credentials(namespace, data_source_id)
            )
            adapter = get_adapter(creds.engine_type)
            conn = await adapter.open_connection(creds)

            self._adapter_cache[cache_key] = adapter
            self._conn_cache[cache_key] = conn
            self._schema_cache[cache_key] = creds.schema
            self._dialect_cache[cache_key] = adapter.sqlglot_dialect
            if source_fingerprint is not None:
                self._source_fingerprint_cache[cache_key] = source_fingerprint
            else:
                self._source_fingerprint_cache.pop(cache_key, None)
            self._conn_created_at[cache_key] = time.monotonic()

            if len(self._conn_cache) > MAX_CONN_CACHE_SIZE:
                # Evict the LRU entry (the oldest key) through the shared disposer so
                # the five per-key caches stay in lockstep and the best-effort close
                # lives in one place. Its close failure must not reach the caller
                # opening a NEW connection — _dispose_cache_entry logs and swallows it.
                await self._dispose_cache_entry(
                    next(iter(self._conn_cache)), close_event="source_db_evict_close_failed"
                )

        return adapter, conn, creds.schema, adapter.sqlglot_dialect

    def _conn_fresh(self, cache_key: str) -> bool:
        """Whether the cached handle for ``cache_key`` is within _CONN_CACHE_TTL_S."""
        created = self._conn_created_at.get(cache_key)
        if created is None:
            return False
        return (time.monotonic() - created) < _CONN_CACHE_TTL_S

    def _cache_matches_fingerprint(self, cache_key: str, source_fingerprint: tuple[object, ...] | None) -> bool:
        """Whether a cached handle was created for the admitted source identity."""
        return source_fingerprint is None or self._source_fingerprint_cache.get(cache_key) == source_fingerprint

    async def _dispose_cache_entry(self, cache_key: str, close_event: str = "source_db_stale_close_failed") -> None:
        """Drop one cache entry and close its connection (best effort). Lock held by caller.

        A close() failure is swallowed and logged under ``close_event`` rather than
        reaching the caller: the caller is either opening an unrelated NEW connection
        (eviction) or re-resolving this one (renewal), and neither should fail
        because a stale handle would not close.
        """
        conn = self._conn_cache.pop(cache_key, None)
        adapter = self._adapter_cache.pop(cache_key, None)
        self._schema_cache.pop(cache_key, None)
        self._dialect_cache.pop(cache_key, None)
        self._source_fingerprint_cache.pop(cache_key, None)
        self._conn_created_at.pop(cache_key, None)
        if adapter is not None and conn is not None:
            try:
                await adapter.close(conn)
            except Exception as exc:
                logger.warning(close_event, cache_key=cache_key, error=str(exc))

    async def _resolve_credentials(
        self, namespace: str, data_source_id: str, admitted_source: dict[str, Any] | None = None
    ) -> DBCredentials:
        loop = asyncio.get_running_loop()

        item = (
            admitted_source
            if admitted_source is not None
            else await self._sources.get_source(namespace, data_source_id)
        )
        if not item:
            raise ValueError(f"Data source not found: {namespace}/{data_source_id}")

        config = SourcesRegistry.parse_configuration(item)
        engine_type = str(config.get("engine", "POSTGRESQL")).upper()

        # Connection metadata comes from the DDB configuration blob (set at
        # onboarding time). The secret is only for authentication credentials.
        host = config.get("host")
        # Port falls back to the engine's default (3306 MySQL, 1433 SQL Server,
        # 5432 PostgreSQL, 5439 Redshift) when the config omits it.
        port = config.get("port") or get_adapter(engine_type).default_port
        database = config.get("databaseName")
        if not host or not port or not database:
            raise ValueError(
                f"Incomplete connection config for {namespace}/{data_source_id}: "
                f"host={bool(host)}, port={bool(port)}, databaseName={bool(database)}"
            )

        secret_arn = config.get("credentialSecretArn")
        if not secret_arn:
            raise ValueError(f"Missing credentialSecretArn for {namespace}/{data_source_id}")
        if not _SECRET_ARN_PATTERN.match(secret_arn):
            raise ValueError(f"Invalid secret ARN format for {namespace}/{data_source_id}")

        # Re-check the secret's namespace binding before reading it, applying the
        # same rule registration and scans apply (coa_common.secret_binding). The
        # stored IAM condition names the namespace of the last scan that reached
        # the grant, not of this request, so a shared or re-bound secret can keep
        # the grant alive for a namespace removed from the tag; this is the only
        # per-request check on the direct-JDBC path. DescribeSecret-only — it never
        # reads the value — and it runs on every cache miss and on every renewal
        # (see _CONN_CACHE_TTL_S). A cross-account secret returns ok (authorized by
        # its own resource policy); a refusal stops the read here, before the value
        # is ever fetched. Resolve the namespace to its UUID: the tag lists UUIDs.
        namespace_uuid = await self._sources.resolve_namespace_uuid(namespace)
        verdict = await loop.run_in_executor(
            _EXECUTOR,
            lambda arn=secret_arn, ns=namespace_uuid: check_secret_namespace_binding(arn, ns),
        )
        if not verdict.ok:
            logger.warning(
                "source_db_secret_binding_refused",
                namespace=namespace,
                data_source_id=data_source_id,
                reason=verdict.reason,
                retryable=verdict.retryable,
            )
            if verdict.retryable:
                # The binding could not be VERIFIED because of a transient AWS
                # failure (a throttled, timed-out or unreachable DescribeSecret, or
                # an unresolved deployment account) — not because the tag stopped
                # listing this namespace. Fail closed for this request, but as a
                # retryable error: a PermissionError here would read to the operator
                # as a misconfigured tag and would recur on every TTL renewal while
                # the tag is in fact fine.
                raise RuntimeError(
                    f"Could not verify credential secret binding for {namespace}/{data_source_id} "
                    f"(temporary AWS error, retry): {verdict.message} [{verdict.reason}]"
                )
            raise PermissionError(
                f"Credential secret is not bound to namespace {namespace}/{data_source_id}: "
                f"{verdict.message} [{verdict.reason}]"
            )

        schema = _resolve_search_path(item, config, engine_type)
        secret_response = await loop.run_in_executor(
            _EXECUTOR,
            lambda arn=secret_arn: self._secrets.get_secret_value(SecretId=arn),
        )

        try:
            raw = json.loads(secret_response["SecretString"])
            return DBCredentials(
                username=raw["username"],
                password=raw["password"],
                host=host,
                port=int(port),
                database=database,
                schema=schema,
                engine_type=engine_type,
            )
        except (json.JSONDecodeError, KeyError, ValueError):
            raise ValueError(f"Failed to parse credentials for {namespace}/{data_source_id}") from None
