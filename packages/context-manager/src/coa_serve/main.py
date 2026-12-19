# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Context Manager — Serve layer orchestration service.

Hosted on Bedrock AgentCore Runtime. The @app.entrypoint handler receives
queries from all consumer surfaces (Data Layer API Lambda, Playground SSE,
MCP) and coordinates downstream services through tiered resolution.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import re
import threading
import time
import traceback
import uuid
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING, Any

import structlog
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from coa_common.constants import StructuredBackend, validate_query_text
from coa_common.guardrail_metrics import COMPONENT_SERVE_RETRIEVAL
from coa_common.label_language import LabelPreference
from coa_common.language_tags import LanguageTagError
from coa_common.logging import setup_logging
from coa_common.metrics import emit_metric
from coa_common.shacl import warm_sparql_parser
from pydantic import ValidationError

from . import structured_request
from .clients.athena import AthenaQueryExecutor
from .clients.bedrock import BedrockLLMClient, role_screener
from .clients.bedrock_role import BedrockRoleUnavailable
from .clients.composite_executor import CompositeQueryExecutor
from .clients.neptune import NeptuneGraphClient
from .clients.opensearch import OpenSearchVectorClient
from .clients.sparql_clients import SparqlClientCache
from .config import ServiceConfig, graph_tier1_enabled, load_config
from .exceptions import (
    AccessDeniedError,
    DataSourceUnavailableError,
    GrantUnreadableError,
    NamespaceNotFoundError,
    NoResultError,
    QueryTranslationError,
    ServeError,
)
from .guardrail_config import GuardrailConfigProvider, build_guardrail_config_provider
from .identity import (
    body_identity_allowed,
    extract_jwt_identity,
    in_serve_image,
    refuse_body_identity_when_deployed,
    resolve_principal,
    resolve_user_id,
)
from .llm_usage import LlmUsageTracker, start_tracked_task
from .metric_grant_names import resolve_names
from .metric_lambda_client import CedarMetricAccess
from .models import InvokeRequest, LlmUsageMetrics, TraceStep
from .namespace_language import bind_label_preference
from .orchestrator import Orchestrator
from .preflight import SystemPreflight, Tier1Preflight, Tier2Preflight, Tier3Preflight
from .role_resolver import ResolvedProfile, resolve_profile
from .router import (
    BedrockIntentClassifier,
    BedrockTaskComposer,
    BedrockTaskPlanner,
    MetricResolverMatcher,
    Router,
)
from .run_scope import bind_run_scope, require_run_scope, unbind_run_scope
from .schema_visibility import (
    NO_VISIBILITY,
    SchemaVisibility,
    client_error_message,
    schema_visibility_scope,
    scrub_graph_traverse_response,
    scrub_query_result,
    scrub_session_messages,
    scrub_trace_step,
    scrub_translate_response,
)
from .served_version import ServedVersionReader
from .session import SessionManager
from .session_actions import (
    handle_create_session,
    handle_delete_session,
    handle_get_recent_session,
    handle_get_session_history,
    handle_list_sessions,
)
from .session_metadata import SessionMetadataStore
from .session_metric_grant import readable_history
from .sql_execution import SqlExecutionService, SqlExecutionStatus
from .sse_emitter import SSEEmitter
from .step_ids import StepId
from .tier1.governed_route import GovernedCatalogReader, GovernedTier1
from .tier1.graph import GraphTier1
from .tier1.graph.catalog import GraphCatalogReader
from .tier1.graph.labels import GraphLabelReader
from .tier1.graph_values import GraphValueReader
from .tier1.matcher import Matcher
from .tier1.matcher import get_matcher as tier1_get_matcher
from .tier1.matcher import spacy as tier1_spacy_matcher
from .tier1.metric_resolver import MetricResolver
from .tier1.sql_values import SqlValueReader, ValueReadRefused
from .tier1.value_index import MAX_VALUES, SqlValueIndex, typed_rows
from .tier2.cedar_authorizer import NullCedarAuthorizer, RealCedarAuthorizer
from .tier2.nl_to_sql.agentic_strategy import AgenticStrategy
from .tier2.nl_to_sql.sql_generator import SQLGenerator
from .tier2.nl_to_sql.strategy import NLtoSQLStrategy
from .tier2.ontop.comparison_spacing import space_comparisons
from .tier2.ontop.nl_to_sparql import NLtoSPARQL
from .tier2.ontop.sparql_example_loader import FewShotExampleLoader
from .tier2.ontop.sparql_guard import MAX_SPARQL_CHARS, SparqlRefused, parse_vkg_sparql, vkg_terms
from .tier2.ontop.sparql_validator import SPARQLValidator
from .tier2.ontop.strategy import OntopStrategy
from .tier2.ontop.vkg_translator import (
    QUERY_COLUMN_MISSING,
    VKG_NO_MAPPING,
    VKG_VERSION_SKEW,
    MissingColumn,
    VKGTranslator,
)
from .tier2.ontop.vkg_translator import TraceStep as Tier2TraceStep
from .tier2.skip.aoss_provenance import AossProvenanceEvaluator
from .tier2.sparql.nl_to_sparql import NativeNLtoSPARQL
from .tier2.sparql.strategy import SparqlStrategy
from .tier2.sql_firewall import SQLFirewall
from .tier2.strategy import StrategyOption, StructuredQueryTier
from .tier2.table_columns import request_columns_scope
from .tier2.unmapped_terms import UnmappedTermsReader
from .tier3.agentic.tools.document_tool import ReadDocumentTool, document_ref
from .tier3.graph_traverser import GraphTraverser, is_traversable_uri
from .tier3.hybrid import BedrockHybridSplitter, HybridPlanDeps
from .tier3.knowledge_retriever import (
    KnowledgeRetriever,
    _supporting_content_from_chunk,
    _validated_document_chunks,
)
from .tier3.synthesizer import Synthesizer

if TYPE_CHECKING:
    from .clients.sources_registry import SourcesRegistry
    from .deadline import Deadline
from .tier3.vector_retriever import VectorRetriever
from .trace import TraceCollector

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)


class _MemoryReadErrorText(logging.Filter):
    """Keep bedrock-agentcore's log that a Memory read failed, without the error's text.

    The SDK (1.18.1, memory/session.py) logs the ClientError with its text, a role or memory ARN,
    before raising it. Where a query sets up its session (blocking or streaming), serve logs the
    failure itself with the request id and the error type. Only the line exactly as 1.18.1 writes it
    is changed: another line the SDK may add keeps its text, to be looked at.
    """

    _TEMPLATE = "Failed to get last K turns: %s"
    _MESSAGE = "Failed to get last K turns"

    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg == self._TEMPLATE:
            record.msg, record.args, record.exc_info, record.exc_text = self._MESSAGE, (), None, None
        return True


logging.getLogger("bedrock_agentcore.memory.session").addFilter(_MemoryReadErrorText())


def _failure_fields(exc: BaseException) -> dict[str, str]:
    """Log fields that say what failed and where, without the error's text (a role or memory ARN).

    The error type, the error code of an AWS ClientError, and the innermost frame of the traceback
    (file:function:line), so a bug in the code can be told apart from a denied call.
    """
    fields = {"error_type": type(exc).__name__}
    response = getattr(exc, "response", None)
    code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
    if isinstance(code, str) and code:
        fields["error_code"] = code
    frames = traceback.extract_tb(exc.__traceback__)
    if frames:
        fields["error_at"] = f"{os.path.basename(frames[-1].filename)}:{frames[-1].name}:{frames[-1].lineno}"
    return fields


@contextlib.asynccontextmanager
async def _lifespan(_app):
    """Release long-lived per-source SPARQL clients when the runtime shuts down."""
    yield
    if _sparql_strategy is not None:
        await _sparql_strategy.stop_refresher()  # before the clients it reads through are closed
    if _sparql_client_cache is not None:
        await _sparql_client_cache.aclose()


# ALLOW_BODY_IDENTITY is for local runs only: a deployed runtime with it on does not start.
refuse_body_identity_when_deployed()
app = BedrockAgentCoreApp(lifespan=_lifespan)

_config: ServiceConfig | None = None
_guardrail_provider: GuardrailConfigProvider | None = None
_orchestrator: Orchestrator | None = None
_metric_grant_graph: NeptuneGraphClient | None = None
_session_manager: SessionManager | None = None
_session_metadata: SessionMetadataStore | None = None
_sources_registry: SourcesRegistry | None = None
_nl_to_sparql: NLtoSPARQL | None = None
_vkg_translator: VKGTranslator | None = None
# Checks the classes and properties of a query console query against the namespace's graph.
_sparql_validator: SPARQLValidator | None = None
# Builds the Tier 3 retrievers only the query path uses, set by _ensure_initialized and
# None once _ensure_query_path_initialized has run it.
_query_path_builder: Callable[[], None] | None = None
_structured_client: structured_request.MetricClient | None = None
_metric_access_check: CedarMetricAccess | None = None
_sparql_client_cache: SparqlClientCache | None = None
_sparql_strategy: SparqlStrategy | None = None  # its catalog refresher is stopped at shutdown
_init_lock = asyncio.Lock()

# The isolated actions use neither the Tier 3 lexical retriever nor the deep-reasoning
# retriever, so they do not wait for them to be built. Every other request builds them
# first, as before: the session actions come from the web app on the runtime session
# that its queries reuse.
_ISOLATED_ACTIONS = ("translate", "kbSearch", "graphTraverse", "sparqlQuery")

# Hard upper bound on the per-request transport budget: max(10, min(env, 300)).
# The 300s cap is a deliberate ceiling — even a misconfigured RESOLVE_TIMEOUT_S
# env cannot let a request run unbounded (e.g. toward a Lambda/runtime ceiling),
# and a caller's options.timeoutMs can only NARROW this via Deadline.from_budget,
# never widen it. Floor of 10s keeps a pathological low env from starving requests.
RESOLVE_TIMEOUT_S = max(10, min(int(os.environ.get("RESOLVE_TIMEOUT_S", "120")), 300))


def _build_deadline(request) -> Deadline:
    """Build the request-scoped deadline for a query.

    The transport budget is ``RESOLVE_TIMEOUT_S`` — set per-transport by the
    deploying stack (REST/data-layer path vs the longer AgentCore/Playground
    path). The caller may narrow it via ``options.timeoutMs`` but never widen it.
    """
    from .deadline import Deadline

    return Deadline.from_budget(RESOLVE_TIMEOUT_S, request.options.get("timeoutMs"))


# Namespace format constraint — mirrors InvokeRequest.namespace so the 400/404
# split is consistent whether validation happens in the pre-gate below or the
# Pydantic model further down. Anchored so a partial match (e.g. an embedded
# valid substring inside "../../evil") does not accidentally pass.
_NAMESPACE_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")


def _build_value_index(firewall: SQLFirewall, query_executor: object) -> SqlValueIndex:
    """Value index for the Tier-1 fragment path, reading through firewall + executor."""
    service = SqlExecutionService(firewall, query_executor)

    async def run_sql(sql: str, namespace: str, data_source_id: str, profile: dict) -> list[dict] | None:
        # Authorized as the CALLER — the firewall fails closed without roles, and a
        # principal must only bind values it could itself read.
        outcome = await service.execute(
            sql,
            namespace=namespace,
            profile=profile,
            data_source_id=data_source_id,
            max_rows=MAX_VALUES,
            timeout_seconds=10,  # a value lookup must not hold the request for the 35s query budget
        )
        if not outcome.ok:
            # A failed or denied read is not an empty column: the index keeps it only for its partial TTL.
            logger.warning("value_index_read_failed", namespace=namespace, status=outcome.status.value)
            return None
        return typed_rows(outcome.rows, outcome.column_types)

    return SqlValueIndex(run_sql)


def _start_spacy_warm_up(matcher_mode: str) -> threading.Thread:
    """Load spaCy off the request path: the fragment path is its one user.

    The matcher's lock makes a first query that arrives mid-load wait for this load instead of starting a second one.
    """
    thread = threading.Thread(
        target=tier1_spacy_matcher.warm_up,
        kwargs={"entities": matcher_mode != "spacy"},
        name="spacy-warm-up",
        daemon=True,
    )
    thread.start()
    return thread


def _metric_access() -> CedarMetricAccess:
    """The ``readMetric`` check for the direct metric-Lambda calls: the route's authorizer is not in their path.

    One evaluator for the process, so its policy cache is shared. With ``SCL_DISABLE_CEDAR`` there is no policy layer
    and ``readMetric`` is denied (``client_from_env`` refuses to build the client then).
    """
    global _metric_access_check
    if _metric_access_check is None:
        disabled = os.environ.get("SCL_DISABLE_CEDAR", "").strip().lower() == "true"
        _metric_access_check = CedarMetricAccess(NullCedarAuthorizer() if disabled else RealCedarAuthorizer())
    return _metric_access_check


def _build_graph_tier1(sources_registry: SourcesRegistry) -> GraphTier1 | None:
    """Graph Tier 1 on the configured EvaluateMetrics route when SERVE_GRAPH_TIER1 is on."""
    if not graph_tier1_enabled():
        return None
    try:
        client = structured_request.client_from_env(_metric_access())
    except structured_request.StructuredRequestsUnavailableError:
        logger.warning("graph_tier1_unavailable", reason="the metric API function is not configured")
        return None
    return GraphTier1(client, GraphCatalogReader(client), GraphLabelReader(sources_registry))


def _build_sql_values(firewall: SQLFirewall, query_executor: object) -> SqlValueReader:
    """SQL entity values for governed Tier 1, read as the caller through the firewall and the query executor."""
    service = SqlExecutionService(firewall, query_executor)

    async def run_sql(
        sql: str, namespace: str, data_source_id: str, profile: dict, max_rows: int, timeout_s: float
    ) -> list[dict]:
        # Authorized as the CALLER, as the fragment path's value index: a principal binds only values it could read.
        outcome = await service.execute(
            sql,
            namespace=namespace,
            profile=profile,
            data_source_id=data_source_id,
            max_rows=max_rows,
            timeout_seconds=max(1, int(timeout_s)),
        )
        if outcome.status in (SqlExecutionStatus.DENIED, SqlExecutionStatus.UNSAFE):
            raise ValueReadRefused(str(outcome.status))
        if not outcome.ok:
            raise RuntimeError(f"value read failed: {outcome.status}")
        return outcome.rows

    return SqlValueReader(run_sql)


def _build_governed_tier1(
    matcher: Matcher,
    sources_registry: SourcesRegistry,
    sql_values: SqlValueReader | None = None,
) -> GovernedTier1 | None:
    """Governed Tier 1 on the configured EvaluateMetrics route, shaping with ``matcher``; None without a route.

    Graph entity values are read from each view's own graph source through ``sources_registry``; SQL ones through
    ``sql_values``.
    """
    try:
        client = structured_request.client_from_env(_metric_access())
    except structured_request.StructuredRequestsUnavailableError:
        logger.warning("governed_tier1_unavailable", reason="the metric API function is not configured")
        return None
    reader = GovernedCatalogReader(client, GraphValueReader(sources_registry), sql_values=sql_values)
    return GovernedTier1(client, reader, matcher)


def _register_sparql_strategy(
    strategies: list,
    *,
    graph_client,
    llm_client,
    guardrail_id: str,
    guardrail_id_provider,
    sources_registry,
    vector_client,
    oss_ontology_index: str,
    firewall: SQLFirewall,
) -> SparqlStrategy:
    """Register the native SPARQL strategy just before Ontop.

    In a mixed namespace the default chain runs NL→SQL, then NL→SPARQL, then
    Ontop: Ontop answers from the SQL mappings with a low measured accuracy. The
    runner only selects it for a namespace that has a graph source, or a request
    that pins it. ``firewall`` is the SQL strategies' own, so Cedar admits the same
    principals to the graph path as to the SQL path.
    """
    strategy = SparqlStrategy(
        translator=NativeNLtoSPARQL(
            graph_client=graph_client,
            llm_client=llm_client,
            guardrail_id=guardrail_id,
            guardrail_id_provider=guardrail_id_provider,
        ),
        sources_registry=sources_registry,
        vector_client=vector_client,
        oss_ontology_index=oss_ontology_index,
        namespace_authorizer=firewall,
    )
    ontop_at = next((i for i, s in enumerate(strategies) if getattr(s, "name", None) == StrategyOption.ONTOP), None)
    if ontop_at is None:
        strategies.append(strategy)
    else:
        strategies.insert(ontop_at, strategy)
    logger.info("sparql_strategy_registered")
    return strategy


def _build_session_manager(config: ServiceConfig) -> SessionManager | None:
    """Conversation memory when MEMORY_ID is set and serve has its dedicated Bedrock role.

    Without the role, memory is off (no AgentCore call on any other credentials) but serve still initializes:
    Tier 1 answers need no model.
    """
    if not config.memory_id:
        return None
    try:
        return SessionManager(memory_id=config.memory_id, region=config.bedrock_region)
    except BedrockRoleUnavailable as e:
        logger.warning("session_memory_unavailable", error=str(e))
        return None


async def _ensure_initialized():
    """Initialize config and orchestrator on first request.

    The Tier 3 lexical retriever and the deep-reasoning retriever (with its tool registry)
    are left to ``_ensure_query_path_initialized``: building them imports graphrag-toolkit,
    which takes seconds on a new runtime session, and the isolated actions use neither.
    """
    global _config, _guardrail_provider, _orchestrator, _session_manager
    global _metric_grant_graph
    global _session_metadata, _sources_registry, _nl_to_sparql, _vkg_translator, _sparql_validator
    global _query_path_builder, _sparql_client_cache, _sparql_strategy
    if _orchestrator is not None:
        return
    async with _init_lock:
        if _orchestrator is not None:
            return
        config = await asyncio.to_thread(load_config)
        # rdflib's first SPARQL parse is not thread-safe; make it here, once,
        # before any request can parse a query on a worker thread.
        await asyncio.to_thread(warm_sparql_parser)

        # The guardrail SSM parameters can change under a running container, so they
        # are read through a short-TTL provider (see guardrail_config). prime() does
        # the first SSM read off the event loop; if it raises, _orchestrator stays
        # None and the next request retries the whole init.
        guardrail_provider = build_guardrail_config_provider()
        await asyncio.to_thread(guardrail_provider.prime)
        _guardrail_provider = guardrail_provider

        # Session manager (optional — requires MEMORY_ID and the dedicated Bedrock role)
        _session_manager = _build_session_manager(config)

        # Session metadata store (optional — requires SESSION_METADATA_TABLE)
        if config.session_metadata_table:
            _session_metadata = SessionMetadataStore(
                table_name=config.session_metadata_table,
                region=config.bedrock_region,
            )

        # Build client layer
        neptune_client = NeptuneGraphClient(endpoint=config.neptune_endpoint)
        _metric_grant_graph = neptune_client
        opensearch_client = OpenSearchVectorClient(endpoint=config.opensearch_endpoint)
        bedrock_client = BedrockLLMClient(model_id=config.bedrock_model_id, region=config.bedrock_region)
        # Imports llama-index (about 1s): off the event loop, and a broken install fails init.
        await asyncio.to_thread(bedrock_client.prime)
        # VKG endpoint used as template: "://vkg." is replaced with "://vkg-{ns}." per request

        from .clients.sources_registry import SourcesRegistry

        sources_registry = SourcesRegistry(
            table_name=config.data_sources_table,
            namespaces_table=os.environ.get("NAMESPACES_TABLE", ""),
            region=config.bedrock_region,
        )
        _sources_registry = sources_registry
        # With a sources table, a reader that asks for the committed-run view
        # outside a request scope gets an unavailable one instead of reading every run.
        require_run_scope(sources_registry.available)
        athena_executor = AthenaQueryExecutor(
            region=config.bedrock_region, sources_registry=sources_registry, stop_on_timeout=True
        )

        # Single-vs-cross-source dispatcher. Direct JDBC is the default fast path
        # for single-source queries (one catalog, all-qualified tables, a resolvable
        # DATABASE source) because direct asyncpg (~20-50ms p50) avoids Athena's
        # federation cold-start; complex/federated/cross-source queries use Athena.
        # The composite only routes to JDBC after confirming the source is a
        # DATABASE source (has_jdbc_endpoint gate) — Glue-native/S3 sources always
        # use Athena. Built by default when a data-sources table is configured; set
        # SCL_DISABLE_JDBC_DISPATCH=true as an operational off-switch (composite
        # then degrades to Athena-only).
        source_db_executor = None
        jdbc_disabled = os.environ.get("SCL_DISABLE_JDBC_DISPATCH", "").lower() == "true"
        if not jdbc_disabled and config.data_sources_table:
            try:
                from .clients.source_db import SourceDBQueryExecutor

                source_db_executor = SourceDBQueryExecutor(
                    data_sources_table=config.data_sources_table,
                    region=config.bedrock_region,
                    sources_registry=sources_registry,
                )
                logger.info("jdbc_dispatch_enabled")
            except Exception as exc:
                logger.warning("source_db_executor_unavailable", error=type(exc).__name__)

        # Redshift Serverless executor for Glue/Iceberg sources that opt
        # into Redshift execution (queryEngine=REDSHIFT). Built by default when a
        # data-sources table is configured; set SCL_DISABLE_REDSHIFT_DISPATCH=true
        # as an operational off-switch (composite then routes those sources to
        # Athena). Never regresses non-Redshift sources.
        redshift_executor = None
        redshift_disabled = os.environ.get("SCL_DISABLE_REDSHIFT_DISPATCH", "").lower() == "true"
        if not redshift_disabled and config.data_sources_table:
            try:
                from .clients.redshift_data import RedshiftDataAPIExecutor

                redshift_executor = RedshiftDataAPIExecutor(
                    sources_registry=sources_registry,
                    region=config.bedrock_region,
                )
                logger.info("redshift_dispatch_enabled")
            except Exception as exc:
                logger.warning("redshift_executor_unavailable", error=type(exc).__name__)

        query_executor = CompositeQueryExecutor(
            athena_executor=athena_executor,
            source_db_executor=source_db_executor,
            firewall=SQLFirewall(),
            sources_registry=sources_registry,
            redshift_executor=redshift_executor,
        )

        # Build tier resolvers
        metric_resolver = MetricResolver(neptune_client=neptune_client)
        # Load metrics from Neptune at startup; start() spawns a background
        # refresh task.
        asyncio.create_task(metric_resolver.start())
        # few-shot example loader (S3). Inert unless ONTOLOGY_BUCKET is set,
        # in which case namespace-scoped examples.json replaces the generic prompt
        # examples; missing file falls back gracefully.
        few_shot_loader = FewShotExampleLoader(
            bucket=os.environ.get("ONTOLOGY_BUCKET", ""),
            region=config.bedrock_region,
        )
        # The ontology version Neptune serves, read at most once a minute per
        # namespace: a VKG translation is refused while the VKG still serves another
        # version, and the deep-reasoning ontology lookup reloads after a deploy. One
        # reader, so both see a new version at the same moment.
        served_versions = ServedVersionReader(neptune_client)
        # The terms no table maps, which both Tier 2 writers are told so that they
        # decline a question about one instead of answering it with a stand-in. One
        # reader, read at most once a minute per namespace, so both list the same terms.
        unmapped_terms = UnmappedTermsReader(neptune_client)
        nl_to_sparql = NLtoSPARQL(
            graph_client=neptune_client,
            llm_client=bedrock_client,
            guardrail_id=config.guardrail_id,
            guardrail_id_provider=guardrail_provider.guardrail_id,
            # enrich Tier-2 metric context with full Neptune metric defs.
            metric_resolver=metric_resolver,
            few_shot_loader=few_shot_loader,
            unmapped_terms=unmapped_terms,
        )
        _nl_to_sparql = nl_to_sparql
        firewall = SQLFirewall()
        vkg_translator = VKGTranslator(
            vkg_endpoint=config.vkg_endpoint,
            firewall=firewall,
            query_executor=query_executor,
            sources_registry=sources_registry,
            served_versions=served_versions,
        )
        _vkg_translator = vkg_translator
        _sparql_validator = SPARQLValidator(neptune_client)
        vector_retriever = VectorRetriever(vector_client=opensearch_client)
        graph_traverser = GraphTraverser(graph_client=neptune_client)

        # Query-time chunk screening: evaluate retrieved content against retrieval
        # guardrail (MEDIUM PROMPT_ATTACK) before synthesis. Graceful degradation:
        # if retrieval guardrail not configured, screening is skipped.
        chunk_screener = None
        if config.retrieval_guardrail_id:
            # ApplyGuardrail runs on the dedicated Bedrock role, like every other Bedrock call of serve.
            chunk_screener = role_screener(
                config.bedrock_region,
                guardrail_id=config.retrieval_guardrail_id,
                guardrail_version=config.retrieval_guardrail_version,
                # Serve emits guardrail decision metrics as stdout EMF — no
                # PutMetricData grant needed on the serve runtime role.
                component=COMPONENT_SERVE_RETRIEVAL,
                metrics_transport="emf",
                # Read the retrieval guardrail id/version LIVE so an operator's SSM
                # change reaches this warm screener without a redeploy,
                # mirroring the input-guardrail consumers above.
                guardrail_id_provider=guardrail_provider.retrieval_guardrail_id,
                guardrail_version_provider=guardrail_provider.retrieval_guardrail_version,
            )
            logger.info("chunk_screener_enabled", guardrail_id=config.retrieval_guardrail_id)

        synthesizer = Synthesizer(
            bedrock_client=bedrock_client,
            guardrail_id=config.guardrail_id,
            guardrail_id_provider=guardrail_provider.guardrail_id,
            chunk_screener=chunk_screener,
        )

        # build_query_path below adds the lexical baseline retriever.
        knowledge_retriever = KnowledgeRetriever(
            vector_retriever=vector_retriever,
            graph_traverser=graph_traverser,
            synthesizer=synthesizer,
            exhaustive_top_k=config.tier3_exhaustive_top_k,
        )

        # NL-to-SQL: Direct SQL generation via LLM with ontology retrieval + FK expansion
        sql_generator = SQLGenerator(
            llm_client=bedrock_client,
            vector_client=opensearch_client,
            guardrail_id=config.guardrail_id,
            guardrail_id_provider=guardrail_provider.guardrail_id,
            unmapped_terms=unmapped_terms,
        )

        # Tier 2 strategies
        oss_ontology_index = os.environ.get("OSS_ONTOLOGY_INDEX", "")
        ontop_strategy = OntopStrategy(
            nl_to_sparql=nl_to_sparql,
            vkg_translator=vkg_translator,
            vector_client=opensearch_client,
            oss_ontology_index=oss_ontology_index,
            metric_resolver=metric_resolver,
        )
        nl_to_sql_strategy = NLtoSQLStrategy(
            sql_generator=sql_generator,
            firewall=firewall,
            query_executor=query_executor,
            oss_ontology_index=oss_ontology_index,
            # Backs the ontology-graph expansion of the retrieved tables, which is ON
            # by default (SERVE_NL2SQL_GRAPH_EXPAND turns it off deployment-wide,
            # options.flatGraphExpand per request); passing None here leaves the flat
            # path on retrieval alone rather than failing.
            graph_client=neptune_client,
            sources_registry=sources_registry,
        )
        # Bounded tool-use agent (iterative schema discovery → generate → execute →
        # self-correct). OPT-IN only: it runs solely when a request pins
        # options.strategy="deep-reasoning" — never as a fallback (see
        # StructuredQueryTier._strategies_for) — so registering it here does not
        # change the default nl_to_sql_first resolution path.
        agentic_strategy = AgenticStrategy(
            sql_generator=sql_generator,
            firewall=firewall,
            query_executor=query_executor,
            vector_client=opensearch_client,
            oss_ontology_index=oss_ontology_index,
            # Backs the opt-in explore_graph tool (SERVE_DEEP_REASONING_GRAPH_TRAVERSAL);
            # with the flag off the client is simply never used.
            graph_client=neptune_client,
        )
        strategies = [ontop_strategy, nl_to_sql_strategy, agentic_strategy]
        sparql_strategy = _register_sparql_strategy(
            strategies,
            graph_client=neptune_client,
            llm_client=bedrock_client,
            guardrail_id=config.guardrail_id,
            guardrail_id_provider=guardrail_provider.guardrail_id,
            sources_registry=sources_registry,
            vector_client=opensearch_client,
            oss_ontology_index=oss_ontology_index,
            firewall=firewall,
        )
        _sparql_client_cache = sparql_strategy.client_cache
        _sparql_strategy = sparql_strategy
        structured_query_tier = StructuredQueryTier(strategies=strategies)

        # Per-query Tier-2 pruning for MIXED namespaces (which namespace-level
        # source-composition gating cannot rule out). On by default; set
        # SERVE_TIER2_SKIP_MODE=off to disable. Fail-open — see aoss_provenance.py.
        tier2_skip_evaluator = None
        if os.environ.get("SERVE_TIER2_SKIP_MODE", "aoss").lower() != "off" and oss_ontology_index:
            tier2_skip_evaluator = AossProvenanceEvaluator(
                vector_client=opensearch_client,
                sources_registry=sources_registry,
                oss_ontology_index=oss_ontology_index,
            )

        # Runtime SHACL validation of Tier-1/Tier-2 result rows. Built from
        # SHACL_ARTIFACTS_BUCKET (its own variable, so setting it does not also
        # turn on the few-shot loader); None (no-op) when unset. Always-on unless
        # the kill switch is off; per-request blocking mode
        # (SHACL_BLOCKING default + options.shaclBlocking override) drops violating
        # rows and records a shacl_blocking trace step.
        from .shacl import build_shacl_validator
        from .shacl.artifact_reader import SHACL_BUCKET_ENV
        from .shacl.metrics import EmfShaclMetrics

        shacl_validator = build_shacl_validator(
            bucket=os.environ.get(SHACL_BUCKET_ENV, ""),
            max_validation_work=config.shacl_max_validation_work,
        )
        shacl_metrics = EmfShaclMetrics(namespace_dim="COA/Serve") if shacl_validator is not None else None
        # Intelligent router: an unpinned request resolves through one routed plan
        # (metric fast path, else one classifier call), reusing the embed /
        # vector / retriever / screener clients the tiers already use. The metric
        # matcher rides today's MetricResolver behind the MetricResolverMatcher
        # adapter, kept behind the MetricMatcher protocol so a richer matcher can
        # replace it. The per-tier preflights share the Tier-1 resolver and the
        # Tier-2 skip evaluator, so reconcile reads the same deterministic skips
        # the cascade would.
        router = Router(
            embed=bedrock_client.embed,
            matcher=MetricResolverMatcher(metric_resolver),
            classifier=BedrockIntentClassifier(
                bedrock_client,
                model_id=config.router_model_id or None,
                guardrail_id=config.guardrail_id or None,
                guardrail_id_provider=guardrail_provider.guardrail_id,
            ),
            tier1_preflight=Tier1Preflight(metric_resolver),
            tier2_preflight=Tier2Preflight(tier2_skip_evaluator),
            tier3_preflight=Tier3Preflight(),
            doc_min_score=config.doc_signal_min_score,
            doc_standout_margin=config.doc_signal_standout_margin,
            vector_client=opensearch_client,
            ontology_index=oss_ontology_index or None,
            document_retriever=vector_retriever,
            screener=chunk_screener,
            embed_model=bedrock_client.embed_model_id,
            exhaustive_single_tier=config.exhaustive_single_tier,
        )
        system_preflight = SystemPreflight(sources_registry)

        # Task plans: the planner decomposes a multi-step question (one fast-model
        # call, grounded and guarded like the classifier) and the composer writes
        # one answer over the sub-answers (the chat model, for answer quality).
        task_planner = BedrockTaskPlanner(
            bedrock_client,
            model_id=config.router_model_id or None,
            guardrail_id=config.guardrail_id or None,
            guardrail_id_provider=guardrail_provider.guardrail_id,
        )
        # Hybrid plans: one guarded call splits the question into a column-only SQL
        # question and the report condition; every SQL candidate's report is then
        # read by its id (scoped to the namespace's DOCUMENTS sources), screened
        # with the retrieval guardrail and checked by one fast-model probe.
        hybrid_plan = HybridPlanDeps(
            splitter=BedrockHybridSplitter(
                bedrock_client,
                model_id=config.router_model_id or None,
                guardrail_id=config.guardrail_id or None,
                guardrail_id_provider=guardrail_provider.guardrail_id,
            ),
            retriever=vector_retriever,
            probe_llm=bedrock_client,
            read_tool=ReadDocumentTool(sources_registry),
            key_of=document_ref,
            screener=chunk_screener,
            probe_model_id=config.router_model_id or None,
            guardrail_id=config.guardrail_id or None,
            guardrail_id_provider=guardrail_provider.guardrail_id,
        )
        task_composer = BedrockTaskComposer(
            bedrock_client,
            guardrail_id=config.guardrail_id or None,
            guardrail_id_provider=guardrail_provider.guardrail_id,
        )

        # Serve output guardrail for a compound or task answer, which is assembled
        # without a synthesis call so Bedrock never screened it (the task composer's
        # own answer is screened by its converse; this also covers its no-LLM
        # per-step fallback and every compound join). An ApplyGuardrail OUTPUT call
        # on the serve guardrail, at the same version the converse path uses
        # (BEDROCK_GUARDRAIL_VERSION). Fail CLOSED — this is the only screening the
        # joined/composed answer gets, so a screener error withholds it rather than
        # returning it unscreened (see Orchestrator._screen_output). ponytail: reuses
        # the serve-retrieval metrics component; a dedicated output component is a
        # STEP-15 telemetry item.
        # Built even when no guardrail is configured at start: the id is read live
        # from the provider on every screen, so a guardrail an operator enables in
        # SSM later screens these answers without a redeploy (see _screen_output).
        # ApplyGuardrail runs on the dedicated Bedrock role, like the retrieval screener.
        output_screener = role_screener(
            config.bedrock_region,
            guardrail_id=config.guardrail_id or "",
            component=COMPONENT_SERVE_RETRIEVAL,
            metrics_transport="emf",
            guardrail_id_provider=guardrail_provider.guardrail_id,
        )

        # build_query_path below adds the deep-reasoning retriever.
        # The one Tier 1 LLM switch: "cascade" (on) or "spacy" (off, no model client used).
        matcher = tier1_get_matcher(
            config.tier1_matcher_mode,
            llm=bedrock_client,
            model_id=config.tier1_matcher_model_id,
            # Off unless TIER1_MATCHER_GUARDRAIL is on: the primary guardrail anonymizes names, and a stored name is
            # what the matcher has to read.
            guardrail_id_provider=guardrail_provider.guardrail_id if config.tier1_matcher_guardrail else None,
        )
        orchestrator = Orchestrator(
            metric_resolver=metric_resolver,
            knowledge_retriever=knowledge_retriever,
            query_executor=query_executor,
            bedrock_client=bedrock_client,
            firewall=firewall,
            structured_query_tier=structured_query_tier,
            lexical_retriever_strategy=(
                config.lexical_retriever_strategy if config.tier3_strategy == "lexical-baseline" else None
            ),
            # Skip inapplicable tiers by namespace source composition (perf).
            # Reuses the same cached registry the executors use; fail-open.
            sources_registry=sources_registry,
            tier2_skip_evaluator=tier2_skip_evaluator,
            # Tier-3 URI-hop seeding: same vector client + ontology index the
            # Tier-2 strategies use, so a non-Latin query seeds graph traversal
            # from matched concept URIs instead of the ASCII keyword branch.
            vector_client=opensearch_client,
            oss_ontology_index=oss_ontology_index,
            tier3_deep_reasoning_default=(config.tier3_strategy == "deep-reasoning"),
            tier1_metric_timeout_s=config.tier1_metric_timeout_s,
            # Fragment (composed-metric) path: values resolve exactly against a
            # per-namespace SELECT DISTINCT index, run through the same firewall.
            value_provider=_build_value_index(firewall, query_executor),
            # The one Tier 1 LLM switch: "cascade" (on) or "spacy" (off, no model client used).
            fragment_matcher=matcher,
            governed_tier1=_build_governed_tier1(
                matcher, sources_registry, _build_sql_values(firewall, query_executor)
            ),
            graph_tier1=_build_graph_tier1(sources_registry),
            # A SPARQL metric's query runs through the SPARQL strategy's source checks and firewall; without
            # one, a matched SPARQL metric falls through to Tier 2.
            sparql_metric_runner=sparql_strategy,
            shacl_validator=shacl_validator,
            shacl_blocking=config.shacl_blocking,
            shacl_block_on_skip=config.shacl_block_on_skip,
            shacl_validation_enabled=config.shacl_validation_enabled,
            shacl_timeout_s=config.shacl_timeout_s,
            shacl_max_validation_rows=config.shacl_max_validation_rows,
            shacl_max_graph_triples=config.shacl_max_graph_triples,
            shacl_executor_workers=config.shacl_executor_workers,
            shacl_graph_validation_enabled=config.shacl_graph_validation_enabled,
            shacl_dr_validation_enabled=config.shacl_dr_validation_enabled,
            shacl_explain_guardrail_id=config.explain_guardrail_id,
            shacl_explain_guardrail_id_provider=guardrail_provider.explain_guardrail_id,
            metrics=shacl_metrics,
            # ROUTER_ENABLED=false: no router, so resolve() runs the tier cascade.
            router=router if config.router_enabled else None,
            system_preflight=system_preflight if config.router_enabled else None,
            task_planner=task_planner,
            task_composer=task_composer,
            output_screener=output_screener,
            hybrid_plan=hybrid_plan,
            routed_sql_mode=config.routed_sql_mode,
            routed_sql_agent_below=config.routed_sql_agent_below,
            tier2_confidence_floor=config.tier2_confidence_floor,
            routed_exhaustive_deep=config.routed_exhaustive_deep,
            speculative_deep_reasoning=config.speculative_deep_reasoning,
            hybrid_fallback_reserve_s=float(config.deep_reasoning_time_budget_s) + 5.0,
        )

        # What only the query path uses, built by the first request that is not an isolated
        # action (_ensure_query_path_initialized).
        def build_query_path() -> None:
            # Lexical baseline retriever (graphrag-toolkit): the default Tier 3 engine under
            # TIER3_STRATEGY="lexical-baseline", and what a request's options.retrieverStrategy runs.
            from .clients.factory import build_lexical_retriever

            knowledge_retriever.set_lexical_retriever(build_lexical_retriever(config))

            # Deep-reasoning Tier 3 path. Its registry's strategy tools wrap a lexical
            # retriever of their own, so building it imports graphrag-toolkit too.
            # Imported here so the serve module import stays graphrag-free; a
            # construction failure only logs a warning.
            #
            # Built AFTER structured_query_tier so the agentic registry can expose the
            # nl_to_sql tool over the same Tier-2 engine; per-namespace composition
            # gating withholds it at request time on document-only namespaces.
            agentic_retriever = None
            try:
                from .clients.base import ClientSet
                from .tier3.agentic.factory import build_agentic_retriever, build_stop_signal_config
                from .tier3.agentic.planner import BedrockStepPlanner

                agentic_clients = ClientSet(
                    graph=neptune_client,
                    vector=opensearch_client,
                    llm=bedrock_client,
                    query_executor=query_executor,
                )
                step_planner = BedrockStepPlanner(
                    bedrock_client,
                    guardrail_id=config.guardrail_id or None,
                    guardrail_id_provider=guardrail_provider.guardrail_id,
                    stop_signals=build_stop_signal_config(config),
                )
                agentic_retriever = build_agentic_retriever(
                    config,
                    agentic_clients,
                    step_planner,
                    structured_query_tier=structured_query_tier,
                    guardrail_id_provider=guardrail_provider.guardrail_id,
                    # Its ontology lookup reloads when this reader sees a new version.
                    served_versions=served_versions,
                    # Scopes the read_document tool to each namespace's DOCUMENTS sources.
                    sources_registry=sources_registry,
                    # Screens the deep-reasoning synthesis context (retrieved chunks
                    # and graph statements), the planner's working answer, and the SQL
                    # writer's evidence (sqlWithEvidence), as Standard mode screens
                    # retrieved chunks before its answer step.
                    chunk_screener=chunk_screener,
                    # metric_lookup runs governed metrics with Tier 1's resolver and checks.
                    metric_resolver=metric_resolver,
                    firewall=firewall,
                )
            except Exception as exc:
                logger.warning("agentic_retriever_unavailable", error=type(exc).__name__, error_msg=str(exc)[:200])
            orchestrator.set_agentic_retriever(agentic_retriever)

        _orchestrator = orchestrator
        _query_path_builder = build_query_path
        _config = config
        _start_spacy_warm_up(config.tier1_matcher_mode)
        logger.info(
            "context_manager_initialized",
            guardrail_configured=bool(config.guardrail_id),
            vkg_endpoint=config.vkg_endpoint,
        )


async def _ensure_query_path_initialized() -> None:
    """Build the Tier 3 lexical retriever and the deep-reasoning retriever once, for the query path.

    Runs after ``_ensure_initialized``, which leaves both to it. A build that raises is tried
    again by the next request that needs it, as a failed ``_ensure_initialized`` is.
    """
    global _query_path_builder
    if _query_path_builder is None:
        return
    async with _init_lock:
        if _query_path_builder is None:
            return
        _query_path_builder()
        _query_path_builder = None


def _format_validation_errors(e: ValidationError) -> list[dict]:
    """Return field-level errors without leaking constraint internals."""
    errors = []
    for err in e.errors():
        field = ".".join(str(loc) for loc in err["loc"])
        # An options check names the option it rejected ("Invalid mode ..."); report
        # it as ``options.<name>``, never the rejected value.
        named = _OPTION_ERROR_RE.match(str(err.get("msg", "")))
        if field == "options" and named:
            field = f"options.{named.group(1)}"
        errors.append({"field": field, "type": err["type"]})
    return errors


_OPTION_ERROR_RE = re.compile(r"^(?:Value error, )?Invalid ([A-Za-z][A-Za-z0-9]*)\b")
# The session id serve hands out, and the only shape it reads back (as the MCP tool checks).
_SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")


def _invalid_payload(details: list[dict], request_id: str, *, stream: bool) -> dict:
    """A 400 for a malformed request, naming the fields (never their values).

    A streaming caller gets it as a typed ``error`` event, like every other event.
    """
    fields = sorted({str(d["field"]) for d in details if d.get("field")})
    message = "Invalid request payload" + (f": {', '.join(fields)}" if fields else "")
    if stream:
        event = SSEEmitter(request_id).format_error("ValidationError", message, 400)
        event["payload"]["details"] = details
        return event
    return {
        "error": "ValidationError",
        "message": message,
        "details": details,
        "requestId": request_id,
        "statusCode": 400,
    }


def _wrong_field_types(payload: dict) -> list[dict]:
    """The fields of the body that have the wrong type for the actions that read them, for a 400.

    ``namespace`` is a string and ``profile`` an object, either one left out or null;
    getSessionHistory's ``cursor`` and ``limit``, when there, are numbers (or their digits).
    """
    details: list[dict] = []
    if payload.get("namespace") is not None and not isinstance(payload["namespace"], str):
        details.append({"field": "namespace", "type": "string_type"})
    if payload.get("profile") is not None and not isinstance(payload["profile"], dict):
        details.append({"field": "profile", "type": "dict_type"})
    if payload.get("action") == "getSessionHistory":
        for field in ("cursor", "limit"):
            if field not in payload:
                continue
            try:
                int(payload[field])
            except (TypeError, ValueError, OverflowError):
                details.append({"field": field, "type": "int_type"})
    return details


def _error(status_code: int, message: str, request_id: str) -> dict:
    return {
        "message": message,
        "requestId": request_id,
        "statusCode": status_code,
    }


async def _structured_backends(namespace: str) -> frozenset[StructuredBackend]:
    """The structured backends the namespace's sources need; empty when graph sources cannot apply to the request.

    Empty when no SPARQL strategy is registered or the composition cannot be read: the translate action then
    behaves as it did before graph sources existed.
    """
    if _sparql_strategy is None or _sources_registry is None:
        return frozenset()
    try:
        composition = await _sources_registry.get_source_composition(namespace)
    except Exception as e:  # a lookup miss never changes what the action did before
        logger.warning("translate_composition_lookup_failed", namespace=namespace, error=type(e).__name__)
        return frozenset()
    return frozenset() if composition.unknown else (composition.structured_backends or frozenset())


async def _translate_for(query: str, namespace: str, profile: dict | None) -> Any:
    """The translation for the translate-only action, over the classes of the backend the namespace has.

    The translator built for SQL sources gates the T-Box to SQL-backed classes, so it drops every class of a graph
    source. A namespace with a graph source is translated by the SPARQL strategy's translator (graph classes, the
    caller's denied predicates left out), exactly as Tier 2 SPARQL starts. A namespace with both kinds of source tries
    the SQL translator first and the graph one when it finds no query; one with SQL sources only is unchanged.
    """
    backends = await _structured_backends(namespace)
    if StructuredBackend.RDF_SPARQL not in backends or _sparql_strategy is None:
        return await _nl_to_sparql.translate(query, namespace)
    if StructuredBackend.SQL in backends:
        first = await _nl_to_sparql.translate(query, namespace)
        if first.sparql:
            return first
    return await _sparql_strategy.translate_only(query, namespace, profile)


async def _handle_translate(payload: dict, request_id: str, profile: dict | None = None) -> dict:
    """NL-to-SPARQL translation only (no VKG execution); ``profile`` is the caller's resolved grant."""
    namespace = payload.get("namespace", "")
    try:
        query = validate_query_text(payload.get("query"))
    except ValueError:
        return _error(400, "invalid query", request_id)
    if not namespace:
        return _error(400, "namespace required", request_id)

    trace = TraceCollector()
    try:
        result = await asyncio.wait_for(_translate_for(query, namespace, profile), timeout=RESOLVE_TIMEOUT_S)
    except TimeoutError as e:
        raise QueryTranslationError("Translation timed out") from e
    except Exception as e:
        logger.error("translate_error", error=str(e), request_id=request_id)
        raise QueryTranslationError("Translation failed") from e

    # Replay full pipeline steps (context_assembly, llm_call, validation)
    if result.trace_steps:
        trace.add_dicts(result.trace_steps)

    # No SPARQL for a well-formed query is an empty result (like kbSearch/graphTraverse), not a 400. A query that
    # failed validation is withheld the same way: translate never hands back SPARQL it knows is invalid.
    sparql = result.sparql if getattr(result, "valid", True) else ""
    return {
        "sparqlQuery": sparql or "",
        "confidence": {"score": result.confidence, "rationale": ""},
        "trace": trace.steps_serializable,
        # Null by design: translation never touches the VKG, so no ontology
        # snapshot version applies.
        "ontologyVersion": None,
        "requestId": request_id,
        "statusCode": 200,
    }


# KBSearch ``topK`` bounds and default, per ``serve.smithy`` (@range(min: 1, max: 100)).
# The data-layer handler enforces the same values at the REST edge; both packages
# have a parity test against the model, so neither can drift from it.
KB_SEARCH_MIN_TOP_K = 1
KB_SEARCH_MAX_TOP_K = 100
KB_SEARCH_DEFAULT_TOP_K = 10

# KBSearch members the retriever cannot honour. ``sourceFilter`` would need a
# server-side k-NN filter on the chunk's document identity, whose field mapping
# in the chunk index is not one this service controls; filtering the top_k hits
# afterwards would return fewer (often zero) chunks while matching chunks exist
# further down the ranking. ``entityFilter`` has nothing to filter on: chunk hits
# carry no entity annotations. Both are rejected rather than ignored, so a caller
# never receives unfiltered results believing a filter was applied.
_KB_SEARCH_UNSUPPORTED_FILTERS = ("sourceFilter", "entityFilter")


def _require_int(value: Any, name: str, lo: int, hi: int) -> int:
    """Return ``value`` if it is a genuine integer in ``[lo, hi]``, else raise ``ValueError``.

    ``bool`` is rejected although it subclasses ``int``, and floats are not coerced
    (``int(1.5) == 1`` would change what the caller asked for). The message names
    the field and the range, never the rejected value.
    """
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValueError(f"Invalid {name}. Must be an integer from {lo} to {hi}.")
    return value


def _parse_kb_search_options(options: Any) -> tuple[int, float | None]:
    """Return ``(top_k, min_score)`` from kbSearch ``options``, or raise ``ValueError``.

    Validated here as well as at the REST edge because the MCP server invokes this
    action directly. Out-of-range values are rejected, not clamped. The messages
    name the field, never the rejected value.
    """
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise ValueError("Invalid options. Must be an object.")
    top_k = options.get("topK")
    if top_k is None:
        top_k = KB_SEARCH_DEFAULT_TOP_K
    else:
        top_k = _require_int(top_k, "topK", KB_SEARCH_MIN_TOP_K, KB_SEARCH_MAX_TOP_K)
    min_score = options.get("minScore")
    if min_score is not None:
        if (
            isinstance(min_score, bool)
            or not isinstance(min_score, (int, float))
            or not math.isfinite(min_score)
            or min_score < 0
        ):
            raise ValueError("Invalid minScore. Must be a finite, non-negative number.")
        min_score = float(min_score)
    for name in _KB_SEARCH_UNSUPPORTED_FILTERS:
        if options.get(name):
            raise ValueError(f"{name} is not supported by kbSearch.")
    return top_k, min_score


SPARQL_MAX_ROWS = 1000
SPARQL_TIMEOUT_S = 20
# The slice of a request's budget the columnDenylist scan-column load may take
# (:func:`~.tier2.table_columns.request_columns_scope`). Past it the firewall denies
# the names whose columns did not arrive, which is the same fail-closed outcome as a
# table the scan never recorded.
COLUMNS_LOAD_BUDGET_S = 5.0
# How long the console waits for the namespace's graph to check a query's terms; then the VKG decides.
SPARQL_TERMS_TIMEOUT_S = 3
VKG_UNAVAILABLE = "The namespace's VKG is not running or not ready; deploy a version or try again later"
NO_TABLE_MATCHES = "No table mapping matches this query, so the VKG cannot answer it."
COLUMN_MISSING_REMEDY = (
    "The deployed ontology version still maps it: re-scan the source and deploy a version that does not map it."
)


def _column_missing_message(missing: MissingColumn | None, view_source: bool) -> str:
    """The console's refusal of a query that reads a column the source no longer has.

    The table and column are the source schema's, so they are named only to a caller who may
    see it (``viewSource``); the table is left out when the SQL's aliases did not tell it.
    """
    if view_source and missing is not None:
        name = f"{missing.table}.{missing.column}" if missing.table else missing.column
        return f"Column {name} is not in the source, so the query cannot run. {COLUMN_MISSING_REMEDY}"
    return f"A column this query reads is not in the source, so the query cannot run. {COLUMN_MISSING_REMEDY}"


def _plain_value(value: Any) -> Any:
    return value if value is None or isinstance(value, (str, int, float, bool)) else str(value)


def _check_console_sparql(sparql: Any) -> tuple[str, str, list[str], list[str]]:
    """The form of the console's query, the query the VKG gets, and the classes and properties every answer needs.

    Raises :class:`SparqlRefused` as the guard does. The terms are read from the guard's parse, so
    the query is parsed once; the spacing changes no term. The caller runs this in a thread: rdflib
    takes about 0.7 s to parse 8,000 characters of a long ``IN`` list, and on the event loop that
    would hold every other request of serve.
    """
    form, parsed = parse_vkg_sparql(sparql)
    classes, properties = vkg_terms(parsed)
    # Ontop's parser would read <2000&&?y> in FILTER(?y<2000&&?y>1900) as an IRI: the VKG gets the comparison spaced.
    return form, space_comparisons(sparql), classes, properties


async def _refuse_vkg_terms(classes: list[str], properties: list[str], namespace: str) -> str | None:
    """Why the VKG cannot answer the classes and properties every answer of the query needs, from the graph.

    ``None`` refuses nothing, also when the graph does not answer in time: the VKG then decides,
    as before.
    """
    if _sparql_validator is None or not (classes or properties):
        return None
    try:
        return await asyncio.wait_for(
            _sparql_validator.refuse_vkg_terms(classes, properties, namespace, timeout_s=SPARQL_TERMS_TIMEOUT_S),
            timeout=SPARQL_TERMS_TIMEOUT_S,
        )
    except TimeoutError:
        logger.warning("vkg_terms_check_timeout", namespace=namespace)
        return None


async def _handle_sparql_query(payload: dict, request_id: str, profile: ResolvedProfile | None) -> dict:
    """Run the caller's own SPARQL over the namespace's VKG (the Ontology designer query console).

    The namespace admission gate has run. The console is an ontology tool, so a caller without
    ``viewOntology`` is refused before the query is read, as the data layer's authorizer
    refuses RunSparqlQuery: its refusals name the ontology's classes and properties. The query
    is checked (``SELECT`` or ``ASK``, no graphs of its own, and the VKG can answer the classes
    and properties every answer needs), then the VKG pipeline translates it, the SQL firewall
    applies the caller's grants and the SQL runs, at most 1,000 rows in 20 s. A query that no
    table mapping matches is refused like a term the VKG cannot answer, not reported as a
    failure to run. So is one the engine refuses for reading a column its table does not have
    (a re-scan removed it while the deployed version still maps it); the refusal names the
    table and column only to a caller with ``viewSource``. The executed SQL names the source
    schema, so it is returned only to a caller who also holds ``viewSource``. Both rights come
    from the schema visibility the query path uses
    (ADR: decompose-viewnamespace-schema-visibility), which fails closed: on an evaluation
    error the console is refused.
    """
    namespace = payload.get("namespace", "")
    if not namespace or profile is None:
        return _error(400, "namespace required", request_id)
    started = time.monotonic()
    caller = _action_profile(namespace, profile)
    vis = await _schema_visibility(namespace, caller)
    if not vis.ontology:
        logger.info("sparql_query_denied", namespace=namespace, request_id=request_id, reason="view_ontology")
        raise AccessDeniedError("viewOntology is required to run SPARQL over the namespace's ontology")
    try:
        form, sparql, classes, properties = await asyncio.to_thread(_check_console_sparql, payload.get("sparql"))
    except SparqlRefused as e:
        return {"error": "ValidationError", "message": str(e), "requestId": request_id, "statusCode": 400}
    if _vkg_translator is None:
        raise DataSourceUnavailableError("The virtual knowledge graph is not configured")
    refusal = await _refuse_vkg_terms(classes, properties, namespace)
    if refusal:
        return {"error": "ValidationError", "message": refusal, "requestId": request_id, "statusCode": 400}
    # The checks' time (the parse and the graph's) comes out of the 25 s, which leaves the data
    # layer and the API (29 s) room to answer.
    budget = SPARQL_TIMEOUT_S + 5 - (time.monotonic() - started)
    steps: list[Tier2TraceStep] = []
    try:
        # In the visibility's scope, so the SQL firewall's check for a source-blind caller
        # reuses this decision rather than asking Cedar again. The scan-column load gets a
        # slice of this handler's own budget, and the query budget is recomputed after it,
        # so a slow DataZone cannot push the request past the 29 s the API allows.
        async with request_columns_scope(namespace, caller, min(COLUMNS_LOAD_BUDGET_S, max(0.0, budget))):
            budget = SPARQL_TIMEOUT_S + 5 - (time.monotonic() - started)
            with schema_visibility_scope(namespace, vis):
                result = await asyncio.wait_for(
                    _vkg_translator.resolve(
                        sparql,
                        namespace=namespace,
                        profile=caller,
                        # One row more than is shown: Athena and Redshift cap the SQL at the rows asked
                        # for and then see no more, so only the extra row tells that there were more.
                        max_rows=SPARQL_MAX_ROWS + 1,
                        timeout_seconds=SPARQL_TIMEOUT_S,
                        trace_steps=steps,
                        refuse_without_table=True,
                    ),
                    timeout=budget,
                )
    except TimeoutError:
        if not steps:  # still waiting for the VKG to translate it: the query never ran
            return _error(503, VKG_UNAVAILABLE, request_id)
        return _error(504, f"The query did not finish within {SPARQL_TIMEOUT_S} seconds", request_id)
    if result.firewall_result is not None and result.firewall_result.denied:
        raise AccessDeniedError(result.firewall_result.reason)
    if result.error == "vkg_unavailable":
        return _error(503, VKG_UNAVAILABLE, request_id)
    if result.error == VKG_VERSION_SKEW:
        # The VKG is still on the previous version's mapping (reloading, or the reload
        # failed): not ready for this version, as above, so retryable.
        reason = next((s.detail["reason"] for s in steps if s.detail.get("error") == VKG_VERSION_SKEW), "")
        return _error(503, f"{reason} Try again once it has loaded the deployed version.".strip(), request_id)
    if result.error == "vkg_translation_error":
        raise QueryTranslationError("The VKG could not translate the query; check its classes and properties")
    if result.error == VKG_NO_MAPPING:
        # Ontop's empty plan or its no-table placeholder: a query problem, not a data source down.
        return {"error": "ValidationError", "message": NO_TABLE_MATCHES, "requestId": request_id, "statusCode": 400}
    if result.error == QUERY_COLUMN_MISSING:
        # The source is up, but a re-scan removed a column the deployed version still maps.
        message = _column_missing_message(result.missing_column, vis.source)
        return {"error": "ValidationError", "message": message, "requestId": request_id, "statusCode": 400}
    if result.error == "query_timeout":
        return _error(504, f"The query did not finish within {SPARQL_TIMEOUT_S} seconds", request_id)
    if result.error or result.query_result is None:
        logger.warning("sparql_query_failed", namespace=namespace, error=result.error, request_id=request_id)
        raise DataSourceUnavailableError("The query could not run")
    qr = result.query_result
    if form == "ASK":
        columns, rows, truncated = ["result"], [[bool(qr.rows)]], False
    else:
        columns = list(qr.columns)
        rows = [[_plain_value(row.get(c)) for c in columns] for row in qr.rows[:SPARQL_MAX_ROWS]]
        truncated = bool(qr.truncated) or len(qr.rows) > SPARQL_MAX_ROWS
    # The SQL names the physical schema: only for a caller who may see the source schema
    # (viewSource), as queryUsed on the query path. Unlike there, no includeDebugInfo opt-in:
    # the console shows the SQL it ran.
    return {
        "form": form,
        "columns": columns,
        "rows": rows,
        "rowCount": len(rows),
        "truncated": truncated,
        "executedSql": result.executed_sql if vis.source else None,
        "requestId": request_id,
        "statusCode": 200,
    }


async def _handle_kb_search(payload: dict, request_id: str) -> dict:
    """Vector search in OpenSearch — returns matching document chunks."""
    namespace = payload.get("namespace", "")
    options = payload.get("options", {})
    try:
        query = validate_query_text(payload.get("query"))
    except ValueError:
        return _error(400, "invalid query", request_id)
    if not namespace:
        return _error(400, "namespace required", request_id)

    try:
        top_k, min_score = _parse_kb_search_options(options)
    except ValueError as exc:
        return _error(400, str(exc), request_id)
    vector_retriever = _orchestrator._knowledge_retriever._vector
    bedrock_client = _orchestrator._bedrock_client

    if not vector_retriever or not bedrock_client:
        raise DataSourceUnavailableError("Vector search not configured")

    trace = TraceCollector()

    try:
        t0 = time.perf_counter()
        embedding = await bedrock_client.embed(query)
        embed_ms = int((time.perf_counter() - t0) * 1000)
        trace.record(StepId.QUERY_EMBED, "success", embed_ms, tool_used="bedrock")
    except Exception as e:
        logger.error("kb_search_embed_error", error=str(e), request_id=request_id)
        raise DataSourceUnavailableError("Embedding generation failed") from e

    try:
        t0 = time.perf_counter()
        chunks = await asyncio.wait_for(
            vector_retriever.search(embedding, namespace, top_k=top_k, max_top_k=KB_SEARCH_MAX_TOP_K),
            timeout=RESOLVE_TIMEOUT_S,
        )
        if getattr(chunks, "source_inventory_unavailable", False):
            raise DataSourceUnavailableError("Document sources for this namespace are unavailable")
        if min_score is not None:
            # Exact, not approximate: k-NN returns the top_k highest-scoring chunks,
            # so every chunk at or above the threshold that could have been returned
            # is in this set. Dropping the rest only shortens the list.
            chunks = [c for c in chunks if c.relevance_score >= min_score]
        search_ms = int((time.perf_counter() - t0) * 1000)
        # Report dropped evidence the same way the Tier-3 vector step does, so a
        # search that discarded provenance-less chunks never reads as complete.
        chunks, dropped_chunk_count = _validated_document_chunks(chunks)
        search_detail = f"{len(chunks)} chunks"
        if dropped_chunk_count:
            search_detail += f"; dropped {dropped_chunk_count} anonymous or malformed document chunks"
        trace.record(
            StepId.T3_VECTOR_SEARCH,
            "degraded" if dropped_chunk_count else "success",
            search_ms,
            detail=search_detail,
            tool_used="opensearch",
        )
    except TimeoutError as e:
        raise DataSourceUnavailableError("Vector search timed out") from e
    except DataSourceUnavailableError:
        raise
    except Exception as e:
        logger.error("kb_search_error", error=str(e), request_id=request_id)
        raise DataSourceUnavailableError("Vector search failed") from e

    return {
        # KBSearch chunks never carried the legacy `sourceDoc` / `label` keys, so the
        # Tier-3-only deprecated aliases are not added here.
        "chunks": [_supporting_content_from_chunk(chunk, include_deprecated_aliases=False) for chunk in chunks],
        "trace": trace.steps_serializable,
        "queryEmbeddingModel": bedrock_client._embed_model_id,
        "requestId": request_id,
        "statusCode": 200,
    }


# GraphTraverse bounds and defaults, per ``serve.smithy``. Enforced here as well as
# at the REST edge because the MCP server invokes this action directly.
GRAPH_TRAVERSE_MIN_DEPTH = 1
GRAPH_TRAVERSE_MAX_DEPTH = 5  # maxDepth @range(min: 1, max: 5)
GRAPH_TRAVERSE_DEFAULT_DEPTH = 2
GRAPH_TRAVERSE_MIN_RESULTS = 1
GRAPH_TRAVERSE_MAX_RESULTS = 1000  # maxResults @range(min: 1, max: 1000)
GRAPH_TRAVERSE_DEFAULT_RESULTS = 100
GRAPH_TRAVERSE_DIRECTIONS = frozenset({"outgoing", "incoming", "both"})  # enum TraversalDirection
# relationshipFilter: FilterValueList @length(max: 50) of FilterValue @length(min: 1, max: 2048)
_FILTER_VALUE_LIST_MAX_ITEMS = 50
_FILTER_VALUE_MAX_LENGTH = 2048


def _parse_graph_traverse_options(options: Any) -> tuple[str, int, int, str, tuple[str, ...]]:
    """Return ``(start_uri, max_depth, max_results, direction, relationship_filter)``.

    Out-of-range values are rejected, not clamped. Absent members take their
    documented defaults. Messages name the field, never the rejected value.

    Raises:
        ValueError: A member has the wrong type or is out of range.
    """
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise ValueError("Invalid options. Must be an object.")
    start_uri = options.get("startUri")
    if start_uri is None or start_uri == "":
        raise ValueError("startUri required in options")
    if not is_traversable_uri(start_uri):
        raise ValueError("Invalid startUri. Must be an http(s) or urn IRI of at most 2048 characters.")
    max_depth = options.get("maxDepth")
    max_depth = (
        GRAPH_TRAVERSE_DEFAULT_DEPTH
        if max_depth is None
        else _require_int(max_depth, "maxDepth", GRAPH_TRAVERSE_MIN_DEPTH, GRAPH_TRAVERSE_MAX_DEPTH)
    )
    max_results = options.get("maxResults")
    max_results = (
        GRAPH_TRAVERSE_DEFAULT_RESULTS
        if max_results is None
        else _require_int(max_results, "maxResults", GRAPH_TRAVERSE_MIN_RESULTS, GRAPH_TRAVERSE_MAX_RESULTS)
    )
    direction = options.get("direction")
    if direction is not None and (not isinstance(direction, str) or direction not in GRAPH_TRAVERSE_DIRECTIONS):
        raise ValueError(f"Invalid direction. Must be one of: {', '.join(sorted(GRAPH_TRAVERSE_DIRECTIONS))}.")
    relationship_filter = options.get("relationshipFilter")
    if relationship_filter is not None and (
        not isinstance(relationship_filter, list)
        or len(relationship_filter) > _FILTER_VALUE_LIST_MAX_ITEMS
        or not all(isinstance(v, str) and 1 <= len(v) <= _FILTER_VALUE_MAX_LENGTH for v in relationship_filter)
    ):
        raise ValueError(
            f"Invalid relationshipFilter. Must be a list of at most {_FILTER_VALUE_LIST_MAX_ITEMS} strings "
            f"of 1 to {_FILTER_VALUE_MAX_LENGTH} characters."
        )
    return start_uri, max_depth, max_results, direction or "both", tuple(relationship_filter or ())


async def _handle_graph_traverse(payload: dict, request_id: str, profile: ResolvedProfile | None = None) -> dict:
    """Graph traversal in Neptune — returns entities and relationships.

    A caller whose grant declares ``allowedMetrics`` traverses without the governed-metrics graph, permitted metrics
    included, so no metric name it may not read comes back through an edge to the start class.
    """
    namespace = payload.get("namespace", "")
    if not namespace:
        return _error(400, "namespace required", request_id)
    try:
        start_uri, max_depth, max_results, direction, relationship_filter = _parse_graph_traverse_options(
            payload.get("options")
        )
    except ValueError as exc:
        return _error(400, str(exc), request_id)

    graph_traverser = _orchestrator._knowledge_retriever._graph

    if not graph_traverser:
        raise DataSourceUnavailableError("Graph traversal not configured")

    trace = TraceCollector()

    try:
        t0 = time.perf_counter()
        entities = await asyncio.wait_for(
            graph_traverser.traverse_graph(
                start_uri,
                namespace,
                max_hops=max_depth,
                direction=direction,
                relationship_filter=relationship_filter,
                max_results=max_results,
                **({"hide_governed": True} if profile is not None and profile.allowed_metrics is not None else {}),
            ),
            timeout=RESOLVE_TIMEOUT_S,
        )
        traverse_ms = int((time.perf_counter() - t0) * 1000)
        trace.record(
            StepId.T3_GRAPH_TRAVERSE,
            "success",
            traverse_ms,
            detail=f"{len(entities)} entities",
            tool_used="neptune",
        )
    except TimeoutError as e:
        raise DataSourceUnavailableError("Graph traversal timed out") from e
    except DataSourceUnavailableError:
        raise
    except Exception as e:
        logger.error("graph_traverse_error", error=str(e), request_id=request_id)
        raise DataSourceUnavailableError("Graph traversal failed") from e

    return {
        "entities": [
            {
                "uri": e.uri,
                "label": e.label,
                "type": e.type,
                "properties": e.properties,
            }
            for e in entities
        ],
        "relationships": [
            {
                "sourceUri": r.get("source_uri", ""),
                "predicateUri": r.get("predicate_uri", ""),
                "targetUri": r.get("target_uri", ""),
                "predicateLabel": r.get("predicate_label", ""),
            }
            for e in entities
            for r in e.relationships
            if r.get("source_uri") and r.get("predicate_uri") and r.get("target_uri")
        ],
        "trace": trace.steps_serializable,
        "requestId": request_id,
        "statusCode": 200,
    }


async def _setup_streaming_session(
    payload: dict,
    session_user_id: str,
    namespace: str,
    query: str,
    profile: dict,
) -> tuple[str | None, list[dict[str, str]] | None]:
    """Create or resume a session for streaming mode.

    IMPORTANT: Memory API requires actor_id matching [a-zA-Z0-9][a-zA-Z0-9-_/]*
    Use the JWT sub (Cognito UUID) for Memory operations, NOT email.

    Returns (session_id, conversation_history).
    """
    session_id: str | None = payload.get("sessionId")
    conversation_history: list[dict[str, str]] | None = None

    if not (_session_manager and session_user_id):
        return session_id, conversation_history

    try:
        if not session_id and _session_metadata:
            meta_record = await _session_metadata.create(session_user_id, namespace_id=namespace, title=query[:60])
            session_id = meta_record.session_id
        elif session_id and _session_metadata:
            is_owner = await _session_metadata.validate_ownership(session_user_id, session_id)
            if not is_owner:
                try:
                    await _session_metadata.create(session_user_id, namespace_id=namespace, session_id=session_id)
                except Exception:
                    logger.warning("session_adopt_failed", session_id=session_id, exc_info=True)
    except Exception as e:
        logger.warning("session_metadata_op_failed", error=str(e), exc_info=True)

    sid, conversation_history = await _session_manager.create_or_resume(
        user_id=session_user_id,
        namespace_id=namespace,
        session_id=session_id,
    )
    return sid, readable_history(conversation_history, restricted=profile.get("allowedMetrics") is not None)


async def _persist_turn(
    session_user_id: str,
    session_id: str,
    query: str,
    namespace: str,
    response,
    request_id: str,
) -> None:
    """Best-effort persistence of a completed query turn to session history."""
    try:
        answer = response.result.synthesized_answer or ""
        turn_metadata: dict | None = response.result.model_dump(
            by_alias=True,
            exclude_none=True,
            exclude={"synthesized_answer", "supporting_content", "llm_usage"},
        )
        turn_metadata["requestId"] = request_id
        turn_metadata["query"] = query
        await _session_manager.append_turn(
            user_id=session_user_id,
            session_id=session_id,
            query=query,
            answer_summary=answer,
            namespace_id=namespace,
            result_metadata=turn_metadata,
        )
        if _session_metadata:
            await _session_metadata.update_activity(session_user_id, session_id, namespace_id=namespace)
    except Exception:
        logger.warning("sse_persist_turn_failed", session_id=session_id, exc_info=True)


def _llm_usage_tracker(request) -> LlmUsageTracker | None:
    """One tracker per request, only when the caller opted in (``options.includeLlmUsage``)."""
    return LlmUsageTracker() if request.options.get("includeLlmUsage") is True else None


def _llm_usage_metrics(tracker: LlmUsageTracker | None) -> LlmUsageMetrics | None:
    """Finalize the request's LLM usage into its typed shape."""
    if tracker is None:
        return None
    return LlmUsageMetrics.from_snapshot(tracker.snapshot())


def _llm_usage_payload(tracker: LlmUsageTracker | None) -> dict | None:
    """Finalize the request's LLM usage into its wire shape (None when not opted in)."""
    usage = _llm_usage_metrics(tracker)
    return usage.model_dump(by_alias=True, mode="json") if usage is not None else None


def _with_llm_usage(payload: dict, tracker: LlmUsageTracker | None) -> dict:
    """Attach usage to an error payload so a failed request's known spend still counts."""
    usage = _llm_usage_payload(tracker)
    if usage is not None:
        payload["llmUsage"] = usage
    return payload


async def _schema_visibility(namespace: str, profile: dict) -> SchemaVisibility:
    """Resolve the caller's schema rights off the event loop (Cedar loads policies synchronously).

    Fails closed: with no orchestrator there is no policy to consult, so all
    schema is withheld.
    """
    if _orchestrator is None:
        return NO_VISIBILITY
    vis = await asyncio.to_thread(_orchestrator.schema_visibility, namespace, profile)
    if not isinstance(vis, SchemaVisibility):
        # Fail closed on anything but a real decision (a truthy stand-in must
        # never read as "may see all schema").
        logger.error("schema_visibility_unresolved", namespace=namespace, got=type(vis).__name__)
        return NO_VISIBILITY
    return vis


async def _replay_visibility(
    payload: dict, namespace: str, jwt_user_id: str | None, jwt_email: str | None, jwt_groups: list[str] | None
) -> SchemaVisibility:
    """Current schema rights for replay; inability to resolve them withholds all schema."""
    try:
        visibility, _ = await _replay_access(payload, namespace, jwt_user_id, jwt_email, jwt_groups)
        return visibility
    except GrantUnreadableError:
        return NO_VISIBILITY


async def _replay_access(
    payload: dict, namespace: str, jwt_user_id: str | None, jwt_email: str | None, jwt_groups: list[str] | None
) -> tuple[SchemaVisibility, bool]:
    """Return the caller's current (schema visibility, metric restriction) for session replay.

    Stored turns are re-scrubbed with these rights. A missing namespace or principal returns
    (NO_VISIBILITY, True). A grant-lookup failure raises GrantUnreadableError (503), refusing replay.
    Use _replay_visibility for the degrade-to-blind behavior.
    """
    blind = NO_VISIBILITY
    if not namespace:
        return blind, True
    try:
        user_id, groups = resolve_principal(payload.get("profile", {}) or {}, jwt_user_id, jwt_email, jwt_groups)
        if not user_id:
            return blind, True
        resolved = await asyncio.to_thread(resolve_profile, user_id, groups, namespace=namespace, email=jwt_email)
    except Exception:
        logger.warning("session_replay_visibility_unresolved", namespace=namespace, exc_info=True)
        raise GrantUnreadableError("Unable to verify current metric permissions") from None
    profile: dict = {"namespace": namespace}
    resolved.inject_into(profile)
    return await _schema_visibility(namespace, profile), resolved.allowed_metrics is not None


def _action_profile(namespace: str, resolved_profile: ResolvedProfile | None) -> dict:
    """The server-resolved profile for an isolated action (never the client-supplied one)."""
    profile: dict = {"namespace": namespace}
    if resolved_profile is not None:
        resolved_profile.inject_into(profile)
    return profile


def _resolver_or_tiers(resolve):
    """``resolve`` when a structured request supplied one, else the orchestrator's tiered resolution."""
    if resolve is not None:
        return resolve
    if _orchestrator is None:
        raise RuntimeError("serve is not initialized")
    return _orchestrator.resolve


async def _handle_blocking_query(
    request, request_id: str, resolve=None, *, payload: dict | None = None, session_user_id: str | None = None
):
    """Non-streaming query resolution. Yields a single result dict.

    The caller's schema visibility is resolved once here and published for the
    resolution (``SCHEMA_BLIND`` for the synthesizer, the decision itself for the
    orchestrator's artifact gates and the firewall), then reset.

    A request that carries ``sessionId`` (an MCP caller continuing a conversation),
    or asks for one with ``startSession: true``, gets the same session handling as
    the streaming path: the session is created or resumed with the same ownership
    check, its last turns are passed to the resolution, the turn is persisted, and
    the envelope returns the ``sessionId``. Other blocking callers start none.
    """
    schema_vis = await _schema_visibility(request.namespace, request.profile)
    async with request_columns_scope(request.namespace, request.profile, COLUMNS_LOAD_BUDGET_S):
        with schema_visibility_scope(request.namespace, schema_vis):
            events = _resolve_blocking(
                request, request_id, schema_vis, resolve, payload=payload or {}, session_user_id=session_user_id
            )
            async with contextlib.aclosing(events) as stream:
                async for event in stream:
                    yield event


async def _resolve_blocking(
    request,
    request_id: str,
    schema_vis: SchemaVisibility,
    resolve=None,
    *,
    payload: dict | None = None,
    session_user_id: str | None = None,
):
    """Body of :func:`_handle_blocking_query`, run inside the visibility scope."""
    resolve = _resolver_or_tiers(resolve)
    resolve_start = time.perf_counter()
    tracker = _llm_usage_tracker(request)
    session_id: str | None = None
    conversation_history: list[dict[str, str]] | None = None
    if payload and (payload.get("sessionId") or payload.get("startSession") is True) and session_user_id:
        try:
            session_id, conversation_history = await _setup_streaming_session(
                payload=payload,
                session_user_id=session_user_id,
                namespace=request.namespace,
                query=request.query,
                profile=request.profile,
            )
        except Exception as exc:
            # As on the streaming path: one 500 with a fixed message and the requestId. An exception that
            # escaped this generator would reach the caller in bedrock-agentcore's own event, with its text,
            # which can hold a role or memory ARN; so the event and the log line leave the text out.
            logger.error("blocking_session_setup_failed", request_id=request_id, **_failure_fields(exc))
            yield {
                "error": "InternalError",
                "message": "Query resolution failed",
                "requestId": request_id,
                "statusCode": 500,
            }
            return
    try:
        resolution = resolve(request, deadline=_build_deadline(request), conversation_history=conversation_history)
        response = await asyncio.wait_for(start_tracked_task(resolution, tracker), timeout=RESOLVE_TIMEOUT_S)
    except TimeoutError:
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.error("orchestrator_timeout", namespace=request.namespace, request_id=request_id)
        yield _with_llm_usage(
            {
                "error": "TimeoutError",
                "message": "Query resolution timed out",
                "requestId": request_id,
                "statusCode": 504,
                "metadata": {"totalMs": total_ms},
            },
            tracker,
        )
        return
    except AccessDeniedError as e:
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.warning("orchestrator_access_denied", request_id=request_id, reason=e.reason)
        d = e.to_dict(request_id)
        d["metadata"] = {"totalMs": total_ms}
        yield _with_llm_usage(d, tracker)
        return
    except NoResultError as e:
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.info("orchestrator_no_result", request_id=request_id, tier=e.tier)
        d = e.to_dict(request_id)
        d["metadata"] = {"totalMs": total_ms}
        yield _with_llm_usage(d, tracker)
        return
    except ServeError as e:
        # Any other typed serve error (e.g. an ambiguous-reference refusal) carries
        # its own status code and a client-safe message — surface it verbatim rather
        # than collapsing it to a generic 500. Mirrors the streaming path's
        # `except ServeError` branch so the two transports return the same shape.
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.warning("orchestrator_serve_error", request_id=request_id, error_type=e.error_type, message=e.message)
        d = e.to_dict(request_id)
        d["message"] = client_error_message(e.error_type, e.message, schema_vis)
        d["metadata"] = {"totalMs": total_ms}
        yield _with_llm_usage(d, tracker)
        return
    except Exception as e:
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.error("orchestrator_error", error_type=type(e).__name__, error_msg=str(e), request_id=request_id)
        yield _with_llm_usage(
            {
                "error": "InternalError",
                "message": "Query resolution failed",
                "requestId": request_id,
                "statusCode": 500,
                "metadata": {"totalMs": total_ms},
            },
            tracker,
        )
        return

    total_ms = int((time.perf_counter() - resolve_start) * 1000)
    response.result.metadata = {**(response.result.metadata or {}), "totalMs": total_ms}
    response.result.llm_usage = _llm_usage_metrics(tracker)
    response.requestId = request_id
    if session_id:
        response.sessionId = session_id
    # Results-only for a schema-blind caller: withhold every schema-bearing
    # field, not only the SQL/SPARQL artifacts. Scrubbed before the turn is
    # persisted, as on the streaming path.
    scrub_query_result(response.result, schema_vis)
    yield response.model_dump(by_alias=True, exclude_none=True, mode="json")
    if session_id and session_user_id:
        await _persist_streamed_turn(session_user_id, session_id, request, response, request_id)


async def _handle_streaming_query(payload: dict, request, request_id: str, session_user_id: str, resolve=None):
    """Streaming SSE query resolution. Yields SSE event strings.

    Visibility is resolved before any step is streamed (a step's detail can name
    tables or ontology edges, so it is scrubbed before it leaves) and published
    for the resolution as in :func:`_handle_blocking_query`.
    """
    schema_vis = await _schema_visibility(request.namespace, request.profile)
    async with request_columns_scope(request.namespace, request.profile, COLUMNS_LOAD_BUDGET_S):
        with schema_visibility_scope(request.namespace, schema_vis):
            stream = _stream_query(payload, request, request_id, session_user_id, schema_vis, resolve)
            async with contextlib.aclosing(stream) as events:
                async for event in events:
                    yield event


async def _stream_query(
    payload: dict, request, request_id: str, session_user_id: str, schema_vis: SchemaVisibility, resolve=None
):
    """Body of :func:`_handle_streaming_query`, run inside the visibility scope."""
    resolve = _resolver_or_tiers(resolve)
    session_id, conversation_history = (None, None)
    try:
        session_id, conversation_history = await _setup_streaming_session(
            payload=payload,
            session_user_id=session_user_id,
            namespace=request.namespace,
            query=request.query,
            profile=request.profile,
        )
    except Exception as exc:
        # Session setup runs before any event is emitted and makes its own
        # Memory/metadata calls, which can hit a transient connection drop. A
        # failure here must still produce a terminal SSE error event rather than
        # escape the generator — AgentCore would otherwise close the stream with
        # no terminal event (a silent cut the web app and harness cannot tell
        # apart from a successful-but-empty response).
        logger.error("sse_session_setup_failed", request_id=request_id, **_failure_fields(exc))
        yield SSEEmitter(request_id).format_error("InternalError", "Query resolution failed", 500)
        return

    emitter = SSEEmitter(request_id, session_id)

    async def on_step(step: TraceStep) -> None:
        emitter.queue_step(scrub_trace_step(step, schema_vis))

    async def on_token(text: str) -> None:
        # Answer tokens can't be redacted reliably (an identifier can span
        # tokens), so a schema-blind caller gets only the redacted final answer
        # in the done event.
        if schema_vis.full:
            emitter.queue_token(text)

    trace = TraceCollector(on_record=on_step)
    resolve_start = time.perf_counter()
    tracker = _llm_usage_tracker(request)

    async def _run_resolve():
        try:
            response = await asyncio.wait_for(
                resolve(
                    request,
                    trace=trace,
                    on_token=on_token,
                    conversation_history=conversation_history,
                    deadline=_build_deadline(request),
                ),
                timeout=RESOLVE_TIMEOUT_S,
            )
            await trace.flush()
            return response
        except AccessDeniedError:
            # Authorization denials must not leak the trace steps that led to the
            # denial: a T1_FIREWALL step's detail names the restricted tables.
            # `discard()` cancels pending step-emit tasks without delivering.
            trace.discard()
            raise
        except Exception:
            # Best-effort: deliver the steps collected before the failure. A
            # flush error here must NOT skip the sentinel queued in `finally` —
            # if it did, the drain loop below would await a sentinel that never
            # arrives and the request would hang with no terminal SSE event
            # until the transport idle-times out (the silent cut observed on a
            # Tier-3 connection drop).
            try:
                await trace.flush()
            except Exception:
                logger.warning("sse_trace_flush_failed", request_id=request_id, exc_info=True)
            raise
        finally:
            # Always unblock emitter.stream() exactly once, however this
            # coroutine exits (return, handled error, or cancellation). The
            # post-stream block then awaits resolve_task and turns any
            # exception into a terminal error event.
            emitter.close()

    resolve_task = start_tracked_task(_run_resolve(), tracker)

    try:
        async for event_str in emitter.stream():
            yield event_str
    except (asyncio.CancelledError, GeneratorExit):
        resolve_task.cancel()
        emitter.close()
        logger.info("sse_client_disconnected", request_id=request_id)
        return

    try:
        await resolve_task
        response = resolve_task.result()
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        response.result.metadata = {**(response.result.metadata or {}), "totalMs": total_ms}
        response.result.llm_usage = _llm_usage_metrics(tracker)
        response.requestId = request_id
        response.sessionId = session_id
        # Scrubbed before it is emitted AND before the turn is persisted, so a
        # replayed session cannot surface what the live response withheld.
        scrub_query_result(response.result, schema_vis)
        yield emitter.format_done(response.result)
        await _persist_streamed_turn(session_user_id, session_id, request, response, request_id)
    except asyncio.CancelledError:
        logger.info("sse_resolve_cancelled", request_id=request_id)
    except Exception as exc:
        yield _sse_failure(exc, emitter, request_id, resolve_start, tracker, schema_vis)


async def _persist_streamed_turn(session_user_id: str, session_id: str, request, response, request_id: str) -> None:
    """Persist a streamed turn when the request belongs to a session."""
    if _session_manager and session_user_id and session_id:
        await _persist_turn(
            session_user_id=session_user_id,
            session_id=session_id,
            query=request.query,
            namespace=request.namespace,
            response=response,
            request_id=request_id,
        )


def _sse_failure(
    exc: Exception,
    emitter: SSEEmitter,
    request_id: str,
    resolve_start: float,
    tracker: LlmUsageTracker | None,
    schema_vis: SchemaVisibility,
) -> str:
    """The SSE error event a failed resolution ends the stream with, logged by kind, carrying its LLM usage.

    A serve error's message is shown as ``client_error_message`` allows for the caller's schema rights.
    """
    llm_usage = _llm_usage_payload(tracker)
    if isinstance(exc, TimeoutError):
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.error("sse_timeout", request_id=request_id, total_ms=total_ms)
        return emitter.format_error("TimeoutError", "Query resolution timed out", 504, llm_usage=llm_usage)
    if isinstance(exc, AccessDeniedError):
        logger.warning("sse_access_denied", request_id=request_id, reason=exc.reason)
        return emitter.format_error("AccessDenied", "Access denied", 403, llm_usage=llm_usage)
    if isinstance(exc, NoResultError):
        logger.info("sse_no_result", request_id=request_id, tier=exc.tier)
        return emitter.format_error("NoResult", exc.message, exc.status_code, llm_usage=llm_usage)
    if isinstance(exc, ServeError):
        logger.warning("sse_serve_error", request_id=request_id, error_type=exc.error_type, message=exc.message)
        return emitter.format_error(
            exc.error_type,
            client_error_message(exc.error_type, exc.message, schema_vis),
            exc.status_code,
            llm_usage=llm_usage,
            rejection_code=getattr(exc, "rejection_code", None),
        )
    logger.error("sse_resolve_error", request_id=request_id, error_type=type(exc).__name__, exc_info=True)
    return emitter.format_error("InternalError", "Query resolution failed", 500, llm_usage=llm_usage)


def _request_resolver(structured_call: dict | None, context):
    """The resolver for a request: the structured route, or the tiers with the caller's token.

    A structured request goes to the EvaluateMetrics route. Otherwise the tiers get the caller's bearer token, which
    governed and graph Tier 1 send to EvaluateMetrics.
    """
    if structured_call is not None:
        return _structured_resolver(structured_call, context)
    return _tiers_with_caller_token(context)


def _tiers_with_caller_token(context):
    """The tiered resolution with the caller's bearer token, which graph Tier 1 sends to EvaluateMetrics."""
    authorization = structured_request.bearer(context)

    async def resolve(request, trace=None, on_token=None, conversation_history=None, deadline=None):
        return await _resolver_or_tiers(None)(
            request,
            trace=trace,
            on_token=on_token,
            conversation_history=conversation_history,
            deadline=deadline,
            authorization=authorization,
        )

    return resolve


def _structured_resolver(call: dict, context):
    """A resolver with the orchestrator's signature that answers ``call`` through the EvaluateMetrics route."""
    authorization = structured_request.bearer(context)

    async def resolve(request, trace=None, on_token=None, conversation_history=None, deadline=None):
        global _structured_client
        if _structured_client is None:
            _structured_client = structured_request.client_from_env(_metric_access())
        budget = None if deadline is None else deadline.remaining_s()
        # The artifact gates: without an orchestrator there is no Cedar decision, so nothing is shown.
        include_sql, include_sparql = (
            _orchestrator.artifact_gates_for(request) if _orchestrator is not None else (False, False)
        )
        trace = trace if trace is not None else TraceCollector()
        response = await structured_request.resolve(
            _structured_client,
            request,
            call,
            authorization,
            trace,
            budget,
            include_sql=include_sql is True,
            include_sparql=include_sparql is True,
        )
        if _orchestrator is None:
            return response
        # The engine's rows are not validated: recorded, and withheld under blocking.
        return await _orchestrator.guard_unvalidated_answer(response, request.options, request.namespace, trace)

    return resolve


async def _bind_namespace_label_preference(
    namespace: str, namespace_present: bool | None, request_id: str
) -> dict | None:
    """Resolve the namespace language once and bind this request's label preference.

    Readers choose display labels from the namespace's immutable language.
    The existence gate has just read the
    namespace item, so the registry answers from that read. When the item is
    missing or unreadable the request fails closed rather than reading as
    English; only a deployment with no namespaces table at all (existence could
    not be checked, ``namespace_present is None``) proceeds untagged-first.

    Returns:
        ``None`` on success, else the error payload to yield.
    """
    from .clients.sources_registry import NamespaceLanguageUnavailableError

    if _sources_registry is None or namespace_present is not True:
        bind_label_preference(LabelPreference.untagged_first())
        return None
    try:
        language = await _sources_registry.namespace_language(namespace)
        preference = LabelPreference.untagged_first() if language is None else LabelPreference.for_namespace(language)
    except (NamespaceLanguageUnavailableError, LanguageTagError):
        logger.warning("namespace_language_unavailable_fail_closed", namespace=namespace, request_id=request_id)
        return DataSourceUnavailableError("Unable to read namespace language").to_dict(request_id)
    bind_label_preference(preference)
    return None


async def _authorize_namespace_access(
    namespace: str,
    jwt_user_id: str,
    jwt_email: str,
    jwt_groups: list[str],
    payload_profile: dict,
    request_id: str,
) -> tuple[ResolvedProfile | None, dict | None]:
    """Resolve the caller's roles and run the Cedar namespace-admission gate.

    The single namespace authorization point for every namespace-scoped surface —
    the isolated ``translate`` / ``kbSearch`` / ``graphTraverse`` actions AND the
    Tier-1/2/3 query path (CWE-862).

    JWT identity is authoritative; ``payload_profile`` userId/groups are a
    fallback used only when no JWT was forwarded (local/dev). Fails CLOSED: a
    grant-lookup error rejects the request, and Cedar itself denies a caller with
    no resolved roles in prod (``SCL_CEDAR_FAIL_OPEN_NO_ROLES`` governs the dev
    bypass).

    Both the grant lookup (DynamoDB) and the Cedar evaluation (``cedarpy`` plus a
    possible policy read) are blocking, so both are dispatched via
    ``asyncio.to_thread`` to keep them off the event loop.

    CANONICAL-ID CONSTRAINT: the decision is evaluated on the namespace string the
    caller sent, verbatim. The namespace-scoped seed policies match
    ``resourceRoles.contains({role, resourceUID: resource.id})`` and the control
    plane writes grants with ``resourceId`` = the namespace **UUID** (see
    ``grants/create_handler.py``), so a caller must pass the canonical id to be
    authorized. A namespace *name* therefore DENIES even for a granted principal.
    This fails closed: canonicalizing here without also canonicalizing the
    retrieval layer's tenant derivation would admit the caller and then read
    under a tenant derived from the unresolved name. The Playground, data-layer
    and MCP callers all send the id.

    Returns:
        ``(resolved_profile, None)`` when allowed — the resolved profile is handed
        back so the query path can reuse it instead of resolving a second time.
        ``(None, error_dict)`` when rejected — the caller must yield ``error_dict``
        and stop. A policy deny is a 403; an inability to evaluate the policy
        (grant lookup failed) is a retryable 503, so a transient DynamoDB fault
        is not reported to every caller as a permissions change.
    """
    upstream_user_id, upstream_groups = resolve_principal(payload_profile, jwt_user_id, jwt_email, jwt_groups)

    try:
        resolved = await asyncio.to_thread(
            resolve_profile, upstream_user_id, upstream_groups, namespace=namespace, email=jwt_email
        )
    except GrantUnreadableError as exc:
        # The grant exists but can't be read: fail closed (503), as metric-service's strict mode does, so a malformed
        # grant is never read as no restriction. The EMF line names the metric the metric API's grant-read alarm
        # watches, but it reaches that alarm only if CloudWatch extracts EMF from this runtime's log group, which is
        # not shown.
        logger.warning("metric_grant_read_failed", namespace=namespace, request_id=request_id, exc_info=True)
        emit_metric("COA/MetricService", "MetricGrantReadFailed", 1, unit="Count")
        return None, exc.to_dict(request_id)
    except Exception:
        # A grant-lookup failure must never widen access — reject rather than
        # dispatch retrieval with an unresolved (empty) profile. Reported as a
        # retryable 503 because the caller's permissions are unknown,
        # not denied: a DynamoDB blip must not look like mass access revocation. Counted on the grant-read metric
        # all the same, so a throttled grant table is counted, not only logged.
        logger.warning("namespace_authz_resolve_failed", namespace=namespace, request_id=request_id, exc_info=True)
        emit_metric("COA/MetricService", "MetricGrantReadFailed", 1, unit="Count")
        return None, GrantUnreadableError("Unable to verify access").to_dict(request_id)

    gate_profile: dict[str, Any] = {}
    resolved.inject_into(gate_profile)
    decision = await asyncio.to_thread(_orchestrator.authorize_namespace, namespace, gate_profile)
    if decision.denied:
        logger.warning(
            "namespace_authz_denied",
            namespace=namespace,
            user_id=upstream_user_id or "unknown",
            request_id=request_id,
        )
        return None, AccessDeniedError(decision.reason or "not permitted to query this namespace").to_dict(request_id)

    try:
        async with asyncio.timeout(10):
            resolved.metric_name_aliases = await resolve_names(resolved.allowed_metrics, namespace, _metric_grant_graph)
    except Exception:
        logger.warning("metric_grant_name_resolution_failed", namespace=namespace, request_id=request_id, exc_info=True)
        emit_metric("COA/MetricService", "MetricGrantReadFailed", 1, unit="Count")
        return None, GrantUnreadableError("Unable to verify current metric permissions").to_dict(request_id)
    return resolved, None


async def _resolve_unscoped_profile(user_id: str, groups: list[str], namespace: str, email: str) -> ResolvedProfile:
    """The caller's profile when no namespace gate ran; a failed grant read is counted, as the gate counts its own."""
    try:
        return await asyncio.to_thread(resolve_profile, user_id, groups, namespace=namespace, email=email)
    except Exception:
        emit_metric("COA/MetricService", "MetricGrantReadFailed", 1, unit="Count")
        raise


def _for_caller(payload: dict, error: dict) -> dict:
    """A flat error dict as the caller reads it: a typed SSE error event when it streams.

    The Playground drops an event without a type and a requestId; a blocking caller (MCP,
    data-layer) reads the flat shape.
    """
    if not payload.get("stream"):
        return error
    event = SSEEmitter(error["requestId"]).format_error(
        error["error"], error["message"], error["statusCode"], rejection_code=error.get("rejectionCode")
    )
    if "details" in error:
        event["payload"]["details"] = error["details"]
    return event


# The caller's requestId goes into the response, its SSE events and the logs, so only a short
# ASCII id (the Playground sends a UUID; the MCP server sends none) is kept: the Playground drops
# an event whose requestId is not a string, and one UTF-8 cannot encode fails the SDK's SSE
# encoding, which then sends its own error in place of this one.
_CALLER_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def _request_id(body: dict) -> str:
    """The body's requestId when it has the form of one, else a new UUID."""
    value = body.get("requestId")
    if isinstance(value, str) and _CALLER_TOKEN.fullmatch(value):
        return value
    return str(uuid.uuid4())


# The actions invoke branches on (a test checks the list against them). invoke's own log lines of
# the body, written before the identity check, hold none of its key names, which can carry anything,
# only its shape, and no action but a known one ("unknown" otherwise). Their requestId is the
# caller's when it has the form of one, as in the response.
_KNOWN_ACTIONS = frozenset(
    {
        "createSession",
        "deleteSession",
        "getRecentSession",
        "getSessionHistory",
        "graphTraverse",
        "kbSearch",
        "listSessions",
        "sparqlQuery",
        "translate",
    }
)


def _known_action(action: object) -> str | None:
    """The action for a log line written before the identity check: itself only when it is a known one."""
    if action is None or (isinstance(action, str) and action in _KNOWN_ACTIONS):
        return action
    return "unknown"


def _body_shape(body: dict) -> dict:
    """What a log line written before the identity check may say of the body."""
    return {"key_count": len(body), "has_query": "query" in body, "has_namespace": "namespace" in body}


@app.entrypoint
async def invoke(payload: dict, context=None):
    """Main entrypoint — AgentCore @app.entrypoint streaming handler.

    All consumer surfaces (Lambda handlers, Playground SSE, MCP) route here.
    Payload follows the InvokeRequest schema.

    This is an async generator:
    - Non-streaming responses (session actions, data-layer): yield single dict, return
    - Streaming queries (Playground SSE): yield multiple SSE event strings

    Health checks use the built-in GET /ping endpoint per AgentCore protocol.

    No exception leaves it. One that escapes the handling (:func:`_invoke`) ends the answer with a
    fixed 500, a typed SSE error event for a streaming caller, that names none of it. The event
    bedrock-agentcore would send instead carries the exception's text, which can hold a role or
    memory ARN, and no ``statusCode``, so a caller that takes a missing status as 200 would pass it on.
    """
    # The body can be any JSON value (an array, null): only an object has fields to read.
    body = payload if isinstance(payload, dict) else {}
    request_id = _request_id(body)
    try:
        async for event in _invoke(payload, context, body, request_id):
            yield event
    except Exception as exc:
        logger.error("invoke_failed", request_id=request_id, **_failure_fields(exc))
        yield _for_caller(
            body,
            {"error": "InternalError", "message": "Request failed", "requestId": request_id, "statusCode": 500},
        )


async def _invoke(payload: Any, context: Any, body: dict, request_id: str) -> AsyncIterator[Any]:
    """What :func:`invoke` answers ``payload`` (``body`` when it is an object, else ``{}``) with."""
    # The identity check below must come first, with nothing assumed about the body.
    logger.info("invoke_entry", has_context=context is not None, **_body_shape(body))

    action = body.get("action")
    # A scope is bound below only for a namespace request; never inherit one.
    unbind_run_scope()

    # See identity.py for the full trust model explanation.
    _jwt_user_id, _jwt_email, _jwt_groups = extract_jwt_identity(context)
    if not context:
        logger.info("invoke_no_context", **_body_shape(body))
    # Every action acts for a caller: without a token identity there is none, unless a
    # local run (ALLOW_BODY_IDENTITY=true) lets the body name one. Refused before
    # initialization, so such a caller gets this 401 alone whatever state the service is
    # in. It is an event, not an HTTP status: the SDK streams this generator as HTTP 200
    # (README, "Requests without a token").
    if not (_jwt_user_id or _jwt_email) and not body_identity_allowed():
        logger.warning("invoke_no_identity", action=_known_action(action), request_id=request_id)
        if body.get("stream"):  # the Playground reads only typed SSE events
            yield SSEEmitter(request_id).format_error("Unauthorized", "A signed-in identity is required", 401)
        else:
            yield {
                "error": "Unauthorized",
                "message": "A signed-in identity is required",
                "requestId": request_id,
                "statusCode": 401,
            }
        return

    if not isinstance(payload, dict):
        yield _invalid_payload([{"field": "body", "type": "dict_type"}], request_id, stream=False)
        return
    wrong_types = _wrong_field_types(payload)
    if wrong_types:
        yield _invalid_payload(wrong_types, request_id, stream=bool(payload.get("stream")))
        return
    if "profile" in payload and payload["profile"] is None:
        payload["profile"] = {}  # as when it is left out

    try:
        await _ensure_initialized()
        if action not in _ISOLATED_ACTIONS:
            await _ensure_query_path_initialized()
    except Exception as e:
        logger.error("invoke_init_failed", request_id=request_id, **_failure_fields(e))
        yield _for_caller(
            payload,
            {"error": "InternalError", "message": "Initialization failed", "requestId": request_id, "statusCode": 500},
        )
        return

    if _orchestrator is None:
        logger.warning("invoke_not_ready", request_id=request_id)
        yield _for_caller(
            payload,
            {"error": "InternalError", "message": "Service not ready", "requestId": request_id, "statusCode": 503},
        )
        return

    if action == "getRecentSession" and _session_metadata:
        user_id = resolve_user_id(payload, _jwt_user_id, _jwt_email)
        if not user_id:
            yield {
                "error": "ValidationError",
                "message": "userId required in profile",
                "requestId": request_id,
                "statusCode": 400,
            }
            return
        recent = await handle_get_recent_session(payload, request_id, user_id, _session_metadata, _session_manager)
        if recent.get("messages"):
            try:
                vis, restricted = await _replay_access(
                    payload, recent.get("namespace", ""), _jwt_user_id, _jwt_email, _jwt_groups
                )
            except GrantUnreadableError as error:
                yield error.to_dict(request_id)
                return
            recent["messages"] = scrub_session_messages(
                readable_history(recent["messages"], restricted=restricted), vis
            )
        yield recent
        return

    if action == "getSessionHistory" and _session_manager:
        user_id = resolve_user_id(payload, _jwt_user_id, _jwt_email)
        history = await handle_get_session_history(payload, request_id, user_id, _session_manager, _session_metadata)
        if history.get("messages"):
            namespace = payload.get("namespace", "")
            if not namespace and _session_metadata:
                namespace = await _session_metadata.get_session_namespace(user_id, payload.get("sessionId", "")) or ""
            try:
                vis, restricted = await _replay_access(payload, namespace, _jwt_user_id, _jwt_email, _jwt_groups)
            except GrantUnreadableError as error:
                yield error.to_dict(request_id)
                return
            history["messages"] = scrub_session_messages(
                readable_history(history["messages"], restricted=restricted), vis
            )
        yield history
        return

    if action == "createSession" and _session_metadata:
        user_id = resolve_user_id(payload, _jwt_user_id, _jwt_email)
        yield await handle_create_session(payload, request_id, user_id, _session_metadata)
        return

    if action == "listSessions" and _session_metadata:
        user_id = resolve_user_id(payload, _jwt_user_id, _jwt_email)
        yield await handle_list_sessions(payload, request_id, user_id, _session_metadata)
        return

    if action == "deleteSession" and _session_metadata:
        user_id = resolve_user_id(payload, _jwt_user_id, _jwt_email)
        yield await handle_delete_session(payload, request_id, user_id, _session_metadata, _session_manager)
        return

    # Strip injectable ROLE fields only. Keep identity fields (userId, groups,
    # email) — the full-query path below needs them for resolve_profile().
    payload.setdefault("profile", {})
    for reserved in ("globalRoles", "resourceRoles", "sub", "tableAllowlist", "columnDenylist", "allowedMetrics"):
        payload["profile"].pop(reserved, None)

    # Query-bearing actions are validated before namespace lookup or any other
    # backend call. The full query path validates again through InvokeRequest;
    # this early gate protects isolated actions and prevents oversized input from
    # reaching synchronous Unicode segmentation.
    if action in (None, "translate", "kbSearch"):
        try:
            payload["query"] = validate_query_text(payload.get("query"))
        except ValueError:
            yield _invalid_payload(
                [{"field": "query", "type": "value_error"}], request_id, stream=bool(payload.get("stream"))
            )
            return
    if action is None and payload.get("sessionId") is not None:
        session_id = payload.get("sessionId")
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
            yield _invalid_payload(
                [{"field": "sessionId", "type": "pattern_mismatch"}], request_id, stream=bool(payload.get("stream"))
            )
            return

    # The sparqlQuery action carries a query too: refuse a missing or oversized one
    # before any backend call. The handler parses and checks it in full.
    if action == "sparqlQuery":
        sparql = payload.get("sparql")
        if not isinstance(sparql, str) or not sparql.strip() or len(sparql) > MAX_SPARQL_CHARS:
            yield {
                "error": "ValidationError",
                "message": "Invalid request payload",
                "details": [{"field": "sparql", "type": "value_error"}],
                "requestId": request_id,
                "statusCode": 400,
            }
            return

    # Reject malformed namespaces (path traversal, spaces, special chars) with a
    # 400 BEFORE any downstream lookup, so callers get a validation error instead
    # of a 404 masking their input mistake. The regex matches the constraint on
    # InvokeRequest.namespace so behavior is identical between paths.
    namespace = payload.get("namespace", "")
    if namespace and not _NAMESPACE_PATTERN.fullmatch(namespace):
        yield _for_caller(
            payload,
            {
                "error": "ValidationError",
                "message": "Invalid namespace format",
                "details": [{"field": "namespace", "type": "pattern_mismatch"}],
                "requestId": request_id,
                "statusCode": 400,
            },
        )
        return

    # A request for a namespace that does not exist returns 404 rather than a
    # Tier-3 "no information available" 200. Session CRUD actions returned above
    # and are not gated. namespace_exists() returns None when it cannot check:
    # fail closed when the namespaces table is configured, proceed when it is not.
    if namespace and _sources_registry is not None:
        namespace_present = await _sources_registry.namespace_exists(namespace)
        if namespace_present is False:
            yield _for_caller(payload, NamespaceNotFoundError(f"Namespace '{namespace}' not found").to_dict(request_id))
            return
        if namespace_present is None and _sources_registry.namespaces_configured:
            logger.warning("namespace_exists_indeterminate_fail_closed", namespace=namespace, request_id=request_id)
            yield _for_caller(payload, DataSourceUnavailableError("Unable to verify namespace").to_dict(request_id))
            return
        language_error = await _bind_namespace_label_preference(namespace, namespace_present, request_id)
        if language_error is not None:
            yield _for_caller(payload, language_error)
            return
        # Document readers return only committed runs.
        if _sources_registry.available:
            bind_run_scope(namespace, _sources_registry.run_visibility)

    # Single namespace admission gate (see _authorize_namespace_access). Session
    # CRUD actions returned above and are not gated (they are user-scoped). The
    # resolved profile is reused by the query path below.
    resolved_profile: ResolvedProfile | None = None
    if namespace:
        resolved_profile, authz_error = await _authorize_namespace_access(
            namespace, _jwt_user_id, _jwt_email, _jwt_groups, payload.get("profile", {}), request_id
        )
        if authz_error is not None:
            # Streaming callers (the web Playground) accept only typed envelopes
            # (`type` in {step, token, done, error, rows}); a flat error dict is
            # dropped by the client, so the user would see no error at all when a
            # namespace admission check denies the request. Blocking callers
            # (MCP, data-layer actions) read the flat shape and keep it.
            if payload.get("stream", False):
                # ``authz_error`` is always a ServeError.to_dict() (AccessDeniedError or
                # DataSourceUnavailableError), so the keys are present. The Tier-1/2
                # streaming deny path reports "AccessDenied"; keep one spelling for clients.
                error_name = authz_error["error"]
                client_name = "AccessDenied" if error_name == "AccessDeniedError" else error_name
                yield SSEEmitter(request_id).format_error(
                    client_name, authz_error["message"], authz_error["statusCode"]
                )
            else:
                yield authz_error
            return

    try:
        if action == "translate":
            # Independent, so run concurrently; the scrub still applies to the
            # result, so a failed visibility check withholds as before.
            translated, vis = await asyncio.gather(
                _handle_translate(payload, request_id, _action_profile(namespace, resolved_profile)),
                _schema_visibility(namespace, _action_profile(namespace, resolved_profile)),
            )
            yield scrub_translate_response(translated, vis)
            return
        if action == "kbSearch":
            yield await _handle_kb_search(payload, request_id)
            return
        if action == "graphTraverse":
            traversed, vis = await asyncio.gather(
                _handle_graph_traverse(payload, request_id, resolved_profile),
                _schema_visibility(namespace, _action_profile(namespace, resolved_profile)),
            )
            yield scrub_graph_traverse_response(traversed, vis)
            return
        if action == "sparqlQuery":
            yield await _handle_sparql_query(payload, request_id, resolved_profile)
            return
    except ServeError as e:
        yield e.to_dict(request_id)
        return

    try:
        request = InvokeRequest(
            query=payload.get("query", ""),
            namespace=payload.get("namespace", ""),
            profile=payload.get("profile", {}),
            options=payload.get("options", {}),
        )
    except ValidationError as e:
        logger.info("invoke_validation_error", errors=e.error_count(), request_id=request_id)
        yield _invalid_payload(_format_validation_errors(e), request_id, stream=bool(payload.get("stream")))
        return

    # The optional structured request (a Playground sample prompt) is answered by the
    # EvaluateMetrics route instead of the tiers; a body without it resolves as before.
    try:
        structured_call = structured_request.structured_call(payload)
    except ValueError:
        yield _invalid_payload(
            [{"field": structured_request.FIELD, "type": "type_error"}], request_id, stream=bool(payload.get("stream"))
        )
        return
    resolve = _request_resolver(structured_call, context)

    # JWT identity is authoritative when present. The request
    # body is attacker-controlled for direct callers (Playground SSE), so we must
    # NOT trust profile.userId/groups over the cryptographically-validated JWT.
    # profile.* values are only used as fallback when no JWT is forwarded.
    upstream_user_id, upstream_groups = resolve_principal(request.profile, _jwt_user_id, _jwt_email, _jwt_groups)
    _reserved_keys = (
        "userId",
        "groups",
        "globalRoles",
        "resourceRoles",
        "sub",
        "email",
        "tableAllowlist",
        "columnDenylist",
        "allowedMetrics",
    )
    injected = [k for k in _reserved_keys if k in request.profile and k not in ("userId", "groups", "email")]
    if injected:
        logger.warning(
            "client_role_injection_stripped",
            stripped_keys=injected,
            user_id=upstream_user_id or "unknown",
            request_id=request_id,
        )
    for reserved in _reserved_keys:
        request.profile.pop(reserved, None)
    if resolved_profile is not None:
        # Reuse the profile resolved for the admission gate above — same principal,
        # same namespace — so the query path does not repeat the grant lookup.
        resolved_profile.inject_into(request.profile)
    elif upstream_user_id:
        # Reached only when the admission gate did not run (no namespace on the
        # request), so this is the non-namespace-scoped fallback. Threaded for the
        # same reason as the gate's own lookup: resolve_profile does blocking
        # DynamoDB I/O and must not run on the event loop.
        resolved = await _resolve_unscoped_profile(upstream_user_id, upstream_groups, request.namespace, _jwt_email)
        resolved.inject_into(request.profile)

    logger.info(
        "invoke",
        namespace=request.namespace,
        query_length=len(request.query),
        structured=structured_call is not None,
        request_id=request_id,
    )

    # If "stream": true in payload, yield SSE events progressively.
    # Otherwise yield a single dict (backward compat for MCP/data-layer callers).
    stream_mode = payload.get("stream", False)

    # Bind the request id for the query, so log lines emitted deep in the
    # resolve path (merge_contextvars) carry it without threading it through.
    structlog.contextvars.bind_contextvars(request_id=request_id)
    try:
        session_user_id = _jwt_user_id or upstream_user_id
        if not stream_mode:
            async for event in _handle_blocking_query(
                request, request_id, resolve, payload=payload, session_user_id=session_user_id
            ):
                yield event
            return

        try:
            async for event in _handle_streaming_query(payload, request, request_id, session_user_id, resolve):
                yield event
        except Exception as exc:
            # Last-resort terminal event. _stream_query emits a terminal
            # done/error on every known path; this guards any unforeseen escape
            # so the client always receives a terminal SSE error event instead
            # of a silently truncated stream.
            logger.error("sse_stream_unhandled", request_id=request_id, error_type=type(exc).__name__, exc_info=True)
            yield SSEEmitter(request_id).format_error("InternalError", "Query resolution failed", 500)
    finally:
        structlog.contextvars.unbind_contextvars("request_id")


def _listen_host() -> str:
    """Every interface in the serve image (COA_SERVE_LISTEN_ALL=1), for AgentCore to reach; else this machine only.

    A local run has no AgentCore JWT authorizer in front of it, and auth.py decodes a token
    without checking its signature: anyone who could reach the port could name any caller.
    """
    return "0.0.0.0" if in_serve_image() else "127.0.0.1"


if __name__ == "__main__":
    app.run(host=_listen_host(), port=8080)
