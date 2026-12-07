# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``definition_readable`` reads every table a definition names, and withholds a shape it can't fully list."""

from __future__ import annotations

from typing import Any

import pytest
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics.api.evaluate_catalog import catalog_view
from coa_metrics.api.fragment_mapping import fragment_to_dict
from coa_metrics.data_grant import definition_readable
from coa_metrics.metric_grant import MetricGrant

pytestmark = pytest.mark.unit

ONLY_ORDERS = {"tableAllowlist": ["orders"]}
PAYROLL = {"table": "payroll", "alias": "p", "on": [{"left": "p.staff_id", "right": "o.staff_id"}],
           "relationship": "many_to_one"}  # fmt: skip


def _fragment(**members: Any) -> dict[str, Any]:
    spec = FragmentSpec.from_dict({"member_key": "o.id", **members})
    return {"fragment": {"spec": fragment_to_dict(spec), "sourceTable": "orders", "dataSourceId": "ds"}}


READABLE = _fragment(filters=[{"column": "o.status", "op": "eq", "param": "status"}],
                     parameters=[{"name": "status", "type": "enum", "allowed_values": ["open"]}])  # fmt: skip


@pytest.mark.parametrize(
    "shape",
    [
        _fragment(joins=[PAYROLL]),
        _fragment(dimensions={"band": "p.band"}, dimension_joins={"band": PAYROLL}),
        _fragment(measures=[{"name": "pay", "agg": "sum", "column": "p.salary", "joins": [PAYROLL]}]),
    ],
    ids=["joins", "dimension-joins", "measure-joins"],
)
def test_a_fragment_reaching_a_denied_table_through_any_join_is_withheld(shape: dict[str, Any]) -> None:
    assert definition_readable(shape, ONLY_ORDERS) is False
    assert definition_readable(shape, None) is True


def test_a_fragment_over_allowed_tables_only_is_shown() -> None:
    assert definition_readable(READABLE, ONLY_ORDERS) is True


@pytest.mark.parametrize(
    "shape",
    [
        {"sourceTable": "orders", "mystery": {"table": "payroll"}},
        {"fragment": {**READABLE["fragment"], "spec": {**READABLE["fragment"]["spec"], "lateral": [PAYROLL]}}},
        {"fragment": {**READABLE["fragment"], "spec": {**READABLE["fragment"]["spec"], "joins": "payroll"}}},
    ],
    ids=["unknown-shape", "unknown-spec-member", "malformed-joins"],
)
def test_under_a_table_grant_a_shape_the_check_cannot_list_is_withheld(shape: dict[str, Any]) -> None:
    assert definition_readable(shape, ONLY_ORDERS) is False


@pytest.mark.parametrize(
    "joins",
    [
        {"joins": [PAYROLL]},
        {"dimensions": {"band": "p.band"}, "dimension_joins": {"band": PAYROLL}},
        {"measures": [{"name": "pay", "agg": "sum", "column": "p.salary", "joins": [PAYROLL]}]},
    ],
)
def test_catalog_filters_fragments_by_every_join(joins: dict[str, Any]) -> None:
    catalog = Catalog()
    catalog.register_source("n", Source("ds", "sql", "TRINO"))
    for name, members in [("visible", {}), ("joined", joins)]:
        body = {"spec": {"member_key": "id", **members}, "sourceTable": "orders", "dataSourceId": "ds"}
        catalog.create_metric("n", {"name": name, "measure": {"fragment": body}}, "owner")
    for tables, expected in [(["orders"], {"visible"}), (["orders", "payroll"], {"visible", "joined"})]:
        grant = MetricGrant("catalog", "n", None, True, data_profile={"tableAllowlist": tables})
        names = [m["name"] for m in catalog_view(catalog, "n", grant)["metrics"]]
        assert sorted(names) == sorted(expected)
