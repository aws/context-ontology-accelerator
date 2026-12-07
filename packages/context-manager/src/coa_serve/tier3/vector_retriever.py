# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Vector similarity search for document chunk retrieval.

Searches the ``chunk_{namespace_short_id}`` OpenSearch index using the
query embedding (already computed in routing).  Returns the top-k chunks
with text, source document attribution, and relevance scores.
"""

from __future__ import annotations

from dataclasses import dataclass

import structlog
from coa_common import graphrag_chunk_index_name
from coa_common.run_visibility import VisibilityStatus, opensearch_filter

from ..clients.base import VectorClient, VectorHit
from ..run_scope import request_run_visibility

logger = structlog.get_logger(__name__)

DEFAULT_TOP_K = 20
# Default cap for the Tier-3 retrieval path. The isolated KBSearch action raises it
# to its contract bound (100) via ``max_top_k``: 100 chunks of indexed text are a
# few hundred KB, well inside the 6 MB synchronous Lambda response limit.
_MAX_TOP_K = 50


@dataclass(frozen=True)
class ChunkResult:
    """A single document chunk returned from vector retrieval."""

    chunk_id: str
    text: str
    source_doc: str
    relevance_score: float
    label: str = ""
    uri: str = ""
    # Human-readable document name (ingest's ``filename``). Display metadata,
    # not identity — distinct documents may share a name.
    source_doc_name: str = ""
    # Statements the lexical graph retrieved for this chunk's source, carried on the
    # source's first chunk. Prompt evidence only; never part of the citation text.
    statements: tuple[str, ...] = ()
    # The chunk's position in its document, when the index records one.
    chunk_index: int | None = None

    @property
    def display_name(self) -> str:
        """The document name a prompt or the router shows, on one line."""
        return " ".join((self.label or self.source_doc_name or self.source_doc or "").split())


def _as_index(value: object) -> int | None:
    """A chunk position from index metadata, or ``None`` when it is missing or not a number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


class ChunkSearchResults(list[ChunkResult]):
    """List-compatible vector result carrying mapping diagnostics.

    ``source_inventory_unavailable`` is true when nothing was searched because
    the namespace's source list could not be read.
    """

    def __init__(
        self,
        chunks: list[ChunkResult],
        *,
        dropped_anonymous_chunks: int = 0,
        source_inventory_unavailable: bool = False,
    ):
        """Store valid chunks plus the count rejected during hit mapping."""
        super().__init__(chunks)
        self.dropped_anonymous_chunks = dropped_anonymous_chunks
        self.source_inventory_unavailable = source_inventory_unavailable


class VectorRetriever:
    """Retrieve document chunks via k-NN search against OpenSearch."""

    def __init__(self, vector_client: VectorClient):
        """Store the vector client used for k-NN chunk retrieval.

        Args:
            vector_client: Client issuing k-NN searches against OpenSearch.
        """
        self._vector = vector_client

    async def search(
        self,
        embedding: list[float],
        namespace: str,
        *,
        top_k: int = DEFAULT_TOP_K,
        max_top_k: int = _MAX_TOP_K,
    ) -> list[ChunkResult]:
        """Search for document chunks matching the query embedding.

        Args:
            embedding: Pre-computed query embedding vector.
            namespace: Namespace to scope the search.
            top_k: Maximum number of chunks to return.
            max_top_k: Ceiling applied to ``top_k``. Tier-3 retrieval keeps the
                default; the KBSearch API passes its own contract bound (100) so a
                caller's validated ``topK`` is not silently cut to the default.

        Returns:
            Chunks of committed runs only (the request's view, see
            :mod:`coa_serve.run_scope`), ordered by relevance score (descending).
        """
        top_k = min(top_k, max_top_k)
        index_name = graphrag_chunk_index_name(namespace)

        view = await request_run_visibility(namespace)
        source_filter = None
        if view is not None:
            if view.status is VisibilityStatus.UNAVAILABLE:
                return ChunkSearchResults([], source_inventory_unavailable=True)
            if view.status is VisibilityStatus.NO_DOCUMENT_SOURCES:
                return ChunkSearchResults([])
            source_filter = opensearch_filter(view)

        hits = await self._vector.search(
            embedding,
            namespace=namespace,
            top_k=top_k,
            index=index_name,
            source_filter=source_filter,
        )

        chunks: list[ChunkResult] = []
        dropped_anonymous_chunks = 0
        for hit in hits:
            chunk = self._hit_to_chunk(hit)
            if chunk is None:
                dropped_anonymous_chunks += 1
                continue
            chunks.append(chunk)

        if dropped_anonymous_chunks:
            logger.warning(
                "vector_chunks_dropped_missing_provenance",
                dropped_count=dropped_anonymous_chunks,
                namespace=namespace,
            )
        return ChunkSearchResults(chunks, dropped_anonymous_chunks=dropped_anonymous_chunks)

    @staticmethod
    def _hit_to_chunk(hit: VectorHit) -> ChunkResult | None:
        """Shape one ``VectorHit`` into a ``ChunkResult``, or ``None`` if it has no provenance.

        A chunk without a usable ``source_doc`` id, chunk id or text cannot be cited
        or read back, so it is dropped (the caller counts it). The single place the
        hit→chunk mapping lives, shared by every retrieval path.
        """
        metadata = hit.metadata if isinstance(hit.metadata, dict) else {}
        source_doc = metadata.get("source_doc", "")
        chunk_id = hit.id
        text = hit.text
        if (
            not isinstance(source_doc, str)
            or not source_doc.strip()
            or not isinstance(chunk_id, str)
            or not chunk_id.strip()
            or not isinstance(text, str)
            or not text.strip()
        ):
            return None
        source_doc_name = metadata.get("source_doc_name", "")
        label = metadata.get("label", "")
        uri = metadata.get("uri", "")
        return ChunkResult(
            chunk_id=chunk_id,
            text=text,
            source_doc=source_doc.strip(),
            source_doc_name=source_doc_name if isinstance(source_doc_name, str) else "",
            relevance_score=hit.score,
            label=label if isinstance(label, str) else "",
            uri=uri if isinstance(uri, str) else "",
            chunk_index=_as_index(metadata.get("chunk_index")),
        )

    async def search_by_document_keys(
        self,
        query_text: str,
        candidate_keys: list[str],
        namespace: str,
        *,
        size: int = 100,
    ) -> list[ChunkResult]:
        """Chunks from EXACTLY the named source documents, ranked by ``query_text``.

        The scoped counterpart to :meth:`search` for a set-aggregation step: instead
        of paging global k-NN and discarding every hit that is not a wanted document
        (which never reaches a candidate outside the global top-k), this asks the
        index for the chunks of the named documents directly, so every candidate a
        structured step returned is reachable. Delegates to the vector client's
        ``search_documents_by_keys`` when it exposes one; returns ``[]`` when it does
        not (the caller then falls back to the paged path) or when no keys are given.
        Hits are shaped into :class:`ChunkResult` exactly as :meth:`search` does.
        """
        keys = [k for k in (candidate_keys or []) if isinstance(k, str) and k.strip()]
        search_by_keys = getattr(self._vector, "search_documents_by_keys", None)
        if not keys or not callable(search_by_keys):
            return []
        index_name = graphrag_chunk_index_name(namespace)
        hits = await search_by_keys(query_text, keys, index=index_name, size=size)
        return [chunk for chunk in (self._hit_to_chunk(hit) for hit in hits) if chunk is not None]
