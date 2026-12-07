# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Search_Documents_Tool: breadth-first, dedup-by-document retrieval for exhaustive questions.

An exhaustive-aggregation question ("which X have had Y", "list every Z", "how
many documents mention W") needs a passage from EVERY document that satisfies the
condition, not the top few. The ordinary chunk retrievers (``vector_search``, the
``strategy:*`` tools, and the session's one guaranteed final semantic search)
return a single page of the most-similar chunks, which clusters on the few
highest-ranked documents: a 24-document answer is scored off the ~3 documents the
top page happened to cover. This tool instead pages the k-NN search, keeps the
best passage from each DISTINCT source document, and keeps going until a page adds
no new document — so the reasoning loop and the final synthesis see one passage
from many more candidate documents and can enumerate every matching item.

Two bounded modes, both scoped to the request namespace's chunk index (the same
tenant-scoped index ``vector_search`` reads, so no new data reaches the agent and
every returned passage flows through the same synthesis-time guardrail screening
as any other chunk):

* **breadth** (default): page the k-NN deduped by document up to ``max_documents``.
* **scoped** (``candidate_keys``): read EXACTLY the named documents — e.g. the
  event ids a structured (SQL) step returned — straight from the index by id (a
  server-side key filter), ranked by the text condition. Every candidate is
  reachable regardless of global similarity, so the condition is checked against
  the FULL candidate set, not just the candidates that happen to rank in the
  global top-k. Falls back to the breadth sweep (below), filtered to the
  candidates, when the retriever cannot fetch by id.

Bounded four ways so it cannot run away: ``max_documents`` (candidate cap), a
per-page size and a max page count, a hard top-k ceiling, and the controller's
per-tool timeout. Per-Tool failure tolerance (Req 9.1-9.2): ``invoke`` never
raises — a missing query/embedding or a backend error yields a (possibly empty)
:class:`ToolResult` whose ``detail`` records the reason.

Import discipline (Requirement 12.3): module load imports only the dependency-free
``.base`` contract and the sibling ``tier3.vector_retriever`` dataclasses, none of
which import ``graphrag_toolkit``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import structlog

from ...vector_retriever import ChunkResult, VectorRetriever
from .base import ToolResult

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .registry import ToolRegistry

logger = structlog.get_logger(__name__)

TOOL_NAME = "search_documents"

# Bounds on one call, all chosen so a breadth sweep stays cheap and its output
# small: at most DEFAULT_MAX_DOCUMENTS (a caller may ask up to _MAX_MAX_DOCUMENTS)
# distinct documents, gathered over at most _MAX_PAGES k-NN pages of _PAGE_SIZE
# chunks each, never requesting more than _MAX_TOP_K chunks from the index. One
# representative (best-ranked) passage is returned per document.
DEFAULT_MAX_DOCUMENTS = 40
_MAX_MAX_DOCUMENTS = 100
_PAGE_SIZE = 50
_MAX_PAGES = 4
_MAX_TOP_K = 250

# Scoped (candidate_keys) direct fetch bounds. The candidate set a structured step
# returns is read by document id straight from the index — not found by global
# similarity — so these bound the fan-out: at most _MAX_CANDIDATE_KEYS ids per
# call, and at most _KEYS_SEARCH_SIZE chunks fetched across them (then deduped to
# one per document and capped by max_documents). A deadline is already imposed by
# the controller's per-tool timeout, as for the paged path.
_MAX_CANDIDATE_KEYS = 100
_KEYS_SEARCH_SIZE = 250

_DESCRIPTION = (
    "Breadth-first document search for EXHAUSTIVE questions — 'which X have had Y', "
    "'list every/all ...', 'how many ... mention ...'. Unlike a plain chunk search "
    "(which returns the top few passages, clustered on a handful of documents), this "
    "pages the search and returns ONE passage from EACH distinct matching document, "
    "across MANY documents, so you can enumerate every matching item. Use it when the "
    "answer is a SET aggregated across many documents. Supply 'query' (the condition "
    "to search for). Optionally supply 'candidate_keys' (document keys/ids a prior "
    "structured step returned) to restrict the search to exactly those documents. Base "
    "the answer on EVERY document returned and list every matching item."
)

_INPUT_SCHEMA: dict = {
    "query": "str (the condition/topic to search every document for)",
    "max_documents": f"int (distinct documents to return; default {DEFAULT_MAX_DOCUMENTS}, max {_MAX_MAX_DOCUMENTS})",
    "candidate_keys": "list[str] (optional: restrict to these document keys/ids/file names, e.g. SQL-returned ids)",
}
_OUTPUT_SCHEMA: dict = {"chunks": "list (one best passage per matching document)", "items": "list"}


@runtime_checkable
class EmbedClient(Protocol):
    """Minimal embed-client contract: an async ``embed(text) -> list[float]``."""

    async def embed(self, text: str) -> list[float]:
        """Return the embedding vector for ``text``."""
        ...


def _doc_identity(chunk: ChunkResult) -> str:
    """Stable per-document dedup key: the toolkit source id, else the document name."""
    return (chunk.source_doc or "").strip() or (chunk.source_doc_name or "").strip()


def _chunk_item(chunk: ChunkResult) -> dict:
    """The planner-facing ``chunk`` item for one returned passage."""
    return {
        "type": "chunk",
        "chunk_id": chunk.chunk_id,
        "text": chunk.text,
        "source_doc": chunk.source_doc,
        "source_doc_name": chunk.source_doc_name,
        "relevance_score": chunk.relevance_score,
        "label": chunk.label,
        "uri": chunk.uri,
    }


def _candidate_tokens(keys: Any) -> set[str]:
    """Normalize candidate document references to lowercase match tokens.

    Accepts ids, keys or file names (``20001206X01950``, ``ntsb__123.md``,
    ``path/123.md``); yields the bare stem plus the full reference so a chunk's
    ``source_doc`` / ``source_doc_name`` can match either form.
    """
    tokens: set[str] = set()
    if isinstance(keys, str):
        keys = [keys]
    for key in keys or []:
        if not isinstance(key, str) or not key.strip():
            continue
        ref = key.strip().lower()
        tokens.add(ref)
        base = ref.rsplit("/", 1)[-1]
        if base.endswith(".md"):
            base = base[:-3]
        if base.startswith("ntsb__"):
            base = base[len("ntsb__") :]
        if base:
            tokens.add(base)
    return tokens


def _matches_candidate(chunk: ChunkResult, tokens: set[str]) -> bool:
    """Whether ``chunk``'s document matches one of the normalized candidate tokens."""
    for value in (chunk.source_doc, chunk.source_doc_name, chunk.label):
        ref = (value or "").strip().lower()
        if not ref:
            continue
        base = ref.rsplit("/", 1)[-1]
        if base.endswith(".md"):
            base = base[:-3]
        if base.startswith("ntsb__"):
            base = base[len("ntsb__") :]
        if ref in tokens or base in tokens:
            return True
    return False


class SearchDocumentsTool:
    """Breadth-first, dedup-by-document chunk search over the namespace index.

    Reuses the shared :class:`VectorRetriever` (the same index ``vector_search``
    reads, namespace-scoped) and the embed client, so it adds no new data source
    and every returned passage is screened at synthesis exactly like any other
    chunk. ``invoke`` pages the k-NN deduped by document and returns the single
    best-ranked passage per distinct document.
    """

    def __init__(self, vector_retriever: VectorRetriever, embed_client: EmbedClient) -> None:
        """Build the tool over a shared ``VectorRetriever`` and embed client."""
        self.name = TOOL_NAME
        self.description = _DESCRIPTION
        self.input_schema = dict(_INPUT_SCHEMA)
        self.output_schema = dict(_OUTPUT_SCHEMA)
        self._vector = vector_retriever
        self._embed = embed_client

    async def invoke(
        self,
        *,
        namespace: str,
        query: str = "",
        embedding: list[float] | None = None,
        max_documents: int = DEFAULT_MAX_DOCUMENTS,
        candidate_keys: list[str] | None = None,
        **_: Any,
    ) -> ToolResult:
        """Return one best passage per distinct matching document (see class doc).

        Pages the namespace k-NN deduped by document until a page adds no new
        document, ``max_documents`` is reached, or the page/top-k bounds are hit.
        With ``candidate_keys`` the returned documents are restricted to those
        references. Never raises for an expected failure (Req 9.1-9.2).
        """
        cap = max_documents if isinstance(max_documents, int) and not isinstance(max_documents, bool) else 0
        cap = max(1, min(_MAX_MAX_DOCUMENTS, cap or DEFAULT_MAX_DOCUMENTS))
        tokens = _candidate_tokens(candidate_keys)
        n_candidates = len([k for k in (candidate_keys or []) if isinstance(k, str) and k.strip()])

        # Scoped mode: when a structured step named the candidate documents, read
        # exactly those from the index by id (server-side key filter), so EVERY
        # candidate is reachable — not only those the global k-NN top-k happens to
        # surface. When the key fetch finds only some candidates (an id that is not a
        # whole token of the document key, say), the paged path below still looks for
        # the rest with its lenient candidate match, keeping what the fetch found.
        best: dict[str, ChunkResult] = {}
        if tokens:
            scoped = await self._scoped_fetch(namespace, query, candidate_keys, cap) or []
            best = {_doc_identity(c): c for c in scoped}
            if best and len(best) >= min(cap, n_candidates):
                chunks = tuple(best.values())
                items = tuple(_chunk_item(c) for c in chunks)
                detail = (
                    f"{self.name}: {len(chunks)} candidate document(s) read directly by id "
                    f"(of {n_candidates} reference(s))"
                )
                return ToolResult(chunks=chunks, items=items, detail=detail)
        by_id = len(best)

        try:
            search_embedding = embedding if embedding else (await self._embed.embed(query) if query.strip() else None)
        except Exception as exc:  # noqa: BLE001 - a Tool must never raise (Req 9.1)
            logger.warning("search_documents_embed_error", tool=self.name, error_type=type(exc).__name__)
            return self._found_by_id(best, n_candidates, f"embed error: {type(exc).__name__}", degraded="error")
        if not search_embedding:
            return self._found_by_id(best, n_candidates, "no query or embedding supplied")

        pages = 0
        degraded = ""
        for page in range(_MAX_PAGES):
            size = min(_MAX_TOP_K, _PAGE_SIZE * (page + 1))
            try:
                results = await self._vector.search(search_embedding, namespace, top_k=size, max_top_k=_MAX_TOP_K)
            except Exception as exc:  # noqa: BLE001 - a Tool must never raise (Req 9.1)
                logger.warning("search_documents_search_error", tool=self.name, error_type=type(exc).__name__)
                degraded = "error"
                break
            pages += 1
            before = len(best)
            for chunk in results:
                ident = _doc_identity(chunk)
                if not ident or ident in best:
                    continue
                if tokens and not _matches_candidate(chunk, tokens):
                    continue
                best[ident] = chunk
                if len(best) >= cap:
                    break
            if len(best) >= cap or len(best) == before:
                # Cap reached, or this larger page surfaced no new document: stop.
                break

        chunks = tuple(best.values())
        items = tuple(_chunk_item(c) for c in chunks)
        scope = f"; restricted to {n_candidates} candidate reference(s)" if tokens else ""
        if by_id:
            scope += f"; {by_id} read directly by id"
        detail = f"{self.name}: {len(chunks)} distinct document(s) over {pages} page(s){scope}"
        return ToolResult(chunks=chunks, items=items, detail=detail, degraded_reason=degraded)

    def _found_by_id(
        self, best: dict[str, ChunkResult], n_candidates: int, reason: str, *, degraded: str = ""
    ) -> ToolResult:
        """What the key fetch found, when the paged path cannot run to look for the rest."""
        chunks = tuple(best.values())
        if not chunks:
            return ToolResult(detail=f"{self.name}: {reason}", degraded_reason=degraded)
        detail = (
            f"{self.name}: {len(chunks)} candidate document(s) read directly by id "
            f"(of {n_candidates} reference(s)); the rest not searched: {reason}"
        )
        return ToolResult(
            chunks=chunks, items=tuple(_chunk_item(c) for c in chunks), detail=detail, degraded_reason=degraded
        )

    async def _scoped_fetch(
        self, namespace: str, query: str, candidate_keys: list[str] | None, cap: int
    ) -> list[ChunkResult] | None:
        """Read the candidate documents directly by id, one best passage each (see :meth:`invoke`).

        Returns the deduped, capped passages, or ``None`` when the retriever has no
        key-scoped fetch or it yields nothing — the signal for ``invoke`` to fall
        back to the paged k-NN path. Never raises (Req 9.1-9.2).
        """
        fetch = getattr(self._vector, "search_by_document_keys", None)
        if not callable(fetch):
            return None
        clean = [k for k in (candidate_keys or []) if isinstance(k, str) and k.strip()][:_MAX_CANDIDATE_KEYS]
        if not clean:
            return None
        try:
            hits = await fetch(query, clean, namespace, size=_KEYS_SEARCH_SIZE)
        except Exception as exc:  # noqa: BLE001 - a Tool must never raise (Req 9.1)
            logger.warning("search_documents_scoped_error", tool=self.name, error_type=type(exc).__name__)
            return None
        # The key filter matches a phrase inside the document key, so it also returns
        # documents whose key only contains a candidate id: keep exact matches only,
        # the same rule the paged path applies.
        tokens = _candidate_tokens(clean)
        best: dict[str, ChunkResult] = {}
        for chunk in hits or []:
            ident = _doc_identity(chunk)
            if not ident or ident in best or not _matches_candidate(chunk, tokens):
                continue
            best[ident] = chunk
            if len(best) >= cap:
                break
        return list(best.values()) or None


def build_search_documents_tool(
    registry: ToolRegistry, vector_retriever: VectorRetriever, embed_client: EmbedClient
) -> str:
    """Register the single :class:`SearchDocumentsTool` into ``registry``.

    Mirrors :func:`build_vector_tool`: registered process-wide when the vector
    index and embed client are configured, but the retriever offers it to the
    planner only on requests that opt in (``options.exhaustiveSearch``). Returns
    the registered Tool name.
    """
    tool = SearchDocumentsTool(vector_retriever, embed_client)
    registry.register(tool)
    logger.info("search_documents_tool_registered", tool_name=tool.name)
    return tool.name
