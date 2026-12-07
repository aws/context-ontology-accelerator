# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Router data types: the tiers, the intent verdict, and the plan ``decide()`` picks.

These types are self-contained: the router library does not import the preflight
module or the generated API models. The wiring step maps a ``RouteDecision`` to
the response shape and passes the preflight results into ``reconcile()`` as a set
of runnable tiers, so the router stays independent of both.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from ..tier3.vector_retriever import ChunkResult

_MAX_DOC_TITLES = 3


class Tier(StrEnum):
    """A serve tier, by the router value the design uses."""

    METRIC = "metric"  # Tier 1
    STRUCTURED = "structured"  # Tier 2
    KNOWLEDGE = "knowledge"  # Tier 3


# How many ontology concepts the router asks for and shows the classifier.
MAX_CONCEPTS = 10


def normalize_term(text: str) -> str:
    """A name in the form every router comparison uses: inner whitespace collapsed, case folded."""
    return " ".join(text.split()).casefold()


# Cascade order, used to intersect the classifier's tiers with what a namespace can serve.
TIER_ORDER: tuple[Tier, ...] = (Tier.METRIC, Tier.STRUCTURED, Tier.KNOWLEDGE)


class Operation(StrEnum):
    """What a question asks for. Only ``CAUSAL`` and ``MULTI_STEP`` change the plan."""

    LOOKUP = "lookup"
    AGGREGATE = "aggregate"
    COMPARE = "compare"
    CAUSAL = "causal"
    DEFINITION = "definition"
    MULTI_STEP = "multi_step"


class Relation(StrEnum):
    """How a question's parts relate."""

    INDEPENDENT = "independent"  # each part stands alone: a compound question
    COMBINE = "combine"  # one part qualifies, explains, compares or constrains another
    DEPENDENT = "dependent"  # one part needs another part's answer


class RelationRule(StrEnum):
    """Which deterministic check found the shared subject."""

    SHARED_METRIC = "shared_metric"
    SHARED_CONCEPT = "shared_concept"
    DOCUMENT_MATCHES_FIGURE = "document_matches_figure"
    # A part's own searches could not run, so the parts cannot be shown to be
    # unrelated; they are combined, the classifier's rule when unsure.
    SEARCH_FAILED = "search_failed"


class PlanKind(StrEnum):
    """The plan ``decide()`` picks for a question."""

    SINGLE_TIER = "single_tier"
    AGENTIC = "agentic"  # deep reasoning
    COMPOUND = "compound"
    TASK = "task"
    CLARIFY = "clarify"
    NO_SOURCE = "no_source"
    # A question the database can filter but which also narrows by a condition
    # stated only in report narrative (the classifier names BOTH "structured" and
    # "knowledge"). The structured tier returns the candidate record ids and the
    # answer columns; each candidate's report is then read in full and checked for
    # the narrative condition, and the answer (a count, a distinct list, a group-by
    # with a threshold) is computed over the checked candidates in code, not
    # inferred from a handful of similar passages.
    HYBRID = "hybrid"


@dataclass(frozen=True)
class QuestionPart:
    """One part of a multi-part question, as the classifier split it.

    ``operation`` and ``complex`` are the classifier's verdict on the part itself
    (None / False when it gave none), so a compound part with one tier and an
    operation can be planned without classifying it again.
    """

    text: str
    tiers: tuple[Tier, ...] = ()
    operation: Operation | None = None
    complex: bool = False


@dataclass(frozen=True)
class RouterFlags:
    """The classifier's verdict: the bounded judgements ``decide()`` reads.

    The free-text entities and clarification are carried separately on
    :class:`QueryIntent`, so ``decide()`` depends only on these bounded values.
    """

    tiers: tuple[Tier, ...] = ()
    operation: Operation | None = None
    complex: bool = False
    ambiguous: bool = False
    # An enumeration over a set of documents: "for each X give its Y", "list every
    # Z", or a model-complex aggregation. It both keeps a single-tier knowledge plan
    # on deep reasoning (so the breadth document search and the per-document window
    # run) and turns on the synthesizer's one-chunk-per-document window ordering.
    # Derived deterministically in the classifier, never a model-named field.
    exhaustive: bool = False
    parts: tuple[QuestionPart, ...] = ()
    relation: Relation | None = None
    predicates: tuple[str, ...] = ()


@dataclass(frozen=True)
class ClarificationOption:
    """One meaning of an ambiguous question."""

    id: str
    label: str
    query: str


@dataclass(frozen=True)
class Clarification:
    """A follow-up question the classifier returns when the question is ambiguous."""

    question: str
    options: tuple[ClarificationOption, ...] = ()


@dataclass(frozen=True)
class QueryIntent:
    """The whole classifier output: the bounded flags plus the free-text fields."""

    flags: RouterFlags
    entities: tuple[str, ...] = ()
    clarification: Clarification | None = None
    reasoning: str = ""
    # The question reworded to the meaning the user's typed follow-up answer gives;
    # "" when there is no typed answer or the classifier returned none.
    resolved_query: str = ""


@dataclass(frozen=True)
class RelationEvidence:
    """Why two parts were judged related: the rule, the two parts (0-based) and the shared term.

    For ``SEARCH_FAILED`` both indexes name the part whose searches failed and
    ``term`` is empty.
    """

    rule: RelationRule
    parts: tuple[int, int]
    term: str


@dataclass(frozen=True)
class RouteDecision:
    """What ``decide()`` concluded, before preflight reconciliation."""

    kind: PlanKind
    tiers: tuple[Tier, ...] = ()
    parts: tuple[QuestionPart, ...] = ()
    entities: tuple[str, ...] = ()
    predicates: tuple[str, ...] = ()
    relation: Relation | None = None
    # Set when a relation check overturned the classifier's ``independent``; for the route log.
    relation_evidence: RelationEvidence | None = None
    clarification: Clarification | None = None
    reasoning: str = ""


@dataclass(frozen=True)
class ExecutionPlan:
    """What ``reconcile()`` produced after dropping tiers preflight skipped."""

    kind: PlanKind
    tiers: tuple[Tier, ...] = ()
    parts: tuple[QuestionPart, ...] = ()
    clarification: Clarification | None = None
    dropped_tiers: tuple[Tier, ...] = field(default_factory=tuple)
    # Carried from the decision so the plan that runs still has what the question said.
    entities: tuple[str, ...] = ()
    predicates: tuple[str, ...] = ()


@dataclass(frozen=True)
class Concept:
    """One ontology concept the concept search found near the question."""

    label: str
    uri: str
    mapped: bool  # True when the class is R2RML-mapped (Tier-2 capable)
    score: float = 0.0


@dataclass(frozen=True)
class ConceptMatches:
    """The concept search's output: the ontology concepts nearest the question.

    ``degraded`` means the search failed (an error or a timeout), which is not the
    same as finding nothing. A namespace with no concept index is not a failure.
    """

    concepts: tuple[Concept, ...] = ()
    degraded: bool = False

    def __post_init__(self) -> None:
        """Reject a failed search that carries concepts."""
        if self.degraded and self.concepts:
            raise ValueError("a degraded concept search result has no concepts")


@dataclass(frozen=True)
class DocumentMatches:
    """The document search's output: whether a relevant document exists, with its titles.

    ``relevant_docs`` and ``titles`` follow from ``hits`` and ``min_score`` by one
    rule (:func:`_derive`): a document is relevant when a hit scores at or above
    ``min_score``, and titles come only from those hits, so the classifier is never
    shown a document that did not count. Build it with :meth:`from_hits` or
    :meth:`degraded_result`; ``__post_init__`` rejects a value that breaks the rule.
    ``hits`` are kept for deep reasoning or Tier 3 to reuse; they are screened by
    the retrieval guardrail only when ``screened`` is true, so a consumer that
    reuses unscreened hits must screen them first. ``degraded`` means the search
    failed (an error or a timeout), which is not the same as finding no relevant
    document. A namespace with no document retriever is not a failure.
    """

    relevant_docs: bool = False
    titles: tuple[str, ...] = ()
    # Reused by Tier 3 and deep reasoning instead of searching again.
    hits: tuple[ChunkResult, ...] = ()
    min_score: float | None = None
    screened: bool = False
    degraded: bool = False

    def __post_init__(self) -> None:
        """Reject a result whose relevance or titles do not follow from its hits."""
        if self.degraded and self.hits:
            raise ValueError("a degraded document search result has no hits")
        if (self.relevant_docs, self.titles) != _derive(self.hits, self.min_score):
            raise ValueError("relevant_docs and titles must follow from the hits and min_score")

    @property
    def top_score(self) -> float | None:
        """The best hit's score, or ``None`` with no hits."""
        return max((h.relevance_score for h in self.hits), default=None)

    @classmethod
    def from_hits(cls, hits: Iterable[ChunkResult], min_score: float, *, screened: bool) -> DocumentMatches:
        """The result for a search that ran: hits in score order, relevance and titles derived from them."""
        ranked = tuple(sorted(hits, key=lambda h: h.relevance_score, reverse=True))
        relevant, titles = _derive(ranked, min_score)
        return cls(relevant_docs=relevant, titles=titles, hits=ranked, min_score=min_score, screened=screened)

    @classmethod
    def degraded_result(cls, min_score: float | None = None) -> DocumentMatches:
        """The result when the search failed: no hits, no relevant document."""
        return cls(min_score=min_score, degraded=True)


def _derive(hits: Iterable[ChunkResult], min_score: float | None) -> tuple[bool, tuple[str, ...]]:
    """Whether a relevant document exists, and the names of up to three relevant documents."""
    if min_score is None:
        return False, ()
    ranked = sorted(hits, key=lambda h: h.relevance_score, reverse=True)
    relevant = [h for h in ranked if h.relevance_score >= min_score]
    titles = tuple(dict.fromkeys(name for h in relevant if (name := h.display_name)))[:_MAX_DOC_TITLES]
    return bool(relevant), titles
