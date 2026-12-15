# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""VKG Translation & Query Execution — Tier 2 resolution pipeline.

Chains: SPARQL -> VKG translate -> SQL Firewall -> Query Execute.
Records trace steps for each stage with timing and status.

Executor dispatch (single-vs-cross-source): executor SELECTION is
delegated to the injected ``QueryExecutor``. Production (main.py) injects a
``CompositeQueryExecutor`` that routes single-source queries (one catalog, all
tables qualified, source confirmed JDBC-capable via the has_jdbc_endpoint gate)
to direct JDBC (SourceDBQueryExecutor) and everything else — cross-source,
Glue-native, ambiguous, or with JDBC disabled — to Athena federation.

Data-source RESOLUTION: ``_resolve_data_source`` /
``_infer_data_source`` resolve a ``data_source_id`` (explicit caller id -> VKG
``datasourceRouting`` -> table-prefix heuristic) that is passed into
``executor.execute(...)``; the composite/Athena use it for routing and
per-source catalog/schema lookup (athena.py ``_resolve_catalog_and_database``).
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import sqlglot
import structlog

from ...clients.base import QueryExecutor, QueryResult, unknown_column
from ...clients.ttl_cache import TtlLruCache
from ...clients.vkg import SparqlProjection, VKGClient, VKGResult, VKGUnavailableError
from ...identity import display_principal
from ...served_version import VERSION_RE, ServedVersionReader
from ...trace import client_error_detail
from ..sql_firewall import (
    FirewallResult,
    SQLFirewall,
    UnsafeSQLError,
    masked_sql,
    tables_visible_to,
    truncate_for_log,
)
from ..table_qualifier import SourceLookup, distinct_datasources, prepare_execution_sql, real_tables

logger = structlog.get_logger(__name__)

#: ``Tier2Result.error`` when the VKG compiled against another ontology version than
#: the one Neptune serves (a reload still in progress, or one that failed).
VKG_VERSION_SKEW = "vkg_version_skew"

#: ``Tier2Result.error`` when the translation reads no table (:func:`reads_no_table`) and the
#: caller asked ``resolve`` to refuse it.
VKG_NO_MAPPING = "vkg_no_mapping"

#: ``Tier2Result.error`` when the engine refused the SQL for reading a column its table does not
#: have: a re-scan removed it while the deployed version still maps it. Not a translation problem,
#: so the code holds no "vkg" (the Ontop strategy asks the model for another query on those).
QUERY_COLUMN_MISSING = "query_column_missing"

_EMPTY_PLAN = re.compile(r"^EMPTY \[", re.MULTILINE)

# How long a confirmed version skew is kept per namespace (:meth:`VKGTranslator.known_skew`):
# short, so Ontop answers again within this long of the VKG loading the deployed version.
_SKEW_TTL_S = 30.0
_SKEW_NAMESPACES = 512


def reads_no_table(vkg_result: VKGResult) -> bool:
    """Whether the VKG answered what Ontop returns for a query that no table mapping matches.

    Ontop proves such a query empty from the mappings alone. It returns its empty plan (``ans1(x)``
    then ``EMPTY [x]``), which holds no SQL, so the VKG passes it on as it is; for an aggregate it
    returns the one-row placeholder ``SELECT 1 AS uselessVariable FROM (SELECT 1) AS tdummy`` instead,
    the aggregate's value a constant in its plan (both measured on Ontop 5.5.0). Neither reads a
    table. An ``ASK`` over a mapped class also selects ``uselessVariable``, from that class's table.
    """
    if vkg_result.source_table_refs:
        return False
    sql = vkg_result.sql
    return bool(_EMPTY_PLAN.search(sql)) or ("uselessVariable" in sql and "tdummy" in sql)


def _missing_column(error: Exception, sql: str) -> MissingColumn | None:
    """The column ``sql`` failed on because its table does not have it, read from ``error``; else ``None``.

    The table is the one the alias or table name in front of the column stands for in ``sql``,
    the statement handed to the executor. Best effort: it stays ``None`` when the engine wrote no
    name, or when ``sql`` gives that name to no table or to more than one (an executor can rename
    an alias before the statement runs).
    """
    found = unknown_column(error)
    if found is None:
        return None
    qualifier, column = found
    return MissingColumn(column=column, table=_aliased_table(sql, qualifier) if qualifier else None)


def _aliased_table(sql: str, name: str) -> str | None:
    """The one table ``name`` stands for in ``sql`` (as Trino, ignoring case), else ``None``."""
    try:
        parsed = sqlglot.parse_one(sql, read="trino")
        tables = {t.name for t in real_tables(parsed) if t.alias_or_name.lower() == name.lower()}
    except Exception:  # noqa: BLE001 - the column is still named without its table
        return None
    return tables.pop() if len(tables) == 1 else None


_MAX_RULE_CHARS = 200


def _log_rejection(sql: str, namespace: str, *, kind: str, rule: str) -> None:
    """Log a firewall rejection of Ontop-compiled SQL so its rule can be found and fixed.

    ``kind`` is ``unsafe`` (any ``UnsafeSQLError`` from the firewall's safety
    checks, ``SQLFirewall.validate``) or ``denied`` (the grant or policy refused it).
    The SQL is logged with its strings, numbers and comments masked
    (:func:`masked_sql`); identifiers stay. ``shape_sha256`` is the first 16 hex
    characters of a SHA-256 over the whole masked SQL (before it is cut for the
    log), so it groups statements that differ only in their values and cannot be
    used to confirm a guessed value. Logs only: the trace a caller can see carries
    neither the rule nor the SQL. Never raises: it is diagnostics and must not
    change the result.
    """
    try:
        full = masked_sql(sql)
        logger.warning(
            "tier2_vkg_firewall_rejected",
            namespace=namespace,
            kind=kind,
            rule=rule[:_MAX_RULE_CHARS],
            sql_masked=truncate_for_log(full),
            sql_len=len(sql),
            shape_sha256=hashlib.sha256(full.encode()).hexdigest()[:16],
        )
    except Exception as exc:  # noqa: BLE001 — a logging failure must not change the firewall's result
        logger.warning("tier2_vkg_firewall_log_failed", namespace=namespace, error_type=type(exc).__name__)


class Tier2Step(StrEnum):
    """Trace step identifiers for the VKG resolution pipeline stages."""

    # SPARQL → SQL compilation by Ontop (distinct from the LLM "generate SPARQL"
    # step in nl_to_sparql.py, which keeps t2.vkg.translate). This is where a
    # syntactically-valid SPARQL can still fail (vkg_translation_error), which
    # is what triggers the retry loop.
    VKG_COMPILE = "t2.vkg.compile"
    VKG_AUTHORIZE = "t2.vkg.authorize"
    SQL_FIREWALL = "t2.vkg.firewall"
    QUERY_EXECUTE = "t2.vkg.execute"


class Tier2Status(StrEnum):
    """Outcome status codes recorded for each VKG resolution step."""

    OK = "success"
    ERROR = "error"
    DENIED = "denied"


@dataclass
class TraceStep:
    """One step in the VKG resolution trace."""

    step: str
    status: str
    duration_ms: int
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MissingColumn:
    """The column behind ``QUERY_COLUMN_MISSING``, as the engine named it."""

    column: str
    #: The table, read from the SQL's aliases; ``None`` when they do not tell.
    table: str | None = None


@dataclass
class Tier2Result:
    """Full result of the Tier 2 VKG resolution pipeline."""

    query_result: QueryResult | None
    vkg_result: VKGResult | None = None
    #: The SPARQL that was resolved, when a strategy re-translated it (a retry); empty for the first attempt.
    sparql: str = ""
    firewall_result: FirewallResult | None = None
    trace_steps: list[TraceStep] = field(default_factory=list)
    error: str | None = None
    #: The statement that ran: the executor's own when it reports one (with the row cap,
    #: dialect and table names it applied), else the one handed to it — i.e.
    #: ``vkg_result.sql`` after the firewall's rewrite AND cross-source qualification,
    #: as opposed to Ontop's raw translate output. ``None`` when the pipeline never
    #: reached execution.
    executed_sql: str | None = None
    #: With ``QUERY_COLUMN_MISSING``, the column; else ``None``. Its names are the source
    #: schema's, so the trace steps never carry them.
    missing_column: MissingColumn | None = None


class VKGTranslator:
    """Orchestrates SPARQL -> SQL translation, firewall check, and execution.

    Dispatch is the injected executor's job (see module docstring): production
    injects a CompositeQueryExecutor that picks direct JDBC (single gated
    source) vs Athena federation (cross-source/Glue/ambiguous) per query.
    """

    def __init__(
        self,
        vkg_endpoint: str,
        firewall: SQLFirewall,
        query_executor: QueryExecutor,
        sources_registry: SourceLookup | None = None,
        served_versions: ServedVersionReader | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        """Configure the VKG endpoint, firewall, and query executor.

        Args:
            vkg_endpoint: Base URL of the VKG service (rewritten per namespace).
            firewall: SQLFirewall enforcing safety and authorization on compiled SQL.
            query_executor: Executor that runs the authorized SQL.
            sources_registry: Optional registry used ONLY to look up the Athena
                catalog name of each datasource when a query spans more than one
                (see :mod:`..table_qualifier`).
            served_versions: Optional reader of the ontology version Neptune serves.
                When wired, a translation compiled against another version is
                refused (see :meth:`_version_skew`); without it nothing is compared.
            clock: Monotonic clock of the kept version skews; injectable for tests.
        """
        self._vkg_endpoint = vkg_endpoint
        self._firewall = firewall
        self._executor = query_executor
        self._sources = sources_registry
        self._served_versions = served_versions
        self._clients: dict[str, VKGClient] = {}
        # The trace detail of each namespace's last confirmed skew (see known_skew).
        self._skews: TtlLruCache[str, dict[str, str]] = TtlLruCache(
            ttl_s=_SKEW_TTL_S, max_size=_SKEW_NAMESPACES, time_fn=clock
        )

    _MAX_CACHED_CLIENTS = 64

    def authorize_namespace(self, namespace: str, profile: dict[str, Any]) -> FirewallResult:
        """Check namespace admission for a SPARQL preview before requesting any physical plan."""
        return self._firewall.authorize_namespace(namespace, profile)

    def known_skew(self, namespace: str) -> dict[str, str] | None:
        """Return the trace detail of a version skew confirmed for ``namespace`` in the last 30 s, else ``None``.

        For a caller that would pay for a translation before it learns of the skew (the
        Ontop strategy's vector search and LLM call). :meth:`resolve` does not consult it:
        the query console translates each query, so it sees the new version as soon as the
        VKG has loaded it. A skew is forgotten on time alone, so a reload that lands is
        noticed within 30 s.
        """
        kept = self._skews.get(namespace)
        return dict(kept) if kept is not None else None

    def _resolve_client(self, namespace: str) -> VKGClient:
        """Resolve a VKGClient for the given namespace.

        Rewrites the base VKG endpoint to target the per-namespace service:
          "http://vkg.coa-dev-services.local:8080"
            → "http://vkg-{namespace}.coa-dev-services.local:8080"

        Clients are cached per namespace (bounded to 64) to reuse HTTP connections.
        """
        if namespace not in self._clients:
            url = self._vkg_endpoint.replace("://vkg.", f"://vkg-{namespace}.")
            if url == self._vkg_endpoint:
                raise ValueError(
                    f"Cannot resolve per-namespace VKG: endpoint '{self._vkg_endpoint}' "
                    f"does not contain '://vkg.' to rewrite"
                )
            if len(self._clients) >= self._MAX_CACHED_CLIENTS:
                oldest = next(iter(self._clients))
                del self._clients[oldest]
            self._clients[namespace] = VKGClient(base_url=url)
        return self._clients[namespace]

    async def resolve(
        self,
        sparql: str,
        *,
        namespace: str,
        data_source_id: str = "",
        profile: dict[str, Any] | None = None,
        max_rows: int = 1000,
        timeout_seconds: int = 60,
        trace_steps: list[TraceStep] | None = None,
        refuse_without_table: bool = False,
    ) -> Tier2Result:
        """Run the full Tier 2 pipeline: translate -> firewall -> execute.

        ``data_source_id`` may be empty for a cross-source query. The steps are appended
        to ``trace_steps`` (a new list by default) as each one finishes, so that a caller
        that stops waiting can tell how far the query got. ``refuse_without_table`` stops
        with ``vkg_no_mapping`` when the translation reads no table
        (:func:`reads_no_table`), before the firewall and the executor. The query console
        and the Ontop strategy ask for it: the firewall refuses a statement that reads no
        table to a caller without ``viewSource``.

        The result's ``error`` is ``vkg_unavailable`` when the VKG could not be reached or
        was not ready, ``vkg_translation_error`` when it could not translate the query,
        ``vkg_version_skew`` when it translated against another ontology version than the
        one Neptune serves, ``vkg_no_mapping`` as ``refuse_without_table`` says, and
        ``query_column_missing`` (with ``missing_column``) when the engine refused the SQL
        for reading a column its table does not have.
        """
        from ...query_utils import validate_namespace

        validate_namespace(namespace)
        trace: list[TraceStep] = [] if trace_steps is None else trace_steps

        # Step 1: VKG Translation (SPARQL -> SQL)
        start = time.perf_counter()
        logger.info("vkg_translate_input", sparql_length=len(sparql))
        logger.debug("vkg_translate_input_full", sparql=sparql)
        try:
            vkg_client = self._resolve_client(namespace)
            vkg_result = await vkg_client.translate(sparql, namespace=namespace)
            compile_ms = int((time.perf_counter() - start) * 1000)
            routing = vkg_result.datasource_routing or {}
            routing_sources = sorted({v.get("datasourceId", "") for v in routing.values()} - {""})
            # No SQL text: the compiled SQL carries query-time literal values
            # (potential PII). Length + routing are enough to trace the step.
            logger.info(
                "vkg_translate_output",
                sql_length=len(vkg_result.sql),
                routing_tables=len(vkg_result.datasource_routing),
                routing_sources=routing_sources,
            )
            skew = await self._version_skew(namespace, vkg_result.ontology_version)
            trace.append(
                TraceStep(
                    step=Tier2Step.VKG_COMPILE,
                    status=Tier2Status.ERROR if skew else Tier2Status.OK,
                    duration_ms=compile_ms,
                    # Recorded before the firewall runs, and replayed into the
                    # client-visible trace on non-deny error paths too, so list
                    # only the tables the grant's ``tableAllowlist`` permits.
                    detail=skew
                    or {
                        "dialect": vkg_result.dialect,
                        "tables": tables_visible_to(vkg_result.source_table_refs, profile),
                    },
                )
            )
        except Exception as e:
            trace.append(
                TraceStep(
                    step=Tier2Step.VKG_COMPILE,
                    status=Tier2Status.ERROR,
                    duration_ms=int((time.perf_counter() - start) * 1000),
                    detail={"error": type(e).__name__},
                )
            )
            error = "vkg_unavailable" if isinstance(e, VKGUnavailableError) else "vkg_translation_error"
            return Tier2Result(query_result=None, trace_steps=trace, error=error)

        if skew:
            # Not a SPARQL problem, so not worth a retry: the SQL was compiled against
            # another mapping and runs nowhere, and Ontop's next answer is the same.
            return Tier2Result(query_result=None, vkg_result=vkg_result, trace_steps=trace, error=VKG_VERSION_SKEW)

        if refuse_without_table and reads_no_table(vkg_result):
            # Ontop answered from the mappings alone: there is no SQL to authorize or run.
            return Tier2Result(query_result=None, vkg_result=vkg_result, trace_steps=trace, error=VKG_NO_MAPPING)

        if vkg_result.ontology_version == "unknown":
            logger.warning(
                "vkg_ontology_version_unknown",
                namespace=namespace,
                ontology_version=vkg_result.ontology_version,
            )

        # Step 2: Authorization + SQL Firewall
        principal_id = display_principal(profile) or "unknown"
        start = time.perf_counter()
        try:
            fw_result = self._firewall.evaluate(vkg_result.sql, profile, namespace=namespace)
            fw_ms = int((time.perf_counter() - start) * 1000)
            authorize_status = Tier2Status.DENIED if fw_result.denied else Tier2Status.OK
            trace.append(
                TraceStep(
                    step=Tier2Step.VKG_AUTHORIZE,
                    status=authorize_status,
                    duration_ms=fw_ms,
                    detail={"principal": principal_id, "decision": "deny" if fw_result.denied else "allow"},
                )
            )
            trace.append(
                TraceStep(
                    step=Tier2Step.SQL_FIREWALL,
                    status=Tier2Status.OK if not fw_result.denied else Tier2Status.DENIED,
                    duration_ms=fw_ms,
                    detail={"denied": fw_result.denied},
                )
            )
        except Exception as e:
            fw_ms = int((time.perf_counter() - start) * 1000)
            # The rule goes to the log only: trace steps reach the client, and an
            # exception message must not (client_error_detail).
            if isinstance(e, UnsafeSQLError):
                _log_rejection(vkg_result.sql, namespace, kind="unsafe", rule=str(e))
            else:
                logger.warning("tier2_vkg_firewall_failed", namespace=namespace, error_type=type(e).__name__)
            trace.append(
                TraceStep(
                    step=Tier2Step.SQL_FIREWALL,
                    status=Tier2Status.ERROR,
                    duration_ms=fw_ms,
                    detail=client_error_detail(e),
                )
            )
            return Tier2Result(query_result=None, vkg_result=vkg_result, trace_steps=trace, error="firewall_error")
        # Outside the try: a denial stays a denial whatever its logging does.
        if fw_result.denied:
            _log_rejection(vkg_result.sql, namespace, kind="denied", rule=fw_result.reason or "")
            return Tier2Result(
                query_result=None,
                vkg_result=vkg_result,
                firewall_result=fw_result,
                trace_steps=trace,
                error=f"Firewall denied: {fw_result.reason}",
            )

        # Step 3: Query Execution
        # Resolve the target data source. An explicit caller-provided ID takes
        # precedence; otherwise we infer from VKG's datasourceRouting (R2RML
        # annotations) which is deterministic, falling back to table-prefix
        # heuristics only when routing metadata is unavailable.
        resolved_source = self._resolve_data_source(data_source_id, vkg_result)
        authorized_sql = fw_result.authorized_sql

        # Make the authorized SQL executable: restore any synthetic schema token
        # the mapping used to keep two sources' same-named tables apart, then
        # qualify to catalog.schema.table if the query spans sources.
        #
        # Runs AFTER authorization by design: the firewall's allowlist/denylist
        # keys are bare table names (unaffected by prefixes), but Cedar sees
        # extract_tables() output verbatim, so rewriting earlier would change the
        # strings a table-scoped policy matches on. A single-source query needing
        # no schema restoration is returned untouched.
        prepared = await prepare_execution_sql(
            authorized_sql,
            vkg_result.datasource_routing,
            self._sources,
            namespace=namespace,
        )
        if prepared.error:
            logger.warning("tier2_qualification_failed", namespace=namespace, error=prepared.error)
            trace.append(
                TraceStep(
                    step=Tier2Step.QUERY_EXECUTE,
                    status=Tier2Status.ERROR,
                    duration_ms=0,
                    detail={"error": prepared.error},
                )
            )
            return Tier2Result(
                query_result=None,
                vkg_result=vkg_result,
                firewall_result=fw_result,
                trace_steps=trace,
                error="query_qualification_error",
            )
        authorized_sql = prepared.sql

        start = time.perf_counter()
        try:
            query_result = await self._executor.execute(
                authorized_sql,
                namespace=namespace,
                data_source_id=resolved_source,
                max_rows=max_rows,
                timeout_seconds=timeout_seconds,
            )
            # Capture the executing engine BEFORE projection: _project_to_sparql may
            # return a fresh QueryResult that does not carry it forward.
            executed_engine = getattr(query_result, "engine", "") or "unknown"
            # The engine's own statement, captured before projection for the same reason.
            executed_sql = getattr(query_result, "sql", "") or authorized_sql
            # Project raw SQL result to SPARQL solution (if projection metadata available)
            if vkg_result.projection:
                query_result = self._project_to_sparql(query_result, vkg_result.projection)
            trace.append(
                TraceStep(
                    step=Tier2Step.QUERY_EXECUTE,
                    status=Tier2Status.OK,
                    duration_ms=int((time.perf_counter() - start) * 1000),
                    detail={
                        "row_count": query_result.row_count,
                        "truncated": query_result.truncated,
                        "engine": executed_engine,
                    },
                )
            )
        except Exception as e:
            logger.warning("tier2_query_execute_failed", error=str(e))
            missing = None if isinstance(e, TimeoutError) else _missing_column(e, authorized_sql)
            detail = {"error": type(e).__name__}
            if missing is not None:
                # Why, without the table or column: the trace reaches the client.
                detail["reason"] = "column_missing"
            trace.append(
                TraceStep(
                    step=Tier2Step.QUERY_EXECUTE,
                    status=Tier2Status.ERROR,
                    duration_ms=int((time.perf_counter() - start) * 1000),
                    detail=detail,
                )
            )
            if isinstance(e, TimeoutError):
                # The executors' own deadlines raise TimeoutError subclasses; keeping
                # them apart lets the caller answer "too slow" rather than "failed".
                error = "query_timeout"
            elif missing is not None:
                error = QUERY_COLUMN_MISSING
            else:
                error = "query_execution_error"
            return Tier2Result(
                query_result=None,
                vkg_result=vkg_result,
                firewall_result=fw_result,
                trace_steps=trace,
                error=error,
                missing_column=missing,
            )

        return Tier2Result(
            query_result=query_result,
            vkg_result=vkg_result,
            firewall_result=fw_result,
            trace_steps=trace,
            executed_sql=executed_sql,
        )

    async def _version_skew(self, namespace: str, vkg_version: str) -> dict[str, str] | None:
        """Return the trace detail of a version skew, or ``None`` when there is none to report.

        After a deploy the VKG task reloads on its own while Neptune already serves
        the new version, and after a failed reload the old task keeps serving. The
        VKG reports the ``owl:versionInfo`` of the ontology it loaded.
        Compared only when both sides name one published version (``vN``): the VKG
        may report ``unknown``, ``none`` or ``latest``, a namespace accepted before
        versions has none, and a failed read of Neptune decides nothing. A mismatch
        with the kept read is confirmed on a fresh one, since the VKG can finish
        reloading before a read from before the deploy expires. A confirmed skew is
        kept for :meth:`known_skew`. Never raises.
        """
        if self._served_versions is None or not VERSION_RE.match(vkg_version or ""):
            return None
        try:
            served = await self._served_versions.versions(namespace)
            if len(served) == 1 and vkg_version not in served:
                served = await self._served_versions.versions(namespace, fresh=True)
        except Exception as e:  # noqa: BLE001 - an unreadable version must not fail the query
            logger.warning("vkg_version_check_skipped", namespace=namespace, error=type(e).__name__)
            return None
        if len(served) != 1 or vkg_version in served:
            return None
        (ontology_version,) = served
        logger.warning(
            "vkg_version_skew", namespace=namespace, vkg_version=vkg_version, ontology_version=ontology_version
        )
        detail = {
            "error": VKG_VERSION_SKEW,
            "reason": f"The VKG still serves {vkg_version}; the ontology is {ontology_version}.",
            "vkgVersion": vkg_version,
            "ontologyVersion": ontology_version,
        }
        self._skews.set(namespace, dict(detail))
        return detail

    def _resolve_data_source(self, explicit_id: str, vkg_result: VKGResult) -> str:
        """Determine which data source to execute against.

        Resolution order:
        1. Explicit caller-provided ID (not empty, not "default")
        2. VKG datasourceRouting — deterministic, from R2RML annotations
        3. Table-prefix heuristic — infers catalog from dotted table refs

        The "default" sentinel means "no preference" and triggers inference.
        """
        if explicit_id and explicit_id != "default":
            return explicit_id
        return self._infer_data_source(vkg_result)

    def _infer_data_source(self, vkg_result: VKGResult) -> str:
        """Infer data source from VKG response metadata.

        Tries datasourceRouting first (deterministic); falls back to
        parsing catalog prefixes from source_table_refs (heuristic).
        Returns empty string if inference is ambiguous or impossible —
        the Athena client then falls back to scanning DDB for any DATABASE
        source in the namespace (works for single-source only).

        The returned source ID is used by the Athena client to fetch the
        source record from DDB (athenaDataCatalogName, discoveredSchemas)
        for catalog/schema resolution.

        "" means no single source applies: ``resolve()`` qualifies multi-source
        SQL to ``catalog.schema.table`` first, and qualified names override the
        Athena ``QueryExecutionContext``.
        """
        if vkg_result.datasource_routing:
            ds_ids = distinct_datasources(vkg_result.datasource_routing)
            if len(ds_ids) == 1:
                resolved = ds_ids.pop()
                logger.info(
                    "datasource_resolved_from_routing",
                    datasource_id=resolved,
                    table_count=len(vkg_result.datasource_routing),
                )
                return resolved
            logger.info("datasource_routing_ambiguous", distinct_sources=len(ds_ids))
            return ""

        if not vkg_result.source_table_refs:
            return ""
        catalogs = set()
        for ref in vkg_result.source_table_refs:
            parts = ref.split(".")
            if len(parts) >= 2:
                catalogs.add(parts[0])
        if len(catalogs) == 1:
            resolved = catalogs.pop()
            logger.info("datasource_resolved_from_prefix", datasource_id=resolved)
            return resolved
        return ""

    def _project_to_sparql(self, qr: QueryResult, proj: SparqlProjection) -> QueryResult:
        """Project raw SQL result to SPARQL solution.

        Maps SQL column aliases to SPARQL variable names and drops columns
        not in the SELECT. A variable Ontop bound to a constant takes that
        value in every row. Handles DISTINCT deduplication when required.

        If any SPARQL variable's alias is absent from the result columns, the
        raw result is returned unchanged: reading a missing key would yield a
        correct-looking header over an all-NULL column, which is a worse
        failure than showing the SQL aliases. Alias lookup falls back to a
        case-insensitive match because some drivers normalise column labels.
        """
        columns = list(proj.select_vars)
        by_lower = {c.lower(): c for c in qr.columns}

        # Resolve every variable to a real result column up front.
        resolved: dict[str, str] = {}
        for var in columns:
            if var in proj.var_to_constant:
                continue
            alias = proj.var_to_column.get(var, var)
            # Exact match must be tried first: by_lower collapses columns that
            # differ only in case (last wins), so a lower-only lookup against a
            # result set holding both "NAME" and "name" could read the wrong
            # one — a correct-looking header over wrong values.
            if alias in qr.columns:
                resolved[var] = alias
            elif alias.lower() in by_lower:
                resolved[var] = by_lower[alias.lower()]
            else:
                logger.warning(
                    "tier2_projection_alias_missing",
                    variable=var,
                    sql_alias=alias,
                    sql_columns=qr.columns,
                )
                return qr

        projected_rows = []
        seen: set[tuple[Any, ...]] = set()

        for row in qr.rows:
            # Read each SPARQL var's value via its SQL alias, or take its constant
            projected = {
                var: row.get(resolved[var]) if var in resolved else proj.var_to_constant[var] for var in columns
            }

            # Dedupe only for SELECT DISTINCT; plain SELECT is a bag
            if proj.distinct:
                key = tuple(projected[c] for c in columns)
                if key in seen:
                    continue
                seen.add(key)

            projected_rows.append(projected)

        return QueryResult(
            rows=projected_rows,
            columns=columns,
            row_count=len(projected_rows),
            truncated=qr.truncated,
            duration_ms=qr.duration_ms,
        )
