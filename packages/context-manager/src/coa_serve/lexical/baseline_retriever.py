# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Lexical-KG retrieval via graphrag-toolkit. No ontology consulted.

Adapter that builds a graphrag-toolkit LexicalGraphQueryEngine for the
selected strategy and exposes a method shaped like
the rest of tier3/. Does NOT subclass any toolkit class.

The published ontology graph (urn:coa:{namespace}:published) is not
consulted. This is the floor against which future ontology-aware
retrieval will be measured.
"""

from __future__ import annotations

import asyncio
import math
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any

import structlog
from botocore.config import Config as BotoConfig
from coa_common import resolve_region
from coa_common.constants import DEFAULT_EMBED_DIMENSIONS, DEFAULT_EMBED_MODEL_ID
from coa_common.run_visibility import RunVisibility, VisibilityStatus

from ..clients.bedrock_role import bedrock_session
from ..graph_context import (
    SUPPORTING_STATEMENTS_KEY,
    bound_supporting_statements,
    encode_supporting_statements,
)
from ..llm_usage import (
    REASON_USAGE_PATCH_INACTIVE,
    CallHandle,
    LlmUsageTracker,
    current_tracker,
    graphrag_retrieval,
)
from ..run_scope import request_run_visibility
from ..step_ids import StepId
from ..tier3.graph_traverser import GraphEntity
from ..tier3.vector_retriever import ChunkResult
from .strategies import (
    _PRESERVED_RESULT_SCORE_METADATA_KEY,
    DEFAULT_SPEC,
    StrategySpec,
    score_preservation_installed,
)

# WORKAROUND: graphrag-toolkit v3.18.3 hardcodes a retired Bedrock model
# (us.anthropic.claude-3-7-sonnet-20250219-v1:0) as the default for both
# extraction and response LLMs, and the GraphRAGConfig.response_llm setter does
# not propagate to keyword_vss_provider, so patch the module-level constants.
# ensure_graphrag_configured() applies the patch before the first toolkit store
# or engine is built.
# TODO: Remove once graphrag-toolkit publishes a fix with active model defaults.
#
# Model resolution: GRAPHRAG_LLM_MODEL (explicit override), then BEDROCK_MODEL_ID
# (serve-stack always sets it from bedrockLlmModelId, which synth validates for
# the deploy region), then the US default. ``or`` so an empty value falls through.
_ACTIVE_MODEL = (
    os.environ.get("GRAPHRAG_LLM_MODEL") or os.environ.get("BEDROCK_MODEL_ID") or "us.anthropic.claude-sonnet-5"
)

logger = structlog.get_logger(__name__)

# graphrag_toolkit (and the llama-index stack under it) is imported only on the
# path that uses it: importing it costs several seconds (most of the Context
# Manager's per-process initialization, measured with ``python -X importtime``),
# and requests that never reach Tier-3 lexical retrieval should not pay that.
# This also restores the botocore sync-only invariant stated in strategies.py
# (no toolkit import at module load).
_graphrag_configured = False
_graphrag_config_lock = threading.Lock()


def ensure_graphrag_configured() -> None:
    """Import graphrag-toolkit and apply serve's process-wide toolkit config, once.

    Must run before any toolkit store or engine is built (``GraphRAGConfig`` is a
    process singleton read at construction): it patches the retired default
    models, then pins the region and the dedicated-role models. Idempotent and
    thread-safe — retrieval builds engines on worker threads.
    """
    global _graphrag_configured
    if _graphrag_configured:
        return
    with _graphrag_config_lock:
        if _graphrag_configured:
            return
        import graphrag_toolkit.lexical_graph.config as _graphrag_cfg

        _graphrag_cfg.DEFAULT_RESPONSE_MODEL = _ACTIVE_MODEL
        _graphrag_cfg.DEFAULT_EXTRACTION_MODEL = _ACTIVE_MODEL

        from graphrag_toolkit.lexical_graph import GraphRAGConfig

        # Pin embed_model to the shared default so serve retrieves with the SAME
        # model doc-kg-build ingested chunks with. Pass an embedding
        # INSTANCE, not a string: the toolkit's string path omits Cohere's
        # output_dimension → 1536-dim query vectors vs the 1024-dim index.
        region = resolve_region()
        GraphRAGConfig.aws_region = region
        GraphRAGConfig.embed_dimensions = DEFAULT_EMBED_DIMENSIONS
        _use_bedrock_role(GraphRAGConfig)
        _graphrag_configured = True
        logger.info("graphrag_toolkit_configured", active_model=_ACTIVE_MODEL)


def _use_bedrock_role(config) -> None:
    """Point the toolkit's LLMs and embedding at the dedicated role.

    Public setters only; the toolkit's own session (S3, AOSS, Neptune) stays on the runtime role. Without a role,
    ``bedrock_session`` raises before anything is set: no default-chain fallback.
    """
    from llama_index.llms.bedrock_converse import BedrockConverse

    from .role_embedding import RoleEmbedding

    region = resolve_region()
    session = bedrock_session(region)
    llm_config = BotoConfig(retries={"max_attempts": 50, "mode": "standard"}, read_timeout=60)
    for setter in ("response_llm", "extraction_llm"):
        setattr(
            config,
            setter,
            BedrockConverse(
                model=_ACTIVE_MODEL,
                temperature=0.0,
                max_tokens=4096,
                region_name=region,
                client=session.client("bedrock-runtime", region_name=region, config=llm_config),
            ),
        )
    config.embed_model = RoleEmbedding(
        embed_model_id=os.environ.get("BEDROCK_EMBED_MODEL_ID", DEFAULT_EMBED_MODEL_ID),
        embed_dimensions=DEFAULT_EMBED_DIMENSIONS,
        embed_region=region,
    )


# Bound the number of worker threads used for synchronous toolkit retrieval.
# A timed-out toolkit call cannot be cancelled (it runs to completion on its
# worker), so without a bound each timed-out query would leak a thread against
# the shared default executor. A dedicated, bounded pool caps concurrency:
# excess concurrent lexical calls queue rather than spawning unbounded threads.
_LEXICAL_MAX_WORKERS = int(os.environ.get("LEXICAL_MAX_WORKERS", "4"))

# Most query engines one retriever keeps: every one of the 8 strategies
# (lexical/strategies.py) for 4 namespaces. Past it the least recently used engine
# is dropped and rebuilt on its next request. Dropping the reference is enough:
# the toolkit's stores and engine have no close(), and a dropped engine may still
# be mid-retrieval on another worker thread.
# shortcut: a fixed count, not a memory budget, because one engine's memory has not
# been measured; size it from a measurement if a runtime's memory becomes a concern.
_ENGINE_CACHE_MAX_ENTRIES = 32

# Default values used when the toolkit node metadata does not carry the
# expected fields.
_DEFAULT_ENTITY_TYPE = "lexical_entity"

# Vector indexes serve OPENS for retrieval. MUST mirror kg-build's EMBEDDING_INDEXES
# (currently ``chunk,topic``) — naming an index the graph does not have is not
# harmless: the toolkit's ``index_exists`` treats a missing index as its cue to
# CREATE one, and on AOSS NEXTGEN that create is rejected with
# ``illegal_argument_exception: Field parameter 'engine' is not supported`` (the
# incompatibility kg-build monkey-patches, which serve does not). The exception is
# logged and swallowed, leaving a broken index handle behind. ``topic`` must still
# be named explicitly or TopicBeamSearch gets a DummyVectorIndex.
#
# Env-overridable so a graph built with a different EMBEDDING_INDEXES set can be
# read without a deploy; keep the two in lockstep.
_READ_EMBEDDING_INDEXES = [
    name.strip() for name in os.environ.get("READ_EMBEDDING_INDEXES", "chunk,topic").split(",") if name.strip()
]

# Tenant override seam (eval-only). In production the retriever derives
# ``tenant_id = to_graphrag_tenant_id(namespace)``; ``tenant_id_override=None``
# (the default) keeps that.
#
# ``DEFAULT_TENANT_OVERRIDE`` is a sentinel — distinct from ``None`` — meaning
# "read under the graphrag-toolkit *default* tenant" (bare ``__Chunk__`` labels /
# bare ``chunk`` index). Its value is NOT a valid graphrag TenantId (1–25
# lowercase alphanumerics/periods), so it can never collide with a real
# namespace-derived tenant. Only the eval/integ harness uses it; it is NOT wired
# into ``build_lexical_retriever`` or the request path.
DEFAULT_TENANT_OVERRIDE = "__graphrag_default_tenant__"

# One-time guard so an unexpected toolkit metadata shape logs a single warning
# rather than once per node per request (which would be noisy under load).
_shape_mismatch_warned = False


def _warn_shape_mismatch_once(**details) -> None:
    """Emit a single ``logger.warning`` for an unexpected toolkit node shape."""
    global _shape_mismatch_warned
    if not _shape_mismatch_warned:
        _shape_mismatch_warned = True
        logger.warning("baseline_map_results_shape_mismatch", **details)


def _extract_source(metadata: dict) -> tuple[str, dict | None]:
    """Read one source identity and its matching metadata container.

    Tries, in order:
      * ``metadata["source"]["sourceId"]`` — the ``Source`` shape produced by
        ``BedrockContextFormat`` grouping / the ``Source`` pydantic model.
      * ``metadata["source"]`` as a plain string (simple/legacy shape).
      * ``metadata["result"]["source"]`` — the traversal retriever emits the
        raw ``SearchResult`` dump under ``"result"``, whose ``source`` is itself
        either a nested ``Source`` dict (``sourceId``) or a bare string.

    The returned source dict is the exact container that supplied the identity,
    preventing a display name from a lower-priority source from being paired
    with a different identity. Legacy string sources have no metadata container.
    """
    source = metadata.get("source")
    if isinstance(source, dict):
        source_id = source.get("sourceId")
        if isinstance(source_id, str) and source_id.strip():
            return source_id.strip(), source
    elif isinstance(source, str) and source.strip():
        return source.strip(), None

    result = metadata.get("result")
    if isinstance(result, dict):
        result_source = result.get("source")
        if isinstance(result_source, dict):
            source_id = result_source.get("sourceId")
            if isinstance(source_id, str) and source_id.strip():
                return source_id.strip(), result_source
        elif isinstance(result_source, str) and result_source.strip():
            return result_source.strip(), None

    return "", None


def _extract_source_doc(metadata: dict) -> str:
    """Read the opaque source document id from the real toolkit shape."""
    source_document_id, _ = _extract_source(metadata)
    return source_document_id


def _extract_source_doc_name(metadata: dict) -> str:
    """Read the original file name from a toolkit ``Source`` metadata payload.

    The raw ``source_s3_key`` preserves the uploaded file's extension, while
    ``filename`` may name a converted staging artifact, so the raw-key basename
    wins. This mirrors the OpenSearch provenance mapping used by the hand-rolled
    path without treating either path-shaped value as document identity.
    """
    _, source = _extract_source(metadata)
    if source is None:
        return ""

    source_metadata = source.get("metadata")
    if not isinstance(source_metadata, dict):
        return ""
    source_s3_key = source_metadata.get("source_s3_key")
    if isinstance(source_s3_key, str) and source_s3_key:
        return source_s3_key.rsplit("/", 1)[-1]
    filename = source_metadata.get("filename")
    return filename if isinstance(filename, str) else ""


def _finite_score(value: object) -> float | None:
    """Return a finite numeric score, rejecting booleans and malformed values."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    return score if math.isfinite(score) else None


def _extract_relevance_score(metadata: dict) -> float | None:
    """Read the exact ranked toolkit score preserved before ``ClearScores``."""
    result = metadata.get("result")
    if not isinstance(result, dict):
        return None

    result_score = _finite_score(result.get("score"))
    if result_score is not None:
        return result_score

    topics = result.get("topics")
    if not isinstance(topics, list):
        return None

    for topic in topics:
        if not isinstance(topic, dict):
            continue
        chunks = topic.get("chunks")
        if not isinstance(chunks, list):
            continue
        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            chunk_metadata = chunk.get("metadata")
            if not isinstance(chunk_metadata, dict):
                continue
            preserved_score = _finite_score(chunk_metadata.get(_PRESERVED_RESULT_SCORE_METADATA_KEY))
            if preserved_score is not None:
                return preserved_score

    return None


def _source_level_chunks(metadata: dict, node_score: float | None) -> list[ChunkResult] | None:
    """Expand a toolkit source-level wrapper into its actual chunk records.

    Traversal retrievers return one formatted ``NodeWithScore`` per source, while
    retaining the unformatted ``SearchResult`` under ``metadata["result"]``.
    Its node id and text describe the aggregate wrapper, not evidence. ``None``
    means this is not that wrapper shape; an empty list means it is a wrapper but
    contains no usable chunk details and must not fall back to aggregate JSON.
    """
    result = metadata.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("topics"), list):
        return None

    source_document_id, _ = _extract_source(metadata)
    if not source_document_id:
        return []
    source_document_name = _extract_source_doc_name(metadata)
    result_score = _finite_score(result.get("score"))
    chunks: list[ChunkResult] = []

    for topic in result["topics"]:
        if not isinstance(topic, dict) or not isinstance(topic.get("chunks"), list):
            continue
        for raw_chunk in topic["chunks"]:
            if not isinstance(raw_chunk, dict):
                continue
            chunk_id = raw_chunk.get("chunkId")
            if chunk_id is None or not str(chunk_id).strip():
                continue
            chunk_metadata = raw_chunk.get("metadata")
            if not isinstance(chunk_metadata, dict):
                chunk_metadata = {}
            text = raw_chunk.get("value")
            if not isinstance(text, str) or not text:
                text = chunk_metadata.get("value")
            if not isinstance(text, str) or not text:
                continue

            score_candidates = (
                _finite_score(raw_chunk.get("score")),
                _finite_score(chunk_metadata.get(_PRESERVED_RESULT_SCORE_METADATA_KEY)),
                result_score,
                node_score,
            )
            score = next((candidate for candidate in score_candidates if candidate is not None), 0.0)
            chunks.append(
                ChunkResult(
                    chunk_id=str(chunk_id),
                    text=text,
                    source_doc=source_document_id,
                    source_doc_name=source_document_name,
                    relevance_score=score,
                )
            )

    return _with_source_statements(chunks, result["topics"])


def _with_source_statements(chunks: list[ChunkResult], topics: list) -> list[ChunkResult]:
    """Carry the source's retrieved statements on its first chunk that has text."""
    statements = _topic_statements(topics)
    if not statements:
        return chunks
    for index, chunk in enumerate(chunks):
        if chunk.text.strip():
            return [*chunks[:index], replace(chunk, statements=statements), *chunks[index + 1 :]]
    return chunks


def _topic_statements(topics: list) -> tuple[str, ...]:
    """Read a source's retrieved statements (toolkit strings or ``Statement`` dumps), bounded."""
    texts: list[str] = []
    for topic in topics:
        if not isinstance(topic, dict) or not isinstance(topic.get("statements"), list):
            continue
        for item in topic["statements"]:
            text = item.get("statement") if isinstance(item, dict) else item
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
    return tuple(bound_supporting_statements(texts))


def _append_graph_statement(entity: GraphEntity, text: str) -> GraphEntity:
    """Retain anonymous graph-derived text as bounded GraphContext evidence."""
    properties = dict(entity.properties)
    statements = bound_supporting_statements(
        [
            *bound_supporting_statements(properties.get(SUPPORTING_STATEMENTS_KEY)),
            text,
        ]
    )
    properties[SUPPORTING_STATEMENTS_KEY] = encode_supporting_statements(statements)
    return replace(entity, properties=properties)


def _extract_entities(metadata: dict) -> list[tuple[str, str, str]]:
    """Read entities as ``(uri, label, type)`` tuples from the toolkit shape.

    Primary shape is the toolkit ``EntityContexts`` dump under
    ``metadata["entity_contexts"]``::

        {"contexts": [{"entities": [{"entity": {"entityId", "value",
         "classification"}, "score": ...}]}], "keywords": [...]}

    Falls back to the simple/legacy ``metadata["entities"]`` list-of-strings
    shape. Every access is defensive (``.get`` / ``isinstance``) so a partial
    or unexpected structure yields fewer entities rather than raising.
    """
    out: list[tuple[str, str, str]] = []

    entity_contexts = metadata.get("entity_contexts")
    if isinstance(entity_contexts, dict):
        contexts = entity_contexts.get("contexts")
        if isinstance(contexts, list):
            for context in contexts:
                if not isinstance(context, dict):
                    continue
                scored_entities = context.get("entities")
                if not isinstance(scored_entities, list):
                    continue
                for scored in scored_entities:
                    if not isinstance(scored, dict):
                        continue
                    entity = scored.get("entity")
                    if not isinstance(entity, dict):
                        continue
                    value = entity.get("value")
                    if not (isinstance(value, str) and value):
                        continue
                    entity_id = entity.get("entityId")
                    uri = entity_id if isinstance(entity_id, str) and entity_id else value
                    classification = entity.get("classification")
                    entity_type = (
                        classification if isinstance(classification, str) and classification else _DEFAULT_ENTITY_TYPE
                    )
                    out.append((uri, value, entity_type))

    legacy_entities = metadata.get("entities")
    if isinstance(legacy_entities, list):
        for name in legacy_entities:
            if isinstance(name, str) and name:
                out.append((name, name, _DEFAULT_ENTITY_TYPE))

    return out


@dataclass(frozen=True)
class BaselineResult:
    """Result from graphrag-toolkit lexical retrieval."""

    chunks: tuple[ChunkResult, ...]
    entities: tuple[GraphEntity, ...]
    source: str = "graphrag-toolkit/lexical"
    trace_steps: tuple[dict, ...] = ()
    dropped_anonymous_chunks: int = 0
    # True when toolkit score preservation could not be installed, so every
    # ``relevance_score`` on ``chunks`` is 0.0 for reasons unrelated to relevance.
    scores_unranked: bool = False
    # True when nothing was retrieved because the namespace's source list could not be read.
    source_inventory_unavailable: bool = False


@dataclass
class _EngineEntry:
    """A cached engine, the view it filters by (``None``: unfiltered) and its stores."""

    fingerprint: str | None
    engine: object
    graph_store: object
    vector_store: object


def _no_visible_runs(strategy: StrategySpec, view: RunVisibility) -> BaselineResult:
    """The empty result for a view without a predicate: success with no sources, degraded when unreadable.

    The trace detail reaches the client, so it leaves out the view's reason, which
    can name source items and DynamoDB error codes. The request scope logs it.
    """
    unavailable = view.status is VisibilityStatus.UNAVAILABLE
    detail = (
        f"strategy={strategy.name}; source list unavailable, no document results returned"
        if unavailable
        else f"strategy={strategy.name}; no document source is visible"
    )
    step = {
        "step": StepId.LEXICAL_BASELINE_RETRIEVE,
        "status": "degraded" if unavailable else "success",
        "durationMs": 0,
        "detail": detail,
    }
    return BaselineResult(chunks=(), entities=(), trace_steps=(step,), source_inventory_unavailable=unavailable)


class BaselineLexicalRetriever:
    """Lexical-KG retrieval via graphrag-toolkit. No ontology consulted."""

    def __init__(
        self,
        graph_store_uri: str,
        vector_store_uri: str,
        *,
        strategy: StrategySpec = DEFAULT_SPEC,
        retrievers: list | None = None,
        post_processors: list | None = None,
        timeout_s: float = 15.0,
        tenant_id_override: str | None = None,
    ):
        """Configure the graphrag stores, strategy, and lexical retrieval knobs.

        Args:
            graph_store_uri: URI of the graphrag graph store.
            vector_store_uri: URI of the graphrag vector store.
            strategy: Retrieval strategy spec (retrievers + post-processors).
            retrievers: Optional explicit retrievers overriding the strategy (tests).
            post_processors: Optional explicit post-processors overriding the strategy.
            timeout_s: Per-query retrieval timeout in seconds.
            tenant_id_override: Eval-only tenant override; None derives the tenant
                from the namespace (production default).
        """
        self._graph_store_uri = graph_store_uri
        self._vector_store_uri = vector_store_uri
        self._strategy = strategy
        # Optional explicit escape hatch for tests: when provided, these override
        # the strategy's own retriever/post-processor configuration.
        self._retrievers = retrievers
        self._post_processors = post_processors
        self._timeout_s = timeout_s
        # Eval-only tenant override seam (see DEFAULT_TENANT_OVERRIDE).
        self._tenant_id_override = tenant_id_override
        # Engines keyed by (effective_tenant, strategy.name), so neither a
        # per-request strategy nor a tenant override collides with another engine.
        # One entry per key: a changed committed-run view replaces the entry's
        # engine (built on the same stores) instead of adding another.
        # Least recently used first, bounded by ``_ENGINE_CACHE_MAX_ENTRIES``.
        self._engines: OrderedDict[tuple[str | None, str], _EngineEntry] = OrderedDict()
        # Builds in progress, keyed by (effective_tenant, strategy.name, view
        # fingerprint), so concurrent first requests for one engine wait for one
        # build instead of each building an engine of their own.
        self._engine_builds: dict[tuple[str | None, str, str | None], Future[_EngineEntry]] = {}
        # Guards ``_engines`` and ``_engine_builds``. Never held while an engine
        # builds, so a slow build for one key does not hold up any other key.
        self._engines_lock = threading.Lock()
        # Strategy names whose engine could NOT be patched for score preservation.
        # Their zero scores are indistinguishable from irrelevance, so retrieval on
        # them is marked degraded.
        self._unranked_strategies: set[str] = set()

        # Dedicated bounded executor for synchronous toolkit retrieval. Owning a
        # private pool (instead of asyncio's shared default `to_thread` executor)
        # bounds concurrency and prevents a timed-out, uncancellable toolkit call
        # from starving unrelated `to_thread` work.
        self._executor = ThreadPoolExecutor(
            max_workers=_LEXICAL_MAX_WORKERS,
            thread_name_prefix="lexical-retr",
        )

        # The toolkit config (GraphRAGConfig, a process singleton) is applied by
        # ensure_graphrag_configured() when the first engine is built, not here, so
        # constructing the retriever at Context Manager startup imports nothing heavy.

        logger.info(
            "baseline_lexical_retriever_init",
            graph_store_uri=graph_store_uri,
            vector_store_uri=vector_store_uri,
            timeout_s=timeout_s,
        )

    def _get_engine(self, namespace: str, strategy: StrategySpec, view: RunVisibility | None = None):
        """Get or create a query engine, cached per (effective_tenant, strategy.name).

        ``view`` restricts the engine to the runs a reader may return; ``None``
        builds an unfiltered engine. A cached engine built for another view is
        rebuilt on the same stores.

        Runs on the worker threads of ``self._executor``. Each (key, view) is built
        once: a request that arrives while it is building waits for that build, up
        to ``self._timeout_s``, and gets its engine or its error. A failed build is
        not cached, so the next request builds again. The cache keeps at most
        ``_ENGINE_CACHE_MAX_ENTRIES`` engines and drops the least recently used one
        past that.
        """
        from coa_common.constants import to_graphrag_tenant_id

        override_used = self._tenant_id_override is not None
        if not override_used:
            tenant_id: str | None = to_graphrag_tenant_id(namespace)
        elif self._tenant_id_override == DEFAULT_TENANT_OVERRIDE:
            tenant_id = None
        else:
            tenant_id = self._tenant_id_override

        key = (tenant_id, strategy.name)
        fingerprint = view.fingerprint if view is not None else None
        build_key = (tenant_id, strategy.name, fingerprint)

        with self._engines_lock:
            entry = self._engines.get(key)
            if entry is not None and entry.fingerprint == fingerprint:
                self._engines.move_to_end(key)
                return entry.engine
            new_build: Future[_EngineEntry] = Future()
            build = self._engine_builds.setdefault(build_key, new_build)

        if build is not new_build:
            # Another request is building this engine: share its engine or its error.
            try:
                # Bounded so a stalled build cannot pin every worker thread that
                # waits on it; ``retrieve`` turns the timeout into a degraded result.
                return build.result(timeout=self._timeout_s).engine
            except TimeoutError:
                logger.warning(
                    "baseline_lexical_engine_build_wait_timeout",
                    tenant_id=tenant_id,
                    namespace=namespace,
                    strategy=str(strategy.name),
                    timeout_s=self._timeout_s,
                )
                raise

        try:
            new_entry = self._create_entry(namespace, tenant_id, strategy, view, entry, override_used=override_used)
        except BaseException as exc:
            with self._engines_lock:
                del self._engine_builds[build_key]
            build.set_exception(exc)
            raise

        with self._engines_lock:
            del self._engine_builds[build_key]
            self._engines[key] = new_entry
            self._engines.move_to_end(key)
            evicted = []
            while len(self._engines) > _ENGINE_CACHE_MAX_ENTRIES:
                evicted.append(self._engines.popitem(last=False)[0])
        build.set_result(new_entry)
        for evicted_tenant_id, evicted_strategy in evicted:
            logger.info(
                "baseline_lexical_engine_evicted",
                tenant_id=evicted_tenant_id,
                strategy=str(evicted_strategy),
                max_entries=_ENGINE_CACHE_MAX_ENTRIES,
            )
        return new_entry.engine

    def _create_entry(
        self,
        namespace: str,
        tenant_id: str | None,
        strategy: StrategySpec,
        view: RunVisibility | None,
        prior: _EngineEntry | None,
        *,
        override_used: bool,
    ) -> _EngineEntry:
        """Build one cache entry (uncached): on ``prior``'s stores when given, else on new stores."""
        # Deferred: run_filter imports the toolkit, which must not load at module import.
        from .run_filter import filter_config_for

        fingerprint = view.fingerprint if view is not None else None
        filter_config = filter_config_for(view) if view is not None else None
        if prior is not None:
            engine = self._build_engine(
                strategy, prior.graph_store, prior.vector_store, tenant_id=tenant_id, filter_config=filter_config
            )
            logger.info(
                "baseline_lexical_engine_refiltered",
                tenant_id=tenant_id,
                strategy=str(strategy.name),
                **(view.summary() if view is not None else {}),
            )
            return _EngineEntry(fingerprint, engine, prior.graph_store, prior.vector_store)

        # Must set config BEFORE engine creation — singleton pattern.
        ensure_graphrag_configured()

        from graphrag_toolkit.lexical_graph.storage import GraphStoreFactory, VectorStoreFactory

        from .cross_script_prune import patch_cross_script_statement_prune
        from .graphrag_patches import patch_llm_usage_accounting, patch_paginated_search_source
        from .run_filter import patch_statement_source_filter

        # Must run before any index is queried: AOSS NEXTGEN omits knn_vector from the
        # default _source, which silently collapses the TopicBeamSearch beam.
        patch_paginated_search_source()
        # Opt-in LLM cost accounting reads GraphRAG's keyword-LLM usage below its cache.
        patch_llm_usage_accounting()
        # A question in one script must not lose the statements written in another
        # because a few same-script statements share a word with it.
        patch_cross_script_statement_prune()
        # Other runs' copies of a file must not take the committed run's source slots.
        patch_statement_source_filter()

        graph_store = GraphStoreFactory.for_graph_store(self._graph_store_uri)
        # Open the topic index too, or TopicBeamSearch gets a DummyVectorIndex; see
        # _READ_EMBEDDING_INDEXES.
        vector_store = VectorStoreFactory.for_vector_store(self._vector_store_uri, index_names=_READ_EMBEDDING_INDEXES)

        engine = self._build_engine(
            strategy, graph_store, vector_store, tenant_id=tenant_id, filter_config=filter_config
        )

        score_preservation = score_preservation_installed(engine)
        if not score_preservation:
            self._unranked_strategies.add(str(strategy.name))
        logger.info(
            "baseline_lexical_engine_created",
            tenant_id=tenant_id,
            namespace=namespace,
            strategy=str(strategy.name),
            tenant_override_used=override_used,
            score_preservation_installed=score_preservation,
        )
        return _EngineEntry(fingerprint, engine, graph_store, vector_store)

    def _build_engine(
        self,
        strategy: StrategySpec,
        graph_store: Any,
        vector_store: Any,
        *,
        tenant_id: str | None,
        filter_config: Any | None,
    ) -> Any:
        """Build the strategy's engine, or the test-hook engine when overrides are set."""
        if self._retrievers is not None or self._post_processors is not None:
            # Explicit escape hatch for tests: build a traversal engine directly
            # with the supplied retrievers/post-processors, bypassing the strategy.
            return self._build_engine_with_overrides(
                graph_store, vector_store, tenant_id=tenant_id, filter_config=filter_config
            )
        return strategy.build_engine(graph_store, vector_store, tenant_id=tenant_id, filter_config=filter_config)

    def _build_engine_with_overrides(self, graph_store, vector_store, *, tenant_id, filter_config):
        """Build a traversal engine from explicit retrievers/post-processors (test hook)."""
        from graphrag_toolkit.lexical_graph import LexicalGraphQueryEngine
        from graphrag_toolkit.lexical_graph.retrieval.post_processors import BedrockContextFormat

        post_processors = self._post_processors if self._post_processors is not None else [BedrockContextFormat()]
        kwargs = {"tenant_id": tenant_id, "post_processors": post_processors, "filter_config": filter_config}
        if self._retrievers is not None:
            kwargs["retrievers"] = self._retrievers
        return LexicalGraphQueryEngine.for_traversal_based_search(graph_store, vector_store, **kwargs)

    # Bounded retry for transient Neptune connection drops. The toolkit's Neptune
    # client hardcodes ``total_max_attempts=1`` (no retry) and does NOT let us
    # override ``retries`` via config (``create_config`` passes it as an explicit
    # Config kwarg, so an override raises "multiple values for keyword 'retries'").
    # Neptune reaps idle/stale pooled connections even when near-idle (so does the
    # VPC endpoint / NAT, ~350 s idle), so a reused connection can drop on first use
    # mid-request and surface as a transient fault on an idempotent read (safe to
    # retry). This retry is the ONLY lever available for the toolkit's own upstream
    # clients: the graphrag Neptune client hardcodes ``total_max_attempts=1`` and
    # blocks a ``retries`` config override (see ``store_factory``), and the toolkit's
    # opensearch-py vector client is equally un-tunable from here — neither lets us
    # bound pool idle lifetime or enable TCP keepalive. urllib3/botocore do discard a
    # socket that failed on read, so the next attempt runs on a FRESH connection.
    # Two upstreams, so two families of signature, both observed on the deployed serve
    # runtime during the benchmark runs:
    #   Neptune openCypher (boto3/botocore, wrapped as GraphQueryError):
    #     * "Connection was closed before we received a valid response" (ConnectionClosedError)
    #     * "SSL: UNEXPECTED_EOF_WHILE_READING" (the TLS socket closed mid-read)
    #   OpenSearch _search (opensearch-py ConnectionError over urllib3, NOT wrapped):
    #     * "Connection reset" (ECONNRESET on a reused socket)
    #     * "Connection aborted" (urllib3 ProtocolError on a dropped keep-alive)
    #     * "Remote end closed connection" (http.client RemoteDisconnected)
    # ``chunk_based_semantic`` is the most exposed strategy because it fans out the
    # most concurrent Neptune + vector queries (cosine seeds x threaded per-chunk
    # statement expansion + beam), so a single dropped connection there previously
    # zeroed the whole retriever. We match on the message substring rather than the
    # exception type because the toolkit wraps every Neptune failure in a generic
    # GraphQueryError and the opensearch-py errors arrive as their own type.
    # ``unexpected_eof_while_reading`` is matched specifically (not the generic
    # "ssl validation failed") so a genuine, persistent cert misconfiguration is NOT
    # silently retried. Every retried call is a READ, so no non-idempotent write is
    # ever retried.
    _RETRIABLE_QUERY_ERROR_MARKERS = (
        "connection was closed",
        "connectionclosederror",
        "unexpected_eof_while_reading",
        "connection reset",
        "connection aborted",
        "remote end closed connection",
    )
    _MAX_QUERY_ATTEMPTS = 3
    _QUERY_RETRY_BACKOFF_S = 0.5

    def _retrieve_sync(
        self,
        query: str,
        namespace: str,
        strategy: StrategySpec,
        tracker: LlmUsageTracker | None = None,
        work: CallHandle | None = None,
        view: RunVisibility | None = None,
    ) -> list:
        """Synchronous retrieval call (toolkit does not support async).

        Retries a transient Neptune connection drop (idempotent read) up to
        ``_MAX_QUERY_ATTEMPTS`` with linear backoff; any other error propagates on
        the first occurrence (the caller turns it into a degraded result).

        ``tracker`` is the request's LLM usage tracker, captured on the event loop and
        bound here because ``run_in_executor`` does not carry context variables into
        this worker, where GraphRAG makes its keyword-LLM call. ``work`` is the pending
        handle :meth:`retrieve` registered before submission; it closes only when this
        worker finishes, so a response assembled while the retrieval is still queued or
        running reports incomplete usage.
        """
        try:
            with graphrag_retrieval(tracker):
                return self._retrieve_with_retry(query, namespace, strategy, tracker, view)
        finally:
            if tracker is not None and work is not None:
                tracker.end_work(work)

    def _retrieve_with_retry(
        self,
        query: str,
        namespace: str,
        strategy: StrategySpec,
        tracker: LlmUsageTracker | None,
        view: RunVisibility | None = None,
    ) -> list:
        from .graphrag_patches import llm_usage_patch_active

        engine = self._get_engine(namespace, strategy, view)
        if tracker is not None and not llm_usage_patch_active():
            tracker.mark_incomplete(REASON_USAGE_PATCH_INACTIVE)
        last_exc: Exception | None = None
        for attempt in range(1, self._MAX_QUERY_ATTEMPTS + 1):
            try:
                return engine.retrieve(query)
            except Exception as exc:  # noqa: BLE001 - inspect message to decide retry
                if not self._is_retriable_connection_error(exc) or attempt == self._MAX_QUERY_ATTEMPTS:
                    raise
                last_exc = exc
                logger.warning(
                    "baseline_retrieval_connection_retry",
                    attempt=attempt,
                    max_attempts=self._MAX_QUERY_ATTEMPTS,
                    error_type=type(exc).__name__,
                )
                time.sleep(self._QUERY_RETRY_BACKOFF_S * attempt)
        # Unreachable (the loop either returns or raises), but satisfies typing.
        raise last_exc if last_exc is not None else RuntimeError("retrieval failed")

    @classmethod
    def _is_retriable_connection_error(cls, exc: Exception) -> bool:
        """True for a transient Neptune connection drop (safe to retry an idempotent read)."""
        msg = str(exc).lower()
        return any(marker in msg for marker in cls._RETRIABLE_QUERY_ERROR_MARKERS)

    async def retrieve(
        self,
        query: str,
        namespace: str,
        strategy: StrategySpec | None = None,
        *,
        run_visibility: RunVisibility | None = None,
    ) -> BaselineResult:
        """Run the toolkit's retrieval and return chunks + entities.

        Args:
            query: Natural language query.
            namespace: Namespace identifier — used to derive tenant_id for
                       scoping retrieval to the correct graph partition.
            strategy: Optional per-request strategy override; when ``None`` the
                      instance default (set at construction) is used.
            run_visibility: The runs this request may read; ``None`` takes the
                      request's view (:mod:`coa_serve.run_scope`). A view
                      without a predicate retrieves nothing.

        Returns:
            BaselineResult with chunks and entities mapped from toolkit output.
            On timeout or any retrieval error, an empty BaselineResult with an
            error trace step is returned rather than raising.
        """
        resolved = strategy if strategy is not None else self._strategy
        start = time.perf_counter()
        trace_steps: list[dict] = []

        if run_visibility is None:
            run_visibility = await request_run_visibility(namespace)
        if run_visibility is not None and run_visibility.status is not VisibilityStatus.AVAILABLE:
            return _no_visible_runs(resolved, run_visibility)

        try:
            loop = asyncio.get_running_loop()
            # Opt-in LLM usage: the worker can outlive this await (timeout below, or a
            # caller's deadline cancelling it) and only reaches GraphRAG's LLM later, so
            # the retrieval is registered as pending work BEFORE submission.
            tracker = current_tracker()
            work = tracker.begin_work("graphrag_retrieval") if tracker is not None else None
            fut = loop.run_in_executor(
                self._executor, self._retrieve_sync, query, namespace, resolved, tracker, work, run_visibility
            )
            nodes = await asyncio.wait_for(asyncio.shield(fut), timeout=self._timeout_s)
            duration_ms = int((time.perf_counter() - start) * 1000)
            trace_steps.append(
                {
                    "step": StepId.LEXICAL_BASELINE_RETRIEVE,
                    "status": "success",
                    "durationMs": duration_ms,
                    "detail": f"strategy={resolved.name}; {len(nodes)} nodes retrieved",
                }
            )
        except TimeoutError:
            duration_ms = int((time.perf_counter() - start) * 1000)
            logger.warning("baseline_retrieval_timeout", timeout_s=self._timeout_s, duration_ms=duration_ms)
            trace_steps.append(
                {
                    "step": StepId.LEXICAL_BASELINE_RETRIEVE,
                    "status": "error",
                    "durationMs": duration_ms,
                    "detail": f"strategy={resolved.name}; TimeoutError after {self._timeout_s}s",
                }
            )
            return BaselineResult(chunks=(), entities=(), trace_steps=tuple(trace_steps))
        except Exception as e:
            duration_ms = int((time.perf_counter() - start) * 1000)
            logger.error("baseline_retrieval_error", error=str(e), error_type=type(e).__name__)
            trace_steps.append(
                {
                    "step": StepId.LEXICAL_BASELINE_RETRIEVE,
                    "status": "error",
                    "durationMs": duration_ms,
                    "detail": f"strategy={resolved.name}; {type(e).__name__}",
                }
            )
            return BaselineResult(chunks=(), entities=(), trace_steps=tuple(trace_steps))

        chunks, entities, dropped_anonymous_chunks = self._map_results_with_diagnostics(nodes)
        if dropped_anonymous_chunks:
            trace_steps[-1] = {
                **trace_steps[-1],
                "status": "degraded",
                "detail": (
                    f"{trace_steps[-1]['detail']}; "
                    f"dropped {dropped_anonymous_chunks} anonymous or malformed document chunks"
                ),
            }

        scores_unranked = str(resolved.name) in self._unranked_strategies
        if scores_unranked:
            logger.warning(
                "lexical_relevance_scores_unavailable",
                strategy=str(resolved.name),
                namespace=namespace,
                chunks=len(chunks),
            )
            trace_steps[-1] = {
                **trace_steps[-1],
                "status": "degraded",
                "detail": (
                    f"{trace_steps[-1]['detail']}; "
                    "toolkit score preservation is not installed, so every relevance score is 0.0"
                ),
            }

        return BaselineResult(
            chunks=tuple(chunks),
            entities=tuple(entities),
            trace_steps=tuple(trace_steps),
            dropped_anonymous_chunks=dropped_anonymous_chunks,
            scores_unranked=scores_unranked,
        )

    @staticmethod
    def _map_results(nodes: list) -> tuple[list[ChunkResult], list[GraphEntity]]:
        """Map toolkit nodes while preserving the historical two-value test API."""
        chunks, entities, _ = BaselineLexicalRetriever._map_results_with_diagnostics(nodes)
        return chunks, entities

    @staticmethod
    def _map_results_with_diagnostics(nodes: list) -> tuple[list[ChunkResult], list[GraphEntity], int]:
        """Map graphrag-toolkit ``NodeWithScore`` results to Tier 3 data model.

        Logs a single warning on an unexpected shape instead of crashing. Source-less
        text attached to real graph entities is kept in their ``supportingStatements``
        property; all other anonymous text is dropped and counted for tracing.
        """
        chunks: list[ChunkResult] = []
        chunks_seen: set[tuple[str, str]] = set()
        entities_seen: dict[str, GraphEntity] = {}
        dropped_anonymous_chunks = 0

        for node in nodes:
            raw_node_id = getattr(node, "node_id", "")
            node_id = raw_node_id if isinstance(raw_node_id, str) and raw_node_id.strip() else ""
            raw_text = getattr(node, "text", "")
            text = raw_text if isinstance(raw_text, str) and raw_text.strip() else ""

            metadata = node.metadata if hasattr(node, "metadata") and isinstance(node.metadata, dict) else {}
            node_score = _finite_score(node.score) if hasattr(node, "score") else None

            source_doc = _extract_source_doc(metadata)
            extracted_entities = _extract_entities(metadata)
            source_level_chunks = _source_level_chunks(metadata, node_score)

            if metadata and not source_doc and not extracted_entities:
                _warn_shape_mismatch_once(
                    node_id=node_id,
                    metadata_keys=sorted(metadata.keys()),
                )

            if source_level_chunks is not None:
                for chunk in source_level_chunks:
                    chunk_key = (chunk.source_doc, chunk.chunk_id)
                    if chunk_key not in chunks_seen:
                        chunks_seen.add(chunk_key)
                        chunks.append(chunk)
                if not source_level_chunks:
                    dropped_anonymous_chunks += 1
            elif source_doc and node_id and text:
                score = node_score if node_score is not None else (_extract_relevance_score(metadata) or 0.0)
                chunk_key = (source_doc, node_id)
                if chunk_key not in chunks_seen:
                    chunks_seen.add(chunk_key)
                    chunks.append(
                        ChunkResult(
                            chunk_id=node_id,
                            text=text,
                            source_doc=source_doc,
                            source_doc_name=_extract_source_doc_name(metadata),
                            relevance_score=score,
                        )
                    )
            elif (node_id or text) and not (extracted_entities and text and not source_doc):
                # Count every drop except text that is kept below as a graph
                # statement (entities + text, no source document). A node with a
                # source document, text and entities but no node id is neither a
                # chunk nor a statement, so it is counted here too.
                dropped_anonymous_chunks += 1

            for uri, label, entity_type in extracted_entities:
                if uri not in entities_seen:
                    entities_seen[uri] = GraphEntity(
                        uri=uri,
                        label=label,
                        type=entity_type,
                    )
                if not source_doc and source_level_chunks is None and text:
                    entities_seen[uri] = _append_graph_statement(entities_seen[uri], text)

        return chunks, list(entities_seen.values()), dropped_anonymous_chunks
