# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared constants for the Context Ontology Accelerator.

These values form the contract between infrastructure (CDK/Step Functions),
backend services (preprocessing Lambda, KG Build ECS), the API layer, and
the web application.
"""

from __future__ import annotations

import os
import re
from enum import StrEnum
from pathlib import PurePosixPath
from urllib.parse import unquote

# ---------------------------------------------------------------------------
# Brand tokens — parameterized via environment variables so different
# deployments (CI/dev = "scl", greenfield = "coa", customer = custom) get
# consistent naming. Defaults match the public OSS brand.
# ---------------------------------------------------------------------------

RESOURCE_PREFIX: str = os.environ.get("RESOURCE_PREFIX", "coa").rstrip("-")
"""Deployment prefix for resource naming (S3, IAM, DynamoDB, SSM paths).

CDK injects this as ``{prefix}-{env}-`` (e.g. ``scl-dev-``) because its consumers
build resource names from it. Do NOT derive data-plane identifiers from it — use
``BRAND`` below.

This module reads ``RESOURCE_PREFIX`` twice, with two different rules, and the
difference is deliberate. Here it is stripped to the bare brand token and defaults to
one, because its consumers are tag keys and index names that must stay resolvable in
a deployment that never set the variable. :func:`require_resource_prefix` reads the
raw ``{prefix}-{env}-`` form and REFUSES to default, because its consumers are the
ExternalId a customer pastes into a trust policy and the catalog name a query resolves.
"""

BRAND: str = "coa"
"""Static brand token for DATA-PLANE identifiers. NOT the resource prefix.

Graph IRIs, URN schemes, EventBridge sources and DataZone type names are data
internal to the system: they are written into RDF stored in Neptune, into event
contracts between services, and into DataZone metadata. They must stay stable
across deployments, so they are fixed here rather than derived from
``resource_prefix``.

Mirrors the BRAND block in libs/ts-shared/src/constants.ts.
"""

GRAPH_BASE_URI: str = os.environ.get("GRAPH_BASE_URI", f"http://{BRAND}.amazon.com")
"""Base authority for knowledge-graph IRIs (ontology classes, properties, instances)."""

URN_PREFIX: str = os.environ.get("URN_PREFIX", BRAND)
"""URN scheme prefix: urn:{URN_PREFIX}:{namespace}:metric:{name}."""

VOCAB_PREFIX: str = os.environ.get("VOCAB_PREFIX", BRAND)
"""Short SPARQL/Turtle prefix alias bound to VOCAB_URI (e.g. coa:isMapped)."""

VOCAB_URI: str = os.environ.get("VOCAB_URI", f"{GRAPH_BASE_URI}/vocab/{VOCAB_PREFIX}#")
"""Full RDF vocabulary namespace URI for platform-defined predicates."""

WORKBENCH_VOCAB_URI: str = "https://ontology-workbench.local/vocab#"
"""Namespace of the ontology engine's own predicates."""

WORKBENCH_DEFINED_BY: str = f"{WORKBENCH_VOCAB_URI}definedBy"
"""Predicate the ontology engine writes from every class and property to its ontology node."""

IMPORT_VOCAB_URI: str = os.environ.get("IMPORT_VOCAB_URI", f"{GRAPH_BASE_URI}/vocab/{VOCAB_PREFIX}_import#")
"""Namespace of AUTHOR-supplied import directives (e.g. ``coa_import:dataSourceName``).

Deliberately separate from :data:`VOCAB_URI`: every caller-supplied ``coa:`` trust marker
is stripped at import, whereas a ``coa_import:`` directive is an input the server
validates and derives ``coa:`` markers from. Directives are removed before the ontology
is loaded, so they never appear in the queryable graph."""

DZ_TYPE_PREFIX: str = os.environ.get("DZ_TYPE_PREFIX", BRAND[:1].upper() + BRAND[1:])
"""PascalCase DataZone type prefix: {DZ_TYPE_PREFIX}TableMetadata."""

EVENT_SOURCE_PREFIX: str = os.environ.get("EVENT_SOURCE_PREFIX", BRAND)
"""EventBridge source prefix: {EVENT_SOURCE_PREFIX}.metric-service, etc."""

# ---------------------------------------------------------------------------
# Ingestion pipeline status values
# ---------------------------------------------------------------------------
# Stored in the ``doc_sources`` DynamoDB table ``status`` attribute.
# Step Functions states reference these strings directly, so they MUST
# stay in sync with ``makeStatusUpdate()`` in unstructured-stack.ts.


class IngestionStatus(StrEnum):
    """Status of a doc-source ingestion pipeline run."""

    PENDING = "pending"
    INGESTING = "ingesting"
    COMPLETED = "completed"
    FAILED = "failed"
    DELETING = "deleting"
    DELETE_FAILED = "delete_failed"


# Fields written by the ingestion pipeline that should be cleared when re-triggering.
# Keep in sync with the Step Functions state machine writes in unstructured-stack.ts.
PIPELINE_RUN_FIELDS: tuple[str, ...] = (
    "errorMessage",
    "filesTotal",
    "filesSkipped",
    "filesErrored",
    "preprocessingIssues",
    "preprocessingIssuesS3Key",
    "preprocessingIssuesTruncated",
)

# Statuses where a new ingestion request should be rejected (409).
ACTIVE_INGESTION_STATUSES: frozenset[str] = frozenset(
    {
        IngestionStatus.PENDING,
        IngestionStatus.INGESTING,
        IngestionStatus.DELETING,
    }
)

# ---------------------------------------------------------------------------
# Unified source pipeline status values
# ---------------------------------------------------------------------------
# These mirror the Smithy SourceStatus enum in unified-sources.smithy.
# Kept here so pipeline Lambdas (discovery, enrichment, preprocessing) can
# reference them without importing the generated server models.

# Statuses where delete/rescan should be rejected (409) for unified sources.
# STOPPING is a document source whose stopped run is still being removed; it
# blocks rescan, source delete and namespace delete until the removal ends.
SOURCE_ACTIVE_STATUSES: frozenset[str] = frozenset(
    {
        "REGISTERED",
        "SCANNING",
        "SCANNING_ENTITY_EXTRACTION",
        "SCANNING_KG_BUILD",
        "ENRICHING",
        "STOPPING",
        "DELETING",
    }
)

# The stop statuses of a document source, for the run cleanup Lambda, which
# does not ship the generated models.
SOURCE_STATUS_STOPPING = "STOPPING"
SOURCE_STATUS_SCAN_STOPPED = "SCAN_STOPPED"
SOURCE_STATUS_STOP_FAILED = "STOP_FAILED"

# Copies of Smithy SourceStatus / SourceType values used by run_visibility,
# because its readers do not ship the generated models.
SOURCE_STATUS_DELETING = "DELETING"
SOURCE_STATUS_DELETE_FAILED = "DELETE_FAILED"
SOURCE_TYPE_DOCUMENTS = "DOCUMENTS"

# A delete moves the source row to one of these and clears the row LAST, without
# clearing ``queryable``, so a source in one of them must be left out of query
# routing even while its row lingers. Defined once here so the serve SQL routes
# (sources_registry, athena, composite_executor) and the SPARQL strategy share
# one set rather than each keeping a copy that could drift out of step.
LEAVING_SOURCE_STATUSES: frozenset[str] = frozenset({SOURCE_STATUS_DELETING, SOURCE_STATUS_DELETE_FAILED})


def is_source_leaving(item: dict[str, object]) -> bool:
    """Whether a source row is being deleted (status DELETING / DELETE_FAILED).

    Compares the row's ``status`` uppercased, so a lowercased value is caught too.
    """
    return str(item.get("status", "")).upper() in LEAVING_SOURCE_STATUSES


# Document ingestion run identity. Each
# create or rescan owns one run: ``currentRunId`` (UUID), a per-source monotonic
# ``ingestionGeneration`` and ``cancellationState``. Every write made on behalf of
# a run is conditional on all three still matching, with cancellation ``NONE``, so
# a delayed or superseded writer cannot change the source.
CANCELLATION_STATE_NONE = "NONE"
# Written by StopSourceIngestion before it stops the workflow.
# Every run-fenced write requires NONE, so no later write of the stopped run lands.
CANCELLATION_STATE_REQUESTED = "REQUESTED"
RUN_FENCE_CONDITION = "#run = :run AND #generation = :generation AND #cancel = :none"
RUN_FENCE_NAMES: dict[str, str] = {
    "#run": "currentRunId",
    "#generation": "ingestionGeneration",
    "#cancel": "cancellationState",
}


def run_fence_values(run_id: str, generation: int) -> dict[str, object]:
    """Condition values for ``RUN_FENCE_CONDITION`` (DynamoDB resource API types)."""
    return {":run": run_id, ":generation": generation, ":none": CANCELLATION_STATE_NONE}


# Run tags on lexical-graph documents. Preprocessing
# writes them into each document's metadata sidecar, and the KG build task sets
# them on every Document it indexes, so the toolkit stores them on the Source node
# and in the vector documents' source metadata. They name the source and the run
# that wrote a row.
RUN_TAG_SOURCE_ID = "doc_source_id"
RUN_TAG_RUN_ID = "coa_run_id"
RUN_TAG_GENERATION = "coa_generation"

# The committed-run value that stands for a source's untagged rows, written before
# runs were tagged. A source item never stores it as committedRunId:
# an absent committedRunId means the source holds only such rows, or none.
LEGACY_COMMITTED_RUN = "legacy"


def source_staging_prefix(namespace_id: str, doc_source_id: str) -> str:
    """Staging prefix of one document source: ``<ns>/staging/<ds>/``.

    Holds one sub-prefix per ingestion run and, for a source last ingested before
    run identity, the flat pre-run layout. Deleting the source deletes this whole
    prefix, which covers both.
    """
    return f"{namespace_id}/staging/{doc_source_id}/"


def run_staging_prefix(namespace_id: str, doc_source_id: str, run_id: str) -> str:
    """Staging prefix of one ingestion run: ``<ns>/staging/<ds>/<runId>/``.

    Preprocessing writes only here and the KG build task reads only here, so a
    later run never reads text that an earlier, stopped or failed run staged.
    """
    return f"{source_staging_prefix(namespace_id, doc_source_id)}{run_id}/"


def staged_document_key(staging_prefix: str, source_key: str, suffix: str) -> str:
    """The key preprocessing stages ``source_key`` under, ending in ``suffix``.

    ``suffix`` is the processor's output extension (``.txt``, ``.md``, always
    lowercase) or ``.metadata.json`` for the sidecar. The source's directory is kept
    as ``PurePosixPath`` normalises it, so ``a//b.txt`` stages as ``a/b.txt``.
    """
    source_path = PurePosixPath(source_key)
    relative_dir = str(source_path.parent) if str(source_path.parent) != "." else ""
    name = f"{source_path.stem}{suffix}"
    return f"{staging_prefix}{relative_dir}/{name}" if relative_dir else f"{staging_prefix}{name}"


def stop_cleanup_execution_name(run_id: str, generation: int, attempt: int) -> str:
    """Step Functions execution name of one stop cleanup.

    Derived from the stopped run, its generation and the cleanup attempt, so a
    restart while the attempt is still running starts nothing new (the same
    name and input return the running execution) and a restart after a failed
    attempt, which moves to the next attempt, gets a fresh name. Step Functions
    keeps a closed execution's name for 90 days, so a failed attempt's name
    cannot be reused.
    """
    return f"stop-{run_id}-g{int(generation)}-a{int(attempt)}"


# The sources-table item that holds the document-ingestion slots. The trigger
# (acquire) and the reaper (release) must address the same item, so both read
# these names from here.
DOC_INGESTION_SEMAPHORE_PK: str = "SYSTEM#DOC_INGESTION"
DOC_INGESTION_SEMAPHORE_SK: str = "SEMAPHORE"
DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR: str = "activeExecutions"
#: ``<prefix><execution name>`` holds the epoch second a slot was taken. Written
#: and removed in the same update as the set member.
DOC_INGESTION_SLOT_ACQUIRED_AT_PREFIX: str = "acquiredAt#"

# The DATABASE members of the Smithy SourceSubType enum, mirrored for the same reason as
# the statuses above. Consumers DERIVE their own sets from these rather than re-listing
# the values, because a sub-type missing from such a set fails silently.
# ``packages/sources/tests/unit/database/test_sub_types.py`` is the tripwire that
# compares this mirror against the generated enum.


class DatabaseSubType(StrEnum):
    """Sub-type of a DATABASE source (Smithy SourceSubType, DATABASE members only)."""

    GLUE_DATABASE = "GLUE_DATABASE"
    JDBC_DATABASE = "JDBC_DATABASE"
    CUSTOM_CONNECTOR = "CUSTOM_CONNECTOR"
    DATABRICKS_SQL_WAREHOUSE = "DATABRICKS_SQL_WAREHOUSE"
    RDF_SPARQL = "RDF_SPARQL"


DATABASE_SUB_TYPES: frozenset[str] = frozenset(s.value for s in DatabaseSubType)

# Sub-types whose source is served by a federation connector Lambda under its own
# top-level Athena ``LAMBDA`` catalog, and so resolves its own database rather than being
# keyed by schema. Tested as MEMBERSHIP, never equality against one of them: that
# shape fails open for every other member.
CONNECTOR_BACKED_SUB_TYPES: frozenset[str] = frozenset(
    {
        DatabaseSubType.CUSTOM_CONNECTOR.value,
        DatabaseSubType.DATABRICKS_SQL_WAREHOUSE.value,
    }
)


class StructuredBackend(StrEnum):
    """Which structured backend answers a class (``coa:queryBackend`` / AOSS ``query_backend``).

    Written by import for graph classes only; an ABSENT marker means :attr:`SQL`, so
    classes and documents that predate the marker need no migration.
    """

    SQL = "SQL"
    RDF_SPARQL = "RDF_SPARQL"


# Sub-types whose data is an RDF graph answered natively over SPARQL, not relational
# tables. They have no Athena/Glue catalog, are never schema-scanned (registration only
# verifies the endpoint is reachable) and are never induced from: their classes come from
# an imported ontology. Serve derives the ``RDF_SPARQL`` structured backend from this
# set. Tested as MEMBERSHIP for the same reason as CONNECTOR_BACKED_SUB_TYPES.
GRAPH_BACKED_SUB_TYPES: frozenset[str] = frozenset({DatabaseSubType.RDF_SPARQL.value})


class ExtractionMode(StrEnum):
    """KG Build extraction mode.

    Mirrors ``ExtractionMode`` in models/src/main/smithy/unified-sources.smithy;
    ``test_extraction_mode_contract`` fails when the two drift.
    """

    CONTINUOUS = "continuous"
    SEPARATED = "separated"


class PdfTextExtraction(StrEnum):
    """How a PDF's pages become text. There is no automatic fallback between modes.

    Mirrors ``PdfTextExtraction`` in models/src/main/smithy/unified-sources.smithy;
    ``test_pdf_text_extraction_contract`` fails when the two drift.
    """

    EMBEDDED_TEXT = "embedded_text"
    VISION_LLM = "vision_llm"


DEFAULT_PDF_TEXT_EXTRACTION: PdfTextExtraction = PdfTextExtraction.EMBEDDED_TEXT

#: Used when the deployment sets no VISION_MODEL_ID. It must accept images at the
#: size VISION_RENDER_DPI produces. A ``global.`` profile may process a page image
#: in any commercial Region.
DEFAULT_VISION_MODEL_ID: str = "global.anthropic.claude-sonnet-5-5"

#: Keep the rendered page within the configured model's image size limit: above
#: it Bedrock downscales the image silently instead of failing.
VISION_RENDER_DPI: int = 150

#: Ceiling on paid vision page reads in one source ingestion.
MAX_VISION_PAGES_PER_SOURCE: int = 5000


# ---------------------------------------------------------------------------
# Supported file extensions for unstructured document processing
# ---------------------------------------------------------------------------

SUPPORTED_EXTENSIONS: frozenset[str] = frozenset({".txt", ".md", ".docx", ".pdf"})

# MIME types accepted for direct file upload via pre-signed S3 URLs.
# Must stay in sync with SUPPORTED_EXTENSIONS above.
SUPPORTED_UPLOAD_CONTENT_TYPES: frozenset[str] = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",  # .docx
        "text/plain",  # .txt
        "text/markdown",  # .md
    }
)

# Extensions produced by preprocessing and consumed by KG Build.
# Preprocessing converts all SUPPORTED_EXTENSIONS into these text formats.
STAGED_TEXT_EXTENSIONS: frozenset[str] = frozenset({".txt", ".md"})

# ---------------------------------------------------------------------------
# File size limit (per file) for the preprocessing Lambda
# ---------------------------------------------------------------------------

DEFAULT_MAX_FILE_SIZE_MB: int = 200

# ---------------------------------------------------------------------------
# GraphRAG extraction batch size
# ---------------------------------------------------------------------------
# Controls how many documents are chunked together per micro-batch.
# Batch inference requires ≥100 chunks per Bedrock batch job; setting this
# high enough ensures a single micro-batch produces enough chunks.

EXTRACTION_BATCH_SIZE: int = 1000

# ---------------------------------------------------------------------------
# KG Build configuration defaults
# ---------------------------------------------------------------------------

DEFAULT_EXTRACTION_MODE: str = ExtractionMode.CONTINUOUS
DEFAULT_USE_BATCH_INFERENCE: str = "true"
DEFAULT_ENABLE_VERSIONING: str = "true"
DEFAULT_ENABLE_PROPOSITION_EXTRACTION: str = "true"
DEFAULT_DELETE_PREV_VERSIONS: str = "false"
# Infer the entity-class vocabulary from the corpus itself instead of inheriting
# graphrag-toolkit's hardcoded DEFAULT_ENTITY_CLASSIFICATIONS ('Company',
# 'Sports Team', 'Creative Work', …), which is a news/finance list that steers
# extraction to the wrong domain on anything else.
DEFAULT_INFER_ENTITY_CLASSIFICATIONS: str = "true"
# Explicit vocabulary is empty by default → falls back to infer (or, in a future
# change, resolves from the namespace's accepted ontology). Represented as an
# empty JSON array in env vars so the state-machine → ECS pipe can carry it
# without needing a new SFN field type.
DEFAULT_PREFERRED_ENTITY_CLASSIFICATIONS_JSON: str = "[]"
# Explicit TOPIC vocabulary, empty by default. Topics are the thematic groupings
# the extractor assigns chunks to (``__Topic__`` nodes, later induced as
# ``skos:Concept``); entity classifications are what a thing *is*
# (``__Entity__.class``, induced as ``owl:Class``). Two different axes.
DEFAULT_PREFERRED_TOPICS_JSON: str = "[]"

# Hard API cap on either vocabulary list. Not a modelling limit — a guard against
# a list so long it crowds the extraction prompt (every entry is injected into
# each chunk's prompt, so cost and adherence both degrade with length). 15-25
# entries is the practical sweet spot; 100 is the refusal threshold, well past
# any vocabulary that still steers the model usefully.
#
# NOTE: this check is load-bearing. The Smithy `@length` on EntityClassificationList
# / TopicList does NOT survive code generation (the generated Pydantic type is a
# plain `Optional[List[...]]` with no max_items), so the handler is the only place
# the list length is actually enforced. Per-ENTRY length does generate, as
# `max_length` on the member.
MAX_VOCABULARY_ENTRIES: int = 100
# Table extraction OFF by default. When ON, PDFs route through Textract's
# AnalyzeDocument(TABLES) instead of unstructured strategy="fast" — preserves
# row/column structure at materially higher per-page cost. Opt in per source.
DEFAULT_ENABLE_TABLE_EXTRACTION: str = "false"
# Chunk size / overlap — 0 means "use the toolkit default" (SentenceSplitter
# chunk_size=256, chunk_overlap=25). Setting a positive integer overrides. The
# graphrag benchmark harness pins 1024 for dense/tabular corpora.
DEFAULT_CHUNK_SIZE: int = 0
DEFAULT_CHUNK_OVERLAP: int = 0

# Complete extraction config defaults — single source of truth for all handlers.
EXTRACTION_DEFAULTS: dict[str, object] = {
    "extraction_mode": DEFAULT_EXTRACTION_MODE,
    "use_batch_inference": DEFAULT_USE_BATCH_INFERENCE.lower() == "true",
    "enable_versioning": DEFAULT_ENABLE_VERSIONING.lower() == "true",
    "enable_proposition_extraction": DEFAULT_ENABLE_PROPOSITION_EXTRACTION.lower() == "true",
    "delete_prev_versions": DEFAULT_DELETE_PREV_VERSIONS.lower() == "true",
    "infer_entity_classifications": DEFAULT_INFER_ENTITY_CLASSIFICATIONS.lower() == "true",
    "preferred_entity_classifications": [],
    "preferred_topics": [],
    "enable_table_extraction": DEFAULT_ENABLE_TABLE_EXTRACTION.lower() == "true",
    "chunk_size": DEFAULT_CHUNK_SIZE,
    "chunk_overlap": DEFAULT_CHUNK_OVERLAP,
    "pdf_text_extraction": DEFAULT_PDF_TEXT_EXTRACTION.value,
}


# ---------------------------------------------------------------------------
# Embedding model — SINGLE SOURCE OF TRUTH
# ---------------------------------------------------------------------------
# Every embedding producer (ontology induction, doc-kg-build ingestion, metric
# onboarding) and consumer (serve Tier-1/2/3 retrieval) MUST use the SAME model,
# or vectors are cross-model incomparable and retrieval degrades silently to
# noise (cosine of orthogonal vectors ≈ 0). Cohere Embed v4 is the canonical
# choice, aligning serve with the graphrag-toolkit default lineage.
#
# NOTE: cohere.embed-v4:0 does NOT support on-demand throughput on Bedrock — it
# must be invoked via an inference profile (the ``us.`` prefix). Both the direct
# invoke path (BedrockEmbedder) and the LlamaIndex/graphrag path accept this
# 3-part "region.provider.model" id.
#
# Changing the model is also a DATA MIGRATION: all existing indexes were written
# with the prior model and must be re-embedded/re-ingested, else retrieval breaks.
DEFAULT_EMBED_MODEL_ID: str = "us.cohere.embed-v4:0"
DEFAULT_EMBED_DIMENSIONS: int = 1024


# ---------------------------------------------------------------------------
# Input validation — reusable across Lambda handlers and API layer
# ---------------------------------------------------------------------------

MAX_QUERY_CODEPOINTS: int = 4000
"""Maximum natural-language query length at every API and tokenizer boundary.

Code points, not bytes, so the allowance does not shrink for non-Latin scripts.

A caller cannot always reach this bound, and the reason is upstream of any code
here: the API's WAF WebACL runs ``AWSManagedRulesCommonRuleSet``, whose
``SizeRestrictions_BODY`` rule blocks any request body over 8,192 bytes. WAF sits
in front of the Lambda, so an oversized body is answered ``403 Forbidden`` with no
explanation and this validator never sees it. Measured against a deployed API: a
body of 8,188 bytes passes, 8,233 is blocked.

The bound the request body actually imposes therefore depends on encoding:

    ASCII (1 byte/char)      ~4000 code points — the full allowance
    CJK (3 bytes/char)       ~2725 code points
    astral (4 bytes/char)    ~2045 code points
"""


# Tier-2 engine selection accepted on ``options.strategy``.
#
# Lives here because the data-layer Lambda validates it and depends only on
# ``coa-common`` — importing the generated ``coa_data_layer_server`` enum or
# context-manager's ``StrategyOption`` would add an undeclared runtime dependency
# to the Lambda bundle.
#
# The THIRD copy of the same set (Smithy ``QueryStrategy``, serve's ``StrategyOption``,
# here), so drift is guarded by a three-way parity test in
# ``packages/context-manager/tests/unit/test_strategy.py``. An unknown value must be
# rejected rather than forwarded: it would silently run the default fallback chain while
# the caller believed it pinned an engine.
QUERY_STRATEGIES: frozenset[str] = frozenset(
    {
        "best",
        "ontop",
        "nl_to_sql",
        "ontop_first",
        "nl_to_sql_first",
        "deep-reasoning",
        "nl_to_sparql",
    }
)


def validate_query_text(value: object) -> str:
    """Return a stripped natural-language query or raise ``ValueError``.

    The raw code-point bound is checked before stripping so oversized input is
    rejected in constant time before any Unicode segmentation or downstream I/O.
    """
    if not isinstance(value, str):
        raise ValueError("query must be a string")
    if len(value) > MAX_QUERY_CODEPOINTS:
        raise ValueError(f"query must be at most {MAX_QUERY_CODEPOINTS} characters")
    query = value.strip()
    if not query:
        raise ValueError("query must not be blank")
    return query


# Namespace and doc-source IDs: alphanumeric, hyphens, underscores only
SAFE_ID_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_-]+$")

# UUID v4 — used for namespace IDs
NAMESPACE_ID_RE: re.Pattern[str] = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")

# Namespace name: alphanumeric start, up to 128 chars total (alphanumeric, underscore, hyphen).
# Used for SPARQL graph URIs, OpenSearch index names, and other label-based lookups.
NAMESPACE_NAME_RE: re.Pattern[str] = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")

# S3 prefixes: relative paths only — no leading slash, no ".." traversal
SAFE_S3_PREFIX_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9_./-]+$")


def validate_id(value: str, name: str) -> None:
    """Raise ``ValueError`` if *value* contains unsafe characters.

    Valid IDs are non-empty strings containing only alphanumeric characters,
    hyphens, or underscores.
    """
    if not value or not SAFE_ID_RE.fullmatch(value):
        raise ValueError(
            f"Invalid {name}. Must be non-empty and contain only alphanumeric characters, hyphens, or underscores."
        )


def validate_namespace_id(value: str, name: str = "namespaceId") -> None:
    """Raise ``ValueError`` if *value* is not a valid UUID v4 namespace ID."""
    if not value or not NAMESPACE_ID_RE.fullmatch(value):
        raise ValueError(f"Invalid {name}. Must be a UUID v4 (e.g. '550e8400-e29b-41d4-a716-446655440000').")


def validate_source_id(value: str, name: str = "sourceId") -> None:
    """Raise ``ValueError`` if *value* is not a safe source ID.

    Source IDs are server-generated UUIDs. Uses the shared safe-id character
    class (alphanumeric, hyphen, underscore) via ``validate_id``.
    """
    validate_id(value, name)


def validate_namespace_name(value: str) -> None:
    """Raise ``ValueError`` if *value* is not a valid namespace name.

    Valid namespace names start with an alphanumeric character and contain
    only alphanumeric characters, underscores, or hyphens (max 128 chars).
    Used for safe interpolation in SPARQL graph URIs and OpenSearch index names.
    """
    if not NAMESPACE_NAME_RE.fullmatch(value):
        raise ValueError("Invalid namespace: must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")


def validate_s3_prefix(value: str, name: str) -> None:
    """Raise ``ValueError`` if *value* is not a safe relative S3 prefix.

    Empty string is allowed (callers should default it). Non-empty values
    must be relative paths with no leading slash, no ``..`` components,
    and no ``s3://`` URI scheme.
    """
    if not value:
        return
    if value.startswith("/") or ".." in value or value.startswith("s3://") or not SAFE_S3_PREFIX_RE.fullmatch(value):
        raise ValueError(f"Invalid {name}. Must be a relative path like 'healthcare/' or 'documents/2024/'.")


def validate_namespace_scoped_key(value: str, namespace_id: str, name: str) -> None:
    """Raise ``ValueError`` unless *value* is a key under this namespace's own upload prefix.

    Valid form is ``{namespace_id}/raw/{uploadId}/{filename}``. Used where a
    caller-supplied S3 key is handed to a backend task that reads from a
    shared bucket on the caller's behalf (e.g.
    ``ExtractionConfig.ontologyGuide.ontologyS3Uri``) — without this check, a
    steward of namespace A could supply a key under namespace B's prefix and
    have the backend read namespace B's object into namespace A's job. Only
    this form is ever produced by any caller in this repo (the console always
    uploads via ``GetDocumentUploadUrls`` first), so a full ``s3://`` URI or
    any other namespace's prefix is rejected outright rather than accepted and
    then silently failing at read time.
    """
    prefix = f"{namespace_id}/raw/"
    if not value.startswith(prefix) or ".." in value:
        raise ValueError(f"Invalid {name}. Must be a key under this namespace's own upload prefix.")
    upload_id, _, filename = value[len(prefix) :].partition("/")
    try:
        validate_id(upload_id, "uploadId")
    except ValueError:
        raise ValueError(f"Invalid {name}. Must be a key under this namespace's own upload prefix.") from None
    if not filename or "/" in filename or filename.startswith("."):
        raise ValueError(f"Invalid {name}. Must be a key under this namespace's own upload prefix.")


# Grant principal IDs: emails, IdP ``sub`` UUIDs, group names, agent IDs.
# IdP group names and emails are free-form (``R&D Team``, ``Sales (EMEA)``,
# non-ASCII letters, ``o'brien@...``), so instead of an allowlist this rejects
# the characters that carry markup or escape a quoted context (``<`` ``>``
# ``"`` backtick ``\``), control characters, and the grant key / grant-id
# delimiters ``#`` and ``|``. ``::`` is rejected separately because a single
# ``:`` is legitimate. Keep in sync with ``PrincipalId`` in
# models/src/main/smithy/grant.smithy.
PRINCIPAL_ID_RE: re.Pattern[str] = re.compile(r'[^<>"`\\#|\x00-\x1F\x7F]{1,256}')

# Ontology URI prefix: http(s), an RFC 1123 host, an optional port 1-65535, and
# an optional path of non-empty segments (no ``.``/``..``) made of RFC 3986
# unreserved characters or ``%HH`` escapes, ending in an optional ``/`` and/or
# ``#``. Escapes are stored as-is and never decoded. Keep in sync with
# ``OntologyUriPrefix`` in models/src/main/smithy/ontology-induction.smithy.
ONTOLOGY_URI_PREFIX_RE: re.Pattern[str] = re.compile(
    r"https?://[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
    r"(?::(?:6553[0-5]|655[0-2][0-9]|65[0-4][0-9]{2}|6[0-4][0-9]{3}|[1-5][0-9]{4}|[1-9][0-9]{0,3}))?"
    r"(?:/(?!\.\.?(?:[/#]|$))(?:[A-Za-z0-9._~-]|%[0-9A-Fa-f]{2})+)*/?#?"
)
MAX_ONTOLOGY_URI_PREFIX_LEN = 2048


def validate_principal_id(value: object, name: str = "principalId") -> str:
    """Return *value* if it is a well-formed grant principal ID, else raise ``ValueError``.

    The raw value is deliberately not echoed in the error: principal IDs are
    caller-supplied and the message is returned in the API response.
    """
    if not isinstance(value, str) or not PRINCIPAL_ID_RE.fullmatch(value) or "::" in value:
        raise ValueError(
            f"Invalid {name}: must be 1-256 characters and may not contain <, >, \", `, \\, #, |, '::', "
            "or control characters."
        )
    return value


def validate_ontology_uri_prefix(value: object, name: str = "ontology_uri_prefix") -> str:
    """Return the stripped *value* if it is a safe http(s) IRI prefix, else raise ``ValueError``.

    The prefix is minted into every induced class/property IRI and stored as the
    ontology ID, so it must not carry markup, quotes, whitespace, query strings,
    or userinfo.
    """
    if not isinstance(value, str):
        raise ValueError(f"Invalid {name}: must be a string.")
    value = value.strip()
    if len(value) > MAX_ONTOLOGY_URI_PREFIX_LEN or not ONTOLOGY_URI_PREFIX_RE.fullmatch(value):
        raise ValueError(
            f"Invalid {name}: must be an http(s) URI such as 'https://example.com/ontology/sales#' "
            "with a valid host and port and a path of letters, digits, ._~- or %HH escapes."
        )
    return value


# ---------------------------------------------------------------------------
# GraphRAG Toolkit tenant ID conversion
# ---------------------------------------------------------------------------
# TenantId rules: 1–25 lowercase letters, numbers, and periods only.
# Periods cannot be at the start or end.


_TENANT_ID_HEX_RE = re.compile(r"^[0-9a-f]+$", re.IGNORECASE)


def to_graphrag_tenant_id(namespace_id: str, doc_source_id: str = "") -> str:
    """Derive a stable GraphRAG TenantId from the namespace ID.

    Strips hyphens from the UUID v4 namespace_id and truncates to 25 chars,
    satisfying the TenantId constraint (1–25 lowercase alphanumeric + periods).
    All doc sources within a namespace share the same tenant, giving 2 OSS
    indexes per namespace (chunk_{tenant_id}, statement_{tenant_id}) rather
    than 2 per doc source.

    The ``doc_source_id`` parameter is accepted but ignored — kept for
    backwards-compatible call sites during migration.

    The stripped value MUST be hex-only. This closes an openCypher-injection
    class of bug at the sink (``NeptuneDatabaseLexicalStore._label``
    interpolates the tenant id into a backtick-quoted label); a backtick or
    other cypher metacharacter that survived hyphen-stripping would break
    out of the label and inject arbitrary cypher. Non-hex input is a strong
    signal the caller either fabricated the id or bypassed the API's
    UUID-shaped route validation — so raise rather than sanitize.

    Empty input is preserved as empty (some call sites use it to signal
    "no tenant scoping").

    Example:
        namespace_id = "550e8400-e29b-41d4-a716-446655440000"
        tenant_id    = "550e8400e29b41d4a71644665"

    Raises:
        ValueError: If ``namespace_id`` is non-empty and, after hyphen
            stripping, contains any character outside ``[0-9a-fA-F]``.
    """
    if not namespace_id:
        return ""
    stripped = namespace_id.replace("-", "")
    if not _TENANT_ID_HEX_RE.match(stripped):
        raise ValueError("namespace_id must be a hex UUID after hyphen stripping")
    return stripped[:25]


def graphrag_chunk_index_name(namespace_id: str) -> str:
    """Return the OpenSearch index name for document chunks (GraphRAG).

    Pattern: ``chunk_{tenant_id}`` where tenant_id is the truncated namespace.
    """
    return f"chunk_{to_graphrag_tenant_id(namespace_id)}"


# GraphRAG vector index prefixes that have EVER been created for a namespace.
#
# ``chunk`` + ``topic`` are the current set (``EMBEDDING_INDEXES`` in
# sources/documents/kg_build/graph_build.py). ``statement`` is legacy: the build
# path stopped embedding statements, but namespaces ingested before that change
# still have a ``statement_*`` index sitting in the collection.
#
# Teardown must cover the legacy name too. AOSS caps a collection at 1000
# indexes, so an index nobody writes any more still consumes the quota that
# eventually fails every embedding write with ``index_limit_breached``.
# Deleting an absent index is a no-op, so listing a name that was never created
# costs nothing.
GRAPHRAG_INDEX_PREFIXES = ("chunk", "topic", "statement")


def graphrag_index_names(namespace_id: str) -> list[str]:
    """Return every GraphRAG vector index name belonging to a namespace.

    These indexes are NAMESPACE-scoped, not source-scoped: all doc sources in a
    namespace share one tenant id (see :func:`to_graphrag_tenant_id`), so they
    become garbage only when the namespace itself goes away — which is why
    namespace teardown owns deleting them and source deletion does not.
    """
    tenant = to_graphrag_tenant_id(namespace_id)
    return [f"{prefix}_{tenant}" for prefix in GRAPHRAG_INDEX_PREFIXES]


def sql_ident(name: str) -> str:
    """Return ``name`` as a SQL-delimited (double-quoted) identifier.

    Preserves the original column/table name verbatim — spaces, parens,
    percent signs, hyphens, mixed case, and SQL reserved words are all legal
    inside a double-quoted identifier. Embedded double quotes are escaped by
    doubling them, per the SQL standard.

    Used for R2RML ``rr:tableName`` / ``rr:column`` values and schema.sql DDL
    so that the SQL Ontop generates references the exact identifier present in
    the source datasource. To embed the result in an R2RML ``rr:template``
    placeholder, wrap it in braces: ``f"...{{{sql_ident(col)}}}"``.
    """
    escaped = (name or "").replace('"', '""')
    return f'"{escaped}"'


def split_sql_ident_path_raw(literal: str) -> list[str]:
    """Split a SQL name on its unquoted dots, keeping each segment's quotes.

    The quote-preserving counterpart of :func:`split_sql_ident_path`, which
    unquotes as it splits. :func:`normalize_sql_ident_path` needs to know whether
    a segment arrived delimited, because an unquoted name and a quoted one are
    different identifiers to H2 (``orders`` folds to ``ORDERS``, ``"orders"`` does
    not), and the unquoted text alone cannot say which it was.

    Args:
        literal: A possibly-qualified, possibly-quoted SQL name.

    Returns:
        The segments, each still carrying whatever quotes it had.
    """
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    i = 0
    while i < len(literal):
        char = literal[i]
        if char == '"':
            if in_quotes and literal[i + 1 : i + 2] == '"':
                buf.append('""')
                i += 2
                continue
            in_quotes = not in_quotes
            buf.append(char)
        elif char == "." and not in_quotes:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(char)
        i += 1
    parts.append("".join(buf))
    return parts


def split_sql_ident_path(literal: str) -> list[str]:
    """Split a possibly-quoted, possibly-qualified SQL name into its bare segments.

    The inverse of :func:`sql_ident` applied to each dotted segment, so
    ``'"public"."customers"'`` yields ``["public", "customers"]`` and a
    round-trip through ``".".join(sql_ident(p) for p in ...)`` is identity.

    Splitting on ``.`` textually is NOT the inverse, and the difference is not
    cosmetic: a table legitimately named ``q1.results`` is emitted as the single
    identifier ``"q1.results"``, and a textual split turns it into the schema
    ``"q1`` and the table ``results"`` — unbalanced quotes that make the whole
    generated DDL a syntax error rather than one bad table. Only an unquoted dot
    separates segments here, and ``""`` inside a quoted segment is one literal
    quote character.
    """
    return [_unquote_sql_ident(raw) for raw in split_sql_ident_path_raw(literal)]


def _unquote_sql_ident(segment: str) -> str:
    """Strip the delimiters from one identifier segment.

    Delimiters are dropped and ``""`` becomes one literal quote. A segment that
    is not a well-formed delimited identifier is still reduced rather than
    rejected, because this is the lenient reader; :func:`normalize_sql_ident_path`
    is the one that decides whether a name may be emitted at all.
    """
    out: list[str] = []
    in_quotes = False
    i = 0
    while i < len(segment):
        char = segment[i]
        if char == '"':
            if in_quotes and segment[i + 1 : i + 2] == '"':
                out.append('"')
                i += 2
                continue
            in_quotes = not in_quotes
        else:
            out.append(char)
        i += 1
    return "".join(out)


_BARE_SQL_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
"""A segment that needs no delimiters: it parses as exactly one SQL identifier.

Matched with ``fullmatch``, deliberately, and with no anchors of its own. ``$``
also matches just before a final newline, so ``^…$`` with :meth:`re.match` would
accept ``orders\\n`` — a segment that is emitted byte-for-byte, splitting the
``CREATE SCHEMA IF NOT EXISTS orders\\n;`` it lands in across two lines and so
missing ``load-schema.sh``'s line-based admin pattern. ``fullmatch`` is what
makes this grammar the same one the shell applies.
"""


def normalize_sql_ident_path(literal: str) -> list[str] | None:
    """Return each segment of a SQL name as text safe to splice into DDL.

    ``None`` means the text is NOT a well-formed identifier path — a segment that
    is neither a delimited ``"…"`` identifier nor a plain bare identifier, an
    unbalanced quote, or an empty segment. The caller must then reject the value
    rather than emit it, because there is no way to splice it into SQL without
    either changing what the parser sees or letting it carry SQL of its own.

    Why this exists, rather than concatenating the name as given: ``rr:tableName``
    literals come from user-supplied R2RML, and what is emitted from them lands in
    the ``CREATE TABLE`` / ``CREATE SCHEMA`` text of the generated schema.sql that
    the VKG container feeds to H2's ``RunScript`` as a database admin. A literal
    like ``x; CREATE ALIAS … ; --.orders`` would otherwise close the statement and
    inject top-level ones — and H2 compiles Java in ``CREATE ALIAS``, so that is
    code execution in the container, not just rogue DDL.

    Segments are returned exactly as they must appear in SQL, so a round trip is
    byte-identical for every path that is already well formed: a delimited segment
    keeps its quotes and its case, and a bare one stays bare (quoting it would
    change the identifier, since an unquoted name folds to upper case in H2 while
    a quoted one does not).

    Args:
        literal: A possibly-qualified, possibly-quoted SQL name.

    Returns:
        The formatted segments, or ``None`` if ``literal`` is not a valid path.
    """
    segments: list[str] = []
    for raw in split_sql_ident_path_raw(literal):
        if raw.startswith('"'):
            # A delimited segment must be ONE complete "…" token: closed, non-empty,
            # and with every interior quote doubled. Anything else (``"x``, ``"y"x``,
            # ``"a""``) is text the SQL parser would read as more than an identifier.
            # A line break or NUL is refused for the same reason as ``orders\n``
            # (see _BARE_SQL_IDENT): load-schema.sh matches schema.sql line by line.
            inner = raw[1:-1]
            if (
                len(raw) < 3
                or not raw.endswith('"')
                or '"' in inner.replace('""', "")
                or any(c in inner for c in "\n\r\0")
            ):
                return None
            segments.append(raw)
        elif _BARE_SQL_IDENT.fullmatch(raw):
            segments.append(raw)
        else:
            return None
    return segments


def ontology_vector_index_name(prefix: str, namespace_id: str, default_namespace: str = "default") -> str:
    """Return the OpenSearch index name for ontology embeddings.

    Pattern: ``{prefix}-{namespace_id}`` — no char limit.
    When ``namespace_id`` equals ``default_namespace``, returns the bare prefix
    (backwards-compatible with single-tenant deployments).

    The prefix is typically the ``OSS_INDEX`` / ``OSS_ONTOLOGY_INDEX`` env var
    value (e.g. ``coa-dev-vectors``).
    """
    if namespace_id == default_namespace:
        return prefix
    return f"{prefix}-{namespace_id}"


# ---------------------------------------------------------------------------
# Namespace constants — keep in sync with models/src/main/smithy/namespace.smithy
# ---------------------------------------------------------------------------


class NamespaceStatus(StrEnum):
    """Lifecycle status of a namespace (Smithy NamespaceStatus enum)."""

    ACTIVE = "ACTIVE"
    ARCHIVED = "ARCHIVED"
    DELETING = "DELETING"
    DELETED = "DELETED"
    DELETE_FAILED = "DELETE_FAILED"


# ---------------------------------------------------------------------------
# Ontology artifact S3 paths — shared between Model (publish) and Serve (read)
# ---------------------------------------------------------------------------
# Base: s3://{ONTOLOGY_BUCKET}/ontologies/{namespace}/{version}/

ONTOLOGY_ARTIFACTS_PREFIX = "ontologies"
ONTOLOGY_ARTIFACT_EXAMPLES = "examples.json"
ONTOLOGY_ARTIFACT_MANIFEST = "manifest.json"
# R2RML mapping turtle (column↔property reverse map) published per namespace-live
# ontology version. Consumed by serve's runtime SHACL row→RDF reverse map.
#
# Must match the key the accept path writes (``proposals.py`` ->
# ``{latest}/mappings.r2rml``), which VKG also reads. With any other name the
# reverse map is empty and every runtime validation skips as "pruned".
ONTOLOGY_ARTIFACT_R2RML = "mappings.r2rml"
# Compiled SHACL shapes turtle (property-based constraints) published per
# namespace-live ontology version. NET-NEW for runtime SHACL validation; distinct from the
# ConstraintConfig JSON the proposal store keeps under its own "constraints" key,
# so it never clobbers that artifact. Consumed by serve's ShapeSource.
ONTOLOGY_ARTIFACT_SHACL = "constraints_shacl.ttl"
# Compiled SHACL-AF *rules* turtle (sh:rule — triple/SPARQL rules), distinct from
# the constraints artifact above. NET-NEW for the pluggable-validation
# follow-up; optional (the rules validation plugin no-ops when this artifact is
# absent). Consumed by serve's ShaclRule plugin.
ONTOLOGY_ARTIFACT_SHACL_RULES = "rules_shacl.ttl"


def ontology_artifact_s3_key(namespace: str, version: str, filename: str) -> str:
    """Build the S3 key for an ontology artifact.

    Example: ontology_artifact_s3_key("pc-insurance", "latest", "examples.json")
             → "ontologies/pc-insurance/latest/examples.json"

    Raises ValueError if any parameter contains path traversal characters.
    """
    validate_namespace_name(namespace)
    validate_id(version, "version")
    validate_id(filename.replace(".", ""), "filename")
    if ".." in filename or "/" in filename:
        raise ValueError("Invalid filename. Must not contain path traversal characters.")
    return f"{ONTOLOGY_ARTIFACTS_PREFIX}/{namespace}/{version}/{filename}"


# ---------------------------------------------------------------------------
# Pagination defaults — shared across all list handlers
# ---------------------------------------------------------------------------

DEFAULT_PAGE_SIZE: int = 25
MAX_PAGE_SIZE: int = 100
# common.smithy PaginationToken @length(max: 8192): the longest nextToken a
# list operation accepts.
PAGINATION_TOKEN_MAX_LENGTH: int = 8192
NAMESPACE_API_LAMBDA_ARN_ENV: str = "NAMESPACE_API_LAMBDA_ARN"


# ---------------------------------------------------------------------------
# Direct-through discovery: env-var names and Smithy resource paths
# ---------------------------------------------------------------------------
# ListMetrics and DescribeSchema are pure catalog reads with no tier
# orchestration, so both surfaces that expose them (data-layer's ``handler.py``
# and MCP's ``coa_mcp.tools.discovery``) invoke the backend Lambdas DIRECTLY
# and skip the Context Manager. The env var names and resource paths below are
# the contract between those callers and the CDK stacks that wire the ARNs in.
#
# If any of these strings diverge between call sites, a caller falls back to
# an empty ARN (silent 501) or hits a URL the ontology-api-proxy's alias table
# does not know. Keep this the single source of truth.

# Env var names that the data-layer and MCP-server Lambdas read at cold start
# to locate the ontology-api-proxy and metric-service Lambdas. Must match what
# ``data-layer-stack.ts`` and ``mcp-stack.ts`` set in the target Lambda's env.
ONTOLOGY_PROXY_LAMBDA_ARN_ENV: str = "ONTOLOGY_PROXY_LAMBDA_ARN"
METRIC_SERVICE_LAMBDA_ARN_ENV: str = "METRIC_SERVICE_LAMBDA_ARN"

# Smithy operation resource paths. Both surfaces must send the identical URI
# to the backend Lambda so it can route it (via ``api_proxy_handler``'s per-path
# alias table) to the underlying FastAPI route. These come from
# ``models/src/main/smithy/serve.smithy`` — the canonical wire contract.
LIST_METRICS_RESOURCE: str = "/namespaces/{namespaceId}/metrics"
DESCRIBE_SCHEMA_RESOURCE: str = "/namespaces/{namespaceId}/schema"
# metric-service.smithy: GetMetric / UpdateMetric, ValidateMetric and CompileMetrics (CreateMetric is
# LIST_METRICS_RESOURCE with POST).
METRIC_RESOURCE: str = "/namespaces/{namespaceId}/metrics/{name}"
VALIDATE_METRIC_RESOURCE: str = "/namespaces/{namespaceId}/metrics/validate"
COMPILE_METRICS_RESOURCE: str = "/namespaces/{namespaceId}/evaluate-metrics/compile"
EVALUATE_METRICS_RESOURCE: str = "/namespaces/{namespaceId}/evaluate-metrics"
EVALUATE_CATALOG_RESOURCE: str = "/namespaces/{namespaceId}/evaluate-metrics/catalog"
IMPORT_METRICS_RESOURCE: str = "/namespaces/{namespaceId}/import-metrics"
LIST_SEGMENTS_RESOURCE: str = "/namespaces/{namespaceId}/segments"
SEGMENT_RESOURCE: str = "/namespaces/{namespaceId}/segments/{segmentId}"


# ---------------------------------------------------------------------------
# SQL Dialect — keep in sync with models/src/main/smithy/metric-service.smithy
# ---------------------------------------------------------------------------


class SqlDialect(StrEnum):
    """Supported SQL dialects for metric expressions (Smithy SqlDialect enum)."""

    POSTGRESQL = "POSTGRESQL"
    TRINO = "TRINO"
    REDSHIFT = "REDSHIFT"
    SNOWFLAKE = "SNOWFLAKE"
    DATABRICKS = "DATABRICKS"
    MYSQL = "MYSQL"


# ---------------------------------------------------------------------------
# Governed Metrics — ontology integration constants
# ---------------------------------------------------------------------------

# The governed-metric vocabulary. Only metric-service writes it, into the governed-metrics graph; an ontology
# import strips it, so no imported class can become a governed metric.
GOVERNED_VOCAB_URI: str = f"urn:{URN_PREFIX}:vocab#"

# The ontology_id under which all governed metrics are stored in the
# per-namespace named graph (same graph scheme as ontology-engine classes).
# Reserved: no ontology may be imported under it.
GOVERNED_METRICS_ONTOLOGY_ID: str = f"{GOVERNED_VOCAB_URI}GovernedMetrics"


def governed_envelope_graph(namespace: str) -> str:
    """The named graph of a namespace's governed envelopes, their revisions and its catalog revision.

    Outside ``{graph base}/{namespace}/``, where every ontology lives, so no ontology read (a download, a graph search,
    a vertex read) ever reaches it. The projection Tier 1 reads stays in the governed-metrics ontology graph.
    """
    return f"urn:{URN_PREFIX}:{namespace}:governed"


def is_reserved_ontology_id(ontology_id: str | None) -> bool:
    """Whether ``ontology_id`` names the governed-metrics graph, also when percent-encoded up to 3 times.

    A route that took it would read, replace or drop every governed metric and segment of the namespace.
    """
    candidate = ontology_id or ""
    for _ in range(3):
        if candidate == GOVERNED_METRICS_ONTOLOGY_ID:
            return True
        decoded = unquote(candidate)
        if decoded == candidate:
            return False
        candidate = decoded
    return candidate == GOVERNED_METRICS_ONTOLOGY_ID


# ---------------------------------------------------------------------------
# Namespace resource-tag binding
# ---------------------------------------------------------------------------
#
# An AWS resource the platform reads on a namespace's behalf but does NOT own —
# today a JDBC source's credential secret — is bound to the namespaces entitled
# to it by a resource tag:
#
#     <prefix>:namespace = "<namespaceId> [<namespaceId> ...]"
#
# The KEY carries the deployment's resource prefix so two deployments co-located
# in one AWS account bind independently: a secret onboarded to `scl` is not
# readable by a `coa` deployment's roles, whose IAM conditions name their own
# key. (Same reasoning as `eventSourcePrefix` in infra/lib/context.ts — the
# resource being tagged is account-global and therefore shared.)
#
# The VALUE is a whitespace-separated list so one secret can serve several
# namespaces (a shared read-only reporting credential, say) without a per-
# namespace copy. It is validated strictly — every entry must be a namespace
# UUID, in canonical single-space form — because it is written by whoever owns
# the secret, and both the registration check and the IAM `StringLike`
# conditions derived from it depend on entries being whole, unambiguous tokens.
#
# Secrets Manager caps a tag value at 256 characters, so a single secret binds
# at most 6 namespaces (37 chars each). That ceiling is AWS-enforced on write;
# nothing here needs to police it.

NAMESPACE_TAG_SEPARATOR: str = " "
"""Canonical separator between namespace IDs in a ``<prefix>:namespace`` tag value."""


def namespace_tag_key(prefix: str | None = None) -> str:
    """Resource-tag key binding a resource to one or more namespaces.

    ``prefix`` defaults to the deployment's bare resource prefix from
    ``RESOURCE_TAG_PREFIX`` (CDK injects ``resolveContext().prefix``), then from
    ``SSM_PREFIX`` with its leading ``/`` removed, falling back to :data:`BRAND`
    (``"coa"``). ``SSM_PREFIX`` is always ``/<prefix>`` (``resolveContext`` and
    the Terraform ``local.ssm_prefix``); it is read for runtimes that already
    carry it, such as serve, whose AgentCore runtime is at its environment
    variable limit.

    Deliberately NOT derived from ``RESOURCE_PREFIX``: that variable means
    different things in different runtimes — CDK injects ``{prefix}-{env}-``
    (``scl-dev-``) into compute, while the integ runner sets the bare prefix
    (``scl``) for SSM paths. A tag key must be one exact string shared by the
    registration check, the IAM conditions, and whoever tags the secret, so it
    gets its own unambiguous variable rather than a guess at which form arrived.
    """
    if prefix is None:
        prefix = os.environ.get("RESOURCE_TAG_PREFIX", "") or os.environ.get("SSM_PREFIX", "").strip().lstrip("/")
    resolved = prefix or BRAND
    return f"{resolved.strip().rstrip('-')}:namespace"


def parse_namespace_tag(value: str) -> list[str]:
    """Parse a ``<prefix>:namespace`` tag value into the namespace IDs it binds.

    Accepts one or more namespace UUIDs separated by single spaces. Returns them
    in the order written; membership, not order, is what callers check.

    Raises ``ValueError`` when the value is empty, holds an entry that is not a
    namespace UUID, or is not in canonical form (leading/trailing whitespace,
    repeated or non-space separators). Canonical form is required, not merely
    preferred: the IAM conditions that enforce this same binding at the platform
    layer match entries by literal space boundary (see
    :func:`namespace_tag_condition_patterns`), so a value this function accepted
    but IAM could not match would pass registration and then fail every read.
    """
    ids = (value or "").split()
    if not ids:
        raise ValueError("Namespace tag value is empty. Expected one or more namespace UUIDs separated by a space.")
    for entry in ids:
        validate_namespace_id(entry, "namespace tag entry")
    canonical = NAMESPACE_TAG_SEPARATOR.join(ids)
    if value != canonical:
        raise ValueError(
            f"Namespace tag value is not in canonical form. Expected {canonical!r} "
            "(namespace UUIDs separated by exactly one space, no leading or trailing whitespace)."
        )
    return ids


def namespace_tag_condition_patterns(namespace_id: str) -> list[str]:
    """IAM ``StringLike`` patterns matching *namespace_id* as a whole tag entry.

    A tag value may list several namespaces, so ``StringEquals`` on the id alone
    would never match a shared secret. IAM has no word-boundary operator, so the
    four possible positions are enumerated: only entry, first, last, or middle.
    Anchoring each on a literal space keeps this an entry match rather than a
    substring one — ``<other><id>`` matches none of these patterns.
    """
    return [
        namespace_id,
        f"{namespace_id}{NAMESPACE_TAG_SEPARATOR}*",
        f"*{NAMESPACE_TAG_SEPARATOR}{namespace_id}",
        f"*{NAMESPACE_TAG_SEPARATOR}{namespace_id}{NAMESPACE_TAG_SEPARATOR}*",
    ]


# ---------------------------------------------------------------------------
# Cross-account datasource onboarding
# ---------------------------------------------------------------------------


def require_resource_prefix() -> str:
    """This deployment's ``{prefix}-{env}-`` resource prefix, refusing to default.

    Every value derived from it is part of a contract a customer or another deployment
    can observe: the ExternalId they paste into a trust policy, the reserved role-name
    prefix their role has to sit inside, and the Athena catalog name a query resolves. A
    default would let a component whose environment lacks the variable register a source
    against a different deployment's names, and the mismatch surfaces at the first query,
    after the customer has already written the wrong ExternalId into their policy. The
    Java connector refuses to construct without it; this is the same refusal.

    Raises:
        RuntimeError: ``RESOURCE_PREFIX`` is unset or empty.
    """
    prefix = os.environ.get("RESOURCE_PREFIX", "").strip()
    if not prefix:
        raise RuntimeError(
            "RESOURCE_PREFIX is not set. It is the deployment's '{prefix}-{env}-' resource prefix, and "
            "the sts:ExternalId, the reserved datasource role-name prefix and the Athena catalog name "
            "are all derived from it — so a default would publish another deployment's values to a "
            "customer. CDK sets it on every Lambda that needs it; a component missing it is misdeployed."
        )
    return prefix


def datasource_external_id(namespace_id: str) -> str:
    """ExternalId the platform presents when assuming a customer's datasource role.

    Derived from the namespace, never from the API request: the cross-account role
    ARN is caller-supplied, so this is what binds an assume to the namespace
    entitled to it. A caller with ``manageSource`` on one namespace therefore
    cannot point a source at a role onboarded for another (confused deputy).

    Single source of truth on purpose. The sources connector sends this value and
    the control plane shows it to the customer for their trust policy — if the two
    derivations drifted, every cross-account onboarding would fail ``AccessDenied``
    with nothing to point at.

    Raises:
        RuntimeError: ``RESOURCE_PREFIX`` is unset. A returned default here becomes an
            ExternalId a customer writes into a trust policy, so there is no safe one.
    """
    return f"{require_resource_prefix()}{namespace_id}"


# ---------------------------------------------------------------------------
# Document source bucket authorization
# ---------------------------------------------------------------------------


def bucket_namespace_tag_key() -> str:
    """Tag key a bucket owner sets to authorize namespaces to read that bucket.

    Only a principal holding ``s3:TagResource`` on the bucket can set this, so the
    tag is evidence that the bucket's owner authorized the read. That is the whole
    control: an S3 document source names a bucket, and creating a source in a
    namespace says nothing about whether the caller may read what it points at.

    Same key as :func:`namespace_tag_key`, which this delegates to — one tag
    contract, one implementation, one ``RESOURCE_TAG_PREFIX``. It exists as a named
    alias because the two uses read differently at the call site: that one binds a
    credential secret to the namespaces entitled to it, this one records that a
    bucket's owner authorized namespaces to read it.
    """
    return namespace_tag_key()


def bucket_grants_namespace(tags: dict[str, str], namespace_id: str) -> bool:
    """Whether *tags* authorize *namespace_id* to read the bucket.

    The value is a whitespace-separated list of namespace ids, so one bucket can
    serve several namespaces: ``coa:namespace = "<ns-a> <ns-b>"``. ``str.split()``
    absorbs repeated, leading and trailing whitespace, so a hand-edited tag with
    untidy spacing still resolves.

    Fails closed on anything unexpected — a missing tag, an empty value, or a
    namespace absent from the list all return ``False``. Matching is exact against
    whole entries, never a substring, so one namespace id cannot authorize another
    by sharing a prefix.
    """
    if not namespace_id:
        return False
    return namespace_id in tags.get(bucket_namespace_tag_key(), "").split()
