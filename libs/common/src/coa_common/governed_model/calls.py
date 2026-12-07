# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The structured-call capability gate.

``plan_call`` resolves which source answers a call and every capability the call needs
(``read:<READ>``, ``aggregate:<AGG>``, ``groupBy``, ``grain:<GRAIN>``). If the source does
not declare one, the call is refused with ``unsupported_capability`` naming it, and the
executor is never invoked.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from coa_common.governed_model import _shape
from coa_common.governed_model.entities import RdfIriIdentity
from coa_common.governed_model.metrics import AggMeasure
from coa_common.governed_model.refusals import CORRUPT_RECORD, SCHEMA_VALIDATION, UNSUPPORTED_CAPABILITY, ModelError

READS = frozenset({"MEMBERS", "COUNT", "MEASURE"})


@dataclass(frozen=True)
class CallPlan:
    """A call admitted by the gate: its source and the capabilities it uses."""

    data_source_id: str
    read: str
    metric_ids: tuple[str, ...]
    group_by: tuple[dict[str, Any], ...]
    required: tuple[str, ...]


def _entity_source(catalog: Any, namespace: str, entity_id: str) -> str:
    identity = catalog.get_entity(namespace, entity_id).identity
    if isinstance(identity, RdfIriIdentity):
        dataset = next(d for d in catalog.datasets(namespace) if d.source.graph_class == identity.class_iri)
    else:
        dataset = catalog.get_dataset(namespace, identity.dataset)
    return str(dataset.source.data_source_id)


def _metric_needs(catalog: Any, namespace: str, metric_ids: list[str]) -> tuple[set[str], list[str]]:
    sources, needs = set(), []
    for metric_id in metric_ids:
        metric = catalog.get_metric(namespace, metric_id)
        if isinstance(metric.measure, AggMeasure):
            sources.add(catalog.get_dataset(namespace, metric.dataset).source.data_source_id)
            needs.append(f"aggregate:{metric.measure.agg}")
        else:
            sources.add(metric.measure.data_source_id)
    return sources, needs


def _call_source(catalog: Any, namespace: str, call: Any, metric_sources: set[str]) -> str:
    if "entity" in call:
        metric_sources.add(_entity_source(catalog, namespace, _shape.text(call["entity"], "call.entity")))
    if len(metric_sources) != 1:
        raise ModelError(SCHEMA_VALIDATION, f"a call is answered by exactly one source, not {sorted(metric_sources)}")
    return metric_sources.pop()


def _group_needs(group_by: list[Any]) -> tuple[list[str], list[tuple[str, bool]]]:
    """The capabilities grouping needs, and each grouped field with whether it has a grain."""
    needs, fields = (["groupBy"] if group_by else []), []
    for item in group_by:
        doc = _shape.mapping(item, "call.groupBy[]")
        _shape.members(doc, "call.groupBy[]", ("field",), ("grain",))
        fields.append((_shape.qualified(doc["field"], "call.groupBy[].field"), "grain" in doc))
        if "grain" in doc:
            needs.append(f"grain:{doc['grain']}")
    return needs, fields


def _check_group_fields(catalog: Any, namespace: str, fields: list[tuple[str, bool]]) -> None:
    """Grouped fields must exist (unknown_reference); a grain needs a time-queryable field."""
    for ref, grained in fields:
        found = catalog.resolve_field(namespace, ref)[1]
        if grained and not found.time_queryable:
            raise ModelError(SCHEMA_VALIDATION, f"{ref} is not time-queryable (no offset, no storedTimezone)")


def _missing(required: list[str], capabilities: Any) -> list[str]:
    declared = {f"read:{r}" for r in capabilities.reads} | {f"aggregate:{a}" for a in capabilities.aggregates}
    declared |= {f"grain:{g}" for g in capabilities.time_grains} | ({"groupBy"} if capabilities.group_by else set())
    return [need for need in required if need not in declared]


def plan_call(catalog: Any, namespace: str, call: Any) -> CallPlan:
    """Admit a call against its source's declared capabilities, or refuse naming what is missing."""
    doc = _shape.mapping(call, "call")
    _shape.members(doc, "call", ("read",), ("entity", "metrics", "groupBy"))
    read = _shape.choice(doc["read"], READS, "call.read")
    metric_ids = [_shape.text(m, "call.metrics[]") for m in _shape.listed(doc.get("metrics", []), "metrics", True)]
    metric_sources, needs = _metric_needs(catalog, namespace, metric_ids)
    source_id = _call_source(catalog, namespace, doc, metric_sources)
    group_by = _shape.listed(doc.get("groupBy", []), "call.groupBy", allow_empty=True)
    group_needs, grouped = _group_needs(group_by)
    required = [f"read:{read}", *needs, *group_needs]
    missing = _missing(required, catalog.capabilities(namespace, source_id))
    if missing:
        raise ModelError(UNSUPPORTED_CAPABILITY, f"source {source_id!r} does not declare {missing}")
    _check_group_fields(catalog, namespace, grouped)
    return CallPlan(source_id, read, tuple(metric_ids), tuple(group_by), tuple(required))


def evaluate(catalog: Any, namespace: str, call: Any, executor: Callable[[CallPlan], Any]) -> Any:
    """Gate the call, then hand the plan to ``executor`` (never reached on a refusal).

    A call that names a record the store cannot read refuses ``schema_validation``.
    """
    try:
        plan = plan_call(catalog, namespace, call)
    except ModelError as error:
        if error.code != CORRUPT_RECORD:
            raise
        raise ModelError(SCHEMA_VALIDATION, f"the call names an unreadable record: {error.message}") from error
    return executor(plan)
