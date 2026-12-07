# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One level of grouping in a question, read deterministically.

Only two new shapes are read here; every other sentence goes to the flat matcher unchanged, so its answer or
decline is exactly today's:

- an OR of conditions followed by an exclusion clause ("A or B but not C", "A or B except C"): the positives
  form one OR group and the exclusion is an excluded top-level condition of an AND call;
- explicit brackets that contain a connective ("(A or B) and not C", "(A and not B) or C"). A bracket inside a
  stored value is part of the value ("Arts (and Crafts)"): the value matcher merges it first, so it is never
  read as structure; brackets without a connective keep today's reading.

Each condition is the flat matcher's reading of its own clause; this module only decides how the clauses
combine, and declines by name what the note does not serve.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from coa_serve.tier1.matcher.base import MatchDecline, MatchResult
from coa_serve.tier1.metric_types import Condition, ConditionGroup, Polarity, ResolvedCall

AMBIGUOUS = "ambiguous_combination: positive conditions that mix 'and' and 'or' need brackets"
EXCLUDED_GROUP = "excluded_group_not_served: an exclusion clause with its own connective is not served"
NEGATED_BRACKET = "excluded_group_not_served: a negated group is not served"
NO_BASE = "exclusion_without_base: an exclusion needs a condition before it"
NOT_A_GROUP = "bracket_not_a_group: brackets must enclose two or more conditions joined by one connective"
SPLIT_IN_CLAUSE = "ambiguous_combination: a split by a dimension goes before the question ('By DMA, …')"
FLAT_GROUP = "bracket_not_a_group: a group joined like the rest of the question is a flat question"


class Mark(StrEnum):
    """What a token is to the grouping reader; ``WORD`` is part of a clause."""

    WORD = "word"
    OR = "or"
    AND = "and"
    BUT = "but"  # a contrastive coordinator ("but") that is neither 'and' nor 'or'
    NOT = "not"  # a negator or exclusion word ("not", "never", "except", "excluding")


@dataclass(frozen=True)
class Token:
    """One sentence word as the reader sees it: its words for a clause, its mark, its brackets."""

    raw: str  # the word as written, brackets included
    mark: Mark
    opens: int = 0  # "(" before the word, outside any value
    closes: int = 0  # ")" after the word, outside any value
    contrast: bool = False  # an exclusion word that is itself a connective ("except", "excluding")
    value: bool = False  # a known stored value as one word ("Arts (and Crafts)"): passed to its clause as written


@dataclass
class _Clause:
    words: list[str]
    excluded: bool
    own_negation: bool
    joined_by: Mark | None  # the connective before it
    bracket: int | None  # the bracket it sits in


def shape(tokens: list[Token]) -> bool:
    """Whether the sentence is one of the two new shapes; anything else is read flat, as today."""
    first_or = next((i for i, t in enumerate(tokens) if t.mark is Mark.OR), None)
    if any(_bracket_has_connective(tokens, i) for i, t in enumerate(tokens) if t.opens):
        return True
    if first_or is None:
        return False
    for i, t in enumerate(tokens):
        if t.mark is not Mark.NOT:
            continue
        clause_exclusion = t.contrast or (i > 0 and tokens[i - 1].mark is Mark.BUT)
        if i > first_or and clause_exclusion:
            return True  # "A or B but not C", "A or B except C"
        if i < first_or and any(u.mark is Mark.BUT for u in tokens[i + 1 : first_or]):
            return True  # "not C, but A or B": an exclusion before its base (declined by name)
    return False


def _bracket_has_connective(tokens: list[Token], start: int) -> bool:
    depth = 0
    for t in tokens[start:]:
        depth += t.opens
        if t.mark in (Mark.OR, Mark.AND) and depth:
            return True
        depth -= t.closes
        if depth <= 0:
            return False
    return False


def read(tokens: list[Token], flat: Callable[[str], MatchResult]) -> MatchResult:
    """The grouped reading of a sentence ``shape`` admitted, or a named decline."""
    clauses = _clauses(tokens)
    if isinstance(clauses, MatchDecline):
        return clauses
    if not clauses[0].words or clauses[0].excluded or clauses[0].bracket is not None:
        reason = NO_BASE if clauses[0].excluded else "no question before the conditions"
        return MatchDecline(reason, final=True)
    head = flat(" ".join(clauses[0].words))  # the scaffolding ("how many households have"), maybe a condition
    if isinstance(head, MatchDecline):
        return _final(head)
    if len(head.conditions) > 1:
        return MatchDecline(AMBIGUOUS, final=True)
    bound = [(_Clause([], False, False, None, None), c) for c in head.conditions]
    for clause in clauses[1:]:
        cond = _clause_condition(clause, flat)
        if isinstance(cond, MatchDecline):
            return cond
        bound.append((clause, cond))
    if not head.conditions and bound and bound[0][0].excluded and bound[0][0].bracket is None:
        return MatchDecline(NO_BASE, final=True)  # "not C, but A or B": the exclusion comes before any condition
    groups: dict[int, list[tuple[_Clause, Condition]]] = {}
    top: list[tuple[_Clause, Condition]] = []
    for clause, cond in bound:
        (groups.setdefault(clause.bracket, []) if clause.bracket is not None else top).append((clause, cond))
    return _bracketed(head, top, groups) if groups else _or_then_exclusion(head, top)


def _clause_condition(clause: _Clause, flat: Callable[[str], MatchResult]) -> Condition | MatchDecline:
    """The one condition a clause reads as, with the clause's polarity; any other reading declines, final."""
    result = flat(" ".join(clause.words))
    if isinstance(result, MatchDecline):
        return _final(result)
    if result.group_by is not None:
        return MatchDecline(SPLIT_IN_CLAUSE, final=True)
    if len(result.conditions) != 1:
        return MatchDecline(AMBIGUOUS, final=True)
    (cond,) = result.conditions
    polarity = Polarity.EXCLUDE if clause.excluded else Polarity.INCLUDE
    return Condition(cond.metric, params=cond.params, polarity=polarity)


def _final(decline: MatchDecline) -> MatchDecline:
    """A clause's decline as the grouped sentence's: final, so no plugin answers a flat reading of it (D874SQL-1)."""
    return MatchDecline(decline.reason, final=True, metrics=decline.metrics)


def _clauses(tokens: list[Token]) -> list[_Clause] | MatchDecline:
    """Split the sentence at connectives, negators and brackets; the first clause is the question's scaffolding."""
    splitter = _Splitter()
    for t in tokens:
        refused = splitter.take(t)
        if refused is not None:
            return refused
    splitter.end_clause()
    return MatchDecline(NOT_A_GROUP, final=True) if splitter.depth else splitter.out


class _Splitter:
    """The clause split, one token at a time: where each clause starts, its bracket, negation and connective."""

    def __init__(self) -> None:
        self.out: list[_Clause] = []
        self.current: _Clause | None = None
        self.depth, self.brackets = 0, 0
        self.bracket: int | None = None
        self.join: Mark | None = None
        self.negate = False

    def take(self, t: Token) -> MatchDecline | None:
        if t.opens:
            refused = self.open(t.opens)
            if refused is not None:
                return refused
        if t.mark is Mark.WORD:
            self.word(t.raw if t.value else t.raw.strip("()"))
        elif (refused := self.connective(t)) is not None:
            return refused
        if t.closes:
            self.end_clause()
            self.depth -= t.closes
            self.bracket = None
        return None

    def open(self, n: int) -> MatchDecline | None:
        if self.negate and self.current is None:
            return MatchDecline(NEGATED_BRACKET, final=True)  # "not (A or B)"
        self.end_clause()
        self.depth += n
        if self.depth > 1:
            return MatchDecline("nesting deeper than one level", final=True)
        self.brackets += 1
        self.bracket = self.brackets
        return None

    def word(self, text: str) -> None:
        if self.current is None:
            self.current = _Clause([], self.negate, self.negate, self.join, self.bracket)
            self.negate, self.join = False, None
        self.current.words.append(text)

    def connective(self, t: Token) -> MatchDecline | None:
        self.end_clause()
        if t.mark is Mark.NOT:
            if self.negate:  # "but not never C": two negators on one clause, as the flat matcher refuses
                return MatchDecline(f"double negation ({t.raw!r}) is not supported", final=True)
            self.negate = True
            self.join = self.join or (Mark.BUT if t.contrast else None)
        elif self.join is None or t.mark is not Mark.BUT:
            self.join = t.mark
        return None

    def end_clause(self) -> None:
        if self.current is not None:
            self.out.append(self.current)
            self.current = None


def _or_then_exclusion(head: ResolvedCall, top: list[tuple[_Clause, Condition]]) -> MatchResult:
    """'A or B but not C': the positives as one OR group, each exclusion an excluded top-level condition."""
    positives = [(c, cond) for c, cond in top if not c.excluded]
    excluded = [(c, cond) for c, cond in top if c.excluded]
    seen_exclusion = False
    for clause, _ in top:
        if clause.excluded and seen_exclusion and clause.joined_by is not Mark.AND:
            return MatchDecline(EXCLUDED_GROUP, final=True)  # "but not C or not D"
        if clause.excluded:
            seen_exclusion = True
        elif seen_exclusion:
            # "but not C or D", "except C and D": the exclusion clause has its own connective
            return MatchDecline(EXCLUDED_GROUP if clause.joined_by in (Mark.OR, Mark.AND) else AMBIGUOUS, final=True)
    joins = {c.joined_by for c, _ in positives[1:]}
    if joins != {Mark.OR}:
        return MatchDecline(AMBIGUOUS, final=True)
    group = ConditionGroup("OR", tuple(cond for _, cond in positives))
    return _call(head, tuple(cond for _, cond in excluded), (group,), "AND")


def _bracketed(
    head: ResolvedCall, top: list[tuple[_Clause, Condition]], groups: dict[int, list[tuple[_Clause, Condition]]]
) -> MatchResult:
    """Explicit brackets: each bracket is a group of one connective; the rest is joined by one other connective."""
    built: list[ConditionGroup] = []
    outer: set[Mark] = set()
    for members in groups.values():
        joins = {c.joined_by for c, _ in members[1:]}
        if len(members) < 2 or len(joins) != 1 or joins - {Mark.OR, Mark.AND}:
            return MatchDecline(NOT_A_GROUP, final=True)
        logic = "OR" if joins == {Mark.OR} else "AND"
        if logic == "OR" and any(c.excluded for c, _ in members):
            return MatchDecline(EXCLUDED_GROUP, final=True)
        built.append(ConditionGroup(logic, tuple(cond for _, cond in members)))
        if members[0][0].joined_by is not None:
            outer.add(members[0][0].joined_by)
    outer |= {c.joined_by for c, _ in top if c.joined_by is not None}
    outer = {Mark.AND if m is Mark.BUT else m for m in outer}
    if len(outer) > 1:
        return MatchDecline(AMBIGUOUS, final=True)
    logic = "OR" if outer == {Mark.OR} else "AND"
    if any(g.logic == logic for g in built):
        return MatchDecline(FLAT_GROUP, final=True)
    return _call(head, tuple(cond for _, cond in top), tuple(built), logic)


def _call(
    head: ResolvedCall, conditions: tuple[Condition, ...], groups: tuple[ConditionGroup, ...], logic: str
) -> ResolvedCall:
    return ResolvedCall(
        space=head.space,
        conditions=conditions,
        read=head.read,
        measure=head.measure,
        measure_params=head.measure_params,
        group_by=head.group_by,
        logic=logic,
        groups=groups,
    )
