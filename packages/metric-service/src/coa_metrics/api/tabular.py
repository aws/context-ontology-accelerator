# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A measure read's answer in one typed tabular shape, ``columns`` and ``rows``, beside ``value``/``groups``.

The columns are the grouped dimension (when grouped) and then the measure, each with its name, role and datatype;
each row holds the cells in that order, exactly as ``value`` and ``groups`` carry them (decimals as exact strings).
A members or count read is left as it is.
"""

from __future__ import annotations

from typing import Any

from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import AggMeasure

MEMBER_COUNT = "member_count"
_INTEGER_AGGS = frozenset({"COUNT", "COUNT_DISTINCT"})


def with_rows(catalog: Catalog, namespace: str, request: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
    """``answer`` with ``columns`` and ``rows`` when it is a successful measure read, else unchanged."""
    metrics = request.get("metrics")
    if answer.get("status") != "ok" or not isinstance(metrics, list) or metrics in ([], [MEMBER_COUNT]):
        return answer
    fields = {f"{d.name}.{f.name}": f.datatype for d in catalog.datasets(namespace) for f in d.fields}
    metric = next((m for m in catalog.metrics(namespace) if m.name == metrics[0]), None)
    measure = {"name": str(metrics[0]), "role": "measure", "datatype": _measure_datatype(metric, fields)}
    group = (request.get("groupBy") or [{}])[0].get("field")
    if group is None:
        return {**answer, "columns": [measure], "rows": [[answer.get("value")]]}
    dimension = {"name": group, "role": "dimension", "datatype": fields.get(group, "string")}
    rows = [[g.get("key"), g.get("value")] for g in answer.get("groups") or []]
    return {**answer, "columns": [dimension, measure], "rows": rows}


def _measure_datatype(metric: Any, fields: dict[str, str]) -> str:
    """The measure column's datatype: integer for a count, average for AVG, else the measured field's."""
    if metric is None or not isinstance(metric.measure, AggMeasure):
        return getattr(metric, "return_type", None) or "decimal"
    agg = metric.measure.agg.upper()
    if agg in _INTEGER_AGGS:
        return "integer"
    if agg == "AVG":
        return "average"
    return fields.get(metric.measure.field, "decimal")
