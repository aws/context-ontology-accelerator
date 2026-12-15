# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The matcher contract: a question in, a ``ResolvedCall`` or a decline out; never a rendered query."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from coa_serve.tier1 import lexicon
from coa_serve.tier1.matcher.timing import MatchTiming, measuring
from coa_serve.tier1.metric_types import Read, ResolvedCall

if TYPE_CHECKING:
    from coa_serve.tier1.metric_types import MemberSpace, MetricDefinition
    from coa_serve.tier1.values import ValueResolver


@dataclass(frozen=True)
class MatchDecline:
    """The matcher could not shape the question; the ``metrics`` it recognised go to Tier 2 as context."""

    reason: str
    # A refusal of the question's shape (OR, ranking …), not its wording: no other matcher mode retries it.
    final: bool = False
    metrics: tuple[str, ...] = ()
    # The noun phrases the question counts or lists, as the model matcher read them; None when no model read the
    # question. The route compares them with each entity's subject nouns instead of parsing the question itself.
    subjects: tuple[str, ...] | None = None


MatchResult = ResolvedCall | MatchDecline


def is_subject(tok: str, space: MemberSpace) -> bool:
    """True if the token names the member subject.

    That is a generic member word, the member table's own name ("customers" for table
    customers), or a subject noun the space declares.
    """
    table = space.source_table.rsplit(".", 1)[-1].lower()
    same = lexicon.same_word
    return tok in lexicon.active().member_nouns or same(tok, table) or any(same(tok, s) for s in space.subject)


def needs_earlier_turn(call: ResolvedCall, *, names_member: bool) -> bool:
    """Whether a question shaped as ``call`` needs an earlier turn to be complete, whichever matcher shaped it.

    With no member noun ("customers") and no breakdown, it is a lone member attribute ("In Denver?", "How many in
    Denver?") or one bare metric to list ("Big spenders?"). A count ("How many big spenders?") or a metric with an
    attribute ("Big spenders in Denver?") is complete.
    """
    if names_member or call.group_by is not None:
        return False
    conditions = call.every_condition()
    if all(c.metric.name.startswith("attr:") for c in conditions):
        return True
    return len(conditions) == 1 and call.read is Read.MEMBERS


NEEDS_EARLIER_TURN = "the question needs an earlier turn to be complete"
_AS_ASKED: ContextVar[bool] = ContextVar("tier1_as_asked", default=False)


@contextmanager
def answering_as_asked() -> Iterator[None]:
    """Within it, every matcher declines a question that needs an earlier turn (``ResolvedCall.elliptical``)."""
    token = _AS_ASKED.set(True)
    try:
        yield
    finally:
        _AS_ASKED.reset(token)


def is_answering_as_asked() -> bool:
    """Whether Tier 1 is answering the question as typed, ahead of a rewrite read from earlier turns."""
    return _AS_ASKED.get()


def as_asked(result: MatchResult) -> MatchResult:
    """``result``, or a final decline of a follow-up fragment ("In Denver?") while answering as asked."""
    if isinstance(result, ResolvedCall) and result.elliptical and _AS_ASKED.get():
        return MatchDecline(NEEDS_EARLIER_TURN, final=True)
    return result


def ambiguity_reason(said: str, takers: dict[str, list[str]]) -> str:
    """Why a value of several segments' classes declines, the same reason whichever matcher read it.

    "'harbor' names a genre (genre_affinity) and a topic (topic_affinity); the question does not say which".
    ``said`` is the question's words for the value; ``takers`` maps each class it is a value of to the segments that
    take that class. Choosing between them is the question's intent, which Tier 1 does not guess, so every matcher
    states the same reason for it in the trace.
    """
    readings = []
    for cls, metrics in sorted(takers.items()):  # by class, never by registration order
        kind = cls.rsplit("#", 1)[-1].rsplit("/", 1)[-1] or cls
        article = "an" if kind[:1].lower() in "aeiou" else "a"
        readings.append(f"{article} {kind} ({', '.join(sorted(metrics))})")
    listed = ", ".join(readings[:-1]) + f" and {readings[-1]}" if len(readings) > 1 else "".join(readings)
    return f"{said!r} names {listed}; the question does not say which"


def class_word_reason(said: str, named: list[str], value_of: list[str]) -> str:
    """Why a word that names a value class and is a value of another one declines, whichever matcher read it.

    "'genre' names a class (Genre) and is a value of Topic; the question does not say which". A class word before a
    value of its class only names it ("the genre comedy"); anywhere else the word is the class's name or the other
    class's value, and choosing is the question's intent, which Tier 1 does not guess.
    """
    return (
        f"{said!r} names a class ({', '.join(sorted(named))}) and is a value of {', '.join(sorted(value_of))}; "
        "the question does not say which"
    )


_NAMES_LISTED = 8


def shared_term_reason(said: str, holders: dict[str, list[str]]) -> str:
    """Why a term several definitions say declines, the same reason whichever matcher read it.

    "'mystery reader count' names 3 metrics (a, b, c); the question does not say which". ``said`` is the term as the
    question says it; ``holders`` maps each kind of definition ("metric", "segment") to the names that say it. Which of
    them is meant is the question's intent, which Tier 1 does not guess.
    """
    parts = []
    for kind, names in sorted(holders.items()):  # by kind and name, never by registration order
        unique = sorted(set(names))
        listed = ", ".join(unique[:_NAMES_LISTED]) + (
            f", and {len(unique) - _NAMES_LISTED} more" if len(unique) > _NAMES_LISTED else ""
        )
        parts.append(f"{len(unique)} {kind}s ({listed})" if len(unique) > 1 else f"a {kind} ({listed})")
    return f"{said!r} names {' and '.join(parts)}; the question does not say which"


class Matcher(Protocol):
    """Shapes a question into a ``ResolvedCall`` over one group of fragment metrics."""

    async def match(
        self, question: str, definitions: Sequence[MetricDefinition], values: ValueResolver, language: str
    ) -> MatchResult:
        """Shape ``question`` over one definition group; failures decline, never raise; CPU work runs off the loop."""
        ...


@dataclass(frozen=True)
class EntityQuestion:
    """One entity a question is read against: its name, its definitions (one member space) and its value resolver."""

    entity: str
    definitions: Sequence[MetricDefinition]
    values: ValueResolver


async def match_entities(
    matcher: Matcher,
    question: str,
    entities: Sequence[EntityQuestion],
    language: str,
    timings: Sequence[MatchTiming],
) -> list[MatchResult]:
    """``question`` read against every entity, one result per entity in order; ``timings[i]`` gets entity i's costs.

    A matcher that can read several entities at once (``match_many``: the model matcher asks the model once for all of
    them) does; any other is asked once per entity. Either way each entity's result is that entity's own call or
    decline, so the caller chooses between entities exactly as before.
    """
    many = getattr(matcher, "match_many", None)
    if many is not None:
        return [as_asked(r) for r in await many(question, entities, language, timings)]
    results: list[MatchResult] = []
    for entity, timing in zip(entities, timings, strict=True):
        with measuring(timing):
            results.append(as_asked(await matcher.match(question, entity.definitions, entity.values, language)))
    return results
