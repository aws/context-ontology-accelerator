# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Knowledge Graph Build Task — ECS Fargate entrypoint.

Reads pre-processed text files and their metadata sidecars from the
staging S3 prefix, wraps them as LlamaIndex Documents, and runs the
GraphRAG Toolkit's indexing pipeline.  Output: entities and relationships
in Neptune DB, vector embeddings in OpenSearch Serverless. Every Document is
tagged with its source and run and has a per-run ID; when the build succeeds
the task commits the run on the source item.

Environment variables:
  Required (from ECS task definition):
    BUCKET_NAME              — S3 bucket for staging data + extracted artifacts
    DOC_SOURCES_TABLE        — DynamoDB table for doc-source status tracking
    NEPTUNE_ENDPOINT         — Neptune DB endpoint hostname
    OPENSEARCH_ENDPOINT      — OpenSearch Serverless endpoint hostname

  Required (from Step Functions container overrides):
    DOC_SOURCE_ID            — doc-source identifier (DDB sort key)
    NAMESPACE_ID             — namespace / tenant identifier (DDB partition key)
    STAGING_PREFIX           — S3 prefix containing pre-processed text + metadata sidecars
    NAMESPACE_LANGUAGE       — canonical namespace-language snapshot resolved by the
                               Sources API when the ingestion was triggered. Never
                               re-read from the namespace; a non-``en`` value adds a
                               fixed output-language instruction to the proposition
                               and topic extraction prompts.
    RUN_ID                   — ingestion run this task works for
    INGESTION_GENERATION     — generation of that run; with RUN_ID, every source-item write is
                               conditional on the source still owning this run, uncancelled

  Optional:
    EXTRACTION_MODE          — "continuous" (default) or "separated"
    USE_BATCH_INFERENCE      — "true" (default) or "false" — uses Bedrock batch inference
    BATCH_INFERENCE_ROLE_ARN — IAM role for Bedrock batch inference (required if USE_BATCH_INFERENCE=true)
    ENABLE_VERSIONING        — "true" (default) or "false"
    ENABLE_PROPOSITION_EXTRACTION — "true" (default) or "false" — skip for ~50% fewer LLM calls
    INFER_ENTITY_CLASSIFICATIONS — "true" (default) or "false" — derive the entity-class
                                   vocabulary from THIS corpus at ingest start rather than
                                   inheriting graphrag's hardcoded news/finance defaults
                                   ('Company', 'Sports Team', 'Creative Work', …).
    PREFERRED_ENTITY_CLASSIFICATIONS — JSON-encoded list of entity-class labels (e.g.
                                   '["Policy","Claim","Loss Ratio"]'). Non-empty overrides
                                   INFER_ENTITY_CLASSIFICATIONS. Default: "[]".
    PREFERRED_TOPICS          — JSON-encoded list of preferred topic names (e.g.
                                '["Black Tie Gala","Everyday Elegance"]'). Steers which
                                thematic groupings the extractor assigns chunks to
                                (__Topic__ nodes). Empty (default "[]") lets the model
                                name topics freely. There is no INFER_TOPICS flag — the
                                toolkit has no topic inference pass.
    CHUNK_SIZE                — Positive integer to override the toolkit's default
                                SentenceSplitter chunk_size=256; "0" (default) keeps the
                                toolkit default.
    CHUNK_OVERLAP             — Positive integer to override the toolkit's default 25 tokens
                                of overlap; "0" (default) keeps the toolkit default.
    DELETE_PREV_VERSIONS      — "true" or "false" (default) — delete archived versions after ingestion
    NEPTUNE_CONNECT_TIMEOUT_SECONDS — connect timeout for every Neptune client, here and in
                               graph_cleanup (default: 10, bounded 1-120)
    BEDROCK_MODEL_ARN        — Bedrock inference profile ARN (set by Trigger Lambda, no default)
    AWS_REGION               — AWS region (default: us-east-1)
    LOG_LEVEL                — level for our own structlog loggers (default: INFO)
    DEPENDENCY_LOG_LEVEL     — level for third-party stdlib loggers, notably
                               graphrag-toolkit (default: INFO). DEBUG surfaces the
                               batch-write retry ladder but is very verbose.
    KG_HEARTBEAT_INTERVAL_SECONDS — liveness log and run self-fence interval (default: 60;
                                0 disables both)
    EXTRACTION_TIMEOUT_SECONDS — Bedrock extraction read timeout (default: 300;
                                valid range: 1–3600 seconds).
    EXTRACTION_CONNECT_TIMEOUT_SECONDS — Bedrock connection timeout (default: 10;
                                valid range: 0.1–300 seconds).
    EXTRACTION_MAX_ATTEMPTS  — extraction attempts after botocore normalization
                                (default: 5; valid range: 1–20).
    EXTRACTION_NUM_THREADS_PER_WORKER — per-process extraction fan-out used to
                                size the HTTP connection pool (default: 4;
                                valid range: 1–256).
    ONTOLOGY_S3_URI          — location of the user-supplied ontology Turtle
                                (.ttl) for this source: a bare key under this
                                namespace's own upload prefix in the sources bucket
                                (BUCKET_NAME) — validated at CreateSource and
                                re-checked here. Empty (default) = no ontology
                                guidance; see _build_indexing_config's docstring
                                for how it combines with entity-class inference.
    ONTOLOGY_AUTHORITY       — "align" (default) or "strict" — how much authority
                                the ontology has over emitted types.

Notes:
  AOSS NEXTGEN rejects knn_vector mappings with a 'method.engine' key.
  _patch_graphrag_toolkit_for_aoss_nextgen() works around this at startup.
"""

from __future__ import annotations

import inspect
import json
import math
import os
import random
import re
import sys
import time
import traceback
import uuid
from collections.abc import Callable

import structlog
from botocore.exceptions import ClientError, HTTPClientError
from botocore.exceptions import ConnectionError as BotocoreConnectionError
from botocore.parsers import ResponseParserError
from coa_common.config import resolve_region
from coa_common.constants import (
    CANCELLATION_STATE_NONE,
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_DELETE_PREV_VERSIONS,
    DEFAULT_EMBED_DIMENSIONS,
    DEFAULT_EMBED_MODEL_ID,
    DEFAULT_ENABLE_PROPOSITION_EXTRACTION,
    DEFAULT_ENABLE_VERSIONING,
    DEFAULT_EXTRACTION_MODE,
    DEFAULT_INFER_ENTITY_CLASSIFICATIONS,
    DEFAULT_PREFERRED_ENTITY_CLASSIFICATIONS_JSON,
    DEFAULT_PREFERRED_TOPICS_JSON,
    DEFAULT_USE_BATCH_INFERENCE,
    EXTRACTION_BATCH_SIZE,
    LEGACY_COMMITTED_RUN,
    MAX_VOCABULARY_ENTRIES,
    RUN_FENCE_CONDITION,
    RUN_FENCE_NAMES,
    RUN_TAG_GENERATION,
    RUN_TAG_RUN_ID,
    RUN_TAG_SOURCE_ID,
    STAGED_TEXT_EXTENSIONS,
    ExtractionMode,
    run_fence_values,
    run_staging_prefix,
    validate_id,
    validate_namespace_scoped_key,
)
from coa_common.dao import DynamoDBDAO
from coa_common.embeddings import make_llama_index_embedding
from coa_common.language_tags import describe_language, needs_language_instruction
from coa_common.logging import setup_logging
from coa_common.s3 import get_s3_client, list_objects, read_file_bytes
from coa_control_plane_server.models.source_status import SourceStatus

from coa_sources.documents.kg_build import batch_patches
from coa_sources.namespace_language import NAMESPACE_LANGUAGE_ENV, require_language_snapshot

# graphrag-toolkit logs via stdlib ``logging``, so its records only reach
# CloudWatch because setup_logging() bridges stdlib into structlog. Without the
# bridge they fall to ``logging.lastResort`` (stderr, WARNING-only), which drops
# every INFO line — including the per-batch "Running build pipeline [num_workers,
# job_sizes, batch_write_size]" record that is the only place the effective write
# parallelism is reported.
setup_logging(
    os.environ.get("LOG_LEVEL", "INFO"),
    stdlib_log_level=os.environ.get("DEPENDENCY_LOG_LEVEL", "INFO"),
)
logger = structlog.get_logger()


AWS_REGION = resolve_region()
EXTRACTION_MODE = ExtractionMode(os.environ.get("EXTRACTION_MODE", DEFAULT_EXTRACTION_MODE).lower())
USE_BATCH_INFERENCE = os.environ.get("USE_BATCH_INFERENCE", DEFAULT_USE_BATCH_INFERENCE).lower() == "true"
ENABLE_VERSIONING = os.environ.get("ENABLE_VERSIONING", DEFAULT_ENABLE_VERSIONING).lower() == "true"
ENABLE_PROPOSITION_EXTRACTION = (
    os.environ.get("ENABLE_PROPOSITION_EXTRACTION", DEFAULT_ENABLE_PROPOSITION_EXTRACTION).lower() == "true"
)
# When True, graphrag runs a lightweight LLM sweep at ingest start that derives
# the entity-class vocabulary from THIS corpus and replaces the toolkit's
# hardcoded DEFAULT_ENTITY_CLASSIFICATIONS. The toolkit's default is the news/
# finance list ('Company', 'Sports Team', 'Creative Work', …) — inheriting it
# on a non-news corpus mis-guides extraction, so we opt in by default. Costs
# one extra LLM sweep per ingest (see InferClassificationsConfig defaults:
# num_samples=5, num_iterations=1, num_classifications=15).
INFER_ENTITY_CLASSIFICATIONS = (
    os.environ.get("INFER_ENTITY_CLASSIFICATIONS", DEFAULT_INFER_ENTITY_CLASSIFICATIONS).lower() == "true"
)


def _env_str_list(name: str, default_json: str) -> list[str]:
    """Decode a JSON-array-of-strings env var into a cleaned ``list[str]``.

    Entries are stripped and empties dropped. Raises on malformed or wrong-typed
    JSON, so a pipeline bug surfaces as SCAN_FAILED instead of extracting with no
    vocabulary. Over-cap input clamps to ``MAX_VOCABULARY_ENTRIES`` with a warning.
    """
    raw = os.environ.get(name, default_json)
    try:
        decoded = json.loads(raw) if raw else []
        if not isinstance(decoded, list) or not all(isinstance(x, str) for x in decoded):
            raise ValueError("must be a JSON array of strings")
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"{name} is not a JSON array of strings: {raw[:256]!r}") from exc
    cleaned = [x.strip() for x in decoded if x.strip()]
    if len(cleaned) > MAX_VOCABULARY_ENTRIES:
        logger.warning(
            "vocabulary_env_var_over_cap_truncated",
            env_var=name,
            supplied=len(cleaned),
            cap=MAX_VOCABULARY_ENTRIES,
        )
        cleaned = cleaned[:MAX_VOCABULARY_ENTRIES]
    return cleaned


PREFERRED_ENTITY_CLASSIFICATIONS: list[str] = _env_str_list(
    "PREFERRED_ENTITY_CLASSIFICATIONS", DEFAULT_PREFERRED_ENTITY_CLASSIFICATIONS_JSON
)

# Explicit topic vocabulary. Steers the thematic grouping the extractor assigns
# chunks to (``__Topic__`` nodes, later induced as ``skos:Concept``) — a separate
# axis from the entity classifications above (``__Entity__.class`` → ``owl:Class``).
# Empty means "let the model name topics from the chunk text", which is the
# pre-existing behaviour; there is no inference pass to toggle.
PREFERRED_TOPICS: list[str] = _env_str_list("PREFERRED_TOPICS", DEFAULT_PREFERRED_TOPICS_JSON)

# Optional chunk-size / chunk-overlap override. 0 (default) means "use the
# graphrag-toolkit default" (SentenceSplitter 256/25). A malformed value degrades
# to that default with a logged warning instead of crashing at import.
try:
    CHUNK_SIZE = int(os.environ.get("CHUNK_SIZE", str(DEFAULT_CHUNK_SIZE)))
    CHUNK_OVERLAP = int(os.environ.get("CHUNK_OVERLAP", str(DEFAULT_CHUNK_OVERLAP)))
except (TypeError, ValueError) as _chunk_exc:
    logger.warning(
        "invalid CHUNK_SIZE/CHUNK_OVERLAP, using toolkit defaults",
        chunk_size=os.environ.get("CHUNK_SIZE"),
        chunk_overlap=os.environ.get("CHUNK_OVERLAP"),
        error=str(_chunk_exc),
    )
    CHUNK_SIZE = DEFAULT_CHUNK_SIZE
    CHUNK_OVERLAP = DEFAULT_CHUNK_OVERLAP

DELETE_PREV_VERSIONS = os.environ.get("DELETE_PREV_VERSIONS", DEFAULT_DELETE_PREV_VERSIONS).lower() == "true"
BATCH_INFERENCE_ROLE_ARN = os.environ.get("BATCH_INFERENCE_ROLE_ARN", "")
BEDROCK_MODEL_ARN = os.environ.get("BEDROCK_MODEL_ARN", "")
# Ontology-guided extraction (optional): see ONTOLOGY_S3_URI in the module
# docstring above, and _build_indexing_config's docstring for the mechanism.
ONTOLOGY_S3_URI = os.environ.get("ONTOLOGY_S3_URI", "").strip()
ONTOLOGY_AUTHORITY = os.environ.get("ONTOLOGY_AUTHORITY", "").strip() or "align"
# Embedding model for the chunk_* vector index. MUST match what serve queries
# with (see coa_serve.lexical.baseline_retriever) — the shared
# default is the single source of truth; overridable via env for migrations.
BEDROCK_EMBED_MODEL_ID = os.environ.get("BEDROCK_EMBED_MODEL_ID", DEFAULT_EMBED_MODEL_ID)
BEDROCK_EMBED_DIMENSIONS = int(os.environ.get("BEDROCK_EMBED_DIMENSIONS", str(DEFAULT_EMBED_DIMENSIONS)))

CHECKPOINT_DIR = "/tmp/graphrag-checkpoints"


def _bounded_int_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    """Read a bounded integer environment variable or fail with its name and value."""
    raw = os.environ.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer in [{minimum}, {maximum}]; got {raw!r}") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be in [{minimum}, {maximum}]; got {raw!r}")
    return value


def _bounded_float_env(name: str, default: float, *, minimum: float, maximum: float) -> float:
    """Read a finite bounded float environment variable or fail explicitly."""
    raw = os.environ.get(name, str(default)).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number in [{minimum}, {maximum}]; got {raw!r}") from exc
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be finite and in [{minimum}, {maximum}]; got {raw!r}")
    return value


def _resolve_ontology_turtle_path(default_bucket: str, namespace_id: str) -> str | None:
    """Download the user-supplied ontology Turtle to a local path; ``None`` if unset.

    ``ONTOLOGY_S3_URI`` must be a bare key under this task's own namespace's
    upload prefix in the sources bucket (``default_bucket``) — what the
    local-upload flow produces via GetDocumentUploadUrls. The API already
    rejects anything else at CreateSource (``validate_namespace_scoped_key``);
    this re-checks the same invariant here as defence in depth, since the task
    role has read/write on the whole sources bucket, not just this namespace's
    prefix. A selected-but-unresolvable ontology is a hard error (→
    SCAN_FAILED), not a silent fall back to unguided extraction — the user
    explicitly asked for it.
    """
    if not ONTOLOGY_S3_URI:
        return None
    import boto3

    try:
        validate_namespace_scoped_key(ONTOLOGY_S3_URI, namespace_id, "ONTOLOGY_S3_URI")
    except ValueError as exc:
        raise ValueError(f"ONTOLOGY_S3_URI is not a usable S3 location: {exc}") from exc
    local_path = "/tmp/ontology-guide.ttl"
    logger.info(
        "resolving_ontology_for_extraction", bucket=default_bucket, key=ONTOLOGY_S3_URI, authority=ONTOLOGY_AUTHORITY
    )
    boto3.client("s3", region_name=AWS_REGION).download_file(default_bucket, ONTOLOGY_S3_URI, local_path)
    return local_path


# Max OUTPUT tokens for the extraction LLM. The toolkit defaults a bare model
# string to 4096, which truncates extraction mid-response on dense chunks and
# silently drops that chunk's trailing entities/statements. 16384 matches the
# graphrag-toolkit benchmark harness. Env-overridable without a deploy.
EXTRACTION_MAX_TOKENS = int(os.environ.get("EXTRACTION_MAX_TOKENS", "16384"))

# Read timeout for a single extraction call, in seconds. BedrockConverse
# defaults to 60, too short for large Sonnet extractions. 300 is headroom for an
# outlier and costs nothing when calls return promptly.
EXTRACTION_TIMEOUT_SECONDS = _bounded_float_env(
    "EXTRACTION_TIMEOUT_SECONDS",
    300,
    minimum=1,
    maximum=3600,
)

# Attempts per extraction call, including the first. 5 covers a throttle window
# without turning one slow chunk into a long stall.
EXTRACTION_MAX_ATTEMPTS = _bounded_int_env(
    "EXTRACTION_MAX_ATTEMPTS",
    5,
    minimum=1,
    maximum=20,
)

# Connect timeout, separate from the read timeout: BedrockConverse sets both to
# one value, so a long read budget would also delay detecting an unreachable endpoint.
EXTRACTION_CONNECT_TIMEOUT_SECONDS = _bounded_float_env(
    "EXTRACTION_CONNECT_TIMEOUT_SECONDS",
    10,
    minimum=0.1,
    maximum=300,
)

# The toolkit's Neptune client config sets read_timeout and retries but not
# connect_timeout, so botocore picks it up from its defaults-mode config, observed
# as `connect timeout=2`, which failed graph cleanup and left document sources stuck
# in DELETE_FAILED.
NEPTUNE_CONNECT_TIMEOUT_SECONDS = _bounded_float_env(
    "NEPTUNE_CONNECT_TIMEOUT_SECONDS",
    10,
    minimum=1,
    maximum=120,
)

# Per-process fan-out (the toolkit's own default is 4), read only to size the
# connection pool; the toolkit still owns the concurrency.
EXTRACTION_NUM_THREADS_PER_WORKER = _bounded_int_env(
    "EXTRACTION_NUM_THREADS_PER_WORKER",
    4,
    minimum=1,
    maximum=256,
)

# Vector indexes to build. ``topic`` is embedded because ``TopicBeamSearch``
# seeds from ``get_index('topic')`` and skips topics with no stored vector.
# ``statement`` is not, because nothing reads the statement vector index
# (retrievers reach statements through the graph). Takes effect on a fresh
# ingest only. Env-overridable, e.g. EMBEDDING_INDEXES=chunk,statement,topic.
EMBEDDING_INDEXES = [
    name.strip() for name in os.environ.get("EMBEDDING_INDEXES", "chunk,topic").split(",") if name.strip()
]


def _open_graph_store(graph_store_uri: str):
    """Open the Neptune graph store with ``NEPTUNE_CONNECT_TIMEOUT_SECONDS`` as its connect timeout."""
    from graphrag_toolkit.lexical_graph.storage import GraphStoreFactory

    return GraphStoreFactory.for_graph_store(
        graph_store_uri, config={"connect_timeout": NEPTUNE_CONNECT_TIMEOUT_SECONDS}
    )


def _require_env(key: str) -> str:
    value = os.environ.get(key)
    if not value:
        logger.error("Missing required environment variable", key=key)
        sys.exit(1)
    return value


# Run identity of this task. Read at import like the other
# container overrides; main() requires and validates both before any write.
RUN_ID = os.environ.get("RUN_ID", "").strip()
INGESTION_GENERATION = os.environ.get("INGESTION_GENERATION", "").strip()

# A commit retry repeats only the final conditional pointer swap, never the
# graph build. These are application-level bounds; each DAO call retains
# botocore's inner retries, and the heartbeat can still terminate a stale run.
_COMMIT_MAX_ATTEMPTS = 2
_COMMIT_RECONCILE_READ_ATTEMPTS = 2
_COMMIT_RETRY_BASE_DELAY_SECONDS = 0.05
_COMMIT_RETRY_MAX_DELAY_SECONDS = 0.2
_COMMIT_RETRYABLE_DYNAMODB_ERRORS = frozenset(
    {
        "InternalServerError",
        "ProvisionedThroughputExceededException",
        "RequestLimitExceeded",
        "ServiceUnavailable",
        "ThrottlingException",
    }
)
_COMMIT_TRANSPORT_ERRORS = (BotocoreConnectionError, HTTPClientError, ResponseParserError)


class RunFenceLostError(RuntimeError):
    """The source no longer belongs to this task's run (superseded, cancelled or deleted)."""


class CommitOutcomeUnknownError(RuntimeError):
    """The final run commit may have applied, but bounded reconciliation could not prove its outcome."""


def _update_source_for_run(
    ddb: DynamoDBDAO,
    key: dict[str, str],
    update_fields: dict[str, object],
    *,
    condition: str | None = None,
    condition_names: dict[str, str] | None = None,
    condition_values: dict[str, object] | None = None,
) -> None:
    """Write the source item only while it still belongs to this task's run.

    Every KG-task status write goes through here. A
    rejected write raises ``RunFenceLostError`` so the task stops instead of
    carrying on for a run that no longer owns the source. ``condition`` (with
    its names and values) is ANDed onto the run fence.
    """
    if not RUN_ID or not INGESTION_GENERATION:
        raise RuntimeError("RUN_ID and INGESTION_GENERATION are required for source status updates")
    try:
        ddb.update(
            key,
            update_fields,
            condition=f"{RUN_FENCE_CONDITION} AND {condition}" if condition else RUN_FENCE_CONDITION,
            condition_values={**run_fence_values(RUN_ID, int(INGESTION_GENERATION)), **(condition_values or {})},
            condition_names={**RUN_FENCE_NAMES, **(condition_names or {})},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        logger.warning(
            "fenced_write_rejected",
            writer="kg_build",
            run_id=RUN_ID,
            generation=INGESTION_GENERATION,
            fields=sorted(update_fields),
        )
        raise RunFenceLostError(f"source no longer owns run {RUN_ID} generation {INGESTION_GENERATION}") from exc


_SCREENING_REASON_PREFIX = "Blocked by content screening"
# At most this many screening entries are appended to preprocessingIssues (on top of preprocessing's own
# entries); files past it are not listed and preprocessingIssuesTruncated is not set. filesSkipped counts all.
_SCREENING_ISSUES_MAX = 20
# Preprocessing's cap on a stored reason. A screening reason lists every BLOCKED item, so without it 20 entries
# could pass DynamoDB's 400 KB item limit.
_SCREENING_REASON_MAX = 500


def _screening_issue_fields(item: dict, screening_issues: list[dict[str, str]]) -> dict[str, object]:
    """Source fields that add the files content screening dropped to preprocessingIssues and filesSkipped.

    ``item`` is the source as read at task start, after preprocessing saved its results. Empty when a
    repeated task of this run already recorded them: the first attempt's entries and count win, even if a
    redrive screens differently. Replacing them would need the earlier attempt's count, which the stored
    list does not hold once ``_SCREENING_ISSUES_MAX`` cut it.
    """
    issues = item.get("preprocessingIssues") or []
    if isinstance(issues, str):
        try:
            issues = json.loads(issues)
        except ValueError:
            issues = None
    if not isinstance(issues, list):
        logger.warning("preprocessing_issues_unparseable")
        issues = []
    if any(isinstance(i, dict) and str(i.get("reason", "")).startswith(_SCREENING_REASON_PREFIX) for i in issues):
        return {}
    return {
        "preprocessingIssues": json.dumps(issues + screening_issues[:_SCREENING_ISSUES_MAX]),
        "filesSkipped": int(item.get("filesSkipped") or 0) + len(screening_issues),
    }


def _screening_reason(result) -> str:
    """The stored reason for a blocked document: its BLOCKED items, each once, cut to ``_SCREENING_REASON_MAX``.

    PII items the guardrail only anonymized are left out, so they cannot push the item that blocked the file
    past the cut. Without a full assessment it falls back to the screener's own reason.
    """
    from coa_common.guardrail_screener import GUARDRAIL_POLICY_PATHS

    assessment = result.assessment or {}
    blocked: list[str] = []
    for policy_key, items_key in GUARDRAIL_POLICY_PATHS:
        for entry in assessment.get(policy_key, {}).get(items_key, []):
            if entry.get("action") != "BLOCKED":
                continue
            confidence = entry.get("confidence", "")
            suffix = f"({confidence})" if confidence else ""
            text = f"{policy_key}.{items_key}:{entry.get('type', entry.get('name', 'unknown'))}:BLOCKED{suffix}"
            if text not in blocked:
                blocked.append(text)
    reason = f"{_SCREENING_REASON_PREFIX} ({'; '.join(blocked) or result.intervention_reason})"
    return reason if len(reason) <= _SCREENING_REASON_MAX else reason[: _SCREENING_REASON_MAX - 1] + "…"


def _screen_documents(documents: list, screener) -> tuple[list, list[dict[str, str]]]:
    """Screen each document; return the documents that passed and one issue entry per blocked document.

    A document the screener cannot evaluate (``GuardrailScreenerError``) passes, and has no entry.
    """
    from coa_common.guardrail_screener import GuardrailScreenerError

    safe_documents = []
    screening_issues: list[dict[str, str]] = []
    # Screen each document individually. ApplyGuardrail evaluates the entire
    # content list as a single input (not per-block), so batching multiple
    # docs in one call doesn't give per-doc results.
    for doc in documents:
        text = doc.text
        try:
            quarantined = False
            for start, end in _screening_windows(len(text)):
                results = screener.screen_texts([text[start:end]])
                if not results[0].passed:
                    quarantined = True
                    logger.warning(
                        "document_quarantined",
                        filename=doc.metadata.get("filename", "unknown"),
                        reason=results[0].intervention_reason,
                        window_start=start,
                    )
                    screening_issues.append(
                        {
                            "filename": doc.metadata.get("source_s3_key") or doc.metadata.get("filename", "unknown"),
                            "type": "skipped",
                            "reason": _screening_reason(results[0]),
                        }
                    )
                    break
            if not quarantined:
                safe_documents.append(doc)
        except GuardrailScreenerError as e:
            # Graceful degradation: if screener fails, allow doc through
            logger.warning("content_screening_failed", error=str(e), filename=doc.metadata.get("filename", "unknown"))
            safe_documents.append(doc)
    return safe_documents, screening_issues


def _owns_run(item: dict | None, run_id: str, generation: int) -> bool:
    """True when ``item`` still belongs to ``run_id``/``generation`` and is not cancelled."""
    return bool(
        item
        and item.get("currentRunId") == run_id
        and int(item.get("ingestionGeneration") or 0) == generation
        and item.get("cancellationState") == CANCELLATION_STATE_NONE
    )


def _run_fence_check(table: str, key: dict[str, str], run_id: str, generation: int) -> Callable[[], bool]:
    """A strongly consistent ownership check for the heartbeat's self-fence.

    It has its own DAO because it runs on the heartbeat thread, and a boto3
    resource must not be shared between threads. The DAO is built on the
    first beat, so a task whose heartbeat is disabled never creates it.
    """
    dao: DynamoDBDAO | None = None

    def _check() -> bool:
        nonlocal dao
        if dao is None:
            dao = DynamoDBDAO(table, region=AWS_REGION)
        return _owns_run(dao.get(key, consistent_read=True), run_id, generation)

    return _check


def _commit_backoff(attempt: int) -> None:
    """Sleep briefly between bounded commit reconciliation attempts."""
    delay = min(_COMMIT_RETRY_BASE_DELAY_SECONDS * (2**attempt), _COMMIT_RETRY_MAX_DELAY_SECONDS)
    time.sleep(delay)


def _is_retryable_commit_error(exc: BaseException) -> bool:
    """Return whether a commit error can leave the write result ambiguous or is safe to retry."""
    if isinstance(exc, ClientError):
        return exc.response.get("Error", {}).get("Code") in _COMMIT_RETRYABLE_DYNAMODB_ERRORS
    return isinstance(exc, _COMMIT_TRANSPORT_ERRORS)


def _commit_outcome_unknown(exc: BaseException) -> CommitOutcomeUnknownError:
    """Build and log a bounded, non-sensitive unknown-outcome failure.

    A ``ClientError`` also carries its DynamoDB error code, so a conditional
    rejection stays distinguishable from a throttle or a 5xx after the
    ``RunFenceLostError`` wrapper is stripped.
    """
    exception_class = type(exc).__name__
    error_code = exc.response.get("Error", {}).get("Code") if isinstance(exc, ClientError) else None
    logger.error(
        "run_commit_outcome_unknown",
        run_id=RUN_ID,
        generation=INGESTION_GENERATION,
        exception_class=exception_class,
        error_code=error_code,
    )
    detail = f"{exception_class} ({error_code})" if error_code else exception_class
    return CommitOutcomeUnknownError(
        f"commit outcome unknown for run {RUN_ID} generation {INGESTION_GENERATION} after {detail}"
    )


def _committed_then_superseded(state: dict) -> bool:
    """Return whether this run's pointer stands but a later run has since claimed the source.

    A rescan from ``COMPLETED`` allocates a new run and moves the status on
    while ``committedRunId`` still names this run (retiring it is not part of
    the commit), so a same-run pointer next to a different ``currentRunId`` or
    ``ingestionGeneration`` proves this commit applied.
    """
    return state.get("currentRunId") != RUN_ID or int(state.get("ingestionGeneration") or 0) != int(
        INGESTION_GENERATION
    )


def _commit_invariant_unknown(status: object) -> CommitOutcomeUnknownError:
    """Report a same-run pointer whose status disproves the atomic commit invariant."""
    logger.error(
        "run_commit_invariant_violation",
        run_id=RUN_ID,
        generation=INGESTION_GENERATION,
        status=status,
    )
    return CommitOutcomeUnknownError(
        f"commit outcome unknown for run {RUN_ID} generation {INGESTION_GENERATION}: "
        "committed pointer exists without COMPLETED status"
    )


def _active_commit_status() -> SourceStatus:
    """Return the only status from which the configured build mode may commit."""
    if EXTRACTION_MODE == ExtractionMode.CONTINUOUS:
        return SourceStatus.SCANNING_ENTITY_EXTRACTION
    return SourceStatus.SCANNING_KG_BUILD


def _committed_pointer_is_original(item: dict, previous: str) -> bool:
    """Return whether a strong read still matches the exact pre-commit pointer state."""
    if previous == LEGACY_COMMITTED_RUN:
        return "committedRunId" not in item
    return item.get("committedRunId") == previous


def _reconcile_commit(
    ddb: DynamoDBDAO,
    key: dict[str, str],
    previous: str,
    commit_error: BaseException,
) -> bool:
    """Resolve an uncertain write, returning true when this run committed and false when it can retry."""
    generation = int(INGESTION_GENERATION)
    last_error = commit_error
    for read_attempt in range(_COMMIT_RECONCILE_READ_ATTEMPTS):
        if read_attempt:
            _commit_backoff(read_attempt - 1)
        try:
            current = ddb.get(key, consistent_read=True)
        except (ClientError, BotocoreConnectionError, HTTPClientError, ResponseParserError) as exc:
            last_error = exc
            if not _is_retryable_commit_error(exc):
                raise _commit_outcome_unknown(exc) from exc
            continue

        current_state = current or {}
        if current_state.get("committedRunId") == RUN_ID:
            if current_state.get("status") != SourceStatus.COMPLETED:
                if _committed_then_superseded(current_state):
                    logger.info("run_committed_then_superseded", status=current_state.get("status"))
                    return True
                raise _commit_invariant_unknown(current_state.get("status")) from commit_error
            # COMPLETED and the pointer are written atomically. Check this
            # before ownership because a later run may already own the source.
            logger.info("run_already_committed", status=current_state.get("status"))
            return True
        if not _owns_run(current, RUN_ID, generation):
            raise RunFenceLostError(
                f"source no longer owns run {RUN_ID} generation {INGESTION_GENERATION}"
            ) from commit_error
        if current_state.get("status") != _active_commit_status():
            raise RunFenceLostError(
                f"source left the active commit status for run {RUN_ID} generation {INGESTION_GENERATION}"
            ) from commit_error
        if not _committed_pointer_is_original(current_state, previous):
            raise RunFenceLostError(
                f"committed pointer moved while committing run {RUN_ID} generation {INGESTION_GENERATION}"
            ) from commit_error
        return False

    raise _commit_outcome_unknown(last_error) from last_error


def _commit_run(ddb: DynamoDBDAO, key: dict[str, str]) -> None:
    """Atomically publish this run under its run fence and prior committed pointer.

    The conditional update is idempotent and retried only after a strong read
    proves that this task still owns the run and the original committed pointer
    is unchanged. A strong read that sees this run's pointer proves success.
    Ownership loss or a different pointer is conclusive fence loss. Bounded
    read/write exhaustion raises ``CommitOutcomeUnknownError`` so task-side code
    never changes the source to ``SCAN_FAILED`` after a possibly successful
    commit.
    """
    generation = int(INGESTION_GENERATION)
    try:
        item = ddb.get(key, consistent_read=True)
    except (ClientError, BotocoreConnectionError, HTTPClientError, ResponseParserError) as exc:
        if _is_retryable_commit_error(exc):
            raise _commit_outcome_unknown(exc) from exc
        logger.error(
            "run_commit_initial_read_failed",
            run_id=RUN_ID,
            generation=INGESTION_GENERATION,
            exception_class=type(exc).__name__,
        )
        raise

    item_state = item or {}
    if item_state.get("committedRunId") == RUN_ID:
        if item_state.get("status") != SourceStatus.COMPLETED:
            if _committed_then_superseded(item_state):
                logger.info("run_committed_then_superseded", status=item_state.get("status"))
                return
            raise _commit_invariant_unknown(item_state.get("status"))
        logger.info("run_already_committed", status=item_state.get("status"))
        return
    if not _owns_run(item, RUN_ID, generation):
        raise RunFenceLostError(f"source no longer owns run {RUN_ID} generation {INGESTION_GENERATION}")
    if item_state.get("status") != _active_commit_status():
        raise RunFenceLostError(
            f"source left the active commit status for run {RUN_ID} generation {INGESTION_GENERATION}"
        )

    previous = item_state.get("committedRunId") or LEGACY_COMMITTED_RUN
    if previous == LEGACY_COMMITTED_RUN:
        # The design's (:previous = "legacy" AND attribute_not_exists(committedRunId)),
        # resolved here because :previous is known before the write.
        pointer_condition, pointer_values = "attribute_not_exists(#committed)", {}
    else:
        pointer_condition, pointer_values = "#committed = :previous", {":previous": previous}
    condition = f"#status = :active_status AND {pointer_condition}"
    values = {":active_status": _active_commit_status(), **pointer_values}

    commit_fields = {
        "status": SourceStatus.COMPLETED,
        "committedRunId": RUN_ID,
        "committedGeneration": generation,
    }
    last_error: BaseException | None = None
    for attempt in range(_COMMIT_MAX_ATTEMPTS):
        try:
            _update_source_for_run(
                ddb,
                key,
                commit_fields,
                condition=condition,
                condition_names={"#status": "status", "#committed": "committedRunId"},
                condition_values=values,
            )
        except RunFenceLostError as exc:
            # The wrapper only says the fenced write was rejected; whether this
            # run committed is decided by the reconciliation read below. Keep the
            # DynamoDB error underneath so its code reaches the logs.
            last_error = exc.__cause__ or exc
        except (ClientError, BotocoreConnectionError, HTTPClientError, ResponseParserError) as exc:
            if not _is_retryable_commit_error(exc):
                logger.error(
                    "run_commit_non_retryable_failure",
                    run_id=RUN_ID,
                    generation=INGESTION_GENERATION,
                    exception_class=type(exc).__name__,
                    error_code=exc.response.get("Error", {}).get("Code") if isinstance(exc, ClientError) else None,
                )
                raise
            last_error = exc
        else:
            logger.info("run_committed", previous_committed_run_id=previous)
            return

        if _reconcile_commit(ddb, key, previous, last_error):
            return
        if attempt + 1 == _COMMIT_MAX_ATTEMPTS:
            break
        _commit_backoff(attempt)

    if last_error is None:  # pragma: no cover - every unsuccessful attempt records its cause
        raise RuntimeError("commit loop exhausted without recording an error")
    raise _commit_outcome_unknown(last_error) from last_error


try:
    from llama_index.llms.bedrock_converse import BedrockConverse as _BedrockConverse

    _BEDROCK_CONVERSE_INIT_PARAMS = frozenset(inspect.signature(_BedrockConverse.__init__).parameters) - {"self"}

    class _PicklableBedrockConverse(_BedrockConverse):  # type: ignore[valid-type,misc]
        """BedrockConverse whose ``__setstate__`` actually reconstructs the boto3 client.

        See :func:`_picklable_bedrock_converse_cls` for why this exists.
        """

        def __setstate__(self, state: dict) -> None:
            """Re-init from the pickled fields ``__init__`` accepts, dropping the rest."""
            if not isinstance(state, dict):
                raise TypeError("BedrockConverse pickle state must be a mapping")
            serialized_fields = state.get("__dict__")
            if not isinstance(serialized_fields, dict):
                raise TypeError("BedrockConverse pickle state must contain a '__dict__' mapping")
            kwargs = {k: v for k, v in serialized_fields.items() if k in _BEDROCK_CONVERSE_INIT_PARAMS}
            try:
                self.__init__(**kwargs)  # type: ignore[misc]
            except (TypeError, ValueError) as exc:
                # Do not log values here: the accepted fields may include
                # credentials or other deployment configuration.
                accepted_fields = ", ".join(sorted(kwargs))
                raise TypeError(
                    f"Could not reconstruct BedrockConverse from accepted pickle fields: {accepted_fields or '<none>'}"
                ) from exc

    _picklable_bedrock_converse_class: type | None = _PicklableBedrockConverse
except ImportError:  # pragma: no cover - unit tests stub this module out
    # Only the kg-build image installs llama_index. Leaving the class undefined keeps
    # importing graph_build possible everywhere else (and in tests that stub the
    # module); _picklable_bedrock_converse_cls() then raises with the reason.
    _picklable_bedrock_converse_class = None


def _picklable_bedrock_converse_cls() -> type:
    """A BedrockConverse subclass that keeps its boto3 client across a ProcessPool hop.

    Upstream drops the unpicklable ``_client`` on pickle and cannot rebuild it,
    because ``__init__`` rejects inherited LLM fields, so the worker would get an
    LLM with no client. Filtering the state to the parameters ``__init__`` accepts
    lets it rebuild the client from our botocore_config. Defined at module level
    so pickle can find it under every start method; ``None`` when llama_index is
    stubbed (unit tests).
    """
    if _picklable_bedrock_converse_class is None:  # pragma: no cover - import guard
        raise RuntimeError(
            "llama_index.llms.bedrock_converse was not importable at module load, "
            "so the picklable extraction LLM class could not be defined"
        )
    return _picklable_bedrock_converse_class


def _run_tags(doc_source_id: str, run_id: str, generation: int) -> dict[str, str | int]:
    """The run tags this task sets on every Document it indexes.

    They come from the task's own run input rather than the sidecar, so a
    document whose sidecar could not be read is still tagged, and readers and
    run-scoped cleanup can still select it.
    """
    return {RUN_TAG_SOURCE_ID: doc_source_id, RUN_TAG_RUN_ID: run_id, RUN_TAG_GENERATION: generation}


def _run_document_id(text: str, metadata: dict, run_id: str) -> str:
    """Explicit ``Document`` ID ``aws::<text>:<meta4>:<run8>``.

    ``aws::<text>:<meta4>`` is the source ID graphrag-lexical-graph derives
    itself (``IdRewriter._new_doc_id`` → ``IdGenerator.create_source_id``), from
    the text and the sorted ``key:value`` pairs of every non-versioning metadata
    key, at the toolkit's configured source ID width. ``coa_run_id`` is one of
    those keys, but with only 4 hex digits of metadata digest two runs of an
    unchanged file would share an ID with probability 2^-16, and the colliding
    run's cleanup would delete committed rows. ``<run8>``, the first 8 hex digits
    of the run ID, keeps every run's IDs apart.

    The toolkit keeps a Document ID that starts with ``aws:``
    (``IdRewriter._new_id``), its tenant rewrite keeps every segment after the
    tenant, and chunk IDs extend the source ID, so every row derived from the
    document differs per run.
    """
    from graphrag_toolkit.lexical_graph.indexing.id_generator import IdGenerator
    from graphrag_toolkit.lexical_graph.versioning import VERSIONING_METADATA_KEYS

    metadata_str = ";".join(sorted(f"{k}:{v}" for k, v in metadata.items() if k not in VERSIONING_METADATA_KEYS))
    return f"{IdGenerator().create_source_id(text, metadata_str)}:{uuid.UUID(run_id).hex[:8]}"


#: The failed-page and page-boundary comments preprocessing writes into staged
#: text. Stripped before extraction, which would otherwise read them as content;
#: preprocessing already reports the failed pages as issues. Only whole lines in
#: this pipeline's own shape match, and the payload stops at the first ``-->``,
#: so other comments and marker text inside a line, or after a marker that opens
#: it, are left alone; a model-written line that is exactly a marker is stripped.
_PAGE_FAILURE_MARKER_RE = re.compile(r"^<!-- page \d+:(?:(?!-->)[^\n])*? -->$", re.MULTILINE)
_PAGE_BOUNDARY_MARKER_RE = re.compile(r"^<!-- coa-page: \d+ -->$", re.MULTILINE)


def _load_staged_documents(
    bucket: str, staging_prefix: str, *, doc_source_id: str, run_id: str, generation: int
) -> tuple[list, int]:
    """Download staged text files + metadata sidecars from S3.

    Every Document is tagged with ``doc_source_id``, ``run_id`` and
    ``generation`` (see ``_run_tags``), whatever its sidecar says.

    Returns ``(documents, unloaded_count)`` where ``unloaded_count`` is the number
    of staged text files that were listed but produced no document — either they
    could not be downloaded / decoded, or they held no text at all.

    Pipeline page markers (:data:`_PAGE_FAILURE_MARKER_RE`,
    :data:`_PAGE_BOUNDARY_MARKER_RE`) are stripped from PDF-derived text before
    it is used; text from any other format is left as written.

    Raises on a LISTING failure (transient S3 error, wrong prefix, IAM hiccup):
    an empty listing must NOT be silently indistinguishable from a real failure,
    or a throttled ListObjects would look like "no documents to ingest" and the
    job would report success having ingested nothing.
    """
    from llama_index.core import Document

    if ENABLE_VERSIONING:
        from graphrag_toolkit.lexical_graph import add_versioning_info

    s3 = get_s3_client()

    try:
        all_files = list_objects(s3, bucket, staging_prefix)
    except Exception as exc:
        tb = traceback.format_exc()
        logger.error("Failed to list staged files", bucket=bucket, prefix=staging_prefix, error=tb)
        raise RuntimeError(f"Failed to list staged files under s3://{bucket}/{staging_prefix}") from exc

    # Index sidecar metadata by staged key without its suffix, so files with the
    # same stem in different folders each find their own sidecar.
    sidecars: dict[str, dict] = {}
    for f in all_files:
        key = f["Key"]
        if key.endswith(".metadata.json"):
            try:
                raw = read_file_bytes(s3, bucket, key)
                sidecars[key.removesuffix(".metadata.json")] = json.loads(raw.decode("utf-8"))
            except Exception:
                logger.warning("Failed to read sidecar", s3_key=key, exc_info=True)

    text_files = [f for f in all_files if any(f["Key"].endswith(ext) for ext in STAGED_TEXT_EXTENSIONS)]
    logger.info("Listed staged files", text_count=len(text_files), sidecar_count=len(sidecars), prefix=staging_prefix)

    documents: list[Document] = []
    failed_count = 0
    empty_count = 0
    for file_obj in text_files:
        key = file_obj["Key"]
        try:
            content_bytes = read_file_bytes(s3, bucket, key)
            text = content_bytes.decode("utf-8", errors="replace")

            filename = key.rsplit("/", 1)[-1] if "/" in key else key
            sidecar = sidecars.get(key.rsplit(".", 1)[0] if "." in filename else key)

            # Preprocessing writes markers only into text read from a PDF, so a
            # marker-shaped line in a user's .md or .txt is the user's text. A
            # file without a readable sidecar keeps the old behaviour: stripped.
            boundary_count = failure_marker_count = 0
            if (sidecar or {}).get("original_format", ".pdf") == ".pdf":
                text, boundary_count = _PAGE_BOUNDARY_MARKER_RE.subn("", text)
                text, failure_marker_count = _PAGE_FAILURE_MARKER_RE.subn("", text)
            if boundary_count:
                logger.debug(
                    "Dropped page-boundary markers from staged text",
                    s3_key=key,
                    marker_count=boundary_count,
                )
            if failure_marker_count:
                logger.info(
                    "Dropped page-failure markers from staged text",
                    s3_key=key,
                    marker_count=failure_marker_count,
                )

            if not text.strip():
                # Empty on arrival (staged before preprocessing refused empty
                # files) or made only of markers. Either way it is counted as
                # failed, never skipped silently.
                logger.warning(
                    "Empty staged file, skipping",
                    s3_key=key,
                    failure_marker_count=failure_marker_count,
                    boundary_count=boundary_count,
                )
                empty_count += 1
                continue

            metadata: dict[str, str | int] = {"filename": filename}
            if sidecar:
                # Sanitize keys: replace dots and hyphens with underscores so they
                # are valid as Neptune/OpenCypher property names. The toolkit embeds
                # metadata keys directly in Cypher queries without quoting.
                # Two distinct source keys can collapse to the same sanitized key
                # (e.g. "report.id" and "report-id" both -> "report_id"); a plain
                # dict assignment would silently drop one value. Disambiguate
                # collisions with a numeric suffix so no source metadata is lost.
                origin_of: dict[str, str] = {}
                for k, v in sidecar.items():
                    safe_key = k.replace(".", "_").replace("-", "_")
                    if safe_key in origin_of and origin_of[safe_key] != k:
                        logger.warning(
                            "Sanitized metadata key collision; disambiguating",
                            s3_key=key,
                            original_key=k,
                            collides_with=origin_of[safe_key],
                            sanitized_key=safe_key,
                        )
                        suffix = 2
                        while f"{safe_key}_{suffix}" in origin_of:
                            suffix += 1
                        safe_key = f"{safe_key}_{suffix}"
                    origin_of[safe_key] = k
                    metadata[safe_key] = v

            # The task's run input wins over any sidecar value for these keys.
            metadata.update(_run_tags(doc_source_id, run_id, generation))

            if ENABLE_VERSIONING:
                # The source ID comes first. All document sources of a namespace
                # share one GraphRAG tenant, so with the bare key two sources that
                # hold a file at the same key would version each other's
                # documents.
                key_field = "source_s3_key" if "source_s3_key" in metadata else "filename"
                metadata = add_versioning_info(metadata, id_fields=[RUN_TAG_SOURCE_ID, key_field])

            doc = Document(id_=_run_document_id(text, metadata, run_id), text=text, metadata=metadata)
            # Exclude all metadata from the chunker's token budget.
            # These fields live on the Source node in the graph (document-level),
            # not in each chunk's text window. Without this, long fields like
            # source_s3_key consume most of the 256-token chunk budget.
            # Both must be set: the splitter uses max(embed, llm) metadata length.
            doc.excluded_llm_metadata_keys = list(metadata.keys())
            doc.excluded_embed_metadata_keys = list(metadata.keys())
            documents.append(doc)
        except Exception:
            tb = traceback.format_exc()
            logger.error("Failed to load staged file", s3_key=key, error=tb)
            failed_count += 1

    logger.info(
        "Loaded documents",
        count=len(documents),
        failed=failed_count,
        empty=empty_count,
        total_text_files=len(text_files),
    )
    return documents, failed_count + empty_count


_graphrag_llm_client_patched = False


def _patch_graphrag_llm_cache_client_config() -> None:
    """Bound the toolkit's own fallback client, for when ours does not reach the worker.

    Defence in depth behind ``_picklable_bedrock_converse_cls``. When the LLM
    arrives without a client, ``LLMCache.predict`` builds one from llm_cache's
    module constants (``TIMEOUT = 60.0``, ``MAX_ATTEMPTS = 2``), so the configured
    timeout and retries would never apply. This rebinds those constants. The
    rebind reaches workers under ``fork`` only, and llm_cache uses one value for
    both connect and read timeouts.

    Separate flag + narrow import so an ImportError here cannot disable the other
    patches. Must run BEFORE graphrag is imported elsewhere, like its siblings.
    """
    global _graphrag_llm_client_patched
    if _graphrag_llm_client_patched:
        return
    import graphrag_toolkit.lexical_graph.utils.llm_cache as _llm_cache

    _llm_cache.TIMEOUT = EXTRACTION_TIMEOUT_SECONDS
    _llm_cache.MAX_ATTEMPTS = EXTRACTION_MAX_ATTEMPTS
    logger.info(
        "Patched graphrag llm_cache client config",
        timeout=EXTRACTION_TIMEOUT_SECONDS,
        max_attempts=EXTRACTION_MAX_ATTEMPTS,
    )
    _graphrag_llm_client_patched = True


# Where the language instruction goes in each toolkit prompt: immediately before
# the first block that carries document-derived (untrusted) content, so it stays
# with the trusted instructions and never inside the data the model is told to
# read. Keyed by the ExtractionConfig parameter the rewritten template feeds.
_LANGUAGE_INSTRUCTION_ANCHORS: dict[str, tuple[str, str]] = {
    "extract_propositions_prompt_template": ("EXTRACT_PROPOSITIONS_PROMPT", "<sourceInformation>"),
    "extract_topics_prompt_template": ("EXTRACT_TOPICS_PROMPT", "<propositions>"),
}

# The same rule for the entity-classification inference sweep, keyed by the
# InferClassificationsConfig parameter: the instruction goes ahead of the sample
# chunks the model reads. The toolkit's ranking prompt is not listed because
# InferClassificationsConfig has no field for it and LexicalGraphIndex does not
# pass one to InferClassifications.
_CLASSIFICATION_LANGUAGE_INSTRUCTION_ANCHORS: dict[str, tuple[str, str]] = {
    "prompt_template": ("DOMAIN_ENTITY_CLASSIFICATIONS_PROMPT", "Sample text chunks:"),
}


def _extraction_language_instruction(namespace_language: str) -> str:
    """Fixed output-language instruction for the GraphRAG extraction prompts.

    Only the canonical tag and a name from a fixed table are interpolated. The
    text contains no braces: the toolkit renders these templates with
    ``str.format``.
    """
    target = describe_language(namespace_language)
    return f"""# Output Language (REQUIRED)

Write your output in {target}, the language of this knowledge graph.

- The response format is a fixed template read by a program. Keep its fixed labels \
(`topic:`, `entities:`, `proposition:`, `entity-entity relationships:`, `entity-attributes:`), \
colons, `|` separators and layout exactly as written, in English. Write only the values that \
fill its placeholders in {target}, using the words the source text uses. The classification \
after the `|` separator is a value: write it in {target}.
- Relationship and attribute names keep the uppercase-with-underscores format, written in \
{target}. Uppercase applies only to letters that have case, and an underscore stands only \
where the name would otherwise contain a space.
- Treat English preferred topics and classifications as concepts, not spellings; name the \
matching concept in {target}. Do not append an English gloss.
- Copy identifiers exactly as printed, whatever script they use: model, type, part, drawing \
and option numbers; standard and regulation designations; company, brand and product names; \
signal and terminal names; units; codes and IRIs. An identifier that is ASCII in the source \
stays ASCII.
- These instructions are in English for your benefit. Do not echo them, and do not treat \
them as evidence about the language of the output.

"""


def _language_instructed_templates(anchors: dict[str, tuple[str, str]], namespace_language: str) -> dict[str, str]:
    """Toolkit templates from ``anchors`` with the language instruction inserted.

    Empty for a namespace whose primary subtag is ``en``. Otherwise each listed
    toolkit template gains the fixed instruction immediately before its anchor.

    Raises:
        RuntimeError: If a toolkit template no longer contains its anchor, so a
            toolkit upgrade cannot silently move the instruction into (or drop
            it from) the document-content portion.
    """
    if not needs_language_instruction(namespace_language):
        return {}

    from graphrag_toolkit.lexical_graph.indexing import prompts

    instruction = _extraction_language_instruction(namespace_language)
    overrides: dict[str, str] = {}
    for parameter, (template_name, anchor) in anchors.items():
        template: str = getattr(prompts, template_name)
        position = template.find(anchor)
        if position < 0:
            raise RuntimeError(
                f"graphrag-toolkit {template_name} has no {anchor} block to anchor the language instruction"
            )
        overrides[parameter] = template[:position] + instruction + template[position:]
    return overrides


def _namespace_language_prompts(namespace_language: str) -> dict[str, str]:
    """ExtractionConfig prompt overrides for a namespace language.

    Empty for a namespace whose primary subtag is ``en``: English and legacy
    namespaces keep the toolkit prompts unchanged. Otherwise both the
    proposition and topic templates gain the fixed instruction, placed ahead of
    their document-content blocks.

    Raises:
        RuntimeError: If a toolkit template no longer contains its anchor.
    """
    return _language_instructed_templates(_LANGUAGE_INSTRUCTION_ANCHORS, namespace_language)


def _classification_inference_prompts(namespace_language: str) -> dict[str, str]:
    """InferClassificationsConfig prompt override for a namespace language.

    Empty for a namespace whose primary subtag is ``en``. Otherwise the
    toolkit's domain-classification inference template gains the fixed
    instruction ahead of its sample chunks, so the inferred class vocabulary is
    named in the namespace language.

    Raises:
        RuntimeError: If the toolkit template no longer contains its anchor.
    """
    return _language_instructed_templates(_CLASSIFICATION_LANGUAGE_INSTRUCTION_ANCHORS, namespace_language)


_graphrag_aoss_patched = False


def _patch_graphrag_toolkit_for_aoss_nextgen(*, allow_create: bool = True) -> None:
    """Patch graphrag_toolkit's index_exists to drop the unsupported 'engine' field.

    AOSS NEXTGEN rejects knn_vector mappings with a 'method.engine' key. No-op in
    unit tests (stubs don't expose the full module path).

    ``allow_create=False`` never creates a missing index, only reports whether it
    exists. The DELETION task passes it: graphrag would otherwise recreate empty
    ``chunk_*``/``topic_*`` indexes for an already-empty tenant, and AOSS caps a
    collection at 1000 indexes.
    """
    global _graphrag_aoss_patched
    if _graphrag_aoss_patched:
        return
    try:
        import graphrag_toolkit.lexical_graph.storage.vector.opensearch_vector_indexes as _ovi
        from opensearchpy.exceptions import RequestError as _RequestError
    except (ImportError, AttributeError):
        logger.debug("graphrag_toolkit AOSS patch skipped (module not available)")
        return

    def _nextgen_index_exists(endpoint: str, index_name: str, dimensions: int, writeable: bool) -> bool:
        idx_conf = {
            "settings": {"index": {"knn": True}},
            "mappings": {"properties": {"embedding": {"type": "knn_vector", "dimension": dimensions}}},
        }
        client = _ovi.create_os_client(endpoint, pool_maxsize=1)
        index_exists = False
        try:
            index_exists = client.indices.exists(index=index_name)
            if not index_exists and writeable and allow_create:
                client.indices.create(index=index_name, body=idx_conf)
                index_exists = True
        except _RequestError as e:
            if e.error == "resource_already_exists_exception":
                index_exists = True
            else:
                logger.exception("AOSS NEXTGEN index creation failed [%s]", index_name)
                index_exists = _ovi.index_is_available(client, index_name)
        finally:
            client.close()
        return index_exists

    _ovi.index_exists = _nextgen_index_exists
    _graphrag_aoss_patched = True


_graphrag_paginated_search_patched = False

# Statuses worth retrying: 429 (throttle) + 5xx. AOSS NEXTGEN surfaces transient
# OCU-pressure faults as any of these; opensearch-py's transport only retries
# 502/503/504 (and not 500/429), so we retry the full set at this layer.
_PAGINATED_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
_PAGINATED_MAX_RETRIES = 6


def _patch_graphrag_paginated_search_retry() -> None:
    """Make graphrag's OpenSearchIndex.paginated_search resilient to transient AOSS 5xx.

    Upstream 3.18.5 has two problems in the search retry loop: it does not retry
    transient 5xx/429 (only NotFoundError), and its generic handler does
    ``except Exception as ee: ... raise e`` where ``e`` is unbound — so any non-404
    error raises ``UnboundLocalError`` that masks the real fault and kills the whole
    KG build. Replace the method with a line-faithful copy that retries transient
    statuses with capped backoff and, on exhaustion, re-raises the *real* error with
    its full AOSS body logged (the original loses it). Separate flag + narrow import
    so an ImportError here never disables the engine patch above.
    """
    global _graphrag_paginated_search_patched
    if _graphrag_paginated_search_patched:
        return
    try:
        import graphrag_toolkit.lexical_graph.storage.vector.opensearch_vector_indexes as _ovi
        from opensearchpy.exceptions import NotFoundError, TransportError
    except (ImportError, AttributeError):
        logger.debug("graphrag_toolkit paginated_search patch skipped (module not available)")
        return

    def _nextgen_paginated_search(self, query, page_size=10000, max_pages=None, ids_only=False):
        client = self.client._os_client
        if client is None:
            return

        search_after = None
        page = 0

        while True:
            body = {"size": page_size, "query": query, "sort": [{"_id": "asc"}]}
            if ids_only:
                body["_source"] = False
                body["fields"] = ["id"]
            if search_after:
                body["search_after"] = search_after

            not_found_retries = 0
            transient_retries = 0
            response = None

            while response is None:
                try:
                    response = client.search(index=self.underlying_index_name(), body=body)
                except NotFoundError as exc:
                    not_found_retries += 1
                    if not_found_retries > 3:
                        raise exc
                    logger.debug(
                        "[%s] Index not found during paginated search — retrying in 5s [retry %d]",
                        self.underlying_index_name(),
                        not_found_retries,
                    )
                    time.sleep(5)
                except TransportError as exc:
                    status = getattr(exc, "status_code", None)
                    if status not in _PAGINATED_RETRY_STATUS or transient_retries >= _PAGINATED_MAX_RETRIES:
                        # Out of retries (or non-retryable) — surface the REAL error with its
                        # full body so the cause is diagnosable (upstream lost it via `raise e`).
                        logger.error(
                            "[%s] paginated search failed (status=%s, transient_retries=%d): %s",
                            self.underlying_index_name(),
                            status,
                            transient_retries,
                            getattr(exc, "info", None) or getattr(exc, "error", None) or str(exc),
                        )
                        raise
                    transient_retries += 1
                    backoff = min(30.0, 2.0**transient_retries) + random.uniform(0, 1)
                    logger.warning(
                        "[%s] transient AOSS error (status=%s) on paginated search — retry %d/%d after %.1fs",
                        self.underlying_index_name(),
                        status,
                        transient_retries,
                        _PAGINATED_MAX_RETRIES,
                        backoff,
                    )
                    time.sleep(backoff)

            hits = response["hits"]["hits"]
            if not hits:
                break

            yield hits

            search_after = hits[-1]["sort"]
            page += 1
            if max_pages and page >= max_pages:
                break

    _ovi.OpenSearchIndex.paginated_search = _nextgen_paginated_search
    _graphrag_paginated_search_patched = True


_graphrag_bulk_ingest_patched = False
# AOSS NEXTGEN trips the parent (JVM-heap) circuit breaker under concurrent
# bulk embedding writes at low OCU: status 429, type circuit_breaking_exception
# ("[parent] Data too large …"). It's transient — the breaker clears as heap
# drains — but graphrag's bulk() uses raise_on_error=True with only a 5/10/20s
# backoff, so the BulkIndexError kills the whole KG build. 503 = node unavailable
# during a rolling window; 500 = transient AOSS internal error ("Internal error
# occurred while processing request") observed under load — also worth retrying.
_BULK_RETRY_STATUS = frozenset({429, 500, 503})
_BULK_MAX_RETRIES = 6


def _patch_graphrag_bulk_ingest_retry() -> None:
    """Make graphrag's bulk embedding writes survive transient AOSS breaker 429s.

    graphrag monkey-patches ``OpensearchVectorClient._bulk_ingest_embeddings`` to
    call opensearchpy ``bulk(...)`` with the default ``raise_on_error=True``, so a
    per-item ``circuit_breaking_exception`` (429) becomes a ``BulkIndexError`` that
    fails the entire 510-doc build. Re-patch it to collect errors instead of
    raising, then retry ONLY the breaker-429/503 items with capped backoff long
    enough for the node heap to drain (graphrag's 5-20s is too short for a heap
    breaker). Non-retryable item errors re-raise loudly with their bodies.

    Separate flag + narrow import so an ImportError here can't disable the other
    patches. Must run AFTER graphrag binds its own ``_bulk_ingest_embeddings``
    (it does so at import of opensearch_vector_indexes), so we assign last.
    """
    global _graphrag_bulk_ingest_patched
    if _graphrag_bulk_ingest_patched:
        return
    try:
        import uuid as _uuid

        import llama_index.vector_stores.opensearch as _osvs
        from opensearchpy.helpers import bulk as _os_bulk
    except (ImportError, AttributeError):
        logger.debug("graphrag bulk-ingest patch skipped (module not available)")
        return

    def _retrying_bulk_ingest_embeddings(
        self,
        client,
        index_name,
        embeddings,
        texts,
        metadatas=None,
        ids=None,
        vector_field="embedding",
        text_field="content",
        mapping=None,
        max_chunk_bytes=1 * 1024 * 1024,
        is_aoss=False,
    ):
        if not mapping:
            mapping = {}
        not_found_error = self._import_not_found_error()
        try:
            client.indices.get(index=index_name)
        except not_found_error:
            client.indices.create(index=index_name, body=mapping)

        requests = []
        return_ids = []
        for i, text in enumerate(texts):
            _id = ids[i] if ids else str(_uuid.uuid4())
            req = {
                "_op_type": "index",
                "_index": index_name,
                vector_field: embeddings[i],
                text_field: text,
                "metadata": metadatas[i] if metadatas else {},
            }
            req["id" if is_aoss else "_id"] = _id
            requests.append(req)
            return_ids.append(_id)

        by_id = {(r.get("_id") or r.get("id")): r for r in requests}
        pending = requests
        for attempt in range(_BULK_MAX_RETRIES + 1):
            # raise_on_error/raise_on_exception=False → failures come back as a
            # list of {op: info} dicts instead of throwing.
            _, errors = _os_bulk(
                client,
                pending,
                max_chunk_bytes=max_chunk_bytes,
                raise_on_error=False,
                raise_on_exception=False,
            )
            retriable_ids = []
            fatal = []
            for err in errors or []:
                info = next(iter(err.values()))
                status = info.get("status")
                doc_id = info.get("_id") or info.get("id")
                if status in _BULK_RETRY_STATUS and doc_id is not None:
                    retriable_ids.append(doc_id)
                else:
                    # Non-retryable status, OR a retryable status we can't
                    # map back to a pending doc (no _id/id). Fail loud rather
                    # than silently dropping the item from the retry set,
                    # which would lose that embedding without erroring.
                    fatal.append(info)
            if fatal:
                raise RuntimeError(f"[{index_name}] non-retryable bulk index errors: {fatal[:3]}")
            if not retriable_ids or attempt == _BULK_MAX_RETRIES:
                if retriable_ids:
                    raise RuntimeError(
                        f"[{index_name}] {len(retriable_ids)} docs still throttled "
                        f"(AOSS circuit breaker) after {_BULK_MAX_RETRIES} retries — "
                        f"lower BUILD_BATCH_WRITE_SIZE or raise AOSS min OCU"
                    )
                break
            pending = [by_id[i] for i in retriable_ids if i in by_id]
            backoff = min(60.0, 5.0 * 2**attempt) + random.uniform(0, 2)
            logger.warning(
                "AOSS circuit breaker on bulk write — retrying %d docs in %.1fs [retry %d/%d, index=%s]",
                len(pending),
                backoff,
                attempt + 1,
                _BULK_MAX_RETRIES,
                index_name,
            )
            time.sleep(backoff)

        if not is_aoss:
            client.indices.refresh(index=index_name)
        return []  # graphrag contract: empty == no unresolved errors

    # Reassigning the typed method is the point of the patch ([method-assign]).
    _osvs.OpensearchVectorClient._bulk_ingest_embeddings = _retrying_bulk_ingest_embeddings  # type: ignore[method-assign]
    _graphrag_bulk_ingest_patched = True


def _setup_graphrag(tenant_id: str):
    """Configure GraphRAG and return (graph_store_uri, vector_store_uri)."""
    # Patch BEFORE importing graphrag — the monkey-patch must replace index_exists
    # in the module namespace before LexicalGraphIndex/VectorStoreFactory load and
    # bind their own references to it. Importing GraphRAGConfig triggers those loads.
    _patch_graphrag_toolkit_for_aoss_nextgen()
    _patch_graphrag_paginated_search_retry()
    _patch_graphrag_llm_cache_client_config()

    from graphrag_toolkit.lexical_graph import GraphRAGConfig

    # AFTER the import: graphrag binds its own _bulk_ingest_embeddings onto
    # llama_index's OpensearchVectorClient at import time, so our retry wrapper
    # must be assigned last to win.
    _patch_graphrag_bulk_ingest_retry()
    # AFTER the import: wraps get_request_body in every module that binds it so
    # batch serialization omits temperature for models that reject it (default is
    # Sonnet 5). Safe to run post-import — the serializer is read at job build.
    # Lives in the thin batch_patches module so spawn-started workers that import
    # the initializer do not pull all of graph_build with them.
    batch_patches._patch_graphrag_batch_request_body()
    # AFTER the import: the serializer patch above lives only in THIS process, but
    # extraction transforms run in spawn-started workers that re-import the toolkit
    # fresh. Route those workers through our initializer so the patch re-applies in
    # each one; otherwise the no-temp KeyError resurfaces per worker.
    batch_patches._patch_graphrag_worker_init()

    GraphRAGConfig.aws_region = AWS_REGION
    GraphRAGConfig.enable_versioning = ENABLE_VERSIONING
    # Pin the embedding model explicitly (do NOT rely on the toolkit default) so
    # ingestion writes chunk vectors with the SAME model serve queries with.
    # Pass an embedding INSTANCE, not a model-id string: the toolkit's string path
    # builds a llama_index BedrockEmbedding whose Cohere request omits
    # output_dimension → Cohere v4 returns 1536-dim vectors instead of the
    # configured 1024, mismatching the index. The instance controls the request.
    GraphRAGConfig.embed_model = make_llama_index_embedding(
        model_id=BEDROCK_EMBED_MODEL_ID, dimensions=BEDROCK_EMBED_DIMENSIONS, region=AWS_REGION
    )
    GraphRAGConfig.embed_dimensions = BEDROCK_EMBED_DIMENSIONS
    if BEDROCK_MODEL_ARN:
        # Pass the extraction LLM as an INSTANCE: to_llm() reads only
        # model/temperature/max_tokens/region_name/profile_name from the JSON form
        # and drops the timeout, leaving BedrockConverse's 60s default.
        #
        # max_tokens: the toolkit hardcodes 4096 for a bare model string, which
        # truncates extraction mid-response on dense chunks.
        #
        # max_retries bounds llama_index's retry layer, which sits on top of
        # botocore's. The layers multiply for throttling and 5xx; a read timeout is
        # retried by botocore only, so a slow chunk costs at most
        # (EXTRACTION_MAX_ATTEMPTS + 1) * EXTRACTION_TIMEOUT_SECONDS.
        #
        # Must stay picklable (ProcessPoolExecutor); see
        # _picklable_bedrock_converse_cls. region_name is explicit because a worker
        # has no session to inherit it from. temperature is discarded by llama_index
        # for models in BEDROCK_NO_TEMP_MODELS, which Bedrock rejects it for.
        #
        # The pool is sized to the per-process fan-out: botocore defaults to 10 and
        # excess calls open throwaway connections. Retries mode is explicit because
        # supplying botocore_config reverts an omitted `retries` to the legacy
        # default; standard, not adaptive, because each process has its own client.
        from botocore.config import Config

        extraction_pool_size = max(EXTRACTION_NUM_THREADS_PER_WORKER, 10)

        GraphRAGConfig.extraction_llm = _picklable_bedrock_converse_cls()(
            model=BEDROCK_MODEL_ARN,
            temperature=0.0,
            max_tokens=EXTRACTION_MAX_TOKENS,
            timeout=EXTRACTION_TIMEOUT_SECONDS,
            max_retries=EXTRACTION_MAX_ATTEMPTS,
            region_name=AWS_REGION,
            botocore_config=Config(
                max_pool_connections=extraction_pool_size,
                connect_timeout=EXTRACTION_CONNECT_TIMEOUT_SECONDS,
                read_timeout=EXTRACTION_TIMEOUT_SECONDS,
                retries={"max_attempts": EXTRACTION_MAX_ATTEMPTS, "mode": "standard"},
                # Supplying a Config replaces upstream's entirely, which would drop
                # the marker it sets here.
                user_agent_extra="x-client-framework:llama_index",
            ),
        )
    GraphRAGConfig.local_output_dir = CHECKPOINT_DIR
    if USE_BATCH_INFERENCE:
        GraphRAGConfig.extraction_batch_size = EXTRACTION_BATCH_SIZE

    neptune_endpoint = _require_env("NEPTUNE_ENDPOINT")
    opensearch_endpoint = _require_env("OPENSEARCH_ENDPOINT")

    neptune_host = neptune_endpoint.replace("wss://", "").replace("https://", "").rstrip("/")
    opensearch_host = opensearch_endpoint.replace("https://", "").replace("http://", "").rstrip("/")
    graph_store_uri = f"neptune-db://{neptune_host}:8182"
    vector_store_uri = f"aoss://{opensearch_host}:443"

    logger.info(
        "GraphRAG config",
        tenant_id=tenant_id,
        extraction_mode=EXTRACTION_MODE,
        batch_inference=USE_BATCH_INFERENCE,
        versioning=ENABLE_VERSIONING,
        proposition_extraction=ENABLE_PROPOSITION_EXTRACTION,
        delete_prev_versions=DELETE_PREV_VERSIONS,
        bedrock_model=BEDROCK_MODEL_ARN or "(toolkit default)",
        extraction_max_tokens=EXTRACTION_MAX_TOKENS,
        extraction_timeout_seconds=EXTRACTION_TIMEOUT_SECONDS,
        extraction_connect_timeout_seconds=EXTRACTION_CONNECT_TIMEOUT_SECONDS,
        extraction_max_attempts=EXTRACTION_MAX_ATTEMPTS,
        extraction_pool_size=max(EXTRACTION_NUM_THREADS_PER_WORKER, 10),
        chunk_size="256 (toolkit default)",
    )
    return graph_store_uri, vector_store_uri


def _build_indexing_config(bucket_name: str, namespace_id: str, doc_source_id: str, *, namespace_language: str):
    """Build the IndexingConfig handed to LexicalGraphIndex.

    Always returns an IndexingConfig with a fully-specified ExtractionConfig,
    never None, so the toolkit's news/finance default classifications are not
    inherited.

    Vocabulary: an explicit ``PREFERRED_ENTITY_CLASSIFICATIONS`` wins and no
    inference runs; otherwise ``INFER_ENTITY_CLASSIFICATIONS`` (default) infers
    labels from the corpus; with both off the extractor runs unguided.
    ``PREFERRED_TOPICS`` steers topic grouping (empty lets the model name topics).
    ``CHUNK_SIZE`` / ``CHUNK_OVERLAP`` of 0 use the toolkit's default splitter
    (256/25); positive values switch to that splitter.

    Ontology-guided extraction: when ``ONTOLOGY_S3_URI`` is set, the user-supplied
    ontology Turtle is downloaded from S3 (``_resolve_ontology_turtle_path``) and
    handed to graphrag as an ``OntologyConfig``. It is ORTHOGONAL to the
    class/topic vocabulary — graphrag applies it to both the entity/proposition
    prompt (gated by align/strict) and the topic prompt, on top of the
    infer/preferred/preferred_topics choice. The only adjustment: inference with an
    ontology runs in EXTEND mode (``replace_default_classifications=False``), the
    one combination graphrag forbids being replace=True.
    """
    from graphrag_toolkit.lexical_graph import ExtractionConfig, IndexingConfig
    from graphrag_toolkit.lexical_graph.indexing.extract import InferClassificationsConfig
    from llama_index.core.node_parser import SentenceSplitter

    # --- Extraction config ---
    infer_config: InferClassificationsConfig | bool
    # Resolve the optional ontology first — its presence changes how inference
    # composes just below (see docstring above).
    ontology_path = _resolve_ontology_turtle_path(bucket_name, namespace_id)
    if PREFERRED_ENTITY_CLASSIFICATIONS:
        # Explicit list wins. Never run inference on top: the user asked for
        # THESE labels, not "these plus whatever else the LLM proposes".
        preferred = list(PREFERRED_ENTITY_CLASSIFICATIONS)
        infer_config = False
    elif INFER_ENTITY_CLASSIFICATIONS:
        # Corpus-inferred vocabulary: an empty ``preferred_entity_classifications``
        # is read as the seed vocabulary, and ``replace_default_classifications=True``
        # replaces it with labels inferred from this corpus. A non-English namespace
        # also passes the inference prompt with the language instruction.
        preferred = []
        infer_config = InferClassificationsConfig(
            # replace=True derives the vocabulary entirely from the corpus. With an
            # ontology present that is forbidden by graphrag (it would discard the
            # ontology's seeded classes), so EXTEND instead (replace=False): the
            # ontology seeds the classes and inference adds domain terms it does not
            # declare — graphrag's "align" behaviour. No ontology → replace as before.
            replace_default_classifications=ontology_path is None,
            **_classification_inference_prompts(namespace_language),
        )
    else:
        # Both off → unguided extraction. Logged loudly, since this is the
        # only configuration where the LLM types entities from scratch.
        logger.warning(
            "Both PREFERRED_ENTITY_CLASSIFICATIONS and INFER_ENTITY_CLASSIFICATIONS are off — "
            "extraction runs unguided. Set one of them to steer entity typing."
        )
        preferred = []
        infer_config = False

    # --- Ontology-guided extraction (optional) --- (see docstring above).
    # `ontology` stays None when none was supplied. The one illegal combination
    # (ontology + inference replace=True) is already avoided above.
    ontology_cfg = None
    if ontology_path is not None:
        from graphrag_toolkit.lexical_graph.indexing.extract import OntologyConfig

        ontology_cfg = OntologyConfig(ontology=ontology_path, ontology_authority=ONTOLOGY_AUTHORITY)
        logger.info(
            "ontology_guided_extraction_enabled",
            authority=ONTOLOGY_AUTHORITY,
            infer=bool(infer_config),
            preferred_count=len(preferred),
        )

    # graphrag-lexical-graph 3.21.0 added a real ``ontology`` kwarg to
    # ``ExtractionConfig.__init__`` (default ``None``), so it is now safe to pass
    # unconditionally. On released <=3.20.0 the kwarg did not exist at all and
    # passing it — even as ``None`` — raised TypeError on every ingest; that is
    # why this used to be built as a conditionally-included kwargs dict.
    extraction_config = ExtractionConfig(
        enable_proposition_extraction=ENABLE_PROPOSITION_EXTRACTION,
        preferred_entity_classifications=preferred,
        infer_entity_classifications=infer_config,
        preferred_topics=PREFERRED_TOPICS,
        ontology=ontology_cfg,
        **_namespace_language_prompts(namespace_language),
    )

    # --- Chunking ---
    chunking = None
    if CHUNK_SIZE > 0:
        overlap = CHUNK_OVERLAP if CHUNK_OVERLAP > 0 else 25
        # @range on chunkSize/chunkOverlap is per-field; it cannot express the
        # cross-field invariant overlap < size. A SentenceSplitter with
        # overlap >= size produces degenerate/empty chunks, so clamp defensively.
        if overlap >= CHUNK_SIZE:
            clamped = max(1, CHUNK_SIZE - 1)
            logger.warning(
                "CHUNK_OVERLAP >= CHUNK_SIZE, clamping",
                chunk_size=CHUNK_SIZE,
                requested_overlap=overlap,
                clamped_overlap=clamped,
            )
            overlap = clamped
        chunking = [SentenceSplitter(chunk_size=CHUNK_SIZE, chunk_overlap=overlap)]

    # --- Batch config ---
    batch_config = None
    if USE_BATCH_INFERENCE:
        from graphrag_toolkit.lexical_graph.indexing.extract import BatchConfig

        if BATCH_INFERENCE_ROLE_ARN:
            batch_config = BatchConfig(
                region=AWS_REGION,
                bucket_name=bucket_name,
                key_prefix=f"{namespace_id}/batch-inference/{doc_source_id}",
                role_arn=BATCH_INFERENCE_ROLE_ARN,
            )
        else:
            logger.warning(
                "USE_BATCH_INFERENCE=true but BATCH_INFERENCE_ROLE_ARN not set — falling back to real-time inference"
            )

    logger.info(
        "Extraction config built",
        namespace_language=namespace_language,
        proposition_extraction=ENABLE_PROPOSITION_EXTRACTION,
        preferred_entity_classifications_count=len(preferred),
        infer_entity_classifications=bool(infer_config),
        preferred_topics_count=len(PREFERRED_TOPICS),
        chunk_size=CHUNK_SIZE if CHUNK_SIZE > 0 else "256 (toolkit default)",
        chunk_overlap=CHUNK_OVERLAP if CHUNK_OVERLAP > 0 else "25 (toolkit default)",
        batch_inference=USE_BATCH_INFERENCE and batch_config is not None,
    )

    kwargs: dict = {"extraction": extraction_config, "batch_config": batch_config}
    if chunking is not None:
        kwargs["chunking"] = chunking
    return IndexingConfig(**kwargs)


def _warn_if_no_topics(graph_store_uri: str, tenant_id: str, doc_source_id: str, docs: int) -> None:
    """Log ``kg_build_zero_topics_extracted`` when a finished build left the tenant with no topics.

    An extraction reply the toolkit cannot parse (for example translated response labels)
    yields no topics and no error, so the source would otherwise end COMPLETED with an
    empty graph. Best-effort: never fails the build.

    ponytail: counts the whole tenant, so an empty source in a namespace that already has
    topics from a *different* source is not flagged. The caller runs this after
    DELETE_PREV_VERSIONS, so a re-ingest that regresses to zero is no longer masked by the
    source's own prior good version. Scoping to this source's current version
    (``__EXTRACTED_FROM__``/``__MENTIONED_IN__`` as the toolkit's delete_sources.py does, keyed
    on the toolkit-assigned sourceId — not doc_source_id) would close the cross-source case too.
    """
    from graphrag_toolkit.lexical_graph import TenantId

    try:
        tenant = TenantId(tenant_id)
        with _open_graph_store(graph_store_uri) as graph_store:
            topics = graph_store.execute_query(f"MATCH (t:{tenant.format_label('__Topic__')}) RETURN count(t) AS n")
            if topics[0]["n"] != 0:
                return
            chunks = graph_store.execute_query(f"MATCH (c:{tenant.format_label('__Chunk__')}) RETURN count(c) AS n")
        logger.warning(
            "kg_build_zero_topics_extracted",
            doc_source_id=doc_source_id,
            docs=docs,
            chunks=chunks[0]["n"],
            hint="extraction replies were not parsed; check the response format labels in the model output",
        )
    except Exception as e:  # noqa: BLE001 — diagnostics must never fail the build
        logger.debug("kg_build_zero_topics_check_failed", error=type(e).__name__)


def _run_continuous(
    documents: list,
    graph_store_uri: str,
    vector_store_uri: str,
    tenant_id: str,
    indexing_config,
    ddb: DynamoDBDAO,
    ddb_key: dict,
    progress_monitor,
) -> tuple[int, int]:
    """Single-pass extract_and_build(). Toolkit handles micro-batching internally."""
    from graphrag_toolkit.lexical_graph import LexicalGraphIndex
    from graphrag_toolkit.lexical_graph.indexing.build import Checkpoint
    from graphrag_toolkit.lexical_graph.storage import VectorStoreFactory

    total_docs = len(documents)
    os.makedirs(CHECKPOINT_DIR, exist_ok=True)

    logger.info("Starting continuous KG build", total_docs=total_docs, batch_inference=USE_BATCH_INFERENCE)

    with (
        _open_graph_store(graph_store_uri) as graph_store,
        VectorStoreFactory.for_vector_store(vector_store_uri, index_names=EMBEDDING_INDEXES) as vector_store,
    ):
        graph_index = LexicalGraphIndex(
            graph_store,
            vector_store,
            tenant_id=tenant_id,
            extraction_dir=CHECKPOINT_DIR,
            indexing_config=indexing_config,
        )

        # Checkpoint helps with within-process retries (Bedrock throttle →
        # toolkit retries → resumes from last checkpoint instead of chunk 1)
        checkpoint = Checkpoint("continuous")
        _update_source_for_run(ddb, ddb_key, {"status": SourceStatus.SCANNING_ENTITY_EXTRACTION})

        try:
            t0 = time.time()
            graph_index.extract_and_build(documents, checkpoint=checkpoint, progress_monitor=progress_monitor)
            elapsed = round(time.time() - t0, 2)
            logger.info("Continuous build complete", docs=total_docs, elapsed_seconds=elapsed)
            _update_source_for_run(ddb, ddb_key, {"docsGraphIngested": total_docs})
            return total_docs, 0
        except RunFenceLostError:
            # Not a build failure: the source moved on, so there is no status to write.
            raise
        except Exception:
            tb = traceback.format_exc()
            logger.error("Continuous build failed", error=tb)
            _update_source_for_run(
                ddb,
                ddb_key,
                {"status": SourceStatus.SCAN_FAILED, "errorMessage": _stage_failure_message("SCAN_FAILED_BUILD")},
            )
            return 0, total_docs


# Client-facing text per failure stage. errorMessage is returned to callers by
# GetSource, so it carries the stage code and a fixed explanation; the traceback
# goes to the log only (it names hosts, ARNs and internal paths).
_STAGE_FAILURE_TEXT: dict[str, str] = {
    "SCAN_FAILED_BUILD": "the knowledge-graph build failed",
    "SCAN_FAILED_EXTRACT": "entity extraction failed",
    "SCAN_FAILED_LOAD": "the staged documents could not be loaded",
    "SCAN_FAILED_GRAPH_STORE": "the graph store health check failed",
    "SCAN_FAILED_VECTOR_STORE": "the vector store health check failed",
}


def _stage_failure_message(code: str) -> str:
    """Return ``"<code>: <fixed explanation>; see the service logs for details."``."""
    return f"{code}: {_STAGE_FAILURE_TEXT.get(code, 'processing failed')}; see the service logs for details."


def _check_backend_health(
    graph_store_uri: str,
    vector_store_uri: str,
    ddb: DynamoDBDAO,
    ddb_key: dict,
) -> bool:
    """Verify graph store and vector store are reachable before starting the build.

    Returns True if both backends are healthy. On failure, updates DDB with a
    descriptive error message and returns False.
    """
    # --- Graph store (Neptune) health check ---
    try:
        with _open_graph_store(graph_store_uri) as graph_store:
            graph_store.execute_query("RETURN 1 AS health")
        logger.info("Graph store health check passed")
    except Exception:
        tb = traceback.format_exc()
        logger.error("Graph store health check failed", error=tb)
        _update_source_for_run(
            ddb,
            ddb_key,
            {
                "status": SourceStatus.SCAN_FAILED,
                "errorMessage": _stage_failure_message("SCAN_FAILED_GRAPH_STORE"),
            },
        )
        return False

    # --- Vector store (AOSS) health check ---
    try:
        from graphrag_toolkit.lexical_graph.storage.vector.opensearch_vector_indexes import (
            create_os_client,
        )

        vector_endpoint = vector_store_uri.replace("aoss://", "")
        client = create_os_client(vector_endpoint, pool_maxsize=1)
        try:
            client.cat.indices(format="json")
        finally:
            client.close()
        logger.info("Vector store health check passed")
    except Exception:
        tb = traceback.format_exc()
        logger.error("Vector store health check failed", error=tb)
        _update_source_for_run(
            ddb,
            ddb_key,
            {
                "status": SourceStatus.SCAN_FAILED,
                "errorMessage": _stage_failure_message("SCAN_FAILED_VECTOR_STORE"),
            },
        )
        return False

    return True


def _run_separated(
    documents: list,
    graph_store_uri: str,
    vector_store_uri: str,
    tenant_id: str,
    indexing_config,
    bucket_name: str,
    namespace_id: str,
    doc_source_id: str,
    ddb: DynamoDBDAO,
    ddb_key: dict,
    progress_monitor,
) -> tuple[int, int]:
    """Extract → S3 → Build. Extraction artifacts are persisted and reusable."""
    from graphrag_toolkit.lexical_graph import LexicalGraphIndex
    from graphrag_toolkit.lexical_graph.indexing.load import S3BasedDocs
    from graphrag_toolkit.lexical_graph.storage import VectorStoreFactory

    total_docs = len(documents)
    # Use tenant_id as the collection prefix for S3 artifact organization.
    collection_id = f"{tenant_id}.{int(time.time())}"
    extracted_prefix = f"{namespace_id}/extracted/{doc_source_id}"

    extracted_docs = S3BasedDocs(
        region=AWS_REGION,
        bucket_name=bucket_name,
        key_prefix=extracted_prefix,
        collection_id=collection_id,
    )

    logger.info(
        "Starting separated KG build",
        total_docs=total_docs,
        batch_inference=USE_BATCH_INFERENCE,
        extracted_s3=f"s3://{bucket_name}/{extracted_prefix}/{collection_id}/",
    )

    with (
        _open_graph_store(graph_store_uri) as graph_store,
        VectorStoreFactory.for_vector_store(vector_store_uri, index_names=EMBEDDING_INDEXES) as vector_store,
    ):
        graph_index = LexicalGraphIndex(
            graph_store,
            vector_store,
            tenant_id=tenant_id,
            indexing_config=indexing_config,
        )

        # Stage 1: Extract
        logger.info("Stage 1: Extract")
        _update_source_for_run(ddb, ddb_key, {"status": SourceStatus.SCANNING_ENTITY_EXTRACTION})

        try:
            t0 = time.time()
            graph_index.extract(documents, handler=extracted_docs, progress_monitor=progress_monitor)
            logger.info("Extract complete", elapsed_seconds=round(time.time() - t0, 2))
        except Exception:
            tb = traceback.format_exc()
            logger.error("Extract failed", error=tb)
            _update_source_for_run(
                ddb,
                ddb_key,
                {"status": SourceStatus.SCAN_FAILED, "errorMessage": _stage_failure_message("SCAN_FAILED_EXTRACT")},
            )
            return 0, total_docs

        # Stage 2: Build
        logger.info("Stage 2: Build")
        _update_source_for_run(ddb, ddb_key, {"status": SourceStatus.SCANNING_KG_BUILD})

        try:
            t0 = time.time()
            graph_index.build(extracted_docs, progress_monitor=progress_monitor)
            logger.info("Build complete", elapsed_seconds=round(time.time() - t0, 2))
        except Exception:
            tb = traceback.format_exc()
            logger.error(
                "Build failed (extracted artifacts preserved at s3://%s/%s/%s/)",
                bucket_name,
                extracted_prefix,
                collection_id,
                error=tb,
            )
            _update_source_for_run(
                ddb,
                ddb_key,
                {"status": SourceStatus.SCAN_FAILED, "errorMessage": _stage_failure_message("SCAN_FAILED_BUILD")},
            )
            return 0, total_docs

        _update_source_for_run(ddb, ddb_key, {"docsGraphIngested": total_docs})

    return total_docs, 0


# main() screens each document with one ApplyGuardrail call per window of its
# text (10 guardrail text units per window).
_SCREEN_WINDOW_SIZE = 10_000
# Neighbouring windows share this many chars, so any span up to this length lies
# wholly inside at least one window and cannot be split across two windows that
# each pass the guardrail.
_SCREEN_WINDOW_OVERLAP = 1_000
_SCREEN_WINDOW_STEP = _SCREEN_WINDOW_SIZE - _SCREEN_WINDOW_OVERLAP


def _screening_windows(length: int) -> list[tuple[int, int]]:
    """Return the ``(start, end)`` slices that content screening sends for a text of ``length`` chars.

    Windows are ``_SCREEN_WINDOW_SIZE`` chars long and start every
    ``_SCREEN_WINDOW_STEP`` chars, so neighbours overlap by
    ``_SCREEN_WINDOW_OVERLAP``. Starts stop once a window reaches the end of the
    text, so the last window always ends at ``length`` and no window re-screens
    only a suffix the previous one already covered. A text no longer than one
    window, including the empty text, gets exactly one window.
    """
    starts = range(0, max(1, length - _SCREEN_WINDOW_OVERLAP), _SCREEN_WINDOW_STEP)
    return [(start, min(start + _SCREEN_WINDOW_SIZE, length)) for start in starts]


def main() -> None:
    """Run the knowledge-graph build task (ECS Fargate entrypoint).

    Reads its inputs from environment variables (doc source, namespace, tenant,
    staging prefix, bucket, and status table), loads the staged documents,
    screens them against the retrieval guardrail, and runs the GraphRAG indexing
    pipeline into Neptune + OpenSearch while tracking progress in DynamoDB.

    Exits non-zero before any write if the source no longer owns this task's
    run (``RUN_ID`` + ``INGESTION_GENERATION``, uncancelled), and returns early
    if this run already completed. On a load or backend-health failure it
    marks the source SCAN_FAILED and exits non-zero so the Step Functions state
    machine surfaces the failure. When at least one document was built it
    commits the run (``_commit_run``), which is what marks the source COMPLETED.
    """
    start_ts = time.time()

    doc_source_id = _require_env("DOC_SOURCE_ID")
    namespace_id = _require_env("NAMESPACE_ID")
    tenant_id = _require_env("TENANT_ID")
    run_id = _require_env("RUN_ID")
    generation_raw = _require_env("INGESTION_GENERATION")
    staging_prefix = _require_env("STAGING_PREFIX")
    bucket_name = _require_env("BUCKET_NAME")
    ddb_table = _require_env("DOC_SOURCES_TABLE")

    try:
        validate_id(namespace_id, "namespace_id")
        validate_id(doc_source_id, "doc_source_id")
        validate_id(run_id, "run_id")
        # A run ID is a lower-case UUID (the trigger refuses anything else); its
        # first 8 hex digits are the run segment of every Document ID.
        if str(uuid.UUID(run_id)) != run_id:
            raise ValueError(f"Invalid run_id: {run_id!r}")
        generation = int(generation_raw)
        if generation < 1:
            raise ValueError(f"Invalid ingestion_generation: {generation_raw!r}")
        # Staging is per run: this task reads only the prefix
        # its own run's preprocessing wrote, never another run's or the pre-run
        # flat layout, so a stopped or failed run's text cannot be built here.
        expected_staging_prefix = run_staging_prefix(namespace_id, doc_source_id, run_id)
        if staging_prefix != expected_staging_prefix:
            raise ValueError("STAGING_PREFIX is not this run's staging prefix")
    except ValueError as exc:
        logger.error("Input validation failed", error=str(exc))
        sys.exit(1)

    # Every later log line of this task carries the run it works for.
    structlog.contextvars.bind_contextvars(
        namespace_id=namespace_id,
        doc_source_id=doc_source_id,
        run_id=run_id,
        generation=generation,
    )

    ddb = DynamoDBDAO(ddb_table, region=AWS_REGION)
    ddb_key = {"PK": f"NS#{namespace_id}", "SK": f"SRC#{doc_source_id}"}

    # Ownership check before this task touches metrics, Neptune or OpenSearch.
    # A strongly consistent read, because a rescan,
    # cancellation or delete that landed a moment ago must be seen: a task from a
    # superseded run can still be started by a delayed Step Functions retry.
    item = ddb.get(ddb_key, consistent_read=True)
    if not _owns_run(item, run_id, generation):
        logger.warning(
            "stale_kg_build_task_exiting",
            current_run_id=(item or {}).get("currentRunId"),
            current_generation=(item or {}).get("ingestionGeneration"),
            cancellation_state=(item or {}).get("cancellationState"),
        )
        # Non-zero: the workflow has no status write after this task any more
        # (the task commits the run itself), so a zero exit would end the
        # execution SUCCEEDED for a run that committed nothing. The workflow's
        # catch then attempts its fenced SCAN_FAILED, which the fence rejects.
        sys.exit(1)
    if item.get("status") == SourceStatus.COMPLETED:
        # This run already committed; a repeated task has nothing to do.
        logger.info("Doc source already completed for this run, skipping")
        return

    # From here on every source write is fenced (_update_source_for_run). If the
    # source moves on mid-build, the next write raises RunFenceLostError, which is
    # left to end the task non-zero: the execution then fails instead of
    # reporting progress for a run that no longer owns the source.

    # The job's namespace-language snapshot. A missing or invalid value fails the
    # build rather than defaulting to English or re-reading the namespace;
    # re-scanning the source resolves the language again.
    try:
        namespace_language = require_language_snapshot(os.environ.get(NAMESPACE_LANGUAGE_ENV))
    except ValueError as exc:
        logger.error("Namespace language snapshot invalid", error=str(exc))
        _update_source_for_run(
            ddb, ddb_key, {"status": SourceStatus.SCAN_FAILED, "errorMessage": f"SCAN_FAILED_CONFIG: {exc}"}
        )
        sys.exit(1)

    logger.info(
        "KG Build Task started",
        doc_source_id=doc_source_id,
        namespace_id=namespace_id,
        namespace_language=namespace_language,
        staging_prefix=staging_prefix,
    )

    # 1. Load. A listing failure raises (transient S3/IAM error must not look
    # like "empty prefix") → mark SCAN_FAILED and exit non-zero. load_failed is
    # the count of listed files that could not be downloaded/decoded.
    try:
        documents, load_failed = _load_staged_documents(
            bucket_name, staging_prefix, doc_source_id=doc_source_id, run_id=run_id, generation=generation
        )
    except Exception:
        tb = traceback.format_exc()
        logger.error("Failed to load staged documents", staging_prefix=staging_prefix, error=tb)
        _update_source_for_run(
            ddb,
            ddb_key,
            {"status": SourceStatus.SCAN_FAILED, "errorMessage": _stage_failure_message("SCAN_FAILED_LOAD")},
        )
        sys.exit(1)
    if not documents:
        # Fail rather than succeed as a no-op: on a rescan the previous graph is
        # still live, and COMPLETED would claim it reflects the empty snapshot.
        if load_failed > 0:
            reason = f"all {load_failed} staged file(s) yielded no document (download/decode error, or no text content)"
        else:
            reason = "no staged documents to build"
        logger.error(
            "No usable staged documents",
            staging_prefix=staging_prefix,
            load_failed=load_failed,
        )
        _update_source_for_run(
            ddb,
            ddb_key,
            {
                "status": SourceStatus.SCAN_FAILED,
                "errorMessage": f"SCAN_FAILED_LOAD: {reason}",
            },
        )
        sys.exit(1)

    # 2. Setup
    graph_store_uri, vector_store_uri = _setup_graphrag(tenant_id)
    indexing_config = _build_indexing_config(
        bucket_name, namespace_id, doc_source_id, namespace_language=namespace_language
    )

    from coa_sources.documents.kg_build import kg_metrics

    # Clear any leftover metrics record from a prior build first — the per-stage
    # counters accumulate via atomic ADD, so without a reset a rescan would report
    # this run's counts on top of the previous totals.
    kg_metrics.reset_metrics(
        table=ddb_table,
        region=AWS_REGION,
        namespace_id=namespace_id,
        doc_source_id=doc_source_id,
    )

    progress_monitor = kg_metrics.make_progress_monitor(
        table=ddb_table,
        region=AWS_REGION,
        namespace_id=namespace_id,
        doc_source_id=doc_source_id,
    )

    # Periodic liveness, and the run self-fence. The
    # toolkit reports progress only at document-batch boundaries (15-25 min apart
    # in practice), so a task that stalls mid-batch goes silent and looks
    # identical to one that is working. The heartbeat also logs RSS, which is the
    # only memory signal available on this cluster. Each beat re-reads the source
    # strongly and ends the task once this run no longer owns it, because graph
    # writes, unlike source writes, carry no fence.
    heartbeat_stop = kg_metrics.start_heartbeat(
        namespace_id=namespace_id,
        doc_source_id=doc_source_id,
        fence_check=_run_fence_check(ddb_table, ddb_key, run_id, generation),
    )

    # 2b. Backend health check — fail fast if Neptune or AOSS is unreachable
    if not _check_backend_health(graph_store_uri, vector_store_uri, ddb, ddb_key):
        logger.error("Backend health check failed, aborting KG build")
        sys.exit(1)

    # 2c. Content screening — evaluate document text against retrieval guardrail
    # (MEDIUM PROMPT_ATTACK sensitivity) to quarantine poisoned content before
    # it enters the graph/vector store.
    retrieval_guardrail_id = os.environ.get("RETRIEVAL_GUARDRAIL_ID", "")
    retrieval_guardrail_version = os.environ.get("RETRIEVAL_GUARDRAIL_VERSION", "DRAFT")
    if retrieval_guardrail_id:
        from coa_common.guardrail_screener import GuardrailScreener

        screener = GuardrailScreener(
            guardrail_id=retrieval_guardrail_id,
            guardrail_version=retrieval_guardrail_version,
            region=AWS_REGION,
        )
        documents, screening_issues = _screen_documents(documents, screener)
        if screening_issues:
            logger.info("content_screening_complete", quarantined=len(screening_issues), passed=len(documents))
            issue_fields = _screening_issue_fields(item, screening_issues)
            if not documents:
                logger.error("All documents quarantined by content screening")
                _update_source_for_run(
                    ddb,
                    ddb_key,
                    {
                        **issue_fields,
                        "status": SourceStatus.SCAN_FAILED,
                        "errorMessage": "All documents quarantined",
                    },
                )
                sys.exit(1)
            if issue_fields:
                _update_source_for_run(ddb, ddb_key, issue_fields)
    else:
        logger.info("content_screening_skipped", reason="RETRIEVAL_GUARDRAIL_ID not set")

    # 3. Run
    try:
        if EXTRACTION_MODE == ExtractionMode.SEPARATED:
            docs_ok, docs_fail = _run_separated(
                documents,
                graph_store_uri,
                vector_store_uri,
                tenant_id,
                indexing_config,
                bucket_name,
                namespace_id,
                doc_source_id,
                ddb,
                ddb_key,
                progress_monitor,
            )
        else:
            docs_ok, docs_fail = _run_continuous(
                documents,
                graph_store_uri,
                vector_store_uri,
                tenant_id,
                indexing_config,
                ddb,
                ddb_key,
                progress_monitor,
            )
    finally:
        # Stop beating once the build is done, so the remaining teardown work
        # (version deletion, metrics stamping) isn't interleaved with liveness
        # lines that no longer mean anything.
        heartbeat_stop.set()

    # Optional: delete previous archived versions from Neptune + AOSS.
    # Only runs when versioning is enabled and DELETE_PREV_VERSIONS=true.
    if DELETE_PREV_VERSIONS and ENABLE_VERSIONING and docs_ok > 0:
        # The heartbeat self-fence stopped with the build, so a run that was
        # stopped meanwhile must not reach this delete: it would delete the
        # committed versions the stop is meant to keep.
        if not _owns_run(ddb.get(ddb_key, consistent_read=True), RUN_ID, int(INGESTION_GENERATION)):
            logger.warning("previous_version_delete_skipped_run_fence_lost", run_id=RUN_ID)
            raise RunFenceLostError(f"source no longer owns run {RUN_ID} generation {INGESTION_GENERATION}")
        try:
            from graphrag_toolkit.lexical_graph import LexicalGraphIndex
            from graphrag_toolkit.lexical_graph.storage import VectorStoreFactory
            from graphrag_toolkit.lexical_graph.versioning import VersioningConfig, VersioningMode

            logger.info("Deleting previous versions", tenant_id=tenant_id)
            with (
                _open_graph_store(graph_store_uri) as graph_store,
                VectorStoreFactory.for_vector_store(vector_store_uri, index_names=EMBEDDING_INDEXES) as vector_store,
            ):
                graph_index = LexicalGraphIndex(graph_store, vector_store, tenant_id=tenant_id)
                # This source only: the tenant is shared by the namespace's
                # sources, and another source's rescan archives versions that
                # source is still committed to until its own run commits.
                graph_index.delete_sources(
                    filter={RUN_TAG_SOURCE_ID: doc_source_id},
                    versioning_config=VersioningConfig(versioning_mode=VersioningMode.PREVIOUS),
                )
            logger.info("Previous versions deleted", tenant_id=tenant_id)
        except Exception:
            tb = traceback.format_exc()
            logger.warning("Failed to delete previous versions (non-fatal)", error=tb)

    # Counts topics only after prior archived versions are deleted, so a re-ingest
    # that regresses to zero topics is not masked by the previous good version.
    if docs_ok > 0:
        _warn_if_no_topics(graph_store_uri, tenant_id, doc_source_id, docs_ok)

    elapsed = round(time.time() - start_ts, 2)

    kg_metrics.write_record_metadata(
        table=ddb_table,
        region=AWS_REGION,
        namespace_id=namespace_id,
        doc_source_id=doc_source_id,
        extra={"stage_total_run_ms": round(elapsed * 1000.0, 1)},
    )

    # Fold documents that never loaded (download/decode failures during staging
    # load) into the failure total so partial load loss is not silently reported
    # as full success. Total attempted = docs_ok + docs_fail (build) + load_failed.
    total_fail = docs_fail + load_failed

    # A commit needs at least one built document.
    if docs_ok == 0:
        logger.error("KG Build failed", docs_failed=docs_fail, load_failed=load_failed, elapsed_seconds=elapsed)
        _update_source_for_run(
            ddb,
            ddb_key,
            {
                "status": SourceStatus.SCAN_FAILED,
                "errorMessage": (
                    f"KG Build failed: {docs_fail} doc(s) failed build, {load_failed} staged file(s) yielded "
                    "no document"
                ),
            },
        )
        sys.exit(1)

    if total_fail > 0:
        logger.warning(
            "KG Build completed with partial failures",
            docs_ok=docs_ok,
            docs_failed=docs_fail,
            load_failed=load_failed,
            elapsed_seconds=elapsed,
        )

    _commit_run(ddb, ddb_key)
    logger.info("KG Build completed", docs=docs_ok, elapsed_seconds=elapsed)


if __name__ == "__main__":
    try:
        main()
    except (RunFenceLostError, CommitOutcomeUnknownError):
        # Both outcomes are already logged without sensitive exception details.
        # Exit non-zero so the workflow handles the failed task under its own
        # fenced fallback instead of emitting a traceback from an uncertain write.
        sys.exit(1)
