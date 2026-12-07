# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Binding: resolved values and ranges → a :class:`Condition` (or a decline); never imports the matcher.

Invariants: a value binds to its resolved class's column (a bare "over 40" declines); a range is one condition,
so negated it is ``NOT (lo AND hi)``; a join-fact qualifier co-locates onto the adjacent fact row ("yoga in
paris"); two values on one member attribute ("UK and Germany") conflict and decline.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Set as AbstractSet
from dataclasses import replace
from typing import TYPE_CHECKING

from coa_serve.tier1 import lexicon
from coa_serve.tier1.metric_types import Condition, Filter, FragmentMetric, MemberSpace, Op, Polarity
from coa_serve.tier1.values import as_number as as_number
from coa_serve.tier1.values import identifier_words
from coa_serve.tier1.values import numeric_value_binding as numeric_value_binding

if TYPE_CHECKING:
    from coa_serve.tier1.values import ResolvedValue

Resolve = Callable[[list[str]], "ResolvedValue | None"]


def _tok_eq(a: str, b: str) -> bool:
    return lexicon.same_word(a, b)


def is_subject(tok: str, space: MemberSpace) -> bool:
    """True if the token is a generic member word, the member table's name, or a declared subject noun."""
    table = space.source_table.rsplit(".", 1)[-1].lower()
    return tok in lexicon.active().member_nouns or _tok_eq(tok, table) or any(_tok_eq(tok, s) for s in space.subject)


def concept_tokens(metric: FragmentMetric) -> set[str]:
    """Schema words a bound condition is about (join tables, filter columns); restating one drops no qualifier."""
    tokens: set[str] = set()
    for j in metric.joins:
        tokens.add(j.table.lower())
        tokens.update(identifier_words(j.table))
    for f in metric.filters:
        tokens.update(identifier_words(f.column.split(".", 1)[-1]))
    return tokens


def restates(tok: str, concept: AbstractSet[str]) -> bool:
    """True if ``tok`` (up to inflection) names one of the bound concept's words."""
    return any(_tok_eq(tok, c) for c in concept)


def range_column(token: str, resolve: Resolve, space: MemberSpace) -> str | None:
    """The dimension an unnamed numeric range's number is a value of; never a "sole numeric dimension" guess.

    ``2021`` -> signup_year when 2021 is a known signup_year value; else None. The value must be the number itself:
    the "2" of "Plan 2" names the plan, so it binds no range.

    Deliberately no "sole numeric dimension" fallback: a bare "over 40" carries nothing
    that says which column it is about, so the caller declines instead of guessing.
    """
    rv = resolve([token])
    if rv is not None and rv.cls is not None and str(rv.value).strip().lower() == token.lower():  # not "Plan 2"
        col = space.dimensions.get(rv.cls)
        if col is not None and col.split(".", 1)[0] == space.alias:
            return col
    return None


def range_condition(column: str, bounds: list[tuple[Op, object]], exclude: bool) -> Condition:
    """One condition with all a range's bounds, so a negated range is `NOT (lo AND hi)`."""
    filters = tuple(Filter(column, op, value=val) for op, val in bounds)
    metric = FragmentMetric(name=f"range:{column}", filters=filters)
    return Condition(metric, params={}, polarity=Polarity.EXCLUDE if exclude else Polarity.INCLUDE)


def _member_eq(cond: Condition) -> tuple[str, object] | None:
    """``(column, value)`` for one INCLUDE ``=`` member-row filter; None if join-backed (two facts can both hold)."""
    m = cond.metric
    if cond.polarity is Polarity.INCLUDE and not m.joins and len(m.filters) == 1:
        f = m.filters[0]
        if f.op is Op.EQ and f.value is not None:
            return f.column, f.value
    return None


def same_dim_conflict(conditions: list[Condition], new: Condition) -> bool:
    """True if ``new`` fixes a member column to a second value ("UK and Germany" would AND to zero rows)."""
    pair = _member_eq(new)
    if pair is None:
        return False
    column, value = pair
    return any(
        (existing := _member_eq(c)) is not None and existing[0] == column and existing[1] != value for c in conditions
    )


def merge_fact_condition(conditions: list[Condition], new: Condition) -> Condition | None:
    """Fold a join-fact qualifier into the previous same-fact condition ("yoga in paris"); None keeps them apart."""
    if not conditions or len(new.metric.joins) != 1:
        return None
    # Only a join-reached member attribute co-locates; two governed metrics are independent facts.
    if not new.metric.name.startswith("attr:") or any(f.param is not None for f in new.metric.filters):
        return None
    prev = conditions[-1]
    if prev.polarity is not new.polarity:
        return None
    # The join of the SAME table: a multi-join metric's first join may be another table.
    target = next((j for j in prev.metric.joins if j.table == new.metric.joins[0].table), None)
    if target is None:
        return None
    alias = target.alias
    remapped = tuple(replace(f, column=f"{alias}.{f.column.split('.', 1)[-1]}") for f in new.metric.filters)
    # Two filters on the SAME column ("yoga and boxing") can't share a row (an unsatisfiable AND).
    prev_cols = {f.column for f in prev.metric.filters}
    if any(f.column in prev_cols for f in remapped):
        return None
    merged = replace(prev.metric, filters=prev.metric.filters + remapped)
    return replace(prev, metric=merged)
