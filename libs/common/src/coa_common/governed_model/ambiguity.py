# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Write-time ambiguity checks: a definition that makes a question's term name two things is refused.

The Tier 1 matcher reads a metric by its name and ``aiContext.synonyms``, a segment by its name (the words of the
identifier), ``matching`` triggers and synonyms, and a segment's value by its preset phrases. When two stored objects
answer to the same phrase the matcher cannot tell which one the question meant, and used to settle it silently by name
order or by dropping the term. These checks run when an object is written (create, update, import and its dry run),
against what is already stored and against what the same import wrote before it, so both orders of a batch are refused
alike. They never run when an object is read, so a catalog stored earlier keeps working.

A shared phrase is refused only where it cannot be told apart:

- two metrics (any namespace-wide) that both answer to a phrase: ``ambiguous_term`` when their definitions differ,
  ``duplicate_definition`` when measure and filters are the same;
- a metric and a segment of one member space that both answer to a name or synonym;
- two segments of one member space that share a synonym (or one's synonym is the other's name), or whose names are
  one phrase spelled differently (the same name in two scopes is reused by id, by design, and stays accepted);
- two segments of one member space with a common value class that share a trigger (or one's trigger is the other's
  name), or that define one preset phrase at different levels, unless each declares triggers and they share none;
- two segments with no value class (fixed conditions) of one member space that share a trigger or synonym or whose
  trigger is the other's name, and a fixed condition whose trigger is another segment's name.

A preset phrase or trigger shared by segments of different value classes is the intended design and stays accepted.

Phrases compare as the matcher compares them: NFKC and lower case, ``_`` and ``-`` as spaces, edge punctuation dropped,
and each word up to inflection (``bought``/``buy``, ``orders``/``order``). Inflection needs the language's lemmatizer,
which lives with the matcher: the service that has it registers it with ``use_word_matcher``; without one, words
compare by spelling.
"""

from __future__ import annotations

import re
import string
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal

from coa_common.governed_model.bodies import Param, SqlBody
from coa_common.governed_model.metrics import Metric
from coa_common.governed_model.refusals import AMBIGUOUS_TERM, DUPLICATE_DEFINITION, ModelError
from coa_common.governed_model.segments import Segment

_SEPARATORS = re.compile(r"[\s_\-]+")
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_IDENT_SPLIT = re.compile(r"[\s_\-.]+")

WordMatcher = Callable[[str, str], bool]
_same_word: WordMatcher = lambda a, b: a == b  # noqa: E731


def use_word_matcher(matcher: WordMatcher) -> None:
    """Register how two words are the same up to inflection (the matcher's own, e.g. its lemmatizer's)."""
    global _same_word
    _same_word = matcher


def _strip_punct(word: str) -> str:
    """``word`` without leading and trailing punctuation, ASCII or Unicode."""
    punct = [c in string.punctuation or unicodedata.category(c).startswith("P") for c in word]
    if all(punct):
        return ""
    return word[punct.index(False) : len(word) - punct[::-1].index(False)]


def fold_term(text: str) -> str:
    """A phrase as the matcher compares it: NFKC, lower case, ``_`` and ``-`` as spaces, no edge punctuation."""
    folded = _SEPARATORS.sub(" ", unicodedata.normalize("NFKC", text).lower()).strip()
    return " ".join(w for w in map(_strip_punct, folded.split()) if w)


def name_term(name: str) -> str:
    """An object's name as the matcher says it: the words of the identifier (``totalSales``, ``total_sales``)."""
    spaced = _CAMEL.sub(r"\1 \2", unicodedata.normalize("NFKC", name))
    return fold_term(" ".join(w for w in _IDENT_SPLIT.split(spaced.lower()) if w))


def same_phrase(a: str, b: str) -> bool:
    """Whether two folded phrases are the same words, each up to inflection."""
    if a == b:
        return True
    left, right = a.split(), b.split()
    return len(left) == len(right) and all(x == y or _same_word(x, y) for x, y in zip(left, right, strict=True))


def _match(phrase: str, pool: Iterable[str]) -> str | None:
    """The first phrase of ``pool`` that ``phrase`` is the same as."""
    return next((p for p in pool if same_phrase(phrase, p)), None)


def _first_shared(mine: Iterable[str], theirs: Iterable[str], known: Iterable[str] = ()) -> tuple[str, str] | None:
    """The first ``(mine, theirs)`` that are the same phrase and not one ``known`` already had."""
    known = tuple(known)
    others = tuple(theirs)
    for phrase in mine:
        found = _match(phrase, others)
        if found is not None and _match(phrase, known) is None:
            return phrase, found
    return None


# -- metrics ---------------------------------------------------------------------------------------------------------


def metric_terms(metric: Metric) -> dict[str, str]:
    """Every phrase a metric answers to, folded: phrase -> ``its name`` or ``a synonym``."""
    terms = {name_term(metric.name): "its name"}
    for synonym in metric.ai_context.synonyms if metric.ai_context else ():
        folded = fold_term(synonym)
        if folded:
            terms.setdefault(folded, "a synonym")
    terms.pop("", None)
    return terms


def require_unambiguous_metric(
    metric: Metric,
    others: Iterable[Metric],
    definition: Callable[[Metric], object],
    previous: Metric | None = None,
) -> None:
    """Refuse ``metric`` when a phrase it answers to is also another metric's.

    ``definition`` is what makes two metrics the same calculation (measure and filters). ``previous`` is the stored
    revision an update (or a replace) supersedes: a phrase it already answered to, with an unchanged definition, is not
    new ambiguity.
    """
    mine = metric_terms(metric)
    own_definition = definition(metric)
    exempt = tuple(metric_terms(previous)) if previous is not None and definition(previous) == own_definition else ()
    for other in others:
        if other.metric_id == metric.metric_id:
            continue
        theirs = metric_terms(other)
        shared = _first_shared(mine, theirs, exempt)
        if shared is None:
            continue
        term, there = shared
        both = f"{metric.name!r} ({mine[term]}) and {other.name!r} ({theirs[there]})"
        if definition(other) == own_definition:
            raise ModelError(
                DUPLICATE_DEFINITION,
                f"metric {metric.name!r} repeats the definition of the existing metric {other.name!r} (same measure "
                f"and filters) and both answer to {term!r}; keep one of them, or drop the shared phrase from one",
                dependents=(f"metric:{other.metric_id}",),
            )
        raise ModelError(
            AMBIGUOUS_TERM,
            f"metrics {both} both answer to {term!r} with different definitions; rename the metric or change the "
            "synonym so each phrase names one metric",
            dependents=(f"metric:{other.metric_id}",),
        )


def require_unambiguous_across(
    metric: Metric, segment: Segment, space: str, *, new_is_metric: bool, previous_terms: Iterable[str] = ()
) -> None:
    """Refuse a metric and a segment of one member space that answer to the same name or synonym.

    ``previous_terms`` are the phrases the object being written (the metric if ``new_is_metric``, else the segment)
    already answered to in the revision it replaces.
    """
    mine_metric = metric_terms(metric)
    seg_terms = {name_term(segment.name): "its name"}
    seg_terms |= {t: "a synonym" for t in map(fold_term, segment.matching.synonyms) if t}
    seg_terms.pop("", None)
    known = tuple(previous_terms)
    shared = (
        _first_shared(mine_metric, seg_terms, known) if new_is_metric else _first_shared(seg_terms, mine_metric, known)
    )
    if shared is None:
        return
    first, second = shared
    term, there = (first, second) if new_is_metric else (second, first)
    raise ModelError(
        AMBIGUOUS_TERM,
        f"metric {metric.name!r} ({mine_metric[term]}) and segment {segment.name!r} ({seg_terms[there]}) of {space} "
        f"both answer to {term!r}; rename one of them or change the synonym so the phrase names one object",
        dependents=(f"segment:{segment.segment_id}" if new_is_metric else f"metric:{metric.metric_id}",),
    )


# -- segments --------------------------------------------------------------------------------------------------------


def value_classes(segment: Segment) -> frozenset[str]:
    """What the values of a segment are values of, by the parameter's value space.

    An entity parameter is its declared class; an enum or class-less one is the field an SQL body compares it with, else
    its declared allowed values, else its name. So two segments over one value space share a class however their
    bodies are written. A segment with no enum or entity parameter (only thresholds) has none: a fixed condition.
    """
    body = segment.body
    classes: set[str] = set()
    for parameter in segment.parameters:
        if parameter.type not in ("enum", "entity"):
            continue
        if parameter.type == "entity" and parameter.entity_class:
            classes.add(parameter.entity_class)
            continue
        where = segment.scope.dataset or segment.scope.entity_id or ""
        fields = (
            [c.field for c in body.conditions if isinstance(c.value, Param) and c.value.name == parameter.name]
            if isinstance(body, SqlBody)
            else []
        )
        if fields:
            classes.update(f"{where}.{field}" for field in fields)
        elif parameter.allowed_values:
            classes.add("values:" + "|".join(sorted(parameter.allowed_values)))
        else:
            classes.add(f"parameter:{parameter.name}")
    return frozenset(classes)


def _short(value_class: str) -> str:
    return re.split(r"[#/:]", value_class.rstrip("/#"))[-1]


def _phrases(words: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(t for t in map(fold_term, words) if t))


def _show(values: dict[str, Decimal | str]) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(values.items())) or "nothing"


@dataclass(frozen=True)
class Claims:
    """The phrases one segment answers to, folded, and the value classes it takes values of."""

    names: tuple[str, ...]
    synonyms: tuple[str, ...]
    triggers: tuple[str, ...]
    presets: dict[str, dict[str, Decimal | str]]
    classes: frozenset[str]

    def of(self, kind: str) -> tuple[str, ...]:
        """The phrases of one kind: ``name``, ``synonym`` or ``trigger``."""
        return {"name": self.names, "synonym": self.synonyms, "trigger": self.triggers}[kind]


def claims_of(segment: Segment) -> Claims:
    """The phrases ``segment`` answers to."""
    name = name_term(segment.name)
    return Claims(
        (name,) if name else (),
        _phrases(segment.matching.synonyms),
        _phrases(segment.matching.triggers),
        {fold_term(p): dict(b) for p, b in segment.presets.items() if fold_term(p)},
        value_classes(segment),
    )


def _pairs(mine: Claims, theirs: Claims) -> list[tuple[str, str, str]]:
    """The (my kind, their kind, advice) pairs of phrases that cannot share a phrase for these two segments."""
    pairs = [
        ("synonym", "synonym", "give one of them a different synonym"),
        ("synonym", "name", "rename the segment or use a different synonym"),
        ("name", "synonym", "rename the segment or use a different synonym"),
        ("name", "name", "rename one of the segments"),
    ]
    fixed_mine, fixed_theirs = not mine.classes, not theirs.classes
    if fixed_mine and fixed_theirs:
        pairs += [
            ("trigger", "trigger", "give one of them a different trigger"),
            ("trigger", "synonym", "give one of them a different trigger or synonym"),
            ("synonym", "trigger", "give one of them a different trigger or synonym"),
        ]
    if fixed_mine or fixed_theirs or mine.classes & theirs.classes:
        pairs += [
            ("trigger", "name", "give the trigger a different wording or rename the segment"),
            ("name", "trigger", "give the trigger a different wording or rename the segment"),
        ]
    if mine.classes & theirs.classes:
        pairs += [("trigger", "trigger", "give one of them a different trigger")]
    return pairs


def require_unambiguous_segment(
    segment: Segment,
    others: Iterable[Segment],
    space: str,
    previous: Segment | None = None,
    claims: Callable[[Segment], Claims] = claims_of,
) -> None:
    """Refuse ``segment`` when it shares a phrase with another segment of its member space it cannot be told from.

    ``others`` are the stored segments of the same member space (``space`` names it for the message). ``previous`` is
    the stored revision an update or a replace supersedes: a claim it already made, over the same value classes, is not
    new. ``claims`` lets a caller that checks many segments compute each segment's phrases once.
    """
    mine = claims(segment)
    before = claims(previous) if previous is not None else None
    known = before if before is not None and before.classes == mine.classes else None
    for other in others:
        if other.segment_id == segment.segment_id:
            continue
        theirs = claims(other)
        for mine_kind, their_kind, advice in _pairs(mine, theirs):
            if mine_kind == their_kind == "name" and segment.name == other.name:
                continue  # one name in two scopes is the designed reuse: each is called by its id
            shared = _first_shared(mine.of(mine_kind), theirs.of(their_kind), known.of(mine_kind) if known else ())
            if shared is not None:
                raise _clash(segment, other, space, shared[0], (mine_kind, their_kind), advice)
        _presets(segment, other, mine, theirs, known, space)


def _clash(segment: Segment, other: Segment, space: str, term: str, kinds: tuple[str, str], advice: str) -> ModelError:
    mine, theirs = kinds
    return ModelError(
        AMBIGUOUS_TERM,
        f"segments {other.name!r} and {segment.name!r} of {space} both answer to {term!r} (the {theirs} of "
        f"{other.name!r}, the {mine} of {segment.name!r}); {advice} so each phrase names one segment",
        dependents=(f"segment:{other.segment_id}",),
    )


def _presets(segment: Segment, other: Segment, mine: Claims, theirs: Claims, known: Claims | None, space: str) -> None:
    shared_class = mine.classes & theirs.classes
    if not shared_class:
        return  # a preset phrase shared across value classes is the design: the value decides
    if mine.triggers and theirs.triggers and _first_shared(mine.triggers, theirs.triggers) is None:
        return  # each is introduced by its own trigger
    for phrase, bindings in sorted(mine.presets.items()):
        there_phrase = _match(phrase, theirs.presets)
        if there_phrase is None:
            continue
        there = theirs.presets[there_phrase]
        old = _match(phrase, known.presets) if known is not None else None
        if there == bindings or (known is not None and old is not None and known.presets[old] == bindings):
            continue
        raise ModelError(
            AMBIGUOUS_TERM,
            f"segments {other.name!r} and {segment.name!r} of {space} both answer to {phrase!r}: both take values of "
            f"{_short(sorted(shared_class)[0])!r} and set the preset at different levels ({other.name}: "
            f"{_show(there)}; {segment.name}: {_show(bindings)}); rename one preset phrase, or give each segment its "
            "own triggers",
            dependents=(f"segment:{other.segment_id}",),
        )


__all__ = [
    "Claims",
    "claims_of",
    "fold_term",
    "metric_terms",
    "name_term",
    "require_unambiguous_across",
    "require_unambiguous_metric",
    "require_unambiguous_segment",
    "same_phrase",
    "use_word_matcher",
    "value_classes",
]
