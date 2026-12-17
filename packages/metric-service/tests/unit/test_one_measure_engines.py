# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The one-measure TRINO render answers exactly on the local Trino (VALUES only; no catalog writes)."""

from __future__ import annotations

import json
import os
import time
from decimal import Decimal
from urllib.request import Request, urlopen

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import render_measure_sql
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

ROWS = "('a', DECIMAL '1.25'), ('b', DECIMAL '2.50'), ('c', DECIMAL '0.0000000000000000001')"


def _trino(url: str, sql: str) -> list[list[object]]:
    headers = {"X-Trino-User": "engines-probe"}
    out = json.load(urlopen(Request(f"{url}/v1/statement", data=sql.encode(), headers=headers), timeout=60))
    rows: list[list[object]] = []
    while True:
        rows += out.get("data", [])
        if "error" in out:
            raise AssertionError(out["error"].get("message"))
        if "nextUri" not in out:
            return rows
        time.sleep(0.05)
        out = json.load(urlopen(Request(out["nextUri"], headers=headers), timeout=60))


@pytest.mark.skipif("COA_TEST_TRINO_URL" not in os.environ, reason="needs a local Trino")
def test_one_measure_value_on_trino() -> None:
    catalog = Catalog()
    catalog.register_source("N1", Source("S1", "sql", "TRINO"))
    dataset = catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [{"name": "order_id", "datatype": "string"}, {"name": "amount", "datatype": "decimal"}],
        },
    )
    metric = catalog.create_metric(
        "N1", {"name": "total", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    sql = render_measure_sql(metric, dataset, "TRINO")
    wrapped = f'WITH "orders" AS (SELECT * FROM (VALUES {ROWS}) AS v (order_id, amount)) {sql}'
    rows = _trino(os.environ["COA_TEST_TRINO_URL"], wrapped)
    print("TRINO", sql, rows)
    assert [Decimal(str(r[0])) for r in rows] == [Decimal("3.7500000000000000001")]
