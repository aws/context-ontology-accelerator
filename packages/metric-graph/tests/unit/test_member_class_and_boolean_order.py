# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A missing member class fails closed, and a boolean ordering is step 4, on graph.

Item 3: a boolean field accepts only equals and notEquals; any other operator is invalid_type in the filters' step 4,
so it also beats a step-5 refusal of another filter (that needs the rule in the shared validator: strict xfail until
integration publishes it). Item 4: without memberClass, a filter-only read has no member universe and is
refused missing_declaration on every read (count, members, sum, grouped sum); a read with a segment takes its members
from the segment and still answers. Fixture (tier1_support, without memberClass): C1 West (orders 150.00), C2 East
(30.00), C3 West (20.00); S1 a Supplier (region West) who placed O15 10.00.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import SCHEMA
from test_shared_validator_answers import DATA, FILTERABLE, POLICY, VIP, VIP_FIELD
from tier1_support import typed_paths

from coa_metric_graph.measure_runtime import execute_measure

S1 = f'id:S1 a <{SCHEMA}Supplier> ; ex:region "West" ; ex:placed id:O15 . id:O15 ex:amount "10.00"^^xsd:decimal .'
WEST = {"dimension": "region", "operator": "equals", "values": ["West"]}
READS = {"sum": {"metrics": ["sum_amount"]}, "count": {"metrics": ["member_count"]},
         "grouped_sum": {"metrics": ["sum_amount"], "groupBy": [{"field": "region"}]},
         "members": {"read": "members", "maxMembers": 10}}  # fmt: skip
MISSING = ("refused", "composition", "missing_declaration")


@pytest.mark.parametrize("read", sorted(READS))
def test_item_4_a_filter_only_read_without_member_class_fails_closed(tmp_path: Path, read: str) -> None:
    files = typed_paths(tmp_path, member_class=False, extra=S1)
    result = execute_measure(*files, {"segments": [], **READS[read], "filters": [WEST]})
    assert (result["status"], result.get("stage"), result.get("code")) == MISSING, result


@pytest.mark.parametrize("read", ["sum", "count"])
def test_item_4_a_segment_read_without_member_class_fails_closed_too(tmp_path: Path, read: str) -> None:
    files = typed_paths(tmp_path, member_class=False)  # a segment does not bound the universe
    result = execute_measure(*files, {"segments": [{"segment": "buyers"}], **READS[read], "filters": [WEST]})
    assert (result["status"], result.get("stage"), result.get("code")) == MISSING, result


def test_item_3_a_boolean_ordering_is_step_4_across_filters(tmp_path: Path) -> None:
    filterable = {**FILTERABLE, "vip": VIP_FIELD,
                  "region": {**FILTERABLE["region"], "allowedValues": ["West", "East"]}}  # fmt: skip
    files = typed_paths(tmp_path, extra=DATA, predicates=(SCHEMA + "credit", VIP), policy=POLICY, filterable=filterable)
    filters = [{"dimension": "region", "operator": "equals", "values": ["Mars"]},
               {"dimension": "vip", "operator": "gt", "values": [False]}]  # fmt: skip
    result = execute_measure(
        *files, {"segments": [{"segment": "buyers"}], "metrics": ["sum_amount"], "filters": filters}
    )
    assert (result["status"], result.get("stage"), result.get("code")) == ("refused", "query_semantics", "invalid_type")
