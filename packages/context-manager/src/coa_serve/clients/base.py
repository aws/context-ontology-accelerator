# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Abstract protocols for upstream clients for serve component.

The resolution pipeline depends ONLY on these protocols. Concrete
implementations (Neptune, OpenSearch, Bedrock, asyncpg) live in separate
modules and are wired via the factory.

Error contract:
- Protocol methods (query, search, converse, execute) RAISE on failure.
  Callers handle exceptions and record them in processing traces.
- health_check() is exception-safe — always returns a status dict.
"""

from __future__ import annotations

import functools
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

import structlog
from coa_common.constants import StructuredBackend
from coa_common.ontology_class_text import read_class_text_head

logger = structlog.get_logger(__name__)


def instrumented(client_name: str):
    """Decorator that logs latency and errors for async client methods."""

    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            start = time.perf_counter()
            try:
                result = await fn(*args, **kwargs)
                logger.info(
                    "client_call",
                    client=client_name,
                    method=fn.__name__,
                    status="ok",
                    duration_ms=int((time.perf_counter() - start) * 1000),
                )
                return result
            except Exception as e:
                logger.error(
                    "client_call",
                    client=client_name,
                    method=fn.__name__,
                    status="error",
                    error=type(e).__name__,
                    duration_ms=int((time.perf_counter() - start) * 1000),
                )
                raise

        return wrapper

    return decorator


@runtime_checkable
class GraphClient(Protocol):
    """Read-only graph query interface for SPARQL operations.

    Used by:
    - T-Box context assembly: retrieves ontology classes, properties, and constraints
    - Graph traversal: navigates entity relationships for context enrichment
    - URI existence validation: verifies resource identifiers before downstream queries
    """

    async def query(self, sparql: str) -> list[dict[str, Any]]:
        """Execute a SPARQL SELECT query. Returns list of binding dicts."""
        ...

    async def ask(self, sparql: str) -> bool:
        """Execute a SPARQL ASK query. Returns boolean."""
        ...

    async def health_check(self) -> dict[str, Any]:
        """Probe graph backend reachability; returns a status dict, never raises."""
        ...


# ── Vector Client (OpenSearch Serverless, Neptune Analytics) ─────────────

# The ``type`` values of ontology hits in the namespace's concept index (classes,
# properties and the ontology itself), shared by Tier 2 and the router.
ONTOLOGY_HIT_TYPES = frozenset({"ontology_class", "ontology_property", "ontology"})


@dataclass
class VectorHit:
    """One nearest-neighbour search result from vector similarity search.

    Attributes:
        id: Unique identifier of the matched document chunk.
        text: The content of the matched chunk.
        score: Cosine similarity score (0.0–1.0, higher is more similar).
        metadata: Additional key-value pairs (e.g., source URI, namespace).
    """

    id: str
    text: str
    score: float
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def data_source_id(self) -> str:
        """Provenance of this hit's entity, or "" if absent.

        Single source of truth for reading data_source_id off hit metadata. For an
        ontology class this is stamped only when the class is R2RML-mapped to a
        relational source, so a non-empty value == "structured/Tier-2-capable".
        """
        return self.metadata.get("data_source_id", "")

    @property
    def ontology_type(self) -> str:
        """The hit's kind in one spelling (``ontology_class``, ``ontology_property``, ``ontology``), or "".

        Ontology ingest writes ``entity_type`` ``class`` or ``property``; every reader
        of the concept index takes the kind from here.
        """
        kind = str(self.metadata.get("entity_type") or self.metadata.get("type") or "")
        if kind in ("class", "property"):
            kind = f"ontology_{kind}"
        return kind if kind in ONTOLOGY_HIT_TYPES else ""

    @property
    def ontology_label(self) -> str:
        """A short name for an ontology hit: the index's label, else the class's business name or table, else "".

        Ingest writes no label field; a class's business name and table are read from
        its stored text with the reader ingest writes it with.
        """
        label = str(self.metadata.get("label") or "")
        if label:
            return label
        head = read_class_text_head(self.text)
        return head.business_name or head.table


@runtime_checkable
class VectorClient(Protocol):
    """Vector search interface for document chunk retrieval.

    Used by:
    - k-NN retrieval: finds semantically similar document chunks for context augmentation
    - Hybrid search: combines BM25 keyword matching with vector similarity for improved recall
    """

    async def search(
        self,
        query_vector: list[float],
        *,
        namespace: str = "",
        top_k: int = 5,
        index: str | None = None,
        entity_type: str | None = None,
        require_mapped: bool = False,
        ontology_ids: list[str] | None = None,
        query_backend: StructuredBackend | None = None,
        source_filter: dict | None = None,
    ) -> list[VectorHit]:
        """k-NN search scoped by index, optionally filtered.

        ``entity_type``, ``require_mapped``, ``ontology_ids`` and ``query_backend``
        filter ontology entries; ``source_filter`` is a ready filter clause on
        chunk source metadata (the committed-run predicate).
        """
        ...

    async def health_check(self) -> dict[str, Any]:
        """Probe vector backend reachability; returns a status dict, never raises."""
        ...


class GuardrailOutcome(StrEnum):
    """What a Bedrock guardrail actually did to a Converse call.

    ``stopReason=guardrail_intervened`` alone cannot distinguish these: Bedrock uses
    it for masking and for blocking alike. Classifying them apart is what keeps a
    merely-anonymized answer from being discarded as blocked content.
    """

    NONE = "none"
    """No intervention — the stop reason was not a guardrail one."""

    ANONYMIZED = "anonymized"
    """Masked only (e.g. PII ``NAME`` → ``{NAME}``). The text remains usable."""

    BLOCKED = "blocked"
    """An explicit ``BLOCKED`` action. Bedrock has already substituted its own
    blocked-message text, so ``ConverseResult.text`` is never model content here."""

    UNKNOWN = "unknown"
    """Intervened, but no trace was available to classify it. Treated as blocked
    (fail closed) AND reported separately, because an unconfirmed suppression is not
    a confirmed policy block."""


STOP_REASON_MAX_TOKENS = "max_tokens"
"""Converse ``stopReason`` for a generation cut short by the output-token cap."""


@dataclass(frozen=True)
class ConverseResult:
    """Result of a Bedrock Converse call.

    ``outcome`` is authoritative; ``guardrail_blocked`` is retained as the
    compatibility surface for existing callers and is kept consistent with it. Passing
    either one alone is supported: whichever is omitted is derived in
    ``__post_init__``.

    ``stop_reason`` is the raw Converse ``stopReason``. It is carried because
    ``max_tokens`` truncation is otherwise INVISIBLE: Bedrock returns the partial
    text with HTTP 200, and a caller that only reads ``.text`` cannot tell a
    finished answer from one cut mid-sentence. For NL→SQL that is a query cut
    mid-statement which still parses as SQL, so it fails at execution rather than
    at generation, where the cause would be obvious.
    """

    text: str
    guardrail_blocked: bool = False
    outcome: GuardrailOutcome | None = None
    stop_reason: str = ""

    def __post_init__(self) -> None:
        """Reconcile ``outcome`` and ``guardrail_blocked`` so they can never disagree."""
        if self.outcome is None:
            derived = GuardrailOutcome.BLOCKED if self.guardrail_blocked else GuardrailOutcome.NONE
            object.__setattr__(self, "outcome", derived)
        else:
            object.__setattr__(
                self,
                "guardrail_blocked",
                self.outcome in (GuardrailOutcome.BLOCKED, GuardrailOutcome.UNKNOWN),
            )

    @property
    def truncated(self) -> bool:
        """True when the model stopped because it hit the output-token cap."""
        return self.stop_reason == STOP_REASON_MAX_TOKENS


class GuardrailBlockedError(Exception):
    """Raised when Bedrock guardrail blocks content (not anonymize — actual block)."""


class ContentFilteredError(ValueError):
    """The MODEL filtered its own output (``stopReason=content_filtered``).

    Deliberately NOT a :class:`GuardrailBlockedError`: this is native model-side
    filtering, not a Bedrock Guardrail policy action, and conflating them would make
    the two indistinguishable in traces and on dashboards. Subclasses ``ValueError``
    for backward-compatible ``except`` clauses.
    """

    def __init__(self, message: str, *, stop_reason: str = "content_filtered") -> None:
        """Carry the originating ``stopReason`` alongside the message."""
        super().__init__(message)
        self.stop_reason = stop_reason


@runtime_checkable
class LLMClient(Protocol):
    """LLM inference interface for Converse API and embeddings.

    Used by:
    - NL-to-SPARQL translation: converts natural language queries into SPARQL via LLM
    - Context synthesis: generates natural language summaries from retrieved data
    - Query embedding: vectorizes user queries for downstream k-NN search
    """

    async def converse(
        self,
        prompt: str,
        *,
        system: str | None = None,
        guardrail_id: str | None = None,
        max_tokens: int = 4096,
        temperature: float | None = None,
        top_p: float | None = None,
        guard_content: str | None = None,
        model_id: str | None = None,
        effort: str | None = None,
        thinking: bool | None = None,
        cache_system: bool = False,
        cache_prompt: bool = False,
    ) -> ConverseResult:
        """Call Bedrock Converse API. Returns ConverseResult with text and guardrail status.

        ``top_p`` is an optional nucleus-sampling cutoff. A caller that needs the same answer for the same input
        (the Tier 1 matcher) sends ``top_p=0`` with ``temperature=0``: where the model rejects ``temperature`` it is
        dropped and ``top_p`` is the sampling constraint that is left. A model that rejects ``top_p`` runs without it.

        ``guard_content`` is the user-supplied text to tag for guardrail
        evaluation (prompt-injection scoping); when set, only that segment is
        guard-evaluated, leaving retrieved context/instructions untouched.

        ``model_id`` overrides the default LLM model for this call. When None,
        the client's configured default is used.

        ``effort`` is the model's effort level (how much it reasons before
        answering); None sends none, so the model's default applies.

        ``thinking=False`` asks the model not to think before answering, for short
        structured replies where the hidden reasoning is most of the call's time;
        None leaves the model's default.
        """
        ...

    def converse_stream(
        self,
        prompt: str,
        *,
        system: str | None = None,
        guardrail_id: str | None = None,
        max_tokens: int = 4096,
        guard_content: str | None = None,
        model_id: str | None = None,
    ) -> AsyncIterator[str]:
        """Stream text fragments from Bedrock ConverseStream.

        Raises GuardrailBlockedError if the guardrail intervenes mid-stream with a
        BLOCK action.

        ``model_id`` overrides the default LLM model for this call.
        """
        ...

    async def embed(self, text: str) -> list[float]:
        """Generate embedding vector for text."""
        ...

    async def health_check(self) -> dict[str, Any]:
        """Probe LLM backend reachability; returns a status dict, never raises."""
        ...


@dataclass
class QueryResult:
    """Result of a SQL query execution."""

    rows: list[dict[str, Any]]
    columns: list[str]
    row_count: int
    truncated: bool
    duration_ms: int = 0
    # Which execution engine produced this result: "athena" | "redshift" | "jdbc".
    # Surfaced in the serve trace (t1.execute / t2.sql.execute) so the routing is
    # observable end-to-end. Empty when the executor doesn't tag itself.
    engine: str = ""
    # The statement the engine ran, after the executor's own row cap and rewrites: the SQL a
    # caller shows as the one that ran. Empty when the executor doesn't report it.
    sql: str = ""
    # Engine type per column ("bigint", "varchar", …) for executors whose rows are all
    # strings (Athena) — lets a caller recover the value's real type. Empty = rows are
    # already natively typed, or the executor doesn't report types.
    column_types: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class QueryExecutor(Protocol):
    """SQL execution interface against source databases.

    Used by:
    - Tier 1 metric execution: runs pre-defined SQL for KPI/metric retrieval
    - Tier 2 VKG-translated queries: executes SQL generated from virtual knowledge graph resolution

    Implementations route queries based on source type:
    - Single-source → direct JDBC (asyncpg)
    - Cross-source → Athena federation
    """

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
        """Execute authorized SQL against the target data source."""
        ...

    async def health_check(self) -> dict[str, Any]:
        """Probe query executor reachability; returns a status dict, never raises."""
        ...


# How an engine refuses a query that reads a column its table does not have. Athena (Trino)
# names its error code first: "COLUMN_NOT_FOUND: line 1:40: Column 'v1.home_state' cannot be
# resolved", to which Athena adds "or requester is not authorized to access requested resources".
# PostgreSQL says 'column "home_state" does not exist', or 'column v1.home_state does not exist'
# for a qualified name, and Redshift 'column "home_state" does not exist in v1'. A pattern is read
# only where the engine's message starts: at the start of the exception's text, after an
# executor's "Athena query FAILED: " or "Redshift statement FAILED: ", and after the engine's
# "ERROR: ". The same words elsewhere (behind another error code, inside a name an error quotes,
# or in the SQL that SQLAlchemy's message repeats) do not match.
_ENGINE_MESSAGE_START = r"(?:[A-Za-z]+ [a-z]+ FAILED:\s+)?(?:ERROR:\s+)?"
_TRINO_COLUMN_NOT_FOUND = re.compile(
    _ENGINE_MESSAGE_START + r"COLUMN_NOT_FOUND:\s+(?:line \d+:\d+:\s+)?Column '(?P<ref>.+?)' cannot be resolved"
)
_POSTGRES_UNDEFINED_COLUMN = re.compile(
    _ENGINE_MESSAGE_START
    + r'column (?:"(?P<column>[^"]+)" does not exist(?: in (?P<relation>[\w$]+|"[^"]+"))?|(?P<ref>\S+) does not exist)'
)
# The exception and those it was raised from that are read: on the direct route, the driver's
# error sits under SQLAlchemy's DBAPI adapter's and SQLAlchemy's own.
_UNKNOWN_COLUMN_CAUSES = 4


def _split_column_ref(ref: str) -> tuple[str, str]:
    """``("v1", "home_state")`` for ``v1.home_state``, ``("", "home_state")`` for a bare name."""
    qualifier, dot, column = ref.partition(".")
    return (qualifier, column) if dot and column else ("", ref)


def unknown_column(error: BaseException) -> tuple[str, str] | None:
    """``(qualifier, column)`` when ``error`` is an engine refusing a column its table does not have, else ``None``.

    ``qualifier`` is the alias or table the engine wrote before the column, "" when it wrote none.
    Read from Athena (Trino), PostgreSQL and Redshift errors, on the exception and on the ones
    it was raised from (see the patterns above).
    """
    current: BaseException | None = error
    for _ in range(_UNKNOWN_COLUMN_CAUSES):
        if current is None:
            break
        text = str(current)
        if trino := _TRINO_COLUMN_NOT_FOUND.match(text):
            return _split_column_ref(trino["ref"])
        if postgres := _POSTGRES_UNDEFINED_COLUMN.match(text):
            if postgres["column"]:
                return (postgres["relation"] or "").strip('"'), postgres["column"]
            return _split_column_ref(postgres["ref"])
        current = current.__cause__
    return None


@dataclass
class ClientSet:
    """All upstream clients needed by the resolution pipeline.

    Passed as a unit to the Orchestrator — modules destructure what they need.
    Call close() during application shutdown to release connections.
    """

    graph: GraphClient
    vector: VectorClient
    llm: LLMClient
    query_executor: QueryExecutor

    async def close(self) -> None:
        """Release resources held by clients that support cleanup."""
        for client in (self.graph, self.vector, self.llm, self.query_executor):
            close_fn = getattr(client, "close", None)
            if close_fn and callable(close_fn):
                try:
                    await close_fn()
                except Exception:
                    logger.warning("client_close_error", client=type(client).__name__, exc_info=True)
