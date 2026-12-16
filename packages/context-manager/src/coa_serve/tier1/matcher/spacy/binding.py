# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Binding: resolved values and ranges → a :class:`Condition` (or a decline).

The matcher recognises tokens; this module owns the *binding invariants* — the rules that
decide which column, join, operator and polarity a value becomes, and whether two of them
can coexist. Keeping them here (instead of spread across the matcher loop) means every
invariant is in one place and unit-testable without spaCy:

- the column a value binds to comes from the value's resolved **class**, not "the only
  numeric dimension" (``2021`` → signup_year, bare age → the numeric dimension);
- a range is a **single** condition carrying all its bounds, so a negated range is
  ``NOT (lo AND hi)``, not two independent halves;
- an orthogonal join-fact qualifier **co-locates** onto the adjacent fact row
  (``yoga in paris`` = one workout), while two values of the same column stay separate;
- two different values on one member attribute (``UK and Germany``) **conflict** and decline.

Depends only on ``metric_types`` plus a ``resolve`` callable, never on the matcher, so the
import graph stays one-way (matcher → binding).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import replace
from decimal import Decimal
from typing import TYPE_CHECKING

from coa_serve.tier1 import lexicon
from coa_serve.tier1.matcher.base import is_subject as is_subject
from coa_serve.tier1.metric_types import Condition, Filter, FragmentMetric, MemberSpace, Op, Polarity
from coa_serve.tier1.values import as_number as as_number
from coa_serve.tier1.values import identifier_words

if TYPE_CHECKING:
    from coa_serve.tier1.values import ResolvedValue

Resolve = Callable[[list[str]], "ResolvedValue | None"]


def _tok_eq(a: str, b: str) -> bool:
    """Token equality up to inflection (soccerfan == soccerfans, box == boxes), via the lemmatizer."""
    return lexicon.same_word(a, b)


def concept_tokens(metric: FragmentMetric) -> set[str]:
    """Schema words naming what a bound condition is about: join tables + filter columns.

    A trailing noun that restates one of these — "toronto studios" after binding
    ``studio_city``, "boxing workout" after a ``workouts`` join — is redundant scaffolding,
    not a dropped qualifier. Keying off the author's actual identifiers (never a
    hand-maintained English list) keeps a real qualifier like "last quarter" declining,
    since "quarter" matches no schema word.
    """
    tokens: set[str] = set()
    for j in metric.joins:
        tokens.add(j.table.lower())
        tokens.update(identifier_words(j.table))
    for f in metric.filters:
        tokens.update(identifier_words(f.column.split(".", 1)[-1]))
    return tokens


def restates(tok: str, concept: AbstractSet[str]) -> bool:
    """True if ``tok`` (modulo a plural ``s``) names one of the bound concept's words."""
    return any(_tok_eq(tok, c) for c in concept)


def range_column(token: str, resolve: Resolve, space: MemberSpace) -> str | None:
    """The column an unnamed numeric range binds to: the dimension the number is a value of.

    ``2021`` -> signup_year when 2021 is a known signup_year value; else None.

    Deliberately no "sole numeric dimension" fallback: a bare "over 40" carries nothing
    that says which column it is about, so the caller declines instead of guessing.
    """
    rv = resolve([token])
    if rv is not None and rv.cls is not None:
        col = space.dimensions.get(rv.cls)
        if col is not None and col.split(".", 1)[0] == space.alias:
            return col
    return None


def range_condition(column: str, bounds: list[tuple[Op, object]], exclude: bool) -> Condition:
    """One condition with all a range's bounds, so a negated range is `NOT (lo AND hi)`."""
    filters = tuple(Filter(column, op, value=val) for op, val in bounds)
    metric = FragmentMetric(name=f"range:{column}", filters=filters)
    return Condition(metric, params={}, polarity=Polarity.EXCLUDE if exclude else Polarity.INCLUDE)


_LOWER_BOUNDS = frozenset({Op.GT, Op.GTE})
_UPPER_BOUNDS = frozenset({Op.LT, Op.LTE})


def empty_bounds(filters: Sequence[Filter]) -> str | None:
    """Why the included bounds of one range cannot all hold, or None when they can.

    "between 30 and 20", "more than 5 and fewer than 3" (no value satisfies both), or two bounds
    on one side: each is a confident zero or an ambiguous read, so the caller declines. Numbers
    are real numbers or numeric strings; a non-numeric bound is not judged here.
    """
    lower = [f for f in filters if f.op in _LOWER_BOUNDS]
    upper = [f for f in filters if f.op in _UPPER_BOUNDS]
    if len(lower) > 1 or len(upper) > 1:
        return "two bounds on one side"
    if not (lower and upper):
        return None
    (lo,), (hi,) = lower, upper
    lo_v, hi_v = _bound_number(lo.value), _bound_number(hi.value)
    if lo_v is None or hi_v is None:
        return None
    if lo_v > hi_v or (lo_v == hi_v and (lo.op is Op.GT or hi.op is Op.LT)):
        return f"no value is {lo.op.value} {lo_v} and {hi.op.value} {hi_v}"
    return None


def _bound_number(value: object) -> int | float | Decimal | None:
    """A bound's value as a number: a typed number or a numeric string, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float | Decimal):
        return value
    if isinstance(value, str):
        return as_number(value.strip())
    return None


def _member_eq(cond: Condition) -> tuple[str, object] | None:
    """``(column, value)`` if ``cond`` is a member-level equality filter, else None.

    Member-level means no join and a single INCLUDE ``=`` literal filter — a filter on
    the member row itself (``m.country = 'uk'``). Join-backed conditions (a workout/coach
    fact) are excluded: a member can have many such facts, so two of them are satisfiable.
    """
    m = cond.metric
    if cond.polarity is Polarity.INCLUDE and not m.joins and len(m.filters) == 1:
        f = m.filters[0]
        if f.op is Op.EQ and f.value is not None:
            return f.column, f.value
    return None


def same_dim_conflict(conditions: list[Condition], new: Condition) -> bool:
    """True if ``new`` equality-filters a member column already fixed to a different value.

    "UK and Germany" yields two ``m.country = …`` filters that AND to zero rows (a member
    has one country). That is a value *set* the matcher doesn't support, so it must decline
    rather than silently compose an unsatisfiable query. Two values of the same join fact
    ("running and strength") are satisfiable and never reach here (they carry a join).
    """
    pair = _member_eq(new)
    if pair is None:
        return False
    column, value = pair
    return any(
        (existing := _member_eq(c)) is not None and existing[0] == column and existing[1] != value for c in conditions
    )


def merge_fact_condition(conditions: list[Condition], new: Condition) -> Condition | None:
    """Fold a join-fact qualifier into the adjacent condition on the same fact row.

    "do yoga in paris" is one workout that is both yoga and in paris, not a yoga workout
    AND some paris workout. When ``new`` (a studio_city filter) joins the same table as the
    previous condition (an activity on the workouts fact) at the same polarity, merge its
    filter onto that join — remapping to the existing alias — so both predicates land on one
    row. Returns the merged condition (to replace the previous) or None (keep them separate).
    """
    if not conditions or len(new.metric.joins) != 1:
        return None
    # Only a member-space attribute reached through a join ("in paris" = attr:studio_city)
    # co-locates. Two governed-metric conditions ("ordered beverages and seafood") are
    # independent facts and must stay separate joins — merging them would drop one value.
    if not new.metric.name.startswith("attr:") or any(f.param is not None for f in new.metric.filters):
        return None
    prev = conditions[-1]
    # "never did yoga in london" is NOT (one workout that is yoga AND in london): an included row
    # detail joins an excluded fact, and the negation covers the whole row. The reverse ("did yoga
    # but never in london") is a different set of rows, so it stays separate and is declined.
    if prev.polarity is not new.polarity and not (
        prev.polarity is Polarity.EXCLUDE and new.polarity is Polarity.INCLUDE
    ):
        return None
    # Land on the previous condition's join of the SAME table (not simply its first join:
    # a multi-join metric's first join may be a different table than the attribute's).
    target = next((j for j in prev.metric.joins if j.table == new.metric.joins[0].table), None)
    if target is None:
        return None
    alias = target.alias
    remapped = tuple(replace(f, column=f"{alias}.{f.column.split('.', 1)[-1]}") for f in new.metric.filters)
    # Only co-locate ORTHOGONAL attributes (activity + city) onto one row. Two filters on
    # the SAME column ("yoga and boxing" — both wa.activity) can't share a row, so they must
    # stay separate joins, not merge into an unsatisfiable AND.
    prev_cols = {f.column for f in prev.metric.filters}
    if any(f.column in prev_cols for f in remapped):
        return None
    merged = replace(prev.metric, filters=prev.metric.filters + remapped)
    return replace(prev, metric=merged)
