# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On SQL, every refusal before execution has 0 executions and 0 fallbacks, lookups counted apart.

Through the structured entrypoint (evaluate_metrics), on PostgreSQL and on Trino, with a recording executor:
- every refusing case of the shared request matrix (coa_common.request_conformance, 15 codes from shape to filters);
- the composition, time and guard codes tier1 adds after the shared validator (fan_out_refused,
  ambiguous_join_path, unreachable_dimension, incompatible_member, inexact_measure_type, time_not_queryable,
  invalid_time_range, undeclared_calendar, final_query_shape, guard_denied).
Each refuses with its code, submits nothing, reports answer_executions 0 and fallbacks 0, and reports the names it
asked the catalog for (the entity, each metric, each segment) as name_lookups, apart from the executions.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable

import pytest
from coa_common import request_conformance as rc
from coa_serve.tier1.metric_evaluate import evaluate_metrics
from coa_serve.tier1.metric_types import MeasureCatalog

from .test_metric_evaluate import _firewall, _jazz_request
from .test_metric_read_dialects import _trino
from .test_metric_read_sql import CATALOG, _rel
from .test_metric_read_time import TIME_CATALOG
from .test_tier1_shared_request_matrix import _catalog

pytestmark = pytest.mark.unit

_DIALECTS = pytest.mark.parametrize("dialect", ["POSTGRESQL", "TRINO"])
_MATRIX = [(cid, call, code) for cid, call, code in rc.all_cases() if code != "ok"]
_AMBIGUOUS = dataclasses.replace(
    CATALOG,
    relationships=CATALOG.relationships
    + (
        _rel("orders_to_stores", "orders", "stores", "store_id"),
        _rel("stores_to_customers", "stores", "customers", "manager_customer_id", "customer_id"),
    ),
)
_BUYERS = {"entity": "customer", "segments": [{"segment": "buyers"}]}
_QUARTER = {"period": "last_quarter", "reference": "2026-10-19T12:00:00+01:00"}
# code -> (request, catalog, guard, final-query seam)
_LATER = {
    "fan_out_refused": (_jazz_request(metrics=["credit_via_orders"]), CATALOG, None, None),
    "ambiguous_join_path": (
        _BUYERS | {"metrics": ["sum_amount"], "groupBy": [{"field": "customers.region"}]},
        _AMBIGUOUS,
        None,
        None,
    ),
    "unreachable_dimension": (
        _jazz_request(metrics=["sum_amount"], groupBy=[{"field": "reach_events.campaign"}]),
        CATALOG,
        None,
        None,
    ),
    "incompatible_member": (
        {"entity": "customer", "segments": [{"segment": "normal_rheumatoid_factor"}], "metrics": ["sum_amount"]},
        CATALOG,
        None,
        None,
    ),
    "inexact_measure_type": (_jazz_request(metrics=["sum_weight"]), CATALOG, None, None),
    "time_not_queryable": (
        _jazz_request(metrics=["sum_amount"], timeRange={"start": "2026-07-01"}),
        CATALOG,
        None,
        None,
    ),
    "invalid_time_range": (
        _jazz_request(metrics=["sum_amount"], timeRange={"start": "2026-05-01", "end": "2026-04-01"}),
        TIME_CATALOG,
        None,
        None,
    ),
    "undeclared_calendar": (
        _jazz_request(metrics=["sum_amount"], timeRange=_QUARTER | {"calendar": "fiscal"}),
        TIME_CATALOG,
        None,
        None,
    ),
    "final_query_shape": (_jazz_request(metrics=["sum_amount"]), CATALOG, None, lambda sql: f"{sql} LIMIT 5"),
    "guard_denied": (_jazz_request(metrics=["sum_amount"]), CATALOG, lambda _sql: "denied", None),
}


class _Engine:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def __call__(self, sql: str) -> list[dict[str, object]]:
        self.statements.append(sql)
        return []


def _names(call: object) -> int:
    """The catalog names a call asks for: its entity, each metric and each segment."""
    if not isinstance(call, dict):
        return 0
    listed = [call.get(k) for k in ("metrics", "segments")]
    return int("entity" in call) + sum(len(v) for v in listed if isinstance(v, list))


async def _refused(
    call: object,
    catalog: MeasureCatalog,
    dialect: str,
    code: str,
    guard: Callable[[str], str | None] | None = None,
    final_query: Callable[[str], str] | None = None,
) -> None:
    catalog = catalog if dialect == "POSTGRESQL" else _trino(catalog)
    engine = _Engine()
    seam = {"final_query": final_query} if final_query is not None else {}
    result = await evaluate_metrics(call, catalog, engine, guard=guard or _firewall, **seam)
    assert result.refusal is not None and str(result.refusal.reason) == code, result.refusal
    assert engine.statements == [] and result.answer_executions == 0 and result.fallbacks == 0
    assert result.name_lookups == _names(call)


@pytest.mark.asyncio
@_DIALECTS
@pytest.mark.parametrize(("cid", "call", "code"), _MATRIX, ids=[c[0] for c in _MATRIX])
async def test_every_shared_matrix_refusal_counts_no_execution_and_no_fallback(
    cid: str, call: object, code: str, dialect: str
) -> None:
    await _refused(call, _catalog(rc.CATALOG), dialect, code)


@pytest.mark.asyncio
@_DIALECTS
@pytest.mark.parametrize("code", _LATER)
async def test_every_composition_time_and_guard_refusal_counts_no_execution_and_no_fallback(
    code: str, dialect: str
) -> None:
    call, catalog, guard, final_query = _LATER[code]
    await _refused(call, catalog, dialect, code, guard, final_query)


def test_the_witness_covers_every_matrix_code_and_the_later_stages() -> None:
    assert len({code for _, _, code in _MATRIX}) == 15 and len(_LATER) == 10
