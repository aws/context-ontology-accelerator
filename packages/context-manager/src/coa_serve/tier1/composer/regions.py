# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Whether a question's condition and a governed metric's own filter can hold of one member.

A segment compares fields (``Constraint``): ``country = :country``, ``amount > :minAmount``, ``country = 'USA'``. A
condition and a metric filter that compare the same field leave no member exactly when their comparisons cannot hold
together (an included condition) or when the filter's comparisons all imply the condition's (an excluded one). That is
decided here on the comparisons' values, with each segment's own operator and a threshold the question leaves out
taken at its default, instead of by the names of the segments.

A member's own field holds one value, so two comparisons on it are about one thing. A comparison on a fact dataset is
about a row of that dataset: a member may have a row for each, so two included conditions on it never exclude each
other, and an excluded one removes the metric's members only when one segment's rows all satisfy it.

Every answer is ``True`` (no member is left), ``False`` (some member is left) or ``None`` (not decidable from the
values at hand: an unknown value, an unequal or unordered comparison): the caller refuses rather than guess.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from coa_serve.tier1.matcher_catalog import SegmentTerms
from coa_serve.tier1.metric_types import Op
from coa_serve.tier1.values import normalize_label

Value = Decimal | str


@dataclass(frozen=True)
class Atom:
    """One comparison with its value known (``value``) or not (None)."""

    hop: str | None
    field: str
    op: Op
    value: Value | None


def value_of(raw: object) -> Value | None:
    """A stored, stated or default value in the form comparisons use: a number, or a folded text."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return str(raw).lower()
    if isinstance(raw, int | float | Decimal):
        try:
            return Decimal(str(raw))
        except InvalidOperation:
            return None
    return normalize_label(str(raw))


def atoms(terms: SegmentTerms, params: Mapping[str, object]) -> list[Atom]:
    """The segment's comparisons for a call's parameter values; a parameter the call leaves out takes its default."""
    out = []
    for c in terms.constraints:
        raw = c.literal if c.param is None else params.get(c.param, terms.defaults.get(c.param))
        out.append(Atom(c.hop, c.field, c.op, value_of(raw)))
    return out


class _Region:
    """The values one field may take under a conjunction of comparisons: a (possibly open) interval."""

    def __init__(self) -> None:
        self.low: tuple[Value, bool] | None = None  # (bound, strict)
        self.high: tuple[Value, bool] | None = None

    def add(self, atom: Atom) -> bool:
        """Narrow by ``atom``; False when it cannot be represented (unequal, unknown, unordered, or unlike values)."""
        value = atom.value
        if value is None or atom.op is Op.NE:
            return False
        if any(isinstance(b[0], Decimal) != isinstance(value, Decimal) for b in (self.low, self.high) if b):
            return False
        if not isinstance(value, Decimal) and atom.op is not Op.EQ:
            return False  # a text has no order
        if atom.op in (Op.EQ, Op.GT, Op.GTE):
            self._raise_low(value, atom.op is Op.GT)
        if atom.op in (Op.EQ, Op.LT, Op.LTE):
            self._lower_high(value, atom.op is Op.LT)
        return True

    def _raise_low(self, value: Value, strict: bool) -> None:
        if self.low is None or value > self.low[0] or (value == self.low[0] and strict):  # type: ignore[operator]
            self.low = (value, strict)

    def _lower_high(self, value: Value, strict: bool) -> None:
        if self.high is None or value < self.high[0] or (value == self.high[0] and strict):  # type: ignore[operator]
            self.high = (value, strict)

    def empty(self) -> bool:
        """Whether no value satisfies every comparison."""
        if self.low is None or self.high is None:
            return False
        (low, low_strict), (high, high_strict) = self.low, self.high
        return low > high or (low == high and (low_strict or high_strict))  # type: ignore[operator]

    def implies(self, other: _Region) -> bool:
        """Whether every value in this region is in ``other``."""
        if self.empty():
            return True
        if other.low is not None:
            if self.low is None:
                return False
            (mine, my_strict), (theirs, their_strict) = self.low, other.low
            if mine < theirs or (mine == theirs and their_strict and not my_strict):  # type: ignore[operator]
                return False
        if other.high is not None:
            if self.high is None:
                return False
            (mine, my_strict), (theirs, their_strict) = self.high, other.high
            if mine > theirs or (mine == theirs and their_strict and not my_strict):  # type: ignore[operator]
                return False
        return True


def _region(items: Sequence[Atom]) -> _Region | None:
    region = _Region()
    return region if all(region.add(a) for a in items) else None


def _by_field(items: Sequence[Atom], hop: str | None) -> dict[str, list[Atom]]:
    out: dict[str, list[Atom]] = {}
    for a in items:
        if a.hop == hop:
            out.setdefault(a.field, []).append(a)
    return out


def leaves_no_member(metric: Sequence[Sequence[Atom]], condition: Sequence[Atom], *, excluded: bool) -> bool | None:
    """Whether the metric's filter segments (each a list of atoms) and the condition leave no member.

    ``excluded`` is the condition negated ("not in the USA"). None when it cannot be decided.
    """
    if not condition:
        return None
    return _excluded_leaves_none(metric, condition) if excluded else _included_leaves_none(metric, condition)


def _included_leaves_none(metric: Sequence[Sequence[Atom]], condition: Sequence[Atom]) -> bool | None:
    # Only a member's own field holds one value; a fact's rows can satisfy both.
    theirs = _by_field([a for group in metric for a in group], None)
    for field_name, mine in _by_field(condition, None).items():
        if field_name not in theirs:
            continue
        region = _region([*theirs[field_name], *mine])
        if region is None:
            return None
        if region.empty():
            return True
    return False


def _excluded_leaves_none(metric: Sequence[Sequence[Atom]], condition: Sequence[Atom]) -> bool | None:
    """The metric's members all satisfy the condition: its own field's comparisons, or one segment's fact rows."""
    undecided = False
    held = _by_field([a for group in metric for a in group], None)
    for field_name, wanted in _by_field(condition, None).items():
        have = held.get(field_name)
        if have is None:
            return False
        theirs, mine = _region(wanted), _region(have)
        if theirs is None or mine is None:
            return None
        if not mine.implies(theirs):
            return False
    for hop in {a.hop for a in condition if a.hop is not None}:
        wanted = _by_field(condition, hop)
        satisfied = False
        for group in metric:
            have = _by_field(group, hop)
            if not all(f in have for f in wanted):
                continue
            regions = [(_region(have[f]), _region(wanted[f])) for f in wanted]
            if any(m is None or t is None for m, t in regions):
                undecided = True
            elif all(m.implies(t) for m, t in regions if m is not None and t is not None):
                satisfied = True
                break
        if not satisfied:
            return None if undecided else False
    return True
