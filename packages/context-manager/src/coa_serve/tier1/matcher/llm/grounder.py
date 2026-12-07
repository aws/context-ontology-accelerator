# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Proposed intent → ``ResolvedCall``: every name checked against the catalog, every value grounded.

The model only proposes. A metric, parameter, preset, dimension or measure the catalog does
not declare declines, and an entity or dimension value binds only when the value index
resolves it to a stored value of the expected class — exactly as stored. A number binds only
when the question writes it, with the metric's own comparison (:mod:`reading`); enums are left
to the composer, which already validates them against the parameter. Anything the model reports
as not expressed (``unmapped``) declines: the call would answer a different question.
"""

from __future__ import annotations

from dataclasses import replace

from coa_serve.tier1.composer.sql.composer import finite_decimal
from coa_serve.tier1.matcher.base import MatchDecline, MatchResult
from coa_serve.tier1.matcher.llm.catalog import MetricCatalog
from coa_serve.tier1.matcher.llm.intent import (
    ProposedCondition,
    ProposedFilter,
    ProposedIntent,
    ProposedNumber,
    Scalar,
)
from coa_serve.tier1.matcher.llm.reading import quoted, unread_symbol, unreadable_number, void_bound
from coa_serve.tier1.metric_types import (
    Condition,
    Filter,
    FragmentMetric,
    Op,
    ParamType,
    Polarity,
    Read,
    ResolvedCall,
)
from coa_serve.tier1.values import ValueResolver, numeric_value_binding

_NEGATED = {Op.EQ: Op.EQ, Op.NE: Op.EQ}  # "not in X" is an excluded equality (NULL-safe in the composer)
_LOWER, _UPPER = {Op.GT, Op.GTE}, {Op.LT, Op.LTE}


def _empty_range(filters: list[Filter]) -> str | None:
    """Why included bounds on one dimension cannot all hold (or are not one range), or None."""
    lower = [f for f in filters if f.op in _LOWER]
    upper = [f for f in filters if f.op in _UPPER]
    if len(lower) > 1 or len(upper) > 1:
        return "two bounds on one side"
    if not (lower and upper):
        return None
    (lo,), (hi,) = lower, upper
    lo_v, hi_v = _as_number(lo.value), _as_number(hi.value)
    if lo_v is None or hi_v is None:
        return None
    if lo_v > hi_v or (lo_v == hi_v and (lo.op is Op.GT or hi.op is Op.LT)):
        return f"no value is {lo.op.value} {lo_v} and {hi.op.value} {hi_v}"
    return None


def _join_on(metric: FragmentMetric, table: str) -> bool:
    return any(j.table == table for j in metric.joins)


def _with_filter(cond: Condition, table: str, flt: Filter) -> Condition:
    """``cond`` with ``flt`` on its own ``table`` join (the column re-aliased to that join)."""
    alias = next(j.alias for j in cond.metric.joins if j.table == table)
    colocated = replace(flt, column=f"{alias}.{flt.column.split('.', 1)[-1]}")
    return replace(cond, metric=replace(cond.metric, filters=(*cond.metric.filters, colocated)))


def _as_number(value: object) -> int | float | None:
    """``value`` as a number when it is one (a typed number, or a stored numeric string), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return value
    for kind in (int, float):
        try:
            return kind(str(value))
        except ValueError:
            continue
    return None


def _denied_at_every_level(metric: FragmentMetric, params: dict[str, object]) -> dict[str, object]:
    """Drop a marked cutoff an exclusion sets to its floor: "never used" = not used at ANY level.

    "never use Peacock" reads as NOT (used at least once), i.e. the lowest preset, excluded. For
    a parameter the author marked ``omit_when_negated`` that is the same denial as leaving the
    cutoff out — which is how the composer denies it at every level.
    """
    kept = dict(params)
    for name, value in params.items():
        param = metric.parameters.get(name)
        if param is None or not param.omit_when_negated or param.minimum is None:
            continue
        number, floor = finite_decimal(value), finite_decimal(param.minimum)  # a void minimum is the bound check's
        if number is not None and floor is not None and number <= floor:
            del kept[name]
    return kept


class IntentGrounder:
    """Validates a proposed intent against one catalog and the namespace's values."""

    def __init__(self, catalog: MetricCatalog, values: ValueResolver, question: str) -> None:
        """Bind the catalog the intent must stay inside, the values it must name, and its question."""
        self._catalog = catalog
        self._values = values
        self._question = question

    def ground(self, intent: ProposedIntent) -> MatchResult:
        """The ``ResolvedCall`` the intent describes, or the first reason it cannot be one."""
        if intent.decline:
            return MatchDecline(f"model declined: {intent.decline}")
        if intent.unmapped:
            return MatchDecline(f"part of the question is not expressible: {intent.unmapped[0]!r}")
        phrases = [p for m in self._catalog.metrics.values() for p in (*m.synonyms, *m.fragment.presets)]
        symbol = unread_symbol(self._question, phrases)
        if symbol is not None:
            # "50% of users", "$50 on Netflix": an amount in a unit no metric here measures.
            return MatchDecline(f"the question uses {symbol!r}, which no metric here measures")
        if not intent.conditions and not intent.member_filters and intent.group_by is None:
            return MatchDecline("model proposed no condition")
        conditions: list[Condition] = []
        for proposed in intent.conditions:
            cond = self._metric_condition(proposed)
            if isinstance(cond, MatchDecline):
                return cond
            conditions.append(cond)
        placed = self._member_conditions(intent.member_filters, conditions)
        if isinstance(placed, MatchDecline):
            return placed
        conditions = placed
        space = self._catalog.space
        if intent.group_by is not None and intent.group_by not in space.dimensions:
            return MatchDecline(f"unknown dimension {intent.group_by!r}")
        if intent.measure is not None and not any(intent.measure in c.metric.measures for c in conditions):
            return MatchDecline(f"unknown measure {intent.measure!r}")
        read = Read.COUNT if intent.read == "count" or intent.group_by is not None else Read.MEMBERS
        return ResolvedCall(
            space=space, conditions=tuple(conditions), read=read, measure=intent.measure, group_by=intent.group_by
        )

    def _metric_condition(self, proposed: ProposedCondition) -> Condition | MatchDecline:
        entry = self._catalog.metrics.get(proposed.metric)
        if entry is None:
            return MatchDecline(f"unknown metric {proposed.metric!r}")
        metric = entry.fragment
        if proposed.any_value and any(p.type is ParamType.ENTITY for p in metric.parameters.values()):
            # Only a metric with a value can be asked about "whatever the value"; on a segment
            # ("with kids") there is no value to leave out, so the flag says nothing.
            cond = self._existence(proposed, metric)
        else:
            cond = self._valued(proposed, metric)
        if isinstance(cond, MatchDecline):
            return cond
        return self._on_own_row(proposed, cond)

    def _valued(self, proposed: ProposedCondition, metric: FragmentMetric) -> Condition | MatchDecline:
        params: dict[str, object] = {}
        if proposed.preset is not None:
            if proposed.preset not in metric.presets:
                return MatchDecline(f"{proposed.metric!r} has no preset {proposed.preset!r}")
            params.update(metric.presets[proposed.preset])
        for name, raw in proposed.params.items():
            param = metric.parameters.get(name)
            if param is None:
                return MatchDecline(f"{proposed.metric!r} has no parameter {name!r}")
            if param.type is ParamType.NUMBER:
                number = self._stated_number(metric, name, raw)
                if isinstance(number, MatchDecline):
                    return number
                params[name] = number
            elif isinstance(raw, ProposedNumber):
                return MatchDecline(f"{proposed.metric!r}: {name!r} is not a number")
            elif param.type is ParamType.ENTITY:
                stored = self._stored_value(raw, param.entity_class)
                if stored is None:
                    return MatchDecline(f"{raw!r} is not a known {param.entity_class or name}")
                params[name] = stored
            elif param.type is ParamType.ENUM:
                params[name] = raw  # the allowed values are checked by the composer
            else:
                # No grounding for this type (TIME_WINDOW): never bind unchecked model text.
                return MatchDecline(f"{proposed.metric!r}: {param.type.value} parameters are not supported")
        missing = [n for n, p in metric.parameters.items() if n not in params and p.default is None]
        if missing:
            return MatchDecline(f"{proposed.metric!r} needs a value for {missing[0]!r}")
        polarity = Polarity(proposed.polarity)
        if polarity is Polarity.EXCLUDE:
            params = _denied_at_every_level(metric, params)
        return Condition(metric, params=params, polarity=polarity)

    def _stated_number(self, metric: FragmentMetric, name: str, raw: ProposedNumber | Scalar) -> object | MatchDecline:
        """A number the question writes, compared the way the metric compares, inside its range."""
        if not isinstance(raw, ProposedNumber):
            return MatchDecline(f"{name!r}: a number needs the question's own words for it")
        if not quoted(raw.quote, self._question):
            return MatchDecline(f"{name!r}: {raw.quote!r} is not in the question")
        unreadable = unreadable_number(raw.quote, raw.value)
        if unreadable is not None:
            return MatchDecline(f"{name!r}: {unreadable}")
        ops = {f.op for f in metric.filters if f.param == name}
        if ops != {Op(raw.comparator)}:
            # "at least 0.9" on a "more than" metric is a different question: decline, never bend.
            return MatchDecline(
                f"{name!r}: the question compares {raw.comparator}, the metric {sorted(o.value for o in ops)}"
            )
        param = metric.parameters[name]
        void = void_bound(param)
        if void is not None:
            return MatchDecline(f"{name!r}: {void}")
        low, high = (None if b is None else finite_decimal(b) for b in (param.minimum, param.maximum))
        if (low is not None and raw.value < low) or (high is not None and raw.value > high):
            return MatchDecline(f"{name!r}: {raw.value} is outside [{param.minimum}, {param.maximum}]")
        return raw.value

    def _on_own_row(self, proposed: ProposedCondition, cond: Condition) -> Condition | MatchDecline:
        """``cond`` with the proposed details of its own fact row ("yoga IN LONDON")."""
        space = self._catalog.space
        for f in proposed.filters:
            join = space.dimension_joins.get(f.dimension)
            if join is None or not _join_on(cond.metric, join.table):
                return MatchDecline(f"{f.dimension!r} is not on a {proposed.metric!r} row")
            if f.polarity == "exclude":
                return MatchDecline(f"{f.dimension!r}: a row detail is negated with its condition, not alone")
            grounded = self._member_filter(f)
            if isinstance(grounded, MatchDecline):
                return grounded
            flt, polarity = grounded
            if polarity is Polarity.EXCLUDE:  # "ne": "a workout not in London" is not expressible
                return MatchDecline(f"{f.dimension!r}: an excluded value on one row is not supported")
            cond = _with_filter(cond, join.table, flt)
        return cond

    @staticmethod
    def _existence(proposed: ProposedCondition, metric: FragmentMetric) -> Condition | MatchDecline:
        """The fact at all: the metric's joins and fixed filters, no value (named ``<metric>:any``)."""
        entities = {n for n, p in metric.parameters.items() if p.type is ParamType.ENTITY}
        if entities & set(proposed.params):
            return MatchDecline(f"{proposed.metric!r}: a value and 'any value' at once")
        filters = tuple(f for f in metric.filters if f.param is None)
        existence = FragmentMetric(name=f"{metric.name}:any", joins=metric.joins, filters=filters)
        return Condition(existence, params={}, polarity=Polarity(proposed.polarity))

    def _member_conditions(
        self, proposed: tuple[ProposedFilter, ...], facts: list[Condition]
    ) -> list[Condition] | MatchDecline:
        """The fact conditions followed by the member filters as conditions.

        A row dimension here is ANY row of that fact, its own condition; same-row details are
        the intent's per-condition ``filters``. As in the deterministic matcher, an excluded
        range is ONE condition, NOT (lo AND hi), while excluded values stay separate: "neither
        the USA nor Canada" is NOT usa AND NOT canada.
        """
        space = self._catalog.space
        rest: list[Condition] = []
        ranges: dict[str, list[Filter]] = {}
        bounds: dict[str, list[Filter]] = {}  # included orderings per dimension: one consistent range at most
        required: dict[str, object] = {}  # member-level dimension -> the value an included equality pins
        for f in proposed:
            grounded = self._member_filter(f)
            if isinstance(grounded, MatchDecline):
                return grounded
            flt, polarity = grounded
            # A member-level dimension holds one value: two included values are an OR.
            member_level = f.dimension not in space.dimension_joins
            pinned = member_level and polarity is Polarity.INCLUDE and flt.op is Op.EQ
            if pinned and required.setdefault(f.dimension, flt.value) != flt.value:
                return MatchDecline(f"{f.dimension!r} cannot be two values at once (an OR?)")
            if polarity is Polarity.EXCLUDE and flt.op is not Op.EQ:
                ranges.setdefault(f.dimension, []).append(flt)
            else:
                if polarity is Polarity.INCLUDE and flt.op is not Op.EQ:
                    bounds.setdefault(f.dimension, []).append(flt)
                rest.append(self._attribute(f.dimension, (flt,), polarity))
        for dimension, fs in [*bounds.items(), *ranges.items()]:
            empty = _empty_range(fs)
            if empty is not None:
                # "between 6 and 2", "more than 5 and fewer than 3": no member, a confident 0.
                return MatchDecline(f"{dimension!r}: {empty}")
        return [*facts, *rest, *(self._attribute(d, tuple(fs), Polarity.EXCLUDE) for d, fs in ranges.items())]

    def _member_filter(self, f: ProposedFilter) -> tuple[Filter, Polarity] | MatchDecline:
        space = self._catalog.space
        column = space.dimensions.get(f.dimension)
        if column is None:
            return MatchDecline(f"unknown dimension {f.dimension!r}")
        op = Op(f.op)
        exclude = f.polarity == "exclude"
        if f.dimension in space.numeric or op not in _NEGATED:
            # A number binds only as the question writes it ("more than 5", not "1.000").
            if not quoted(f.quote, self._question):
                return MatchDecline(f"{f.dimension!r}: the number is not quoted from the question")
            unreadable = unreadable_number(f.quote or "", f.value) if not isinstance(f.value, bool) else "not a number"
            if unreadable is not None:
                return MatchDecline(f"{f.dimension!r}: {unreadable}")
        if f.dimension in space.numeric:
            if isinstance(f.value, bool) or not isinstance(f.value, int | float):
                return MatchDecline(f"{f.value!r} is not a number for {f.dimension!r}")
            value: object = f.value
        else:
            stored = self._stored_value(f.value, f.dimension)
            if stored is None:
                return MatchDecline(f"{f.value!r} is not a known {f.dimension}")
            if op in _NEGATED:
                exclude = exclude != (op is Op.NE)
                op = _NEGATED[op]
            else:
                # An ordering needs a number: one of this dimension's stored values ("before 2022").
                number = _as_number(stored)
                if number is None:
                    return MatchDecline(f"{f.dimension!r} is not numeric")
                stored = number
            value = stored
        return Filter(column, op, value=value), Polarity.EXCLUDE if exclude else Polarity.INCLUDE

    def _attribute(self, dimension: str, filters: tuple[Filter, ...], polarity: Polarity) -> Condition:
        join = self._catalog.space.dimension_joins.get(dimension)
        metric = FragmentMetric(name=f"attr:{dimension}", joins=(join,) if join else (), filters=filters)
        return Condition(metric, params={}, polarity=polarity)

    def _stored_value(self, raw: Scalar, cls: str) -> object | None:
        """The stored value ``raw`` names in class ``cls`` (the whole of ``raw``, nothing partial)."""
        span = [str(raw).strip()]
        resolve_as = getattr(self._values, "resolve_as", None)
        hit = resolve_as(span, cls) if resolve_as is not None and cls else self._values.resolve(span)
        hit = numeric_value_binding(span, hit)
        if hit is None or (cls and hit.cls != cls):
            return None
        return hit.value
