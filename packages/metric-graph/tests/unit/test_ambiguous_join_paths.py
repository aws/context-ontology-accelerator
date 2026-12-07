# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""On graph (catalog K-AMB), two declared join paths to the entity refuse.

A measure catalog may declare its relationships as dataset joins, {predicate, from, to} (many-to-one), as the
governed catalog does. Plain predicate IRIs keep their meaning. The joins reach the shared request validator,
whose step 2 counts the paths from the metric's dataset to the entity's. With orders -> customers and
orders -> stores -> customers declared, every read of an orders metric refuses ambiguous_join_path at composition
with 0 executions. One path answers. A member count is on the entity's own dataset.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import AMOUNT, PLACED, POLICY, REGION, SCHEMA, XSD, interest, write_fixture

from coa_metric_graph import measure_runtime
from coa_metric_graph.measure_catalog import load_measure_catalog
from coa_metric_graph.models import AdmissionError

STORE, MANAGER = SCHEMA + "store", SCHEMA + "manager"
DIRECT = {"predicate": PLACED, "from": "orders", "to": "customers"}
VIA_STORES = [{"predicate": STORE, "from": "orders", "to": "stores"},
              {"predicate": MANAGER, "from": "stores", "to": "customers"}]  # fmt: skip
CATALOG = {
    "entity": "customer",
    "measures": {"revenue": {"aggregate": "SUM", "fact": PLACED, "value": AMOUNT, "valueScale": 2}},
    "dimensions": {"customers.region": {"predicate": REGION}},
    "filterable": {"orders.amount": {"predicate": AMOUNT, "subject": "fact", "datatype": XSD + "decimal"}},
}
READS = [{"metrics": ["revenue"]}, {"metrics": ["revenue"], "groupBy": [{"field": "customers.region"}]}]


def paths(tmp_path: Path, joins: list[object]) -> tuple[Path, Path, Path]:
    catalog = {**copy.deepcopy(CATALOG), "relationships": joins}
    return write_fixture(tmp_path, measures=catalog, extra_predicates=(STORE, MANAGER), policy=dict(POLICY))


@pytest.mark.parametrize("read", READS, ids=["sum", "grouped-sum"])
def test_d_r02_two_paths_to_the_entity_are_ambiguous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: dict[str, object]
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", lambda *args: calls.append(args))
    request = {"segments": [interest()], **read}
    result = measure_runtime.execute_measure(*paths(tmp_path, [DIRECT, *VIA_STORES]), request)
    assert (result["status"], result.get("stage"), result.get("code"), calls) == (
        "refused", "composition", "ambiguous_join_path", [])  # fmt: skip


@pytest.mark.parametrize("joins", [[DIRECT], [DIRECT, VIA_STORES[0]], [PLACED]], ids=["one", "dead-end", "predicate"])
def test_one_path_answers(tmp_path: Path, joins: list[object]) -> None:
    request = {"segments": [interest()], "metrics": ["revenue"]}
    result = measure_runtime.execute_measure(*paths(tmp_path, joins), request)
    assert (result["status"], result.get("value")) == ("ok", "180.00"), result


def test_a_member_count_is_on_the_entitys_own_dataset(tmp_path: Path) -> None:
    request = {"segments": [interest()], "metrics": ["member_count"]}
    result = measure_runtime.execute_measure(*paths(tmp_path, [DIRECT, *VIA_STORES]), request)
    assert (result["status"], result.get("value")) == ("ok", 2), result


@pytest.mark.parametrize(
    "join",
    [{"predicate": PLACED, "from": "orders"}, {"predicate": "relative", "from": "orders", "to": "customers"},
     {"predicate": PLACED, "from": "", "to": "customers"}, {**DIRECT, "extra": 1}],
    ids=["no-to", "relative-iri", "empty-dataset", "extra-key"],
)  # fmt: skip
def test_a_malformed_join_is_located(tmp_path: Path, join: dict[str, object]) -> None:
    _, _, catalog = paths(tmp_path, [DIRECT, join])
    with pytest.raises(AdmissionError) as caught:
        load_measure_catalog(catalog)
    payload = caught.value.payload.model_dump()
    assert (payload["stage"], payload.get("path"), payload.get("rule")) == ("definition", "/relationships/1",
                                                                          "relationships")  # fmt: skip
