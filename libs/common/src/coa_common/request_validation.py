# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ONE request validator for EvaluateMetrics on every layer: ``validate_request(call, catalog)``.

It runs the whole request-level order and stops at the first failing step:

1. the request shape: members, containers and names, ``segmentLogic`` and polarity (the shared reading), served
   features, one metric, the condition cap, and the exclusion rule; ``segmentGroups`` (one level of grouping)
   first, when present: groups served, the empty list, nesting, undeclared members, types, one spelling per question;
   the cap counts every segment and the exclusion rule holds at each level;
2. the metric and the entity: ``wrong_kind``, ``unknown_metric``, ``incompatible_member``, and whether the
   metric's dataset reaches the entity (``unreachable_dimension``, ``ambiguous_join_path``, ``fan_out_refused``);
3. the segments: their kind (``wrong_kind``, ``unknown_metric``), the member they select (``incompatible_member``)
   and their dataset's reach, then their parameters (presets, declared names, single values of the declared type,
   IRIs, bounds and enums, preset conflicts, unbound parameters);
4. ``groupBy``: a declared dimension the metric allows (``undeclared_dimension``);
5. the filters, by ``filter_options.validate``, on the fields this read may
   filter: declared filterable AND, if the metric lists ``allowedFilters``, listed;

and last the filter-only cohort rule: a member count names a segment or a filter on the entity's own dimensions.
Steps 2 to 5 read a grouped call's segments as one list: the call's, then each group's.

``catalog`` is read structurally (``RequestCatalog``); tier1's ``MeasureCatalog`` has this shape, and the handler
and graph pass theirs. Standard library only, like ``filter_options``: the graph prototype loads it from the checkout.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from .filter_options import Refusal, validate
from .segment_options import SegmentOptionError, exclusion_allowed, polarity, segment_logic

MEMBER_COUNT = "member_count"
MAX_MEMBERS = 100_000  # governed_model.sources.MAX_ROWS (this reader imports no model; a test pins them equal)
REQUEST_KEYS = frozenset(
    {
        "entity",
        "segments",
        "segmentGroups",
        "segmentLogic",
        "metrics",
        "read",
        "groupBy",
        "filters",
        "maxMembers",
        "timeRange",
    }
)
_SEGMENT_KEYS = frozenset({"segment", "preset", "params", "polarity"})
_SEGMENT_GROUP_KEYS = frozenset({"logic", "segments"})
_NESTING_KEYS = frozenset({"segmentGroups", "segments", "logic"})
_GROUP_KEYS = frozenset({"field", "grain"})
_TIME_RANGE_KEYS = frozenset({"start", "end", "period", "basePeriod", "reference", "calendar"})
_RESERVED_KEYS = ("orderBy", "limit")
_MANY_TO_ONE = frozenset({"many_to_one", "one_to_one"})
_PARAM_OPERATORS = frozenset({"eq", "gt", "gte", "lt", "lte", "between"})
_IRI = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:[^\s<>\"{}|^`\\]+")


class ReachCatalog(Protocol):
    """The dataset and relationship declarations used to bind a member entity."""

    @property
    def datasets(self) -> Mapping[str, Any]:
        """Dataset name to an object whose ``fields`` maps a field name to its declaration."""

    @property
    def relationships(self) -> Sequence[Any]:
        """Declared joins: ``from_dataset``, ``to_dataset``, ``to_columns`` and ``cardinality``."""


class RequestCatalog(ReachCatalog, Protocol):
    """What the request validator reads; tier1's MeasureCatalog has exactly this shape."""

    @property
    def entities(self) -> Mapping[str, Any]:
        """Entity name to an object with ``dataset``, ``key`` and ``dimensions`` (dataset.field names)."""

    @property
    def segments(self) -> Mapping[str, Any]:
        """Segment name to ``dataset``, ``entity``, ``parameters`` and ``presets``."""

    @property
    def metrics(self) -> Mapping[str, Any]:
        """Metric name to ``dataset``, ``allowed_dimensions`` and ``allowed_filters``."""

    @property
    def max_segments(self) -> int:
        """The condition cap."""

    # Optional: ``serves_segment_groups``, whether this layer's compiler serves segmentGroups; absent is False.
    # Optional: ``serves_param_operators``, whether it serves a parameter value that states its comparison (False).


class _Refused(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.refusal = Refusal(code, detail)


def _refuse(code: str, detail: str) -> _Refused:
    return _Refused(code, detail)


def validate_request(
    call: object,
    catalog: RequestCatalog,
    *,
    allow_exclusion: bool | None = None,
    max_members: int = MAX_MEMBERS,
    serves_groups: bool | None = None,
) -> Refusal | None:
    """None when the call is valid against ``catalog``, else the first refusal in the shared order.

    ``allow_exclusion`` is COA_ALLOW_EXCLUSION unless the caller pins it (tier1's catalog carries its own).
    ``max_members`` is the highest maxMembers a members read may name; 100,000 unless the caller passes it.
    ``serves_groups`` is the catalog's ``serves_segment_groups`` (False when absent) unless the caller pins it.
    """
    allowed = exclusion_allowed() if allow_exclusion is None else allow_exclusion
    groups = getattr(catalog, "serves_segment_groups", False) if serves_groups is None else serves_groups
    try:
        request = _shape(call, catalog, getattr(catalog, "allow_exclusion", allowed), max_members, groups)
        _metric_and_entity(request, catalog)
        _segments(request, catalog)
        _group_by(request, catalog)
    except _Refused as refused:
        return refused.refusal
    filtered = validate(request.get("filters"), _filter_fields(request, catalog))
    return filtered or _cohort(request, catalog)


def shape_refusal(
    call: object,
    *,
    max_segments: int,
    allow_exclusion: bool | None = None,
    max_members: int = MAX_MEMBERS,
    serves_groups: bool = False,
) -> Refusal | None:
    """Step 1 alone, for a layer whose catalog is not yet in RequestCatalog's shape (the graph route)."""
    allowed = exclusion_allowed() if allow_exclusion is None else allow_exclusion
    try:
        _shape(call, _Limits(max_segments), allowed, max_members, serves_groups)
    except _Refused as refused:
        return refused.refusal
    return None


class _Limits:
    def __init__(self, max_segments: int) -> None:
        self.max_segments = max_segments


# --- step 1: shape ---------------------------------------------------------------------


def _list(request: Mapping[str, Any], key: str) -> list[Any]:
    value = request.get(key, [])
    return value if isinstance(value, list) else [value]


def _undeclared(entries: list[Any], allowed: frozenset[str], where: str) -> None:
    for entry in entries:
        if not isinstance(entry, dict):
            raise _refuse("invalid_shape", f"each {where} entry must be an object")
        unknown = sorted(set(entry) - allowed)
        if unknown:
            raise _refuse("undeclared_field", f"{where} does not take {unknown}")


def _shape(
    call: object, catalog: RequestCatalog | _Limits, allow_exclusion: bool, max_members: int, serves_groups: bool
) -> dict[str, Any]:
    """Unknown members anywhere first, then the groups, containers and names, served features, arity and exclusion.

    The call itself is returned for a flat call; a grouped call's view for steps 2 to 5 lists every segment.
    """
    if not isinstance(call, dict):
        raise _refuse("invalid_shape", "the request must be an object")
    unknown = sorted(set(call) - REQUEST_KEYS - set(_RESERVED_KEYS))
    if unknown:
        raise _refuse("undeclared_field", f"the request does not take {unknown}")
    groups = _segment_groups(call, serves_groups) if "segmentGroups" in call else []
    _undeclared([call["timeRange"]] if "timeRange" in call else [], _TIME_RANGE_KEYS, "timeRange")
    _undeclared(_list(call, "segments"), _SEGMENT_KEYS, "segments")
    _undeclared(_list(call, "groupBy"), _GROUP_KEYS, "groupBy")
    _types(call)
    grouped = [s for group in groups for s in group["segments"]]
    _features(call, allow_exclusion, grouped)
    _members_bound(call, max_members)
    _arity(call, catalog, len(grouped))
    _exclusion(call, groups)
    if "segmentGroups" not in call:
        return call
    view = {k: v for k, v in call.items() if k != "segmentGroups"}
    return {**view, "segments": _list(call, "segments") + grouped}


def _segment_groups(call: dict[str, Any], serves: bool) -> list[dict[str, Any]]:
    """The group rules, in the contract note's order; the groups when they pass."""
    groups = _group_container(call, serves)
    inner = [s for g in groups if isinstance(g.get("segments"), list) for s in g["segments"]]
    logic = _group_members(groups, inner)
    _one_spelling(call, groups, logic)
    return [{"logic": level, "segments": g["segments"]} for level, g in zip(logic, groups, strict=True)]


def _group_container(call: dict[str, Any], serves: bool) -> list[dict[str, Any]]:
    """Groups served (whenever the member is present), the list (not empty), and each entry an object."""
    if not serves:
        raise _refuse("unsupported_feature", "not served: ['segmentGroups']")
    groups = call["segmentGroups"]
    if not isinstance(groups, list):
        raise _refuse("invalid_shape", "segmentGroups must be a list")
    if not groups:
        raise _refuse("unsupported_composition", "an empty segmentGroups is a flat request")
    if any(not isinstance(g, dict) for g in groups):
        raise _refuse("invalid_shape", "each segmentGroups entry must be an object")
    return groups


def _group_members(groups: list[dict[str, Any]], inner: list[Any]) -> list[str]:
    """Nesting, undeclared members and types; each group's logic, read as ``segmentLogic`` is."""
    if any("segmentGroups" in g for g in groups) or any(isinstance(s, dict) and _NESTING_KEYS & set(s) for s in inner):
        raise _refuse("unsupported_composition", "nesting deeper than one level")
    _undeclared(groups, _SEGMENT_GROUP_KEYS, "segmentGroups")
    if any("logic" not in g or not isinstance(g.get("segments"), list) for g in groups):
        raise _refuse("invalid_shape", "each segmentGroups entry needs logic and a segments list")
    _undeclared(inner, _SEGMENT_KEYS, "segmentGroups[].segments")
    logic = [_group_logic(g["logic"]) for g in groups]
    try:
        for segment in inner:
            polarity(segment.get("polarity"), "wire")
    except SegmentOptionError as unreadable:
        raise _refuse(unreadable.code, f"segmentGroups[].segments[].{unreadable.member} is {unreadable.code}") from None
    error = _entry_type_error({"segments": inner})
    if error:
        raise _refuse("invalid_shape", error.replace("segments[]", "segmentGroups[].segments[]"))
    return logic


def _group_logic(value: object) -> str:
    """A group's logic, read as ``segmentLogic`` is; required, so null is ``invalid_type`` rather than the default."""
    try:
        if value is None:
            raise SegmentOptionError("logic", "invalid_type")
        return segment_logic(value, "wire")
    except SegmentOptionError as unreadable:
        raise _refuse(unreadable.code, f"segmentGroups[].logic is {unreadable.code}") from None


def _one_spelling(call: dict[str, Any], groups: list[dict[str, Any]], logic: list[str]) -> None:
    """A grouped call that a flat call already spells is refused, so each question has one spelling."""
    if any(len(g["segments"]) < 2 for g in groups):
        raise _refuse("unsupported_composition", "a group needs at least two segments")
    if _call_logic(call) in logic:
        raise _refuse("unsupported_composition", "a group with the call's own logic is a flat request")
    if len(_list(call, "segments")) + len(groups) < 2:
        raise _refuse("unsupported_composition", "a single group is a flat request")


def _call_logic(call: dict[str, Any]) -> str:
    try:
        return segment_logic(call.get("segmentLogic"), "wire")
    except SegmentOptionError:
        return ""  # _types refuses it next, with today's code


def _types(request: dict[str, Any]) -> None:
    lists = [k for k in ("segments", "metrics", "groupBy") if not isinstance(request.get(k, []), list)]
    if lists or not isinstance(request.get("entity"), str) or not request["entity"]:
        raise _refuse("invalid_shape", f"entity must be a name and {lists or 'lists'} lists")
    try:
        for segment in request.get("segments", []):
            polarity(segment.get("polarity"), "wire")
        segment_logic(request.get("segmentLogic"), "wire")
    except SegmentOptionError as unreadable:
        raise _refuse(unreadable.code, f"{unreadable.member} is {unreadable.code}") from None
    error = _entry_type_error(request)
    if error:
        raise _refuse("invalid_shape", error)


def _entry_type_error(request: dict[str, Any]) -> str | None:
    segments, groups = request.get("segments", []), request.get("groupBy", [])
    if any(not isinstance(s.get("segment"), str) for s in segments):
        return "segments[].segment must be a name"
    if any(not isinstance(s.get("preset", ""), str) for s in segments):
        return "segments[].preset must be a phrase"
    if any(not isinstance(g.get("field"), str) for g in groups):
        return "groupBy[].field must be a dataset.field name"
    if any(not isinstance(g.get("grain", ""), str) for g in groups):
        return "groupBy[].grain must be a grain name"
    if any(not isinstance(v, str) for v in request.get("timeRange", {}).values()):
        return "timeRange values must be strings"
    return None


def _excludes(segment: Mapping[str, Any]) -> bool:
    return polarity(segment.get("polarity"), "wire") == "EXCLUDE"


def _features(request: dict[str, Any], allow_exclusion: bool, grouped: list[Any]) -> None:
    reserved = [k for k in ("orderBy",) if k in request]
    if "limit" in request and not _is_members_read(request):
        reserved.append("limit")
    if not allow_exclusion:
        reserved += ["polarity" for s in _list(request, "segments") + grouped if _excludes(s)]
    if "read" in request and not _is_count_read(request) and not _is_members_read(request):
        reserved.append("read")
    if len(_list(request, "groupBy")) > 1:
        reserved.append("more than one groupBy dimension")
    if reserved:
        raise _refuse("unsupported_feature", f"not served: {reserved}")


def _members_bound(request: dict[str, Any], max_members: int) -> None:
    """A members read names its bound: an integer from 1 to the source's ``max_members``; no other read takes one."""
    if not _is_members_read(request):
        if "maxMembers" in request:
            raise _refuse("unsupported_feature", "not served: ['maxMembers']")
        return
    if "maxMembers" not in request:
        raise _refuse("undeclared_field", "a members read needs maxMembers")
    bound = request["maxMembers"]
    if isinstance(bound, bool) or not isinstance(bound, int):
        raise _refuse("invalid_type", "maxMembers is an integer")
    if not 1 <= bound <= max_members:
        raise _refuse("out_of_bounds", f"maxMembers is 1 to {max_members}")
    sample = request.get("limit")
    if sample is None:
        return
    if isinstance(sample, bool) or not isinstance(sample, int):
        raise _refuse("invalid_type", "limit is an integer")
    if not 1 <= sample <= bound:
        raise _refuse("out_of_bounds", f"limit is 1 to maxMembers ({bound})")


def _is_count_read(request: Mapping[str, Any]) -> bool:
    return request.get("read") == "count" and "metrics" not in request and "groupBy" not in request


def _is_members_read(request: Mapping[str, Any]) -> bool:
    return request.get("read") == "members" and not any(k in request for k in ("metrics", "groupBy", "timeRange"))


def _metrics(request: Mapping[str, Any]) -> list[Any]:
    member_read = _is_count_read(request) or _is_members_read(request)
    return [MEMBER_COUNT] if member_read else _list(request, "metrics")


def _arity(request: dict[str, Any], catalog: RequestCatalog | _Limits, grouped: int) -> None:
    metrics, conditions = _metrics(request), len(_list(request, "segments")) + grouped
    if len(metrics) != 1 or not isinstance(metrics[0], str):
        raise _refuse("unsupported_composition", "a metric read names exactly one metric")
    if conditions > catalog.max_segments:
        raise _refuse("unsupported_composition", f"{conditions} conditions; at most {catalog.max_segments}")


def _exclusion(request: dict[str, Any], groups: list[dict[str, Any]]) -> None:
    """Today's rule at each level: a group counts as one positive item of the call's level."""
    _level_exclusion(request.get("segmentLogic"), _list(request, "segments"), positive_items=len(groups))
    for group in groups:
        _level_exclusion(group["logic"], group["segments"], positive_items=0)


def _level_exclusion(logic: object, segments: list[Any], *, positive_items: int) -> None:
    items = len(segments) + positive_items
    excluded = sum(1 for s in segments if _excludes(s))
    if excluded and logic == "OR" and items > 1:
        raise _refuse("unsupported_feature", "an excluded segment needs an AND group")
    if excluded and excluded == items:
        raise _refuse("unsupported_feature", "exclusion needs at least one positive segment")


# --- step 2: metric and entity ---------------------------------------------------------


def _metric_and_entity(request: dict[str, Any], catalog: RequestCatalog) -> None:
    metric = _metrics(request)[0]
    if metric in catalog.segments:
        raise _refuse("wrong_kind", f"{metric!r} is a segment, not a metric")
    if metric != MEMBER_COUNT and metric not in catalog.metrics:
        raise _refuse("unknown_metric", f"no metric {metric!r}")
    entity = catalog.entities.get(request["entity"])
    if entity is None:
        raise _refuse("incompatible_member", f"no entity {request['entity']!r}")
    if metric != MEMBER_COUNT:
        _reaches(catalog, catalog.metrics[metric].dataset, entity, many_to_one=True)


def entity_reach_refusal(catalog: ReachCatalog, dataset: str, entity: Any, *, many_to_one: bool) -> Refusal | None:
    """The same member binding used by request validation, without validating an entire call."""
    try:
        _reaches(catalog, dataset, entity, many_to_one=many_to_one)
    except _Refused as refused:
        return refused.refusal
    return None


def _forward(catalog: ReachCatalog, dataset: str) -> list[Any]:
    return [r for r in catalog.relationships if r.from_dataset == dataset and _cardinality(r) in _MANY_TO_ONE]


def _cardinality(rel: Any) -> str:
    value = getattr(rel.cardinality, "value", rel.cardinality)
    return str(value).lower() if value is not None else ""


def _paths(catalog: ReachCatalog, start: str, goal: str) -> int:
    """How many simple many->one paths lead from ``start`` to ``goal`` (tier1's _paths, counted)."""
    found = 0
    frontier: list[tuple[Any, ...]] = [()]
    for _ in range(len(catalog.datasets)):
        extended = [(*p, r) for p in frontier for r in _forward(catalog, p[-1].to_dataset if p else start)]
        simple = [p for p in extended if p[-1].to_dataset not in {start, *(r.to_dataset for r in p[:-1])}]
        found += sum(1 for p in simple if p[-1].to_dataset == goal)
        frontier = [p for p in simple if p[-1].to_dataset != goal]
    return found


def _reaches(catalog: ReachCatalog, dataset: str, entity: Any, *, many_to_one: bool) -> None:
    """``dataset`` holds the entity key, or reaches it by one declared relationship."""
    if dataset == entity.dataset:
        return
    rels = [r for r in catalog.relationships if r.from_dataset == dataset and r.to_dataset == entity.dataset]
    if len(rels) > 1 or _paths(catalog, dataset, entity.dataset) > 1:
        raise _refuse("ambiguous_join_path", f"several declared paths from {dataset!r} to the entity")
    if not rels or tuple(rels[0].to_columns) != (entity.key,):
        raise _refuse("unreachable_dimension", f"{dataset!r} has no declared relationship to the entity")
    if many_to_one and _cardinality(rels[0]) not in _MANY_TO_ONE:
        raise _refuse("fan_out_refused", f"{getattr(rels[0], 'name', '')!r} has no declared many->one cardinality")


# --- step 3: segments ------------------------------------------------------------------


def _segments(request: dict[str, Any], catalog: RequestCatalog) -> None:
    names = [s.get("segment") for s in _list(request, "segments")]
    if any(n in catalog.metrics or n == MEMBER_COUNT for n in names):
        raise _refuse("wrong_kind", "a metric is named where a segment is required")
    missing = [n for n in names if n not in catalog.segments]
    if missing:
        raise _refuse("unknown_metric", f"no segment {missing[0]!r}")
    entity = catalog.entities[request["entity"]]
    for entry in _list(request, "segments"):
        segment = catalog.segments[entry["segment"]]
        if segment.entity != request["entity"]:
            raise _refuse("incompatible_member", f"{segment.name!r} selects {segment.entity!r}")
        _reaches(catalog, segment.dataset, entity, many_to_one=False)
    for entry in _list(request, "segments"):
        _bind(catalog.segments[entry["segment"]], entry, getattr(catalog, "serves_param_operators", False))


def stated_operator(raw: object, serves: bool = True) -> tuple[str | None, object]:
    """A parameter value as (operator, bounds): ``{"operator": op, "value": v}`` states its own comparison.

    The bounds are a list, two for ``between``. Any other value, or any value where the layer does not serve
    operators, is returned as it is with no operator.
    """
    if not (serves and isinstance(raw, dict) and set(raw) == {"operator", "value"}):
        return None, raw
    return raw["operator"], raw["value"]


def _bind(segment: Any, entry: Mapping[str, Any], serves: bool) -> None:
    supplied = entry.get("params", {})
    if not isinstance(supplied, dict):
        raise _refuse("invalid_shape", "segment params must be an object")
    preset = entry.get("preset")
    if preset is not None and preset not in segment.presets:
        raise _refuse("unknown_preset", f"{segment.name!r} declares no preset {preset!r}")
    fixed = dict(segment.presets.get(preset, {})) if isinstance(preset, str) else {}
    for name, raw in supplied.items():
        param = segment.parameters.get(name)
        if param is None:
            raise _refuse("undeclared_field", f"{segment.name!r} has no parameter {name!r}")
        operator, value = stated_operator(raw, serves)
        if operator is None:
            _value(param, value)
        else:
            _stated(param, operator, value)
        if name in fixed and (operator is not None or not _equal(param, fixed[name], value)):
            raise _refuse("binding_conflict", f"{name!r} is {value!r}, but {preset!r} sets it")
    bound = {**fixed, **supplied}
    unbound = [n for n, p in segment.parameters.items() if n not in bound and p.default is None]
    if unbound:
        raise _refuse("unbound_parameter", f"{segment.name!r} needs {unbound[0]!r}")


def _stated(param: Any, operator: object, value: object) -> None:
    """A number compared by a stated operator: one value, or for ``between`` a low and a high, each within bounds."""
    if _kind(param) != "number" or operator not in _PARAM_OPERATORS:
        raise _refuse("not_in_enum", f"{param.name!r} is not compared by {operator!r}")
    bounds = value if operator == "between" else [value]
    if not isinstance(bounds, list) or len(bounds) != (2 if operator == "between" else 1):
        raise _refuse(
            "invalid_shape", f"{operator} takes {'a low and a high' if operator == 'between' else 'one value'}"
        )
    for bound in bounds:
        _value(param, bound)
    low, high = _number(bounds[0]), _number(bounds[-1])
    if low is not None and high is not None and low > high:
        raise _refuse("invalid_shape", f"between takes a low then a high; got {bounds[0]} > {bounds[1]}")


def _kind(param: Any) -> str:
    return str(getattr(param.type, "value", param.type)).lower()


def _number(value: object) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        number = Decimal(repr(value)) if isinstance(value, float) else Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _equal(param: Any, a: object, b: object) -> bool:
    if _kind(param) == "number":
        x, y = _number(a), _number(b)
        return x is not None and x == y
    return a == b


def _value(param: Any, value: object) -> None:
    """One caller value against its parameter: a single value, its type, an IRI, then its domain."""
    if isinstance(value, (dict, list, tuple)):
        raise _refuse("invalid_shape", f"{param.name!r} needs a single value, not a container")
    kind = _kind(param)
    if kind == "number":
        finite = isinstance(value, (int, Decimal)) or (isinstance(value, float) and math.isfinite(value))
        if isinstance(value, bool) or not finite or (isinstance(value, Decimal) and not value.is_finite()):
            raise _refuse("invalid_type", f"{param.name!r} needs a finite number, not {value!r}")
    elif kind in ("enum", "entity") and not isinstance(value, str):
        raise _refuse("invalid_type", f"{param.name!r} needs a string, not {value!r}")
    if getattr(param, "iri", False) and not _IRI.fullmatch(str(value)):
        raise _refuse("invalid_iri", f"{param.name!r} needs an absolute IRI, not {value!r}")
    _domain(param, kind, value)


def _domain(param: Any, kind: str, value: object) -> None:
    """tier1's validate_value: bounds for a number, the enum's values, and no TIME_WINDOW."""
    if kind == "number":
        number = _number(value)
        low, high = getattr(param, "minimum", None), getattr(param, "maximum", None)
        if number is None:
            raise _refuse("out_of_bounds", f"{value!r} is not a finite number")
        if (low is not None and number < Decimal(str(low))) or (high is not None and number > Decimal(str(high))):
            raise _refuse("out_of_bounds", f"{value} is outside [{low}, {high}]")
    elif kind in ("enum", "entity") and str(value) not in (getattr(param, "allowed_values", None) or (str(value),)):
        raise _refuse("not_in_enum", f"{value!r} not allowed")  # an entity's declared member IRIs too
    elif kind == "time_window":
        raise _refuse("bad_definition", f"{param.name!r} is a TIME_WINDOW, which is unsupported")


# --- step 4: groupBy -------------------------------------------------------------------


def _group_by(request: dict[str, Any], catalog: RequestCatalog) -> None:
    groups = _list(request, "groupBy")
    if not groups:
        return
    name = groups[0]["field"]
    dataset, _, column = name.partition(".")
    declared = catalog.datasets[dataset].fields.get(column) if dataset in catalog.datasets else None
    if declared is None or not getattr(declared, "dimension", False):
        raise _refuse("undeclared_dimension", f"{name!r} is not a declared dimension")
    metric = _metrics(request)[0]
    allowed = catalog.metrics[metric].allowed_dimensions if metric in catalog.metrics else ()
    if allowed and name not in allowed:
        raise _refuse("undeclared_dimension", f"{metric!r} does not allow {name!r}")


# --- step 5: filters, then the cohort rule ---------------------------------------------


class _ReadField:
    """A field as the filter validator sees it for one read: filterable here, or not."""

    def __init__(self, declared: Any, filterable: bool) -> None:
        self.name, self.datatype, self.filterable = declared.name, declared.datatype, filterable
        self.allowed_values = tuple(getattr(declared, "allowed_values", ()))
        self.scale, self.precision = getattr(declared, "scale", None), getattr(declared, "precision", None)


def _filter_fields(request: Mapping[str, Any], catalog: RequestCatalog) -> dict[str, _ReadField]:
    metric = _metrics(request)[0]
    listed = tuple(catalog.metrics[metric].allowed_filters) if metric in catalog.metrics else ()
    return {
        f"{name}.{f.name}": _ReadField(f, bool(f.filterable) and (not listed or f"{name}.{f.name}" in listed))
        for name, dataset in catalog.datasets.items()
        for f in dataset.fields.values()
    }


def _cohort(request: Mapping[str, Any], catalog: RequestCatalog) -> Refusal | None:
    """A member count names its cohort by a segment or a filter on the entity's own dimensions."""
    if _metrics(request) != [MEMBER_COUNT] or _list(request, "segments"):
        return None
    own = set(catalog.entities[request["entity"]].dimensions)
    named = {f.get("dimension", f.get("field")) for f in _list(request, "filters") if isinstance(f, dict)}
    if own & named:
        return None
    return Refusal("unsupported_composition", "a member count takes a segment, or a filter on the entity's dimensions")
