# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""How another tool's Ossie 0.2 document (no COA extension) is read.

Only standard Ossie members are read, and only in forms that mean the same in every SQL dialect: a table name of 1
to 3 identifiers, a bare column, and an aggregate of one column. Vendor dialects (THOUGHTSPOT, HOLISTICS_AQL, DAX,
...) and vendor extensions are never read.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from coa_common.governed_model.metrics import NUMERIC_ONLY, AggMeasure, parse_measure_text
from coa_common.governed_model.refusals import ModelError

SQL_DIALECTS = ("ANSI_SQL", "SNOWFLAKE", "DATABRICKS", "BIGQUERY", "OSSIE_SQL_2026")
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_PART = re.compile(rf'({_NAME})|"({_NAME})"|`({_NAME})`')


class LossesNotAccepted(ModelError):
    """A foreign document would lose items and the caller did not accept that: its first loss's refusal, and all."""

    def __init__(self, first: ModelError, losses: list[dict[str, Any]]) -> None:
        """Carry the first loss's code and message, and every loss."""
        super().__init__(first.code, first.message)
        self.losses = losses


def _identifier(part: str) -> tuple[str, bool] | None:
    match = _PART.fullmatch(part)
    if match is None:
        return None
    bare, double, back = match.groups()
    return (bare, False) if bare else (double or back, True)


def table_name(source: str) -> tuple[str, bool] | None:
    """``source`` as a stored table (1 to 3 identifiers, quotes removed) and whether it was quoted; None if not one.

    No identifier holds a dot, quoted or not, so a plain split on dots reads every table; one pass, at most 4 parts.
    """
    parts = [_identifier(p) for p in source.strip().split(".", 3)]
    if not 1 <= len(parts) <= 3 or any(p is None for p in parts):
        return None
    return ".".join(p[0] for p in parts if p), any(p[1] for p in parts if p)


def _sql_expressions(expression: Mapping[str, Any]) -> list[str]:
    by_dialect = {d["dialect"]: d["expression"] for d in expression.get("dialects", [])}
    return [by_dialect[d] for d in SQL_DIALECTS if d in by_dialect]


def column(expression: Mapping[str, Any]) -> str | None:
    """The column a field's SQL expression names, bare or quoted; None for a computed or vendor-only field."""
    return next((c[0] for text in _sql_expressions(expression) if (c := _identifier(text.strip()))), None)


_QUOTED_REFERENCE = re.compile(rf'(?<=\()(\s*(?:DISTINCT\s+)?)("{_NAME}"|{_NAME})\.("{_NAME}"|{_NAME})(?=\s*\)\s*$)')


def parse_measure(text: str) -> AggMeasure:
    """Read the qualified identifiers in an Ossie aggregate using the governed measure grammar."""

    def unquote(match: re.Match[str]) -> str:
        prefix, dataset, field = match.groups()
        return prefix + dataset.strip('"') + "." + field.strip('"')

    return parse_measure_text(_QUOTED_REFERENCE.sub(unquote, text))


def measure(expression: Mapping[str, Any]) -> AggMeasure | None:
    """The one-column aggregate a metric's SQL expression is (``SUM(orders.amount)``); None outside the grammar."""
    for text in _sql_expressions(expression):
        try:
            return parse_measure(text)
        except ModelError:
            continue
    return None


@dataclass
class Plan:
    """What the metrics and relationships need of each dataset, read before any dataset is built."""

    key_columns: dict[str, list[str]] = field(default_factory=dict)  # dataset -> key and join columns
    aggregated: dict[tuple[str, str], bool] = field(default_factory=dict)  # (dataset, column) -> numeric
    field_of: dict[tuple[str, str], str] = field(default_factory=dict)  # (dataset, column) -> stored field


def plan(doc: Mapping[str, Any]) -> Plan:
    """Read the document's keys, joins and metric columns."""
    out = Plan()
    for d in doc.get("datasets", []):
        out.key_columns.setdefault(d["name"], []).extend(d.get("primary_key", []))
    for r in doc.get("relationships", []):
        out.key_columns.setdefault(r["from"], []).extend(r["from_columns"])
        out.key_columns.setdefault(r["to"], []).extend(r["to_columns"])
    for m in doc.get("metrics", []):
        agg = measure(m["expression"])
        if agg is not None:
            dataset, _, col = agg.field.partition(".")
            key = (dataset, col)
            out.aggregated[key] = out.aggregated.get(key, False) or agg.agg in NUMERIC_ONLY
    return out


def complete_fields(
    dataset: str, fields: list[dict[str, Any]], declared: set[str], p: Plan, conversions: list[dict[str, str]]
) -> None:
    """Add the key, join and aggregated columns no field declares, and type an untyped aggregated field numeric."""
    by_column = {f.get("expr", {}).get("column", f["name"]): f for f in fields}
    for col in dict.fromkeys(p.key_columns.get(dataset, [])):
        if col not in declared and col not in by_column:
            by_column[col] = _added(fields, col, "string", conversions, dataset, "key_column_field")
    for (name, col), numeric in p.aggregated.items():
        if name != dataset:
            continue
        found = by_column.get(col)
        if found is None and col not in declared:
            found = _added(fields, col, "decimal" if numeric else "string", conversions, dataset, "metric_column_field")
        if found is None:
            continue
        if numeric and found.pop("_untyped", False):
            found["datatype"] = "decimal"
        p.field_of[(dataset, col)] = found["name"]
    for f in fields:
        f.pop("_untyped", None)


def _added(
    fields: list[dict[str, Any]], col: str, datatype: str, conversions: list[dict[str, str]], dataset: str, reason: str
) -> dict[str, Any]:
    added = {"name": col, "datatype": datatype}
    fields.append(added)
    conversions.append(
        {
            "object": f"field:{dataset}.{col}",
            "path": "",
            "reason": reason,
            "message": f"the column {col} is stored as a {datatype} field",
        }
    )
    return added


def stored_measure(agg: AggMeasure, p: Plan) -> AggMeasure:
    """The metric's measure on its stored field (a metric may name the column its field holds)."""
    dataset, _, col = agg.field.partition(".")
    return AggMeasure(agg.agg, f"{dataset}.{p.field_of.get((dataset, col), col)}")
