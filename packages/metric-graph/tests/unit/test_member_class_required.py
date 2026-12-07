# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every measure-route read needs the catalog's
memberClass, because a segment does not bound the universe.

The fixture adds a Supplier S1 in the West that placed O15 (10.00): a buyer that is not a customer. Without
memberClass, every read refuses missing_declaration at composition with 0 executions. That covers a sum, a filtered
sum, a sum with no segment, a grouped sum, a member count and a members read, with or without segments and
filters. Before this, a buyers sum answered 210.00 and a buyers West sum 180.00, both counting S1. With the class,
the answers are the class hand counts: 200.00 and 170.00.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import GRAPH, ID, MEASURES, PLACED, REGION, SCHEMA, write_fixture

from coa_metric_graph import measure_members, measure_runtime

CUSTOMER, SUPPLIER = SCHEMA + "Customer", SCHEMA + "Supplier"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
TYPED = " ".join(f"<{ID}{member}> <{RDF_TYPE}> <{CUSTOMER}> ." for member in ("C1", "C2", "C3"))
S1 = (f'<{ID}S1> <{RDF_TYPE}> <{SUPPLIER}> ; <{REGION}> "West" ; <{PLACED}> <{ID}O15> . '
      f'<{ID}O15> <{SCHEMA}amount> "10.00"^^<http://www.w3.org/2001/XMLSchema#decimal> .')  # fmt: skip
BUYERS = {"segment": "buyers"}
WEST = [{"dimension": "region", "operator": "equals", "values": ["West"]}]
READS = {
    "sum": {"segments": [BUYERS], "metrics": ["sum_amount"]},
    "filtered-sum": {"segments": [BUYERS], "metrics": ["sum_amount"], "filters": WEST},
    "no-segment-sum": {"segments": [], "metrics": ["sum_amount"]},
    "grouped-sum": {"segments": [BUYERS], "metrics": ["sum_amount"], "groupBy": [{"field": "region"}]},
    "member-count": {"segments": [BUYERS], "metrics": ["member_count"]},
    "members": {"segments": [BUYERS], "read": "members", "maxMembers": 10},
    "filter-only-count": {"segments": [], "metrics": ["member_count"], "filters": WEST},
}


def universe(tmp_path: Path, member_class: str | None) -> tuple[Path, Path, Path]:
    measures = copy.deepcopy(MEASURES)
    measures["filterable"] = {"region": {"predicate": REGION, "subject": "member",
                                         "datatype": "http://www.w3.org/2001/XMLSchema#string"}}  # fmt: skip
    paths = write_fixture(tmp_path, measures=measures, extra_predicates=(RDF_TYPE,), member_class=member_class)
    trig = Path(paths[1].read_text().split('"dataset_path": "')[1].split('"')[0])
    trig.write_text(trig.read_text().replace(f"<{GRAPH}> {{", f"<{GRAPH}> {{\n{TYPED}\n{S1}\n", 1))
    return paths


@pytest.mark.parametrize("read", sorted(READS))
def test_every_read_without_member_class_is_missing_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", lambda *args: calls.append(args))
    monkeypatch.setattr(measure_runtime, "deadline_rows", lambda *args: calls.append(args))
    monkeypatch.setattr(measure_members, "deadline_rows", lambda *args: calls.append(args))
    result = measure_runtime.execute_measure(*universe(tmp_path, None), READS[read])
    assert (result["status"], result.get("stage"), result.get("code"), calls) == (
        "refused", "composition", "missing_declaration", [])  # fmt: skip


@pytest.mark.parametrize(
    ("read", "value"), [("sum", "200.00"), ("filtered-sum", "170.00"), ("no-segment-sum", "200.00")]
)
def test_with_the_class_the_answer_is_the_class_hand_count(tmp_path: Path, read: str, value: str) -> None:
    result = measure_runtime.execute_measure(*universe(tmp_path, CUSTOMER), READS[read])
    assert (result["status"], result.get("value")) == ("ok", value), result
