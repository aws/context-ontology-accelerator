# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The composer for governed catalogs: a ``ResolvedCall`` becomes one ``EvaluateMetrics`` call.

The same call for a SQL and a graph catalog: it names governed segments, dimensions and metrics, never SQL or
SPARQL. The back end's own compiler (``measure_sql`` for SQL, metric-graph for graphs) turns it into a query, with
its own guard. What a back end cannot answer is in its :class:`Capabilities`, and a call needing it is refused here
with a typed reason, before anything is sent.

A condition that stands for a governed metric (``MatcherView.metric_conditions``: "the comedy housemate count") is not
a segment: it names the call's metric, and the metric's own filters are the back end's to apply. A question condition
on one of those filter segments that leaves no member of the filter ("the domestic count in Canada", the metric being
filtered to the USA) is refused rather than sent for a confident 0.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from coa_serve.tier1.composer import regions
from coa_serve.tier1.matcher_catalog import MatcherView, MetricRef, SegmentRef
from coa_serve.tier1.metric_types import ComposeRefusal, Condition, Op, Polarity, Read, RefusalReason, ResolvedCall
from coa_serve.tier1.values import normalize_label
from coa_serve.timeouts import env_count

ATTRIBUTE_PREFIX = "attr:"  # the matcher's name for a condition on a member dimension ("in Canada")
MAX_MEMBERS_SETTING = "TIER1_MAX_MEMBERS"  # the most members a Tier 1 members answer asks for
DEFAULT_MAX_MEMBERS = 10_000


def configured_max_members() -> int:
    """``TIER1_MAX_MEMBERS``, default 10,000; the route reads a larger value as its own ceiling."""
    return env_count(MAX_MEMBERS_SETTING, DEFAULT_MAX_MEMBERS) or DEFAULT_MAX_MEMBERS


@dataclass(frozen=True)
class Capabilities:
    """What a back end answers, as far as the composer must know."""

    dimension_filters: bool  # a member-dimension value as a call filter, when no segment compares that field


SQL = Capabilities(dimension_filters=True)
GRAPH = Capabilities(dimension_filters=False)  # the graph route filters fact fields only
CAPABILITIES = {"sql": SQL, "graph": GRAPH}


class _Refused(Exception):
    def __init__(self, reason: RefusalReason, detail: str) -> None:
        super().__init__(detail)
        self.refusal = ComposeRefusal(reason, detail)


def _stored(ref: SegmentRef, value: object) -> str:
    stored = ref.stored.get(normalize_label(str(value)))
    if stored is None:
        raise _Refused(RefusalReason.NOT_IN_ENUM, f"{value!r} is not a value of {ref.segment}.{ref.parameter}")
    return stored


def _number(value: object) -> int | float:
    """A threshold as a JSON number (a preset or default may carry it as a decimal string)."""
    if isinstance(value, bool):
        raise _Refused(RefusalReason.UNSUPPORTED_FEATURE, f"{value!r} is not a number")
    if isinstance(value, int | float):
        return value
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise _Refused(RefusalReason.UNSUPPORTED_FEATURE, f"{value!r} is not a number") from None
    return int(number) if number == number.to_integral_value() else float(number)


def _polarity(entry: dict[str, Any], cond: Condition, *, negated: bool = False) -> dict[str, Any]:
    return {**entry, "polarity": "exclude"} if (cond.polarity is Polarity.EXCLUDE) != negated else entry


def _dimension_value(cond: Condition) -> tuple[object, bool]:
    """A dimension condition's one value, and whether it is negated ("not from the USA" is ``country != USA``)."""
    if len(cond.metric.filters) != 1:
        # An excluded range ("not between 1980 and 1990") is one condition of two bounds: no segment value.
        raise _Refused(RefusalReason.UNSUPPORTED_FEATURE, "a range on a dimension has no call form")
    (flt,) = cond.metric.filters
    if flt.op not in (Op.EQ, Op.NE):
        raise _Refused(
            RefusalReason.UNSUPPORTED_FEATURE, f"a {flt.op.value!r} comparison on a dimension has no call form"
        )
    return flt.value, flt.op is Op.NE


def _segment(view: MatcherView, cond: Condition) -> dict[str, Any] | None:
    """The segment entry for ``cond``; None for a dimension condition the back end takes as a filter instead."""
    name = cond.metric.name
    if name in view.segments:
        ref = view.segments[name]
        # A fixed condition has no value parameter (ref.parameter ""); its thresholds below are all it sends.
        params = {ref.parameter: _stored(ref, cond.params.get(ref.parameter))} if ref.parameter else {}
        if cond.polarity is Polarity.EXCLUDE and ref.parameter:
            # "Never X" denies X at every level; an exclusion that states no level would deny only above the
            # segment's default ("not above 0.5"), a different set of members. (A segment with no value to bind
            # is its own definition: "without kids" denies that.)
            unstated = [n for n in ref.numbers if cond.params.get(n) is None]
            if unstated:
                raise _Refused(
                    RefusalReason.UNSUPPORTED_FEATURE,
                    f"{ref.segment!r} is excluded at its default {unstated[0]!r}; the question states no level",
                )
        # A stated threshold ("above 0.8"); one the question leaves out is the segment's default, applied by the engine.
        params |= {n: _number(cond.params[n]) for n in ref.numbers if cond.params.get(n) is not None}
        return _polarity({"segment": ref.segment, "params": params}, cond)
    if name.startswith(ATTRIBUTE_PREFIX):
        dimension = name[len(ATTRIBUTE_PREFIX) :]
        ref = view.dimension_segments.get(dimension)
        if ref is not None:
            value, negated = _dimension_value(cond)
            entry = {"segment": ref.segment, "params": {ref.parameter: _stored(ref, value)}}
            return _polarity(entry, cond, negated=negated)
        return None
    raise _Refused(RefusalReason.UNSUPPORTED_FEATURE, f"condition {name!r} names no governed segment")


def _filter(view: MatcherView, cond: Condition, capabilities: Capabilities) -> dict[str, Any]:
    dimension = cond.metric.name[len(ATTRIBUTE_PREFIX) :]
    if not capabilities.dimension_filters:
        raise _Refused(RefusalReason.UNDECLARED_FILTER, f"no segment compares {dimension!r} on this back end")
    value, negated = _dimension_value(cond)
    if (cond.polarity is Polarity.EXCLUDE) != negated:
        raise _Refused(RefusalReason.UNSUPPORTED_FEATURE, f"an excluded {dimension!r} filter has no call form")
    return {"dimension": view.dimensions[dimension], "operator": "equals", "values": [value]}


def _entries(
    view: MatcherView, conditions: tuple[Condition, ...], capabilities: Capabilities, filters: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    out = []
    for cond in conditions:
        if cond.metric.name in view.metric_conditions:
            continue  # the call's metric (``_named_metric``), not a segment
        entry = _segment(view, cond)
        if entry is None:
            filters.append(_filter(view, cond, capabilities))
        else:
            out.append(entry)
    return out


@dataclass(frozen=True)
class _Condition:
    """A question condition as the comparisons it makes, to be held against the metric's own filter."""

    text: str
    atoms: list[regions.Atom]
    excluded: bool


def _describe(entry: dict[str, Any]) -> str:
    params = ", ".join(f"{k}={v}" for k, v in (entry.get("params") or {}).items())
    return f"{'not ' if entry.get('polarity') == 'exclude' else ''}{entry['segment']}({params})"


def _conditions(view: MatcherView, conditions: tuple[Condition, ...]) -> list[_Condition]:
    """The question's own conditions (not the metric's) as comparisons: a segment's, or a dimension filter's."""
    out = []
    for cond in conditions:
        if cond.metric.name in view.metric_conditions:
            continue
        entry = _segment(view, cond)
        if entry is not None:
            terms = view.segment_terms.get(entry["segment"])
            known = regions.atoms(terms, entry.get("params") or {}) if terms is not None else []
            out.append(_Condition(_describe(entry), known, entry.get("polarity") == "exclude"))
            continue
        dimension = cond.metric.name[len(ATTRIBUTE_PREFIX) :]
        value, negated = _dimension_value(cond)
        field = view.dimensions[dimension].split(".", 1)[-1]
        known = [regions.Atom(None, field, Op.EQ, regions.value_of(value))]
        text = f"{'not ' if (cond.polarity is Polarity.EXCLUDE) != negated else ''}{dimension}={value}"
        out.append(_Condition(text, known, (cond.polarity is Polarity.EXCLUDE) != negated))
    return out


def _refuse_contradictions(view: MatcherView, call: ResolvedCall, ref: MetricRef) -> None:
    """Refuse a question condition that leaves no member of the metric's own filter: the engine would answer 0.

    The metric's filter segments and the condition are compared by what they compare (``regions``): a fixed segment
    (``country = 'USA'``), a segment's value or threshold with its own operator (an unstated one is its default) and a
    dimension filter on the same field. Only a provable contradiction refuses, a narrower or wider threshold is
    answered as asked; so does a relation that cannot be decided from the values.

    The call's conditions are all of the metric's (no OR: refused before), so any contradicting one refuses; so does
    one of a group of every one (AND). A group of any one (OR) contradicts only when each of its branches does.
    Unknown filter segments (``filter_segments`` None) are not checked.
    """
    if not ref.filter_segments:
        return
    metric: list[list[regions.Atom]] = []
    unknown = False
    for name, params in ref.filter_segments:
        terms = view.segment_terms.get(name)
        unknown = unknown or terms is None
        metric.append(regions.atoms(terms, params) if terms is not None else [])

    def verdicts(conditions: tuple[Condition, ...]) -> list[tuple[_Condition, bool]]:
        out = []
        for item in _conditions(view, conditions):
            conflict = None if unknown else regions.leaves_no_member(metric, item.atoms, excluded=item.excluded)
            if conflict is None:
                raise _Refused(
                    RefusalReason.UNSUPPORTED_COMPOSITION,
                    f"cannot tell whether the condition {item.text} leaves any member of the filter of governed"
                    f" metric {ref.metric!r}",
                )
            out.append((item, conflict))
        return out

    def refuse(conflicting: list[_Condition]) -> None:
        stated = " or ".join(c.text for c in conflicting)
        raise _Refused(
            RefusalReason.UNSUPPORTED_COMPOSITION,
            f"the condition {stated} contradicts the filter of governed metric {ref.metric!r}",
        )

    conflicting = [c for c, conflict in verdicts(call.conditions) if conflict]
    if conflicting:
        refuse(conflicting[:1])
    for group in call.groups:
        branches = verdicts(group.conditions)
        conflicting = [c for c, conflict in branches if conflict]
        if group.logic == "OR":
            if branches and len(conflicting) == len(branches) == len(group.conditions):
                refuse(conflicting)
        elif conflicting:
            refuse(conflicting[:1])


def _named_metric(view: MatcherView, call: ResolvedCall) -> MetricRef | None:
    """The governed metric the question names as a condition, or None; refused where it cannot be the call's metric."""
    named = [c for c in call.conditions if c.metric.name in view.metric_conditions]
    if any(c.metric.name in view.metric_conditions for g in call.groups for c in g.conditions):
        raise _Refused(RefusalReason.UNSUPPORTED_COMPOSITION, "a governed metric cannot be one branch of a group")
    if not named:
        return None
    if len({view.metric_conditions[c.metric.name].metric for c in named}) > 1:
        raise _Refused(RefusalReason.UNSUPPORTED_COMPOSITION, "the question names more than one governed metric")
    if any(c.polarity is Polarity.EXCLUDE for c in named):
        raise _Refused(RefusalReason.UNSUPPORTED_COMPOSITION, "a governed metric cannot be excluded")
    if call.logic == "OR" and (len(call.conditions) > 1 or call.groups):
        raise _Refused(RefusalReason.UNSUPPORTED_COMPOSITION, "a governed metric cannot be one branch of an OR")
    ref = view.metric_conditions[named[0].metric.name]
    if call.measure is not None and call.measure != ref.metric:
        raise _Refused(RefusalReason.UNSUPPORTED_COMPOSITION, f"{ref.metric!r} and {call.measure!r} are two metrics")
    _refuse_contradictions(view, call, ref)
    return ref


def to_evaluate_call(
    view: MatcherView,
    call: ResolvedCall,
    capabilities: Capabilities | None = None,
    *,
    max_members: int | None = None,
) -> dict[str, Any] | ComposeRefusal:
    """The ``EvaluateMetrics`` call ``call`` stands for over ``view``, or why there is none."""
    caps = capabilities or CAPABILITIES[view.backend]
    try:
        filters: list[dict[str, Any]] = []
        out: dict[str, Any] = {"entity": view.entity, "segments": _entries(view, call.conditions, caps, filters)}
        if call.groups:
            out["segmentGroups"] = [
                {"logic": g.logic, "segments": _entries(view, g.conditions, caps, filters)} for g in call.groups
            ]
        elif call.logic == "OR" and len(out["segments"]) > 1:
            out["segmentLogic"] = "OR"
        if filters:
            if out.get("segmentLogic") == "OR":
                raise _Refused(RefusalReason.UNSUPPORTED_COMPOSITION, "a filter cannot be one branch of an OR")
            out["filters"] = filters
        metric = _named_metric(view, call)
        measure = call.measure if metric is None else metric.metric
        included = any(s.get("polarity") != "exclude" for s in out["segments"]) or call.groups or filters
        if not included and metric is not None and view.universe is None and metric.filter_segments:
            # No universe: the metric's own filter segments are its members, the engine applies them as the metric's.
            out["segments"] = [
                *({"segment": name, "params": dict(params)} for name, params in metric.filter_segments),
                *out["segments"],
            ]
        elif not included:
            # Both routes need one included segment: "customers who never bought X", "customers per country".
            if view.universe is None:
                raise _Refused(
                    RefusalReason.UNSUPPORTED_COMPOSITION,
                    "the call names no included segment and no universe is declared",
                )
            out["segments"] = [{"segment": view.universe, "params": {}}, *out["segments"]]
            out.pop("segmentLogic", None)
        if measure is not None and measure not in view.measures:
            raise _Refused(RefusalReason.UNKNOWN_MEASURE, f"{measure!r} is not a governed metric of {view.entity}")
        if call.group_by is not None:
            field = view.dimensions.get(call.group_by)
            if field is None:
                raise _Refused(RefusalReason.UNKNOWN_DIMENSION, f"{call.group_by!r} is not a governed dimension")
            out |= {"metrics": [measure or "member_count"], "groupBy": [{"field": field}]}
        elif measure is not None:
            out["metrics"] = [measure]
        elif call.read is Read.MEMBERS:
            out |= {"read": "members", "maxMembers": max_members or configured_max_members()}
        else:
            out["read"] = "count"
    except _Refused as refused:
        return refused.refusal
    return out


__all__ = ["CAPABILITIES", "GRAPH", "SQL", "Capabilities", "to_evaluate_call"]
