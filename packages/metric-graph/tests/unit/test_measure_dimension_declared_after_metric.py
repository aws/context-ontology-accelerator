# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A dimension declared after a metric that names it.

Revision 1 registers orders.channel without the dimension flag, while channel_only's allowedDimensions already
names it. The loader refuses only that metric, at its allowedDimensions (measure.allowed-dimensions), and keeps the
others. So sum_amount grouped by channel is undeclared_dimension, as specified, and sum_amount answers. Revision 2
declares the dimension, with no metric change, and both metrics group by channel.
"""

from __future__ import annotations

import copy
from pathlib import Path

from measure_support import CHANNEL, MEASURES, POLICY, XSD, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

CHANNEL_ONLY = {**MEASURES["measures"]["sum_amount"], "allowedDimensions": ["channel"]}  # type: ignore[index]
BUYERS = {"segment": "buyers"}


def revision(tmp_path: Path, declared: bool) -> tuple[Path, Path, Path]:
    catalog = copy.deepcopy(MEASURES)
    catalog["measures"]["channel_only"] = CHANNEL_ONLY  # type: ignore[index]
    if declared:
        catalog["dimensions"]["channel"] = {"predicate": CHANNEL, "subject": "fact"}  # type: ignore[index]
    policy = {**POLICY, CHANNEL: {"functional": True, "datatypes": [XSD + "string"]}}
    return write_fixture(tmp_path, "FILTERS", measures=catalog, policy=policy, extra_predicates=(CHANNEL,))


def outcome(result: dict[str, object]) -> object:
    if result["status"] != "ok":
        return (result["status"], result.get("stage"), result.get("code"), result.get("path"), result.get("rule"))
    return result.get("groups", result.get("value"))


def test_revision_1_loads_and_the_other_metrics_answer(tmp_path: Path) -> None:
    files = revision(tmp_path, declared=False)
    total = outcome(execute_measure(*files, {"segments": [BUYERS], "metrics": ["sum_amount"]}))
    assert total == "1204.00"  # C1 155.00, C2 30.00, C3 20.00, C4 999.00
    grouped = {"segments": [BUYERS], "metrics": ["sum_amount"], "groupBy": [{"field": "channel"}]}
    assert outcome(execute_measure(*files, grouped))[:3] == ("refused", "query_semantics", "undeclared_dimension")


def test_revision_1_refuses_only_the_widening_metric_at_its_list(tmp_path: Path) -> None:
    result = execute_measure(*revision(tmp_path, declared=False), {"segments": [BUYERS], "metrics": ["channel_only"]})
    assert outcome(result) == ("refused", "definition", "bad_definition", "/measures/channel_only/allowedDimensions",
                               "measure.allowed-dimensions")  # fmt: skip


def test_revision_2_serves_both_metrics_by_channel(tmp_path: Path) -> None:
    files = revision(tmp_path, declared=True)
    for metric in ("sum_amount", "channel_only"):
        request = {"segments": [BUYERS], "metrics": [metric], "groupBy": [{"field": "channel"}]}
        assert outcome(execute_measure(*files, request)) == [{"key": "store", "value": "75.00"},
                                                              {"key": "web", "value": "1129.00"}]  # fmt: skip
