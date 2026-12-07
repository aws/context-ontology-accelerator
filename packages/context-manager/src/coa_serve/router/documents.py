# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Whether a document in the namespace matters for a question.

Runs Tier 3's own vector search (top 5) with the query embedding, so it scopes
to the request's namespace exactly as Tier 3 does. ``relevant_docs`` is true when
any hit scores at or above ``DOC_SIGNAL_MIN_SCORE``; the top three document
titles ground the intent classifier, and the hits are kept so deep reasoning or Tier 3 reuse
them instead of searching again.

The caller runs it only in a namespace with both database and document sources,
and once per part for a compound question; in a namespace without documents a
relevant document cannot change the plan.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING

import structlog

from ..tier3.chunk_screener import screen_chunks
from ..tier3.vector_retriever import VectorRetriever
from .types import DocumentMatches

if TYPE_CHECKING:
    from coa_common.guardrail_screener import GuardrailScreener

logger = structlog.get_logger(__name__)

DOC_SIGNAL_TOP_K = 5
# The document search is a k-NN query (tens of milliseconds); past this it counts
# as failed and the router plans as if no document were relevant.
DOC_SEARCH_TIMEOUT_S = 2.0
# Screening outcomes that mean the guardrail actually judged the text.
_SCREENED_REASONS = frozenset({"passed", "intervened"})


async def find_documents(
    embedding: list[float],
    namespace: str,
    retriever: VectorRetriever | None,
    *,
    min_score: float,
    screener: GuardrailScreener | None = None,
    top_k: int = DOC_SIGNAL_TOP_K,
    embed_model: str | None = None,
    timeout_s: float = DOC_SEARCH_TIMEOUT_S,
) -> DocumentMatches:
    """Return whether a relevant document exists, with its top titles and the hits.

    Never raises. With no retriever it returns a result with no relevant document;
    on a search error or timeout it returns one marked ``degraded``. Either way the
    router plans as if there were no relevant document and the request still
    answers; only the relation check tells the two apart.

    Args:
        embedding: The query embedding (shared with the concept search, Tier 2 and Tier 3).
        namespace: The target namespace.
        retriever: Tier 3's vector retriever, or ``None`` when unavailable.
        min_score: ``DOC_SIGNAL_MIN_SCORE``; a hit at or above it is relevant.
        screener: The retrieval guardrail screener. Each hit is screened with its
            document name and its text together, because the name reaches the
            router prompt too. A hit it blocks neither names its document nor
            counts towards ``relevant_docs``. The result is marked ``screened``
            only when the guardrail judged every hit; after an error or a timeout
            it is not, so no title reaches the router prompt and a consumer that
            reuses the hits screens them again.
        top_k: How many hits to fetch.
        embed_model: The embedding model id, logged with the scores because a score
            only means something for the model that produced it.
        timeout_s: How long the search may take before it counts as failed.
    """
    if retriever is None:
        return DocumentMatches(min_score=min_score)
    try:
        async with asyncio.timeout(timeout_s):
            chunks = list(await retriever.search(embedding, namespace, top_k=top_k))
    except Exception as exc:  # noqa: BLE001 — a document-search failure must not block routing
        logger.warning("document_search_failed", namespace=namespace, error_type=type(exc).__name__)
        return DocumentMatches.degraded_result(min_score)
    screened = screener is not None
    if screener is not None and chunks:
        # Screen the name with the text: the name is what reaches the router prompt.
        probes = [replace(c, text=f"{c.display_name}\n{c.text}") for c in chunks]
        outcomes = await screen_chunks(screener, probes)
        screened = all(o.reason in _SCREENED_REASONS for o in outcomes)
        chunks = [chunk for chunk, outcome in zip(chunks, outcomes, strict=True) if outcome.allowed]
    result = DocumentMatches.from_hits(chunks, min_score, screened=screened)
    # Logged so the threshold can be checked and tuned from real traffic: the
    # second score and the counts above the threshold tell
    # one strong hit from several, and the model splits the data when it changes.
    # No document text is logged.
    above = [h for h in result.hits if h.relevance_score >= min_score]
    logger.info(
        "document_search_scored",
        namespace=namespace,
        top_score=result.top_score,
        second_score=result.hits[1].relevance_score if len(result.hits) > 1 else None,
        hits=len(result.hits),
        hits_above_min=len(above),
        docs_above_min=len({h.source_doc for h in above}),
        relevant_docs=result.relevant_docs,
        min_score=min_score,
        screened=result.screened,
        embed_model=embed_model,
    )
    return result
