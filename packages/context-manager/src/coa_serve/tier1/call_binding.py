# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bind a structured metric call: a named metric, an optional preset and typed values.

The matcher builds conditions from sentences; this is the seam for callers that already
know the metric, preset and values. Each caller value must be a single value
(``invalid_shape``) of its parameter's type (``invalid_type``): a finite number for
NUMBER, never a string, bool or null, and a string for ENUM and ENTITY. A preset must be
one the metric declares (``unknown_preset``); it fills the parameters the caller did not
supply, measure parameters included. A caller value and a preset value for the same
parameter must be exactly equal, compared as exact decimals for NUMBER parameters, or the
call refuses with ``binding_conflict``. Defaults stay the composer's job. ``resolve_call``
then joins one or two bound conditions into one call, refusing conditions whose member
spaces name different members.
"""

from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from coa_common.filter_options import read_filter
from coa_common.request_validation import stated_operator, validate_request
from coa_common.segment_options import polarity

from coa_serve.tier1.composer.sql.composer import validate_value
from coa_serve.tier1.metric_types import (
    DEFAULT_MAX_CONDITIONS,
    MEMBER_COUNT,
    BoundSegment,
    ComposeRefusal,
    Condition,
    FragmentMetric,
    MeasureCatalog,
    MemberSpace,
    MetricParameter,
    MetricRead,
    Op,
    ParamType,
    Polarity,
    QueryFilter,
    Read,
    RefusalReason,
    ResolvedCall,
    SegmentDefinition,
    SegmentGroup,
    TimeRange,
    segment_limits_refusal,
    segment_logic_refusal,
)

MAX_CONDITIONS = DEFAULT_MAX_CONDITIONS


def _number(value: object) -> Decimal | None:
    """The exact decimal a number or decimal string denotes, else None."""
    if isinstance(value, bool):
        return None
    try:
        return Decimal(repr(value)) if isinstance(value, float) else Decimal(str(value))
    except InvalidOperation:
        return None


def _preset_value(param: MetricParameter | None, value: object) -> object:
    """A declared preset value in its compute form: NUMBER presets become exact Decimals."""
    if param is not None and param.type is ParamType.NUMBER:
        num = _number(value)
        return value if num is None else num
    return value


def _equal(param: MetricParameter | None, a: object, b: object) -> bool:
    if param is not None and param.type is ParamType.NUMBER:
        x, y = _number(a), _number(b)
        return x is not None and x == y
    return a == b


def _type_error(param: MetricParameter, value: object) -> str | None:
    """Why a caller value cannot fill ``param``, or None when its type fits."""
    if param.type is ParamType.NUMBER:
        finite = isinstance(value, (int, Decimal)) or (isinstance(value, float) and math.isfinite(value))
        if isinstance(value, bool) or not finite or (isinstance(value, Decimal) and not value.is_finite()):
            return f"{param.name!r} needs a finite number, not {value!r}"
    elif param.type in (ParamType.ENUM, ParamType.ENTITY) and not isinstance(value, str):
        return f"{param.name!r} needs a string, not {value!r}"
    return None


def _declared(metric: FragmentMetric, name: str) -> MetricParameter | None:
    """The metric's or one of its measures' declaration of parameter ``name``."""
    if name in metric.parameters:
        return metric.parameters[name]
    return next((m.parameters[name] for m in metric.measures.values() if name in m.parameters), None)


def bind_condition(
    metric: FragmentMetric, preset: str | None, supplied: dict[str, object]
) -> Condition | ComposeRefusal:
    """Merge a preset's values with the caller's, refusing a caller value that contradicts them."""
    if preset is not None and preset not in metric.presets:
        return ComposeRefusal(RefusalReason.UNKNOWN_PRESET, f"{metric.name!r} declares no preset {preset!r}")
    bindings = metric.presets[preset] if preset is not None else {}
    params = {name: _preset_value(_declared(metric, name), value) for name, value in bindings.items()}
    for name, value in supplied.items():
        param = _declared(metric, name)
        if isinstance(value, (dict, list, tuple)):
            return ComposeRefusal(RefusalReason.INVALID_SHAPE, f"{name!r} needs a single value, not a container")
        type_error = _type_error(param, value) if param is not None else None
        if type_error is not None:
            return ComposeRefusal(RefusalReason.INVALID_TYPE, type_error)
        if name in params and not _equal(param, params[name], value):
            return ComposeRefusal(
                RefusalReason.BINDING_CONFLICT, f"{name!r} is {value!r}, but preset {preset!r} sets {params[name]!r}"
            )
        params[name] = value
    return Condition(metric, params=params)


def resolve_call(
    read: Read,
    bound: list[tuple[MemberSpace, Condition]],
    *,
    logic: str | None = "AND",
    max_conditions: int = MAX_CONDITIONS,
) -> ResolvedCall | ComposeRefusal:
    """Join 1 to ``max_conditions`` bound conditions, each with its member space, into one AND or OR group."""
    logic_refusal = segment_logic_refusal(logic, "logic")
    if logic_refusal is not None:
        return logic_refusal
    logic = logic or "AND"
    conditions = [c for _, c in bound]
    excluded_count = sum(1 for c in conditions if c.polarity is Polarity.EXCLUDE)
    limits = segment_limits_refusal(len(bound), excluded_count, max_conditions=max_conditions)
    if limits is not None:
        return limits
    if not bound:
        return ComposeRefusal(
            RefusalReason.UNSUPPORTED_COMPOSITION, f"0 conditions; a call takes 1 to {max_conditions}"
        )
    excluded = _excluded_conditions_refusal([c for _, c in bound], logic)
    if excluded is not None:
        return excluded
    space = bound[0][0]
    for other, condition in bound[1:]:
        if (other.source_table, other.member_key) != (space.source_table, space.member_key):
            return ComposeRefusal(
                RefusalReason.INCOMPATIBLE_MEMBER,
                f"{condition.metric.name!r} counts {other.source_table}.{other.member_key}, "
                f"not {space.source_table}.{space.member_key}",
            )
    return ResolvedCall(
        space=space,
        conditions=tuple(c for _, c in bound),
        read=read,
        logic=logic,
        max_conditions=max_conditions,
    )


# --- structured metric reads (EvaluateMetrics) ----------------------------------------

_CUBE_OPS = {"equals": Op.EQ, "notEquals": Op.NE, "gt": Op.GT, "gte": Op.GTE, "lt": Op.LT, "lte": Op.LTE}
_TIME_RANGE_KEYS = {
    "start": "start",
    "end": "end",
    "period": "period",
    "basePeriod": "base_period",
    "reference": "reference",
    "calendar": "calendar",
}
_IRI = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:[^\s<>\"{}|^`\\]+")


def _list(request: dict[str, Any], key: str) -> list[Any]:
    value = request.get(key, [])
    return value if isinstance(value, list) else [value]


def _is_count_read(request: dict[str, Any]) -> bool:
    """read: count (or members, whose route counts the same cohort) alone is the built-in member_count read."""
    return request.get("read") in ("count", "members") and "metrics" not in request and "groupBy" not in request


def _metrics(request: dict[str, Any]) -> list[Any]:
    return [MEMBER_COUNT] if _is_count_read(request) else _list(request, "metrics")


def _excluded_conditions_refusal(conditions: list[Condition], logic: str) -> ComposeRefusal | None:
    """The structured call's rule for EXCLUDE conditions; the matcher's own negations are its own."""
    excluded = sum(1 for c in conditions if c.polarity is Polarity.EXCLUDE)
    if not excluded:
        return None
    if logic == "OR" and len(conditions) > 1:
        return ComposeRefusal(RefusalReason.UNSUPPORTED_FEATURE, "an excluded condition needs an AND group")
    if excluded == len(conditions):
        return ComposeRefusal(RefusalReason.UNSUPPORTED_FEATURE, "exclusion needs at least one positive condition")
    return None


def _excludes(segment: dict[str, Any]) -> bool:
    """The shared reading of the Smithy values, include or exclude, as every layer reads them."""
    return polarity(segment.get("polarity"), "wire") == "EXCLUDE"


def _value_refusal(param: MetricParameter, value: object) -> ComposeRefusal | None:
    type_error = _type_error(param, value)
    if type_error is not None:
        return ComposeRefusal(RefusalReason.INVALID_TYPE, type_error)
    if param.iri and not _IRI.fullmatch(str(value)):
        return ComposeRefusal(RefusalReason.INVALID_IRI, f"{param.name!r} needs an absolute IRI, not {value!r}")
    checked = validate_value(param, value)
    return checked if isinstance(checked, ComposeRefusal) else None


def _merge(segment: SegmentDefinition, preset: object, supplied: dict[str, Any]) -> dict[str, object] | ComposeRefusal:
    if preset is not None and preset not in segment.presets:
        return ComposeRefusal(RefusalReason.UNKNOWN_PRESET, f"{segment.name!r} declares no preset {preset!r}")
    fixed = segment.presets.get(preset, {}) if isinstance(preset, str) else {}
    params = {name: _preset_value(segment.parameters.get(name), v) for name, v in fixed.items()}
    for name, value in supplied.items():
        param = segment.parameters.get(name)
        if param is None:
            return ComposeRefusal(RefusalReason.UNDECLARED_FIELD, f"{segment.name!r} has no parameter {name!r}")
        if isinstance(value, (dict, list, tuple)):
            return ComposeRefusal(RefusalReason.INVALID_SHAPE, f"{name!r} needs a single value, not a container")
        refusal = _value_refusal(param, value)
        if refusal is not None:
            return refusal
        if name in params and not _equal(param, params[name], value):
            return ComposeRefusal(RefusalReason.BINDING_CONFLICT, f"{name!r} is {value!r}, but {preset!r} sets it")
        params[name] = value
    return params


def _bind_segment(entry: dict[str, Any], catalog: MeasureCatalog) -> BoundSegment | ComposeRefusal:
    segment = catalog.segments[entry["segment"]]
    supplied = entry.get("params", {})
    if not isinstance(supplied, dict):
        return ComposeRefusal(RefusalReason.INVALID_SHAPE, "segment params must be an object")
    stated = {name: stated_operator(raw) for name, raw in supplied.items()}  # validated, so no shape is left to check
    params = _merge(segment, entry.get("preset"), {n: v for n, (op, v) in stated.items() if op is None})
    if isinstance(params, ComposeRefusal):
        return params
    operators = {n: op for n, (op, _) in stated.items() if op is not None}
    params |= {n: tuple(v) if operators[n] == "between" else v for n, (_, v) in stated.items() if n in operators}
    for name, param in segment.parameters.items():
        if name not in params:
            if param.default is None:
                return ComposeRefusal(RefusalReason.UNBOUND_PARAMETER, f"{segment.name!r} needs {name!r}")
            params[name] = _preset_value(param, param.default)
    return BoundSegment(entry["segment"], params, exclude=_excludes(entry), operators=operators)


def _query_filter(entry: dict[str, Any]) -> QueryFilter:
    """A filter the shared validator has passed, in either wire form, as the compiler's QueryFilter."""
    read = read_filter(entry)
    return QueryFilter(read.dimension, _CUBE_OPS[read.operator], read.values)


def bind_metric_request(request: object, catalog: MeasureCatalog) -> MetricRead | ComposeRefusal:
    """Bind a structured EvaluateMetrics request to one metric read, or refuse it.

    The one shared request validator decides first, in its order (shape, metric and entity, segments,
    groupBy, filters, the cohort rule), as the handler and graph do. A failed import fails loudly. A call it
    passes is then bound: presets, defaults and exact values merged into each segment, and each filter read.
    Composition refusals (fan-out, reachability of a dimension) stay the compiler's.
    """
    refused = validate_request(request, catalog)
    if refused is not None:
        return ComposeRefusal(RefusalReason(refused.code), refused.detail)
    assert isinstance(request, dict)
    segments = _bind_segments(_list(request, "segments"), catalog)
    if isinstance(segments, ComposeRefusal):
        return segments
    groups: list[SegmentGroup] = []
    for entry in _list(request, "segmentGroups"):
        bound = _bind_segments(entry["segments"], catalog)
        if isinstance(bound, ComposeRefusal):
            return bound
        groups.append(SegmentGroup(entry["logic"], bound))
    group = _list(request, "groupBy")
    return MetricRead(
        entity=str(request["entity"]),
        metric=_metrics(request)[0],
        segments=segments,
        segment_logic=request.get("segmentLogic") or "AND",
        group_by=group[0].get("field") if group else None,
        filters=tuple(_query_filter(entry) for entry in request.get("filters") or []),
        time_range=_time_range(request.get("timeRange")),
        group_grain=group[0].get("grain") if group else None,
        segment_groups=tuple(groups),
    )


def _bind_segments(entries: list[Any], catalog: MeasureCatalog) -> tuple[BoundSegment, ...] | ComposeRefusal:
    """Each entry bound in order, or the first refusal."""
    bound: list[BoundSegment] = []
    for entry in entries:
        segment = _bind_segment(entry, catalog)
        if isinstance(segment, ComposeRefusal):
            return segment
        bound.append(segment)
    return tuple(bound)


def _time_range(raw: dict[str, Any] | None) -> TimeRange | None:
    """The wire timeRange as a TimeRange; its validity is the compiler's (invalid_time_range)."""
    return None if raw is None else TimeRange(**{_TIME_RANGE_KEYS[k]: v for k, v in raw.items()})
