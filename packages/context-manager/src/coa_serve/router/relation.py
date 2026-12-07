# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Whether a split question's parts share a subject ("Parts and relation").

The intent classifier says how a question's parts relate. It is told to pick
``combine`` when unsure, but it can still call related parts ``independent``,
and splitting those would drop the link between them (a figure returned without
the caveat that changes it). So each part gets its own concept and document
search (:func:`find_part_matches`), and :func:`check_relation` compares the
parts with three deterministic rules:

- ``shared_metric``: both parts matched the same governed metric;
- ``shared_concept``: the parts' own concepts (each part's nearest few) include the
  same table or class, or a classifier entity resolves to a concept of both parts;
- ``document_matches_figure``: a document part's relevant hit is a document the
  figure part also found, or names one of the figure part's own concepts or metrics.

A part's own concepts are its nearest few (``_OWN_CONCEPTS``), not every concept
the search returns (``MAX_CONCEPTS``): k-NN always returns its full top k, so in a
small ontology two unrelated parts nearly always share a weak neighbour.

Any rule that fires overturns ``independent`` to ``combine``. The rules only
ever move towards ``combine``, so a real link is never dropped; a false link
costs a deep-reasoning run instead of two cheaper ones.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass

import structlog

from ..tier3.vector_retriever import ChunkResult
from .types import (
    Concept,
    ConceptMatches,
    DocumentMatches,
    QuestionPart,
    RelationEvidence,
    RelationRule,
    Tier,
    normalize_term,
)

logger = structlog.get_logger(__name__)

# Terms shorter than this are too common in text ("id", "q3") to prove a shared subject.
_MIN_TERM_LENGTH = 3
# How many of a part's nearest concepts say what the part is about.
# ponytail: a rank cutoff, because no concept-score threshold has been calibrated
# (Appendix E covers document scores only). The cost: a subject that is only a
# part's third or later concept does not relate the parts on its own (the
# classifier-entity branch still catches it when the classifier names it). A score
# cutoff calibrated from the route log's per-part concepts would keep such matches.
_OWN_CONCEPTS = 2
_FIGURE_TIERS = frozenset({Tier.METRIC, Tier.STRUCTURED})


@dataclass(frozen=True)
class PartMatches:
    """One part of a split question, with its own search results.

    ``metrics`` are the governed metrics the metric matcher matched for this part;
    the wiring step fills them in (empty until then, which only disables the
    ``shared_metric`` rule). ``searched`` is false when the part's embedding failed
    or either search came back degraded (an error or a timeout), so its empty
    matches say nothing about the other parts.
    """

    part: QuestionPart
    concepts: ConceptMatches = ConceptMatches()
    documents: DocumentMatches = DocumentMatches()
    metrics: tuple[str, ...] = ()
    searched: bool = True

    @property
    def own_concepts(self) -> tuple[Concept, ...]:
        """The part's nearest few concepts, the ones that say what it is about."""
        # Ties break on the URI, so the cut does not depend on the order the search returned.
        ranked = sorted(self.concepts.concepts, key=lambda c: (-c.score, c.uri))
        return tuple(ranked[:_OWN_CONCEPTS])

    @property
    def is_figure(self) -> bool:
        """Whether the part asks for a figure (Tier 1 or Tier 2)."""
        return bool(_FIGURE_TIERS & set(self.part.tiers))

    @property
    def is_document(self) -> bool:
        """Whether the part asks for document knowledge (Tier 3)."""
        return Tier.KNOWLEDGE in self.part.tiers


async def find_part_matches(
    parts: Sequence[QuestionPart],
    *,
    embed: Callable[[str], Awaitable[list[float]]],
    concepts_for: Callable[[list[float]], Awaitable[ConceptMatches]],
    documents_for: Callable[[list[float]], Awaitable[DocumentMatches]],
) -> tuple[PartMatches, ...]:
    """Run each part's embedding, concept search and document search, all parts at once.

    The callables are bound by the wiring step to the request's namespace, the
    caller's grant and the retrieval guardrail (``find_concepts``, ``find_documents``),
    so a part sees exactly what the whole question would. Never raises. A part whose
    embedding or search raises gets empty matches with ``searched=False`` (logged
    with the part's index); one whose concept or document search comes back
    degraded (``find_concepts`` and ``find_documents`` catch their own errors and
    timeouts) keeps its results with ``searched=False``. :func:`check_relation` then combines the parts rather than
    split them without evidence. A namespace with no concept index or no document
    retriever is not a failure.
    """

    async def _one(index: int, part: QuestionPart) -> PartMatches:
        try:
            embedding = await embed(part.text)
            concepts, documents = await asyncio.gather(concepts_for(embedding), documents_for(embedding))
        except Exception as exc:  # noqa: BLE001 — a part's search failing must not block routing
            # Only the type: the message can carry the part's text.
            logger.warning("part_search_failed", part_index=index, error_type=type(exc).__name__)
            return PartMatches(part=part, documents=DocumentMatches.degraded_result(), searched=False)
        searched = not (concepts.degraded or documents.degraded)
        if not searched:
            logger.warning("part_search_degraded", part_index=index)
        return PartMatches(part=part, concepts=concepts, documents=documents, searched=searched)

    return tuple(await asyncio.gather(*(_one(i, p) for i, p in enumerate(parts))))


def check_relation(parts: Sequence[PartMatches], entities: Iterable[str] = ()) -> RelationEvidence | None:
    """The first shared subject between two parts, or ``None`` when the parts look independent.

    Pairs are checked in order, and for each pair the rules in the order of
    :class:`RelationRule`, so the result is deterministic. When any part's own
    searches could not run, the parts cannot be shown to be unrelated, so the
    evidence is ``SEARCH_FAILED`` for the first such part (they are combined).
    """
    for index, part in enumerate(parts):
        if not part.searched and len(parts) > 1:
            return RelationEvidence(RelationRule.SEARCH_FAILED, (index, index), "")
    entity_keys = _keys(entities)
    for i in range(len(parts)):
        for j in range(i + 1, len(parts)):
            evidence = _pair_evidence(parts[i], parts[j], (i, j), entity_keys)
            if evidence is not None:
                return evidence
    return None


def _pair_evidence(
    a: PartMatches, b: PartMatches, pair: tuple[int, int], entity_keys: set[str]
) -> RelationEvidence | None:
    shared_metrics = _keys(a.metrics) & _keys(b.metrics)
    if shared_metrics:
        return RelationEvidence(RelationRule.SHARED_METRIC, pair, min(shared_metrics))

    a_uris = {c.uri for c in a.own_concepts if c.uri}
    b_uris = {c.uri for c in b.own_concepts if c.uri}
    if shared := a_uris & b_uris:
        return RelationEvidence(RelationRule.SHARED_CONCEPT, pair, min(shared))
    shared_entities = entity_keys & _labels(a) & _labels(b)
    if shared_entities:
        return RelationEvidence(RelationRule.SHARED_CONCEPT, pair, min(shared_entities))

    for doc_part, figure_part in ((a, b), (b, a)):
        if doc_part.is_document and figure_part.is_figure:
            term = _document_matches_figure(doc_part, figure_part)
            if term is not None:
                return RelationEvidence(RelationRule.DOCUMENT_MATCHES_FIGURE, pair, term)
    return None


def _document_matches_figure(doc_part: PartMatches, figure_part: PartMatches) -> str | None:
    """A term the document part's relevant hits share with the figure part, if any."""
    relevant = _relevant_hits(doc_part.documents)
    if not relevant:
        return None
    figure_docs = {h.source_doc for h in _relevant_hits(figure_part.documents) if h.source_doc}
    for hit in relevant:
        if hit.source_doc and hit.source_doc in figure_docs:
            return hit.source_doc
    terms = sorted(_keys(c.label for c in figure_part.own_concepts) | _keys(figure_part.metrics))
    for hit in relevant:
        text = normalize_term(hit.text or "")
        for term in terms:
            if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", text):
                return term
    return None


def _relevant_hits(documents: DocumentMatches) -> list[ChunkResult]:
    if documents.min_score is None:
        return []
    return [h for h in documents.hits if h.relevance_score >= documents.min_score]


def _labels(part: PartMatches) -> set[str]:
    return _keys(c.label for c in part.concepts.concepts)


def _keys(terms: Iterable[str]) -> set[str]:
    """Terms in ``normalize_term`` form (the form ``decide`` validates entities in), long enough to match on."""
    return {key for t in terms if t and len(key := normalize_term(t)) >= _MIN_TERM_LENGTH}
