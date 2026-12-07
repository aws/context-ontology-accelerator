# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A qualified question is answered deterministically through one structured call.

"Revenue by channel last quarter": metrics [revenue], groupBy [orders.channel], a filter, and timeRange
2026-07-01..2026-10-01, sent twice. It is answered from the structured fields alone: a call profiler records no
call into the matcher, the lexicon, the orchestrator, the agents, Tier 3, or Tier 2 beyond the SQL firewall (the
guard), once the modules are imported (a first, unprofiled run). Both profiled runs submit byte-identical SQL,
and the answer equals the fixture's groups.
"""

from __future__ import annotations

import importlib.util
import sys
from decimal import Decimal
from pathlib import Path
from types import FrameType
from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics import governed_store

from .test_evaluate_metrics_handler import _Executor
from .test_evaluate_metrics_operators_and_numbers import _handle
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

QUESTION = {
    "entity": "customer",
    "metrics": ["revenue"],
    "groupBy": [{"field": "orders.channel"}],
    "filters": [{"dimension": "orders.channel", "operator": "notEquals", "values": ["test"]}],
    "timeRange": {"start": "2026-07-01", "end": "2026-10-01"},
}
ROWS = [
    {
        "is_total": 1,
        "group_key": None,
        "sum_value": Decimal("300.50"),
        "value_count": 3,
        "row_count": 3,
        "fact_count": 3,
    },
    {
        "is_total": 0,
        "group_key": "store",
        "sum_value": Decimal("100.25"),
        "value_count": 1,
        "row_count": 1,
        "fact_count": 1,
    },
    {
        "is_total": 0,
        "group_key": "web",
        "sum_value": Decimal("200.25"),
        "value_count": 2,
        "row_count": 2,
        "fact_count": 2,
    },
]
NOT_STRUCTURED = (
    "/coa_serve/tier3/",
    "/coa_serve/agents/",
    "/coa_serve/lexical/",
    "/tier1/matcher/",
    "/tier1/lexicon/",
)
GUARD = ("/tier2/sql_firewall.py", "/tier2/cedar_authorizer.py")
# The only ``table_columns`` functions the no-denylist path may enter: it decides there
# is nothing to load and yields. A catalog fetch or a published scope here would mean
# this path started loading columns it does not need.
COLUMNS_SCOPE_FUNCTIONS = frozenset(
    {
        "request_columns_scope",
        "denylisted_tables",
        "table_columns_scope",
        "request_table_columns",
        # Publishing the caller's grant for the request, and the executors' read of
        # it when they re-decide the column rules on the text they send. Entering
        # the module for either is the scope being set up, not a catalog load.
        "request_grant_scope",
        "request_grant_profile",
    }
)


def _namespace() -> None:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    customers = [{"name": "customer_id", "datatype": "string"}]
    orders = [
        {"name": "order_id", "datatype": "string"},
        {"name": "customer_id", "datatype": "string"},
        {"name": "amount", "datatype": "decimal"},
        {"name": "channel", "datatype": "string", "dimension": True, "filterable": True},
        {"name": "order_date", "datatype": "dateTimeStamp", "dimension": {"isTime": True, "grains": ["DAY", "MONTH"]}},
    ]
    for name, key, fields in (("customers", "customer_id", customers), ("orders", "order_id", orders)):
        source = {"dataSourceId": "S1", "table": name}
        catalog.create_dataset("N1", {"name": name, "source": source, "primaryKey": [key], "fields": fields})
    join = {"from": "orders", "to": "customers", "cardinality": "MANY_TO_ONE"}
    catalog.create_relationship(
        "N1", {"name": "o2c", **join, "fromColumns": ["customer_id"], "toColumns": ["customer_id"]}
    )
    identity = {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}
    catalog.create_entity("N1", {"name": "customer", "identity": identity})
    metric = {
        "name": "revenue",
        "dataset": "orders",
        "measure": {"agg": "SUM", "field": "orders.amount"},
        "allowedDimensions": ["orders.channel"],
        "allowedFilters": ["orders.channel"],
        "timeDimension": "orders.order_date",
        "timezone": "UTC",
    }
    catalog.create_metric("N1", metric, "P")


def _profiled(call: dict[str, Any]) -> tuple[dict[str, Any], list[str], list[str]]:
    """The answer, the submitted SQL, and every non-structured call; a profile that saw no guard call fails."""
    executor, touched, guarded = _Executor(ROWS), [], []

    def profile(frame: FrameType, event: str, _: Any) -> None:
        name = frame.f_code.co_filename
        if event == "call" and name.endswith(GUARD):
            guarded.append(name)
        # table_columns.py is part of the firewall's column policy (it loads the scan
        # columns the guard checks a columnDenylist against); the no-denylist path here
        # only enters the scope and yields, touching no catalog. Exempt by function, not
        # by module, so a future call into the catalog from this path is still flagged.
        unguarded_tier2 = (
            "/coa_serve/tier2/" in name
            and not name.endswith(GUARD)
            and not (name.endswith("/tier2/table_columns.py") and frame.f_code.co_name in COLUMNS_SCOPE_FUNCTIONS)
        )
        if (
            event == "call"
            and frame.f_code.co_name != "<module>"
            and (unguarded_tier2 or any(part in name for part in NOT_STRUCTURED) or name.endswith("/orchestrator.py"))
        ):
            touched.append(f"{name}:{frame.f_code.co_name}")

    sys.setprofile(profile)
    try:
        _, answer, _ = _handle(call, executor=executor)
    finally:
        sys.setprofile(None)
    assert guarded, "the profiler saw no call at all into the guard"
    return answer, [sql for sql, *_ in executor.calls], touched


def test_revenue_by_channel_last_quarter_is_one_structured_call_with_a_byte_identical_query() -> None:
    _namespace()
    _handle(QUESTION, executor=_Executor(ROWS))  # imports happen here, unprofiled: an import is not an invocation
    first, first_sql, touched = _profiled(QUESTION)
    assert first["status"] == "ok", first
    assert touched == [], touched
    assert first["groups"] == [{"key": "store", "value": "100.25"}, {"key": "web", "value": "200.25"}]
    second, second_sql, _ = _profiled(QUESTION)
    assert len(first_sql) == len(second_sql) == 1 and first_sql == second_sql
    assert second == first
    assert "2026-07-01" in first_sql[0] and "2026-10-01" in first_sql[0] and "'test'" in first_sql[0]


def test_every_traced_path_part_names_existing_serve_code() -> None:
    """A part that matches no coa_serve file makes the trace guard pass hollow (e.g. a module moved into a package)."""
    spec = importlib.util.find_spec("coa_serve")
    assert spec is not None and spec.submodule_search_locations
    files = [str(p) for root in spec.submodule_search_locations for p in Path(root).rglob("*.py")]
    hollow = [part for part in NOT_STRUCTURED if not any(part in f for f in files)]
    hollow += [suffix for suffix in GUARD if not any(f.endswith(suffix) for f in files)]
    assert hollow == []
