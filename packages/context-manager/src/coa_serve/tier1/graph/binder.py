# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bind a typed question to one EvaluateMetrics call over the graph catalog, or decline with the reason.

Deterministic and model-free: the same question, catalog and labels give the same call. Every token must be read
as a value, a class or schema word, a comparison with its number, a connector, an intent, a group-by dimension or
filler; anything else declines. A threshold binds only to the segment whose NUMBER parameter declares the same
comparison, inside its bounds. Conditions combine in one AND or OR, and an exclusion only narrows an AND that
keeps an included segment. One level of grouping is read into segmentGroups: a bracket that contains a
connective, or positives joined by 'or' before their exclusions ("A or B but not C" is (A or B) and not C). Any
other parenthetical keeps the flat reading, and a stored label that spans brackets is the label. The condition cap
is the route's own typed refusal. Graph Tier 1 writes no SPARQL: the engine compiles the call.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from coa_common.governed_model.segments import Parameter
from coa_common.request_validation import MEMBER_COUNT

from .catalog import GraphCatalog, GraphEntity, GraphMetric, GraphSegment
from .labels import GraphValue, LabelIndex, local_name, name_tokens
from .lexicon_en import (
    AGGREGATE_SUFFIXES,
    AGGREGATES,
    AND,
    COMMA,
    COMPARISONS,
    CONNECTORS,
    COUNT,
    EXCLUDE,
    FILLER,
    GROUP_BY,
    INTENTS,
    MEMBERS,
    OR,
    SCOPE_PREFIXES,
    SCOPE_SUFFIXES,
    SCOPE_WORDS,
    SUBJECT_WORDS,
    VALUE_OPENERS,
    longest_phrase,
    tokenize,
)

_NUMBER = re.compile(r"-?(?:\d+(?:\.\d+)?|\.\d+)")
_STRUCTURAL_STARTS = frozenset(
    phrase[0] for table in (COMPARISONS, CONNECTORS, INTENTS, GROUP_BY, AGGREGATES) for phrase in table
)
_BARE_NEGATION = ("not",)  # negates the next condition; it joins none, so it does not make a bracket a group
_MIXED = "the question mixes AND and OR; ask one at a time"
_EXCLUSION_UNDER_OR = "an exclusion under OR is not supported; an exclusion only narrows an AND"
# The grouping declines the matcher names: a bracket that is not one group of two or more conditions joined by one
# connective, brackets nested deeper than one level, an exclusion with its own connective (or an excluded group), and
# an exclusion with no condition before it.
BRACKET_NOT_A_GROUP = "bracket_not_a_group"
NESTING = "nesting_deeper_than_one_level"
EXCLUDED_GROUP = "excluded_group_not_served"
EXCLUSION_WITHOUT_BASE = "exclusion_without_base"
NAMED_DECLINES: Mapping[str, str] = {
    BRACKET_NOT_A_GROUP: "brackets must enclose two or more conditions joined by one connective",
    NESTING: "nesting deeper than one level",
    EXCLUDED_GROUP: "an exclusion clause with its own connective is not served",
    EXCLUSION_WITHOUT_BASE: "an exclusion needs a condition before it",
}
# The member list a 'which' / 'list' question asks for; a larger one gets the route's typed row_limit refusal.
MAX_MEMBERS = 100


@dataclass(frozen=True)
class BoundCall:
    """The EvaluateMetrics call the question binds to, the value spans it bound, and the segments it uses."""

    call: dict[str, Any]
    spans: tuple[str, ...]
    segments: tuple[GraphSegment, ...]


@dataclass(frozen=True)
class GraphDecline:
    """Why the question was not bound, and the graph segments it recognised (the Tier-2 hand-off)."""

    reason: str
    recognised: tuple[GraphSegment, ...] = ()
    code: str = ""  # one of NAMED_DECLINES, for a grouping decline; empty for every other


class _Refused(Exception):
    def __init__(self, reason: str, code: str = "") -> None:
        super().__init__(reason)
        self.reason, self.code = reason, code

    @classmethod
    def named(cls, code: str) -> _Refused:
        return cls(NAMED_DECLINES[code], code)


@dataclass(frozen=True)
class _Vocabulary:
    """The words the catalog itself contributes: class, schema, entity and dimension names."""

    class_words: Mapping[tuple[str, ...], str]
    schema_words: frozenset[str]
    entity_words: Mapping[tuple[str, ...], str]
    dimensions: Mapping[tuple[str, ...], str]
    numbered_names: frozenset[tuple[str, ...]]  # the names with a number among their words (revenue_2024)
    segment_names: Mapping[tuple[str, ...], set[str]]

    fixed_names: Mapping[tuple[str, ...], set[str]]
    presets: Mapping[tuple[str, ...], dict[str, str | None]]
    max_preset_words: int

    def segments_in(self, tokens: Sequence[str]) -> set[str]:
        names: set[str] = set()
        max_words = max(map(len, self.segment_names), default=0)
        i = 0
        while i < len(tokens):
            size, matched = longest_phrase(tokens, i, self.segment_names, max_words)
            if matched:
                names.update(matched)
            i += size or 1
        return names

    @classmethod
    def of(cls, catalog: GraphCatalog) -> _Vocabulary:
        # Only segments the caller may evaluate lend their names: one read only as part of a permitted metric must
        # not make its name a known word, or a decline would tell a hidden segment from a missing one. A permitted
        # metric lends its own value class.
        evaluable = [s for s in catalog.segments if catalog.can_evaluate(s)]
        class_words: dict[tuple[str, ...], str] = {}
        typed = [s for s in evaluable if s.value_parameter]
        for segment in typed:
            for name in (local_name(segment.value_class), segment.value_name):
                class_words.setdefault(name_tokens(name), segment.value_class)
        for metric in catalog.metrics:
            class_words.setdefault(name_tokens(local_name(metric.value_class)), metric.value_class)
        names = [n for s in typed for n in (s.name, *(p.name for p in s.parameters))]
        names += [n for m in catalog.metrics for n in (m.name, m.measure)]
        schema = {word for name in names for word in name_tokens(name)}
        numbered = {words for words in map(name_tokens, names) if any(map(_NUMBER.fullmatch, words))}
        entity_words: dict[tuple[str, ...], str] = {}
        for entity in catalog.entities:
            words = name_tokens(entity.name)
            entity_words[words] = entity_words[(*words[:-1], words[-1] + "s")] = entity.name
        dimensions = {name_tokens(d.split(".", 1)[-1]): d for e in catalog.entities for d in e.dimensions}
        segment_names: dict[tuple[str, ...], set[str]] = {}
        fixed_names: dict[tuple[str, ...], set[str]] = {}
        for segment in evaluable:
            target = segment_names if segment.value_parameter else fixed_names
            target.setdefault(name_tokens(segment.name), set()).add(segment.name)
        presets = _preset_phrases(evaluable)
        return cls(
            class_words,
            frozenset(schema),
            entity_words,
            dimensions,
            frozenset(numbered),
            segment_names,
            fixed_names,
            presets,
            max(map(len, presets), default=0),
        )


def _preset_phrases(segments: Sequence[GraphSegment]) -> dict[tuple[str, ...], dict[str, str | None]]:
    """Keep ambiguous spellings visible so binding cannot depend on catalog order."""
    phrases: dict[tuple[str, ...], dict[str, str | None]] = {}
    for segment in segments:
        for name, bindings in segment.preset_bindings.items():
            by_segment = phrases.setdefault(tuple(tokenize(name)), {})
            previous = by_segment.setdefault(segment.name, name)
            if previous is not None and segment.preset_bindings[previous] != bindings:
                by_segment[segment.name] = None
    return phrases


@dataclass
class _Condition:
    span: str
    values: frozenset[GraphValue]
    classes: list[str]
    exclude: bool
    join: str | None = None  # AND or OR from the condition before it; None for the first
    op: str | None = None
    threshold: str | None = None
    named_segment: str | None = None
    preset_names: dict[str, str | None] = field(default_factory=dict)
    fixed: set[str] = field(default_factory=set)


@dataclass
class _Bracket:
    """One outermost bracket: where it opens in the conditions and errors, and what it held when it closed."""

    start: int
    error_at: int
    excluded: bool
    connectives: int = 0
    nested: bool = False
    splits: bool = False  # it opens or closes inside a condition, or closes on a connective (a comma included)
    end: int | None = None

    @property
    def structural(self) -> bool:
        """Only a closed bracket with a connective inside is read as a group."""
        return self.end is not None and self.connectives > 0


@dataclass
class _Reading:
    """What the tokens said, in order: the conditions, how they join, the intent, the grouping and any errors."""

    conditions: list[_Condition] = field(default_factory=list)
    joins: set[str] = field(default_factory=set)
    intents: set[str] = field(default_factory=set)
    aggregates: set[str] = field(default_factory=set)
    words: frozenset[str] = frozenset()
    tokens: tuple[str, ...] = ()
    group_by: list[str] = field(default_factory=list)
    entities: set[str] = field(default_factory=set)
    named_classes: set[str] = field(default_factory=set)
    clause_start: int = 0
    value_span: tuple[int, int] = (0, 0)
    errors: list[str] = field(default_factory=list)
    pending_join: str | None = None
    pending_exclude: bool = False
    pending_classes: list[str] = field(default_factory=list)
    brackets: list[_Bracket] = field(default_factory=list)
    depth: int = 0
    term_end: int = -1  # the token after the last value or class word
    subject_end: int = -1  # the token after the subject a count or members intent opens ("how many of the YouTube ...")

    def extend_subject(self, i: int, size: int) -> None:
        if i == self.subject_end:
            self.subject_end = i + size

    def open_condition(self) -> _Condition | None:
        return self.conditions[-1] if self.conditions and self.conditions[-1].op is None else None

    def finish_clause(self, end: int, vocab: _Vocabulary) -> None:
        start_value, end_value = self.value_span
        if end_value <= self.clause_start:
            if vocab.segments_in(self.tokens[self.clause_start : end]):
                self.errors.append("a named segment needs a value")
            return
        names = vocab.segments_in(self.tokens[self.clause_start : start_value])
        names.update(vocab.segments_in(self.tokens[end_value:end]))
        if len(names) > 1:
            self.errors.append("a condition names several segments")
        elif names:
            self.conditions[-1].named_segment = names.pop()

    def connect(self, kind: str, phrase: tuple[str, ...]) -> None:
        if self.depth and kind != COMMA and phrase != _BARE_NEGATION:
            self.brackets[-1].connectives += 1
        if kind == EXCLUDE:
            self.pending_exclude = True
        elif kind == COMMA:
            self.pending_join = self.pending_join or COMMA
        elif self.conditions:
            if self.pending_join in (AND, OR) and self.pending_join != kind:
                self.joins.add(self.pending_join)
            self.pending_join = kind

    def value(self, span: str, values: frozenset[GraphValue]) -> None:
        join = None
        if self.conditions:
            if self.pending_join is None and not self.pending_exclude:
                self.errors.append(f"no 'and' or 'or' before {span!r}")
            join = OR if self.pending_join == OR else AND
            self.joins.add(join)
        self.conditions.append(_Condition(span, values, self.pending_classes, self.pending_exclude, join))
        self.pending_join, self.pending_exclude, self.pending_classes = None, False, []

    def open_bracket(self) -> None:
        if self.depth:
            self.brackets[-1].nested = True
        else:
            splits = self.open_condition() is not None
            self.brackets.append(_Bracket(len(self.conditions), len(self.errors), self.pending_exclude, splits=splits))
        self.depth += 1

    def close_bracket(self) -> None:
        if not self.depth:
            self.errors.append("unrecognised term ')'")
            return
        self.depth -= 1
        if not self.depth:
            bracket = self.brackets[-1]
            bracket.end = len(self.conditions)
            trailing = self.pending_join is not None or self.pending_exclude
            bracket.splits |= trailing or self.open_condition() is not None

    def class_word(self, entity_class: str) -> None:
        self.named_classes.add(entity_class)
        current = self.open_condition()
        (current.classes if current is not None else self.pending_classes).append(entity_class)

    def compare(self, op: str, phrase: str, number: str) -> None:
        current = self.open_condition()
        if current is None:
            self.errors.append(f"{phrase} {number} names no value")
            return
        current.op, current.threshold = op, number

    def finish(self) -> None:
        if self.pending_exclude:
            self.errors.append("an exclusion names no condition")
        # An aggregate question names its value without a threshold. A count or members question may too,
        # and takes the segment's default, as on SQL, except with any 'or': 'A or B' keeps its decline.
        if not self.aggregates and (OR in self.joins or not self.intents):
            self.errors.extend(f"no threshold for {c.span!r}" for c in self.conditions if c.op is None)
        if self.aggregates:  # an aggregate question is not grouped: its brackets keep the flat reading
            self.brackets = [_Bracket(b.start, b.error_at, b.excluded) for b in self.brackets]
        for bracket in reversed(self.brackets):  # the flat reading of a bracket that is not a group
            if not bracket.structural:
                self.errors.insert(bracket.error_at, "unrecognised term '('")
        self.brackets = [b for b in self.brackets if b.structural]


Step = Callable[[Sequence[str], int, _Vocabulary, LabelIndex, _Reading], int]


def _name_number(tokens: Sequence[str], i: int, vocab: _Vocabulary, labels: LabelIndex, reading: _Reading) -> int:
    """A number inside a name written in full ("revenue_2024") is a word of that name, not a threshold."""
    if not _NUMBER.fullmatch(tokens[i]):
        return 0
    return int(any(_written_around(tokens, i, name) for name in vocab.numbered_names))


def _written_around(tokens: Sequence[str], i: int, name: tuple[str, ...]) -> bool:
    starts = (i - k for k, word in enumerate(name) if word == tokens[i] and k <= i)
    return any(tuple(tokens[start : start + len(name)]) == name for start in starts)


def _comparison(tokens: Sequence[str], i: int, vocab: _Vocabulary, labels: LabelIndex, reading: _Reading) -> int:
    size, op = longest_phrase(tokens, i, COMPARISONS)
    if op is None:
        if _NUMBER.fullmatch(tokens[i]):
            reading.errors.append(f"threshold {tokens[i]} without a comparison")
            return 1
        return 0
    phrase = " ".join(tokens[i : i + size])
    if i + size < len(tokens) and _NUMBER.fullmatch(tokens[i + size]):
        reading.compare(op, phrase, tokens[i + size])
        return size + 1
    reading.errors.append(f"comparison {phrase!r} without a number")
    return size


def _connector(tokens: Sequence[str], i: int, vocab: _Vocabulary, labels: LabelIndex, reading: _Reading) -> int:
    size, kind = longest_phrase(tokens, i, CONNECTORS)
    if kind is not None:
        reading.finish_clause(i, vocab)
        reading.clause_start = i + size
        reading.connect(kind, tuple(tokens[i : i + size]))
    return size


def _intent(tokens: Sequence[str], i: int, vocab: _Vocabulary, labels: LabelIndex, reading: _Reading) -> int:
    size, aggregate = longest_phrase(tokens, i, AGGREGATES)
    if aggregate is not None:
        reading.aggregates.add(aggregate)
        return size
    size, kind = longest_phrase(tokens, i, INTENTS)
    if kind is not None:
        reading.intents.add(kind)
        reading.subject_end = i + size
    return size


def _group_by(tokens: Sequence[str], i: int, vocab: _Vocabulary, labels: LabelIndex, reading: _Reading) -> int:
    size, _ = longest_phrase(tokens, i, GROUP_BY)
    if not size:
        return 0
    named, dimension = longest_phrase(tokens, i + size, vocab.dimensions)
    if dimension is not None:
        reading.group_by.append(dimension)
        return size + named
    if i + size < len(tokens):
        reading.errors.append(f"unknown dimension {tokens[i + size]!r}")
        return size + 1
    reading.errors.append("a group-by names no dimension")
    return size


def _value(tokens: Sequence[str], i: int, vocab: _Vocabulary, labels: LabelIndex, reading: _Reading) -> int:
    size, values = labels.longest(tokens, i)
    fixed_size, fixed = longest_phrase(tokens, i, vocab.fixed_names, max(map(len, vocab.fixed_names), default=0))
    if fixed and fixed_size >= size:
        if not labels.complete or fixed_size == size:
            reading.errors.append("a fixed segment name needs an unambiguous, readable catalog")
        size, values = fixed_size, frozenset()
    if size:
        if i == reading.subject_end and (entity := vocab.entity_words.get(tuple(tokens[i : i + size]))):
            reading.entities.add(entity)
        reading.value(" ".join(tokens[i : i + size]), values)
        if fixed and size == fixed_size:
            reading.conditions[-1].fixed = fixed
        reading.value_span = (i, i + size)
        reading.term_end = i + size
        reading.extend_subject(i, size)
    return size


def _preset_value(tokens: Sequence[str], i: int, vocab: _Vocabulary, labels: LabelIndex, reading: _Reading) -> int:
    """A segment's exact preset immediately before its value, including ordinary filler such as 'fans of'."""
    size, names = longest_phrase(tokens, i, vocab.presets, vocab.max_preset_words)
    if not names:
        return 0
    matched = tuple(tokens[i : i + size])
    if any(word in _STRUCTURAL_STARTS or not word.isalpha() for word in matched):
        reading.errors.append("a governed preset overlaps a comparison, connective or read intent")
        return size
    value_size = _value(tokens, i + size, vocab, labels, reading)
    if value_size:
        reading.conditions[-1].preset_names = names
    else:
        reading.errors.append("a governed preset needs its value immediately afterwards")
    return size + value_size


def _bracket(tokens: Sequence[str], i: int, vocab: _Vocabulary, labels: LabelIndex, reading: _Reading) -> int:
    """After _value: a stored label is matched from its first word, so it takes its own brackets first."""
    if tokens[i] == "(":
        reading.open_bracket()
    elif tokens[i] == ")":
        reading.close_bracket()
    else:
        return 0
    return 1


def _word(tokens: Sequence[str], i: int, vocab: _Vocabulary, labels: LabelIndex, reading: _Reading) -> int:
    size, entity_class = longest_phrase(tokens, i, vocab.class_words)
    if entity_class is not None:
        reading.class_word(entity_class)
        reading.term_end = i + size
        reading.extend_subject(i, size)
        return size
    size, entity = longest_phrase(tokens, i, vocab.entity_words)
    if entity is not None:
        if not _segment_word_in_a_condition(tokens[i : i + size], i, vocab, reading):
            reading.entities.add(entity)
        return size
    if tokens[i] in SUBJECT_WORDS:
        reading.extend_subject(i, 1)
    if tokens[i] in SCOPE_WORDS and reading.aggregates:
        return 1  # "of any household": only an aggregate question has a scope
    return 1 if tokens[i] in vocab.schema_words or tokens[i] in FILLER else 0


def _segment_word_in_a_condition(words: Sequence[str], i: int, vocab: _Vocabulary, reading: _Reading) -> bool:
    """Whether entity words right after a value or class word are a segment's own ("YouTube app affinity").

    Never in the subject a count or members question opens: "how many YouTube affinity" counts affinity.
    """
    return i == reading.term_end and i != reading.subject_end and set(words) <= vocab.schema_words


_STEPS: tuple[Step, ...] = (
    _name_number,
    _comparison,
    _connector,
    _intent,
    _group_by,
    _value,
    _preset_value,
    _bracket,
    _word,
)


def _read(tokens: Sequence[str], vocab: _Vocabulary, labels: LabelIndex) -> _Reading:
    reading, i = _Reading(words=frozenset(tokens), tokens=tuple(tokens)), 0
    # A connector inside a complete segment name belongs to that name. A stored label spanning it still wins.
    connector_names = {
        words: names
        for words, names in vocab.segment_names.items()
        if len(words) > 1 and any((w,) in CONNECTORS for w in words)
    }
    max_words = max(map(len, connector_names), default=0)
    while i < len(tokens):
        name_size, _ = longest_phrase(tokens, i, connector_names, max_words)
        if name_size:
            label_size, _ = labels.longest(tokens, i)
            i += _value(tokens, i, vocab, labels, reading) if label_size >= name_size else name_size
            continue
        size = next((n for n in (step(tokens, i, vocab, labels, reading) for step in _STEPS) if n), 0)
        if not size:
            reading.errors.append(f"unrecognised term {tokens[i]!r}")
        i += size or 1
    reading.finish_clause(len(tokens), vocab)
    reading.finish()
    return reading


def bind(question: str, catalog: GraphCatalog, labels: LabelIndex) -> BoundCall | GraphDecline:
    """The one EvaluateMetrics call ``question`` asks over ``catalog``, or why there is none."""
    if not catalog.segments:
        return GraphDecline("the namespace has no graph segments")
    vocabulary = _Vocabulary.of(catalog)
    reading = _read(tokenize(question), vocabulary, labels)
    try:
        call, segments = _call(reading, catalog, vocabulary)
    except _Refused as refused:
        return GraphDecline(refused.reason, _recognised(reading, catalog), refused.code)
    if any(_could_name_missing(c, labels.missing, bool(reading.aggregates)) for c in reading.conditions):
        return GraphDecline("the matching graph labels could not all be read")
    return BoundCall(call, tuple(c.span for c in reading.conditions), segments)


def _could_name_missing(condition: _Condition, missing: tuple[GraphSegment, ...], aggregate: bool) -> bool:
    """Use the same named class and segment constraints as the IRI lookup; aggregates bind by class alone."""
    named = None if aggregate else condition.named_segment
    return any(
        (not named or segment.name == named) and (not condition.classes or segment.value_class in condition.classes)
        for segment in missing
    )


def _recognised(reading: _Reading, catalog: GraphCatalog) -> tuple[GraphSegment, ...]:
    """The segments a decline hands to Tier 2: none when a value is the only graph word among unread ones."""
    unread = any(error.startswith("unrecognised term") for error in reading.errors)
    if unread and not (reading.entities or reading.named_classes):
        return ()
    names = {v.segment for c in reading.conditions for v in _of_named_class(c) or c.values}
    recognised = (s for s in catalog.segments if s.name in names or s.value_class in reading.named_classes)
    return tuple(s for s in recognised if catalog.can_evaluate(s))


def _call(
    reading: _Reading, catalog: GraphCatalog, vocabulary: _Vocabulary
) -> tuple[dict[str, Any], tuple[GraphSegment, ...]]:
    if reading.errors:
        raise _Refused(reading.errors[0])
    if not reading.conditions:
        raise _Refused("the question names no graph value")
    if reading.aggregates:
        if any(c.fixed for c in reading.conditions):
            raise _Refused("a fixed segment is not an aggregate filter value")
        if any(c.preset_names for c in reading.conditions):
            raise _Refused("an aggregate does not apply a segment preset")
        return _aggregate_call(reading, catalog, vocabulary), ()
    shape = _shape(reading)
    read = _single_intent(reading)
    bound = [_condition_call(c, catalog) for c in reading.conditions]
    entity = _entity(reading, [s for s, _ in bound], catalog)
    call: dict[str, Any] = {"entity": entity.name}
    if read == COUNT:
        call["metrics"] = [MEMBER_COUNT]
    if shape.groups or shape.logic == OR:
        call["segmentLogic"] = shape.logic.upper()
    call["segments"] = [bound[i][1] for i in shape.top]
    if shape.groups:
        call["segmentGroups"] = [
            {"logic": logic.upper(), "segments": [bound[i][1] for i in members]} for logic, members in shape.groups
        ]
    if read == MEMBERS:
        call |= {"read": MEMBERS, "maxMembers": MAX_MEMBERS}
    call |= _grouping(reading.group_by, read, entity)
    return call, tuple(s for s, _ in bound)


def _aggregate_call(reading: _Reading, catalog: GraphCatalog, vocabulary: _Vocabulary) -> dict[str, Any]:
    """Aggregate one saved metric over every member's records for a value supplied as the call's filter.

    "What is the average YouTube app affinity score?" names AVG and the value youtube (an App): the metric is the one
    AVG metric whose filter field takes App values, and the call filters that field to youtube, with no segment.
    """
    if reading.intents:
        raise _Refused("the question asks for members, not one aggregate value; ask one at a time")
    if len(reading.aggregates) > 1:
        raise _Refused(f"the question names {len(reading.aggregates)} aggregates; ask one at a time")
    if reading.group_by:
        raise _Refused("an aggregate question is not grouped")
    if len(reading.conditions) != 1:
        raise _Refused("an aggregate question names one value")
    (condition,) = reading.conditions
    if condition.exclude or condition.op is not None:
        raise _Refused(f"an aggregate question takes no threshold or exclusion ({condition.span!r})")
    iri, segment_names = _single_value(condition)
    (aggregate,) = reading.aggregates
    value_class = next(v.entity_class for v in _of_named_class(condition))
    segments = [s for s in catalog.segments if s.name in segment_names]
    entity = _entity(reading, segments, catalog)
    metric = _aggregate_metric(
        catalog, reading, aggregate=aggregate, value_class=value_class, entity_id=entity.entity_id, span=condition.span
    )
    if not _asks_the_value(list(reading.tokens), metric, condition.span, vocabulary.entity_words):
        raise _Refused(
            "an aggregate answers only a question that asks for the value itself, such as"
            " 'What is the average YouTube app affinity score?'"
        )
    filters = [{"dimension": metric.filter_field, "operator": "equals", "values": [iri]}]
    return {"entity": entity.name, "metrics": [metric.name], "filters": filters}


def _aggregate_metric(
    catalog: GraphCatalog, reading: _Reading, *, aggregate: str, value_class: str, entity_id: str, span: str
) -> GraphMetric:
    """The one saved metric of the aggregate, over the value's class, for the entity, measuring what the question names.

    The measure must be named, so a question that names none (or another) is not answered with a score.
    """
    matching = [
        m
        for m in catalog.metrics
        if (m.aggregate, m.value_class, m.entity_id) == (aggregate, value_class, entity_id)
        and m.measure
        and set(name_tokens(m.measure)) <= reading.words
    ]
    if not matching:
        raise _Refused(f"no saved {aggregate} metric of {span!r} measures what the question names")
    if len(matching) > 1:
        raise _Refused(f"several saved {aggregate} metrics take {span!r}: {', '.join(m.name for m in matching)}")
    return matching[0]


def _asks_the_value(tokens: list[str], metric: GraphMetric, span: str, entities: Mapping[tuple[str, ...], str]) -> bool:
    """The value allow rule (lexicon_en.VALUE_OPENERS): the question asks for this metric's value of ``span`` only.

    The value words may only be the value's own, its class's and the metric's name words, so "min score" or
    "households" in them declines.
    """
    rest = _after_opener(tokens)
    if not rest or (rest[0],) not in AGGREGATES:
        return False
    measure, rest = list(name_tokens(metric.measure)), rest[1:]
    if rest[: len(measure)] == measure and rest[len(measure) : len(measure) + 1] == ["of"]:
        body = rest[len(measure) + 1 :]
        phrase, tail = _split_scope(body[1:] if body[:1] == ["the"] else body, entities)
    else:
        at = next((k for k in range(len(rest)) if rest[k : k + len(measure)] == measure), None)
        if at is None:
            return False
        phrase, tail = rest[:at], rest[at + len(measure) :]
    value = set(span.split())
    own = set(name_tokens(metric.name)) | set(name_tokens(local_name(metric.value_class))) | value
    allowed = own - set(measure) - AGGREGATE_SUFFIXES
    return bool(phrase) and value <= set(phrase) <= allowed and _is_scope(tail, entities)


def _after_opener(tokens: list[str]) -> list[str]:
    opener = next(o for o in VALUE_OPENERS if tuple(tokens[: len(o)]) == o)  # () always matches
    rest = tokens[len(opener) :]
    return rest[1:] if rest[:1] == ["the"] else rest


def _is_scope(tail: list[str], entities: Mapping[tuple[str, ...], str]) -> bool:
    if not tail:
        return True
    prefixed = any(tail[: len(p)] == list(p) and tuple(tail[len(p) :]) in entities for p in SCOPE_PREFIXES)
    return prefixed or any(tail == [*e, *s] for e in entities for s in SCOPE_SUFFIXES)


def _split_scope(body: list[str], entities: Mapping[tuple[str, ...], str]) -> tuple[list[str], list[str]]:
    at = next(j for j in range(len(body) + 1) if j == len(body) or (body[j:] and _is_scope(body[j:], entities)))
    return body[:at], body[at:]


@dataclass(frozen=True)
class _Shape:
    """How the conditions combine: ``logic`` over the top-level conditions ``top`` and the ``groups``."""

    logic: str
    top: tuple[int, ...]
    groups: tuple[tuple[str, tuple[int, ...]], ...] = ()


def _shape(reading: _Reading) -> _Shape:
    if reading.brackets:
        return _bracketed(reading)
    if {AND, OR} <= reading.joins and any(c.exclude for c in reading.conditions):
        return _unbracketed(reading)
    return _Shape(_logic(reading), tuple(range(len(reading.conditions))))


def _unbracketed(reading: _Reading) -> _Shape:
    """Positives joined by 'or', then exclusions each with its own negation, read as (A or B) and not C..."""
    conditions = reading.conditions
    if conditions[0].exclude:
        raise _Refused.named(EXCLUSION_WITHOUT_BASE)
    first = next(i for i, c in enumerate(conditions) if c.exclude)
    if conditions[first].join == OR:  # "A or not B and C": an exclusion under OR declines as mixed connectives
        raise _Refused(_MIXED)
    if any(not c.exclude or c.join == OR for c in conditions[first + 1 :]):
        raise _Refused.named(EXCLUDED_GROUP)
    if {c.join for c in conditions[1:first]} != {OR}:
        raise _Refused(_MIXED)
    return _Shape(AND, tuple(range(first, len(conditions))), ((OR, tuple(range(first))),))


@dataclass(frozen=True)
class _Item:
    """One top-level item: a condition (``logic`` None) or a bracketed group with its own logic."""

    join: str | None
    members: tuple[int, ...]
    logic: str | None = None


def _bracketed(reading: _Reading) -> _Shape:
    """Each bracket is one group of one connective, one level deep; the top level has one connective."""
    conditions = reading.conditions
    items = _items(reading)
    if conditions[items[0].members[0]].exclude:
        raise _Refused.named(EXCLUSION_WITHOUT_BASE)
    excluded = [item.logic is None and conditions[item.members[0]].exclude for item in items]
    for k in range(1, len(items)):
        # "(A or B) but not C or D" / "... and D": the exclusion clause has its own connective; a group is positive
        if any(excluded[:k]) and (items[k].join == OR or items[k].logic is None and not excluded[k]):
            raise _Refused.named(EXCLUDED_GROUP)
    joins = {item.join for item in items[1:]}
    if len(joins) > 1:
        raise _Refused(_MIXED)
    logic = joins.pop() if joins else items[0].logic or AND
    if logic == OR and any(excluded):
        raise _Refused(_EXCLUSION_UNDER_OR)
    top = tuple(i for item in items if item.logic in (None, logic) for i in item.members)
    groups = tuple((item.logic, item.members) for item in items if item.logic not in (None, logic))
    return _Shape(logic, top, groups)  # a group with the top level's own logic is flat


def _items(reading: _Reading) -> list[_Item]:
    conditions, items, at = reading.conditions, [], 0
    for bracket in reading.brackets:
        items.extend(_Item(conditions[i].join, (i,)) for i in range(at, bracket.start))
        items.append(_group(reading, bracket))
        at = bracket.end or bracket.start
    items.extend(_Item(conditions[i].join, (i,)) for i in range(at, len(conditions)))
    return items


def _group(reading: _Reading, bracket: _Bracket) -> _Item:
    if bracket.nested:
        raise _Refused.named(NESTING)
    if bracket.excluded:  # "not (A or B)": an excluded group is not served
        raise _Refused.named(EXCLUDED_GROUP)
    members = tuple(range(bracket.start, bracket.end or bracket.start))
    conditions = [reading.conditions[i] for i in members]
    joins = {c.join for c in conditions[1:]}
    # Each connective inside joins two of its conditions: none leads, trails, or ties it to a condition outside.
    if bracket.splits or len(conditions) < 2 or len(joins) != 1 or bracket.connectives != len(conditions) - 1:
        raise _Refused.named(BRACKET_NOT_A_GROUP)
    if conditions[0].exclude:
        raise _Refused.named(EXCLUSION_WITHOUT_BASE)
    logic = joins.pop() or AND
    if logic == OR and any(c.exclude for c in conditions):
        raise _Refused(_EXCLUSION_UNDER_OR)
    return _Item(conditions[0].join, members, logic)


def _logic(reading: _Reading) -> str:
    if {AND, OR} <= reading.joins:
        raise _Refused(_MIXED)
    logic = OR if OR in reading.joins else AND
    excluded = [c for c in reading.conditions if c.exclude]
    if excluded and logic == OR:
        raise _Refused(_EXCLUSION_UNDER_OR)
    if len(excluded) == len(reading.conditions):
        raise _Refused("an exclusion without an included segment")
    return logic


def _single_intent(reading: _Reading) -> str:
    if not reading.intents:
        raise _Refused("no count or members intent ('how many', 'which')")
    if len(reading.intents) > 1:
        raise _Refused("both a count and a members intent")
    return next(iter(reading.intents))


def _of_named_class(condition: _Condition) -> frozenset[GraphValue]:
    if not condition.classes:
        return condition.values
    return frozenset(v for v in condition.values if v.entity_class in condition.classes)


def _single_value(condition: _Condition, named_segment: str | None = None) -> tuple[str, set[str]]:
    """The one IRI the condition names, and the segments it was read for."""
    values = _of_named_class(condition)
    if not values:
        raise _Refused(f"{condition.span!r} is not a value of the class named beside it")
    if named_segment:
        values = frozenset(v for v in values if v.segment == named_segment)
        if not values:
            raise _Refused(f"no named segment takes {condition.span!r}")
    classes = {v.entity_class for v in values}
    if len(classes) > 1:
        raise _Refused(f"{condition.span!r} is ambiguous: it names values of {len(classes)} classes; name the class")
    iris = {v.iri for v in values}
    if len(iris) > 1:
        raise _Refused(f"{condition.span!r} is ambiguous: it names multiple values")
    return iris.pop(), {v.segment for v in values}


def _condition_call(condition: _Condition, catalog: GraphCatalog) -> tuple[GraphSegment, dict[str, Any]]:
    if condition.fixed:
        return _fixed_call(condition, catalog)
    iri, segment_names = _single_value(condition, condition.named_segment)
    candidates = [s for s in catalog.segments if s.name in segment_names and catalog.can_evaluate(s)]
    if not candidates:  # its values are read only as part of a permitted metric
        raise _Refused(f"no segment counts {condition.span!r}")
    if condition.preset_names:
        segment, written = _preset_threshold(condition, candidates)
    else:
        segment = _segment_for(condition, candidates)
        written = condition.threshold if condition.op is not None else str(segment.threshold_parameter.default)
    threshold = _threshold(segment.threshold_parameter, written or "")
    entry: dict[str, Any] = {
        "segment": segment.name,
        "params": {segment.value_name: iri, segment.threshold_parameter.name: threshold},
    }
    if condition.exclude:
        entry["polarity"] = "exclude"
    return segment, entry


def _fixed_call(condition: _Condition, catalog: GraphCatalog) -> tuple[GraphSegment, dict[str, Any]]:
    """A fixed segment already owns its target; only its named numeric threshold can be bound."""
    if len(condition.fixed) != 1 or condition.named_segment or condition.classes:
        raise _Refused("a fixed condition needs exactly one segment name")
    segment = next(s for s in catalog.segments if s.name in condition.fixed and catalog.can_evaluate(s))
    parameter = segment.threshold_parameter
    if condition.preset_names:
        _, raw = _preset_threshold(condition, [segment])
    elif condition.op is not None and condition.op != parameter.operator:
        raise _Refused(f"{segment.name} compares with {parameter.operator!r}")
    else:
        raw = condition.threshold or str(parameter.default)
    entry: dict[str, Any] = {"segment": segment.name, "params": {parameter.name: _threshold(parameter, raw)}}
    if condition.exclude:
        entry["polarity"] = "exclude"
    return segment, entry


def _preset_threshold(condition: _Condition, candidates: list[GraphSegment]) -> tuple[GraphSegment, str]:
    matching = [s for s in candidates if s.name in condition.preset_names]
    if len(matching) != 1 or condition.op is not None:
        raise _Refused("a preset needs one matching segment and no competing threshold")
    (segment,) = matching
    spelling = condition.preset_names[segment.name]
    if spelling is None:
        raise _Refused("this preset spelling is ambiguous for the selected segment")
    bindings = segment.preset_bindings[spelling]
    threshold = segment.threshold_parameter.name
    if set(bindings) != {threshold}:
        raise _Refused("this graph preset does not bind just its threshold")
    return segment, str(bindings[threshold])


def _segment_for(condition: _Condition, candidates: list[GraphSegment]) -> GraphSegment:
    """The one segment of the condition's value that compares as it does.

    No comparison ("fans of Streamflix", "Streamflix and sports") is the strict '>' segment at its default
    threshold, as SQL's fragment reads it.
    """
    op = condition.op or ">"
    matching = [s for s in candidates if s.threshold_parameter.operator == op]
    if condition.op is None:
        matching = [s for s in matching if s.threshold_parameter.default is not None]
        if not matching:
            raise _Refused(f"no threshold for {condition.span!r}")
    if not matching:
        declared = "; ".join(f"{s.name} compares with {s.threshold_parameter.operator!r}" for s in candidates)
        raise _Refused(f"{declared}, not {condition.op!r} ({condition.span!r})")
    if len(matching) > 1:
        names = ", ".join(s.name for s in matching)
        raise _Refused(f"{condition.span!r} {op} fits several segments: {names}")
    return matching[0]


def _threshold(parameter: Parameter, raw: str) -> float:
    number = Decimal(raw)
    wire_number = float(number)
    if not math.isfinite(wire_number):  # the call carries it as a JSON number, which has no infinity
        raise _Refused(f"threshold {raw} is too large for {parameter.name}")
    low, high = parameter.minimum, parameter.maximum
    if (low is not None and number < low) or (high is not None and number > high):
        bounds = f"{'' if low is None else low}..{'' if high is None else high}"
        raise _Refused(f"threshold {raw} is outside {parameter.name}'s bounds {bounds}")
    if Decimal(str(wire_number)) != number:
        raise _Refused(f"threshold cannot be represented precisely for {parameter.name}")
    return wire_number


def _entity(reading: _Reading, segments: list[GraphSegment], catalog: GraphCatalog) -> GraphEntity:
    names = {s.entity for s in segments}
    if len(names) != 1:
        raise _Refused(f"the conditions select different entities: {', '.join(sorted(names))}")
    name = names.pop()
    if reading.entities - {name}:
        raise _Refused(f"the question asks about {', '.join(sorted(reading.entities))}; the segments select {name}")
    return next(e for e in catalog.entities if e.name == name)


def _grouping(group_by: list[str], read: str, entity: GraphEntity) -> dict[str, Any]:
    if not group_by:
        return {}
    if read == MEMBERS:
        raise _Refused("a members read is not grouped")
    if len(set(group_by)) != len(group_by):
        raise _Refused("the question groups by the same dimension twice")
    undeclared = [d for d in group_by if d not in entity.dimensions]
    if undeclared:
        raise _Refused(f"{entity.name} has no dimension {undeclared[0]!r}")
    return {"groupBy": [{"field": d} for d in group_by]}
