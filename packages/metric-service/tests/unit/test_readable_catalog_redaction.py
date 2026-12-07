# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Integrity refusals disclose neither dependent identities nor counts.

Their fixed message permits only dependency-existence feedback. In report mode a write's dry run still sees the
namespace whole.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from coa_common.governed_model.refusals import DUPLICATE_NAME, IN_USE, ModelError
from coa_metrics import readable_catalog
from coa_metrics.metric_grant import MetricGrant
from coa_metrics.readable_catalog import Outside, redacted

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

OUTSIDE = Outside(keys=frozenset({("metric", "m-hidden")}))
REPORT = MetricGrant(surface="UpdateSegment", namespace="NS", allowed=frozenset({"revenue"}), strict=False)


def test_an_in_use_refusal_names_and_counts_no_dependents() -> None:
    err = ModelError(
        IN_USE, "segment s is used by metric:m-shown, metric:m-hidden", ["metric:m-shown", "metric:m-hidden"]
    )
    refusal = redacted(err, OUTSIDE)
    assert refusal == {
        "code": IN_USE,
        "message": "Other objects depend on this one; remove those references first.",
    }
    assert "m-hidden" not in refusal["message"]


def test_an_in_use_refusal_with_only_hidden_dependents_names_none() -> None:
    refusal = redacted(ModelError(IN_USE, "used by metric:m-hidden", ["m-hidden (unreadable)"]), OUTSIDE)
    assert refusal == {"code": IN_USE, "message": "Other objects depend on this one; remove those references first."}


def test_integrity_refusals_are_fixed_even_when_no_dependent_is_hidden() -> None:
    assert redacted(ModelError(IN_USE, "used by metric:m-shown", ["metric:m-shown"]), OUTSIDE) == {
        "code": IN_USE,
        "message": "Other objects depend on this one; remove those references first.",
    }
    assert redacted(ModelError(DUPLICATE_NAME, "metric 'x' already exists"), OUTSIDE)["message"] == (
        "metric 'x' already exists"
    )


@pytest.mark.parametrize("kind", ["metric", "segment", "dataset", "entity", "relationship"])
@pytest.mark.parametrize("count", [1, 7])
def test_the_integrity_body_is_independent_of_dependent_kind_and_count(kind: str, count: int) -> None:
    dependents = [f"{kind}:private_{index}" for index in range(count)]
    refusal = redacted(ModelError(IN_USE, f"the change would break {dependents}", dependents), OUTSIDE)
    assert refusal == {"code": IN_USE, "message": "Other objects depend on this one; remove those references first."}


def test_report_mode_keeps_nothing_back_from_a_dry_run() -> None:
    catalog = MagicMock()
    assert readable_catalog.as_found(catalog, "NS", REPORT) is catalog
    readable_catalog.drop_hidden(catalog, "NS", REPORT)
    assert readable_catalog.outside_grant(catalog, "NS", REPORT) == Outside()
    assert catalog.mock_calls == []
