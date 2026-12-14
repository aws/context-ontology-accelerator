# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Dimensions reached through one more hop: a hop that is not declared functional from its owner is
one-to-many, so every measure grouped by it refuses fan_out_refused at composition, before any execution; a
functional hop (a many-to-one join) is not rendered by this profile and refuses unsupported_feature."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import AFFINITY, MEASURES, POLICY, PRODUCT, REGION, TARGET, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

BUYERS = {"segment": "buyers"}


def catalog() -> dict[str, object]:
    value = copy.deepcopy(MEASURES)
    value["dimensions"] = {
        "region": {"predicate": REGION},
        "topic": {"predicate": TARGET, "through": AFFINITY},
        "product_region": {"predicate": REGION, "subject": "fact", "through": PRODUCT},
    }
    return value


def grouped(tmp_path: Path, metric: str, field: str, policy: dict[str, object] | None = None) -> tuple[object, ...]:
    request = {"segments": [BUYERS], "metrics": [metric], "groupBy": [{"field": field}]}
    result = execute_measure(*write_fixture(tmp_path, measures=catalog(), policy=policy), request)
    return result["status"], result.get("stage"), result.get("code"), "query" in result


@pytest.mark.parametrize("metric", ["sum_amount", "avg_amount", "min_amount", "order_count", "product_count"])
def test_a_one_to_many_hop_refuses_every_measure(tmp_path: Path, metric: str) -> None:
    assert grouped(tmp_path, metric, "topic") == ("refused", "composition", "fan_out_refused", False)


def test_a_fact_side_hop_that_is_not_functional_refuses(tmp_path: Path) -> None:
    policy = {**POLICY, PRODUCT: {"iriValued": True}}
    assert grouped(tmp_path, "sum_amount", "product_region", policy) == (
        "refused", "composition", "fan_out_refused", False
    )  # fmt: skip


def test_a_functional_hop_is_not_rendered_by_this_profile(tmp_path: Path) -> None:
    assert grouped(tmp_path, "sum_amount", "product_region") == ("refused", "composition", "unsupported_feature", False)


def test_a_hop_through_an_undeclared_predicate_refuses_fan_out(tmp_path: Path) -> None:
    """No predicate allowlist: a hop the source never declared is one-to-many by its (absent) declarations."""
    value = catalog()
    value["dimensions"]["topic"]["through"] = "https://example.test/fm/schema/undeclared"  # type: ignore[index]
    request = {"segments": [BUYERS], "metrics": ["sum_amount"], "groupBy": [{"field": "topic"}]}
    result = execute_measure(*write_fixture(tmp_path, measures=value), request)
    assert (result["stage"], result["code"], "query" in result) == ("composition", "fan_out_refused", False)


def test_member_counts_over_a_hop_are_not_rendered(tmp_path: Path) -> None:
    assert grouped(tmp_path, "member_count", "topic") == ("refused", "composition", "unsupported_feature", False)
