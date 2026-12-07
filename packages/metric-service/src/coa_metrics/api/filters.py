# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""EvaluateMetrics filters at the handler: read once, refused typed, sent in seam form.

Every filter is checked by ``coa_common.filter_options.validate``, the one validator every layer calls, with
the namespace's governed fields: the shared order, step by step across all filters. Both engines take the Smithy seam
form, so by default a filter reaches them as ``{dimension, operator, values}`` and a multi-value filter is served.
With ``COA_SMITHY_FILTER_SEAM`` off, a single-value filter reaches them as ``{field, op, value}``, op a Smithy value,
and a multi-value filter is ``unsupported_feature`` with 0 executions. A count or members read with no
segment is a filter-only cohort, served only when a filter is on the entity's own dimensions.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from coa_common.filter_options import Filter, FilterError, read_filter, validate
from coa_common.flags import flag_on
from coa_common.governed_model.catalog import Catalog
from coa_serve.tier1.metric_types import Op

SMITHY_SEAM_FLAG = "COA_SMITHY_FILTER_SEAM"
_TO_OP = {"equals": Op.EQ, "notEquals": Op.NE, "gt": Op.GT, "gte": Op.GTE, "lt": Op.LT, "lte": Op.LTE}


def _refused(code: str) -> dict[str, Any]:
    return {"status": "refused", "code": code, "answerExecutions": 0}


def _smithy_seam() -> bool:
    return flag_on(SMITHY_SEAM_FLAG, default=True)


def filter_refusal(
    catalog: Catalog, namespace: str, filters: Any, request: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """The shared validator's first refusal, with the fields this read may filter."""
    if filters is None:
        return None
    fields = _filter_fields(catalog, namespace, request or {})
    refusal = validate(filters, fields, legacy_ops="smithy")  # the public contract
    return None if refusal is None else _refused(refusal.code)


def _filter_fields(catalog: Catalog, namespace: str, request: dict[str, Any]) -> dict[str, Any]:
    """The governed fields, filterable only when declared so AND, if the read's metric lists allowedFilters, listed."""
    fields = {f"{d.name}.{f.name}": f for d in catalog.datasets(namespace) for f in d.fields}
    metrics = request.get("metrics")
    name = metrics[0] if isinstance(metrics, list) and len(metrics) == 1 else None
    listed = next((m.allowed_filters for m in catalog.metrics(namespace) if m.name == name), ())
    if not listed:
        return fields
    return {key: f if key in listed else dataclasses.replace(f, filterable=False) for key, f in fields.items()}


def multi_value_refusal(request: dict[str, Any]) -> dict[str, Any] | None:
    """IN / NOT IN is served in the Smithy seam form; with the seam switch off it is unsupported_feature."""
    if _smithy_seam():
        return None
    many = any(len(_seam_values(f)) > 1 for f in request.get("filters") or [] if isinstance(f, dict))
    return _refused("unsupported_feature") if many else None


def seam_filters(filters: list[Any]) -> list[Any]:
    """The filters in the seam's form; an unreadable one is left as sent (its refusal comes first)."""
    out: list[Any] = []
    for entry in filters:
        try:
            read = read_filter(entry)
        except FilterError:
            out.append(entry)
            continue
        out.append(_smithy(read) if _smithy_seam() or len(read.values) > 1 else _today(read))  # never narrowed
    return out


def _smithy(read: Filter) -> dict[str, Any]:
    return {"dimension": read.dimension, "operator": read.operator, "values": list(read.values)}


def _today(read: Filter) -> dict[str, Any]:
    return {"field": read.dimension, "op": _TO_OP[read.operator].value, "value": read.values[0]}  # eq..lte


def _dimension(entry: Any) -> Any:
    return entry.get("dimension", entry.get("field")) if isinstance(entry, dict) else None


def _seam_values(entry: dict[str, Any]) -> list[Any]:
    return list(entry["values"]) if isinstance(entry.get("values"), list) else [entry.get("value")]


def filter_only_refusal(catalog: Catalog, namespace: str, request: dict[str, Any]) -> dict[str, Any] | None:
    """A count or members read with no segment needs a filter on the entity's own dimensions.

    With neither segments nor filters it is unsupported_composition on both routes. An unknown entity
    is left to the binder, so it keeps incompatible_member.
    """
    member_read = request.get("read") in ("count", "members") or request.get("metrics") == ["member_count"]
    filters = request.get("filters") or []
    if not member_read or request.get("segments") or request.get("segmentGroups"):
        return None
    entity = next((e for e in catalog.entities(namespace) if e.name == request.get("entity")), None)
    if entity is None:
        return None  # the binder's incompatible_member
    if not filters:
        return _refused("unsupported_composition")
    return (
        None if any(_dimension(f) in set(entity.dimensions) for f in filters) else _refused("unsupported_composition")
    )
