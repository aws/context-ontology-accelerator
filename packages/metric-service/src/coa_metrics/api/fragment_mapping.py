# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Mapping between the generated fragment contract and the storage dataclasses.

The Smithy-generated request/response models (`coa_control_plane_server.models`)
and the Neptune storage dataclasses (`coa_metrics.neptune_client`) are separate
bounded contexts. This module is the single place they translate — so the three
write handlers (create / update / validate) don't each re-implement the mapping.

Enum values travel UPPER on the wire (Smithy idiom) and are stored lower-case to
match the compute-layer vocabulary. Scalar values (parameter defaults, filter
literals, preset bindings) are carried through as strings; the compute layer
coerces them to their declared types when it builds the composer's metric.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from coa_common.fragment_contract import (
    Filter,
    FragmentSpec,
    Join,
    JoinOn,
    MetricMeasure,
    MetricParameter,
)

if TYPE_CHECKING:
    from coa_control_plane_server.models.fragment_spec import FragmentSpec as FragmentSpecRequest
    from coa_control_plane_server.models.metric_filter import MetricFilter as MetricFilterRequest
    from coa_control_plane_server.models.metric_join import MetricJoin as MetricJoinRequest
    from coa_control_plane_server.models.metric_measure import MetricMeasure as MetricMeasureRequest
    from coa_control_plane_server.models.metric_parameter import MetricParameter as MetricParameterRequest


def _enum_value(value: Any) -> str:
    """Return a Smithy enum's string value (``member.value`` or the bare string)."""
    return value.value if hasattr(value, "value") else str(value)


# ── Request (generated) → storage dataclass ─────────────────────────────


def fragment_from_request(fragment: FragmentSpecRequest | None) -> FragmentSpec | None:
    """Convert the generated FragmentSpec into the storage dataclass, or None."""
    if fragment is None:
        return None
    return FragmentSpec(
        member_key=fragment.member_key,
        joins=[_join_from_request(j) for j in fragment.joins or []],
        filters=[_filter_from_request(f) for f in fragment.filters or []],
        parameters=[_param_from_request(p) for p in fragment.parameters or []],
        presets=fragment.presets or {},
        dimensions=fragment.dimensions or {},
        dimension_joins={name: _join_from_request(j) for name, j in (fragment.dimension_joins or {}).items()},
        subject=list(fragment.subject or []),
        numeric=list(fragment.numeric or []),
        measures=[_measure_from_request(m) for m in fragment.measures or []],
    )


def _join_from_request(j: MetricJoinRequest) -> Join:
    return Join(
        table=j.table,
        alias=j.alias,
        on=[JoinOn(left=o.left, right=o.right) for o in j.on],
        relationship=_enum_value(j.relationship).lower() if j.relationship else "one_to_many",
    )


def _filter_from_request(f: MetricFilterRequest) -> Filter:
    return Filter(column=f.column, op=_enum_value(f.op).lower(), param=f.param, value=f.value)


def _param_from_request(p: MetricParameterRequest) -> MetricParameter:
    return MetricParameter(
        name=p.name,
        type=_enum_value(p.type).lower(),
        default=p.default_value,
        minimum=p.minimum,
        maximum=p.maximum,
        allowed_values=list(p.allowed_values or []),
        entity_class=p.entity_class or "",
        omit_when_negated=bool(p.omit_when_negated),
    )


def _measure_from_request(m: MetricMeasureRequest) -> MetricMeasure:
    return MetricMeasure(
        name=m.name,
        agg=_enum_value(m.agg).lower(),
        joins=[_join_from_request(j) for j in m.joins or []],
        column=m.column or "",
        parameters=[_param_from_request(p) for p in m.parameters or []],
        filters=[_filter_from_request(f) for f in m.filters or []],
    )


# ── Storage dataclass → response dict (camelCase, UPPER enums) ───────────


def fragment_to_dict(fragment: FragmentSpec | None) -> dict[str, Any] | None:
    """Convert the storage FragmentSpec into a camelCase response dict, or None."""
    if fragment is None:
        return None
    return {
        "memberKey": fragment.member_key,
        **_query_fields_to_dict(fragment),
        **_dimension_measure_fields_to_dict(fragment),
    }


def _query_fields_to_dict(fragment: FragmentSpec) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if fragment.joins:
        out["joins"] = [_join_to_dict(j) for j in fragment.joins]
    if fragment.filters:
        out["filters"] = [_filter_to_dict(f) for f in fragment.filters]
    if fragment.parameters:
        out["parameters"] = [_param_to_dict(p) for p in fragment.parameters]
    if fragment.presets:
        out["presets"] = fragment.presets
    return out


def _dimension_measure_fields_to_dict(fragment: FragmentSpec) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if fragment.dimensions:
        out["dimensions"] = fragment.dimensions
    if fragment.dimension_joins:
        out["dimensionJoins"] = {name: _join_to_dict(j) for name, j in fragment.dimension_joins.items()}
    if fragment.subject:
        out["subject"] = fragment.subject
    if fragment.numeric:
        out["numeric"] = fragment.numeric
    if fragment.measures:
        out["measures"] = [_measure_to_dict(m) for m in fragment.measures]
    return out


def _join_to_dict(j: Join) -> dict[str, Any]:
    return {
        "table": j.table,
        "alias": j.alias,
        "on": [{"left": o.left, "right": o.right} for o in j.on],
        "relationship": j.relationship.upper(),
    }


def _filter_to_dict(f: Filter) -> dict[str, Any]:
    out: dict[str, Any] = {"column": f.column, "op": f.op.upper()}
    if f.param is not None:
        out["param"] = f.param
    if f.value is not None:
        out["value"] = f.value
    return out


def _param_to_dict(p: MetricParameter) -> dict[str, Any]:
    out: dict[str, Any] = {"name": p.name, "type": p.type.upper()}
    if p.default is not None:
        out["defaultValue"] = p.default
    if p.minimum is not None:
        out["minimum"] = p.minimum
    if p.maximum is not None:
        out["maximum"] = p.maximum
    if p.allowed_values:
        out["allowedValues"] = p.allowed_values
    if p.entity_class:
        out["entityClass"] = p.entity_class
    if p.omit_when_negated:
        out["omitWhenNegated"] = True
    return out


def _measure_to_dict(m: MetricMeasure) -> dict[str, Any]:
    out: dict[str, Any] = {"name": m.name, "agg": m.agg.upper()}
    if m.joins:
        out["joins"] = [_join_to_dict(j) for j in m.joins]
    if m.column:
        out["column"] = m.column
    if m.parameters:
        out["parameters"] = [_param_to_dict(p) for p in m.parameters]
    if m.filters:
        out["filters"] = [_filter_to_dict(f) for f in m.filters]
    return out
