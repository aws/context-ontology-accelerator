# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The grant an import job recorded is read fail closed: a malformed record permits no stored metric.

``to_record`` stores ``{"allowedMetrics": [...] | None, "strict": bool}`` on the job, and the worker applies what
``from_record`` reads back. Anything else in its place, such as a map, a bare string, a non-text name or a non-bool
``strict``, permits nothing, and is strict.
"""

from __future__ import annotations

import pytest
from coa_metrics import metric_grant

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]


@pytest.fixture(autouse=True)
def _strict_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("METRIC_GRANT_MODE", raising=False)


@pytest.mark.parametrize(
    "record",
    [
        {"allowedMetrics": {"revenue": True}, "strict": True},
        {"allowedMetrics": "revenue", "strict": True},
        {"allowedMetrics": ["revenue", 1], "strict": True},
        {"allowedMetrics": ["revenue"], "strict": "yes"},
        {"allowedMetrics": None, "strict": "false"},
        ["revenue"],
        None,
    ],
    ids=["map", "string", "non-string-item", "non-bool-strict", "unrestricted-non-bool-strict", "list", "missing"],
)
def test_a_malformed_recorded_grant_permits_no_stored_metric(record: object) -> None:
    grant = metric_grant.from_record(record, "NS", "ImportOsi")
    assert (grant.allowed, grant.strict) == (frozenset(), True)
    assert not grant.permits("revenue")


def test_a_recorded_grant_permits_its_metrics_only() -> None:
    grant = metric_grant.from_record({"allowedMetrics": ["revenue"], "strict": True}, "NS", "ImportOsi")
    assert grant.permits("revenue") and not grant.permits("margin")


def test_a_recorded_unrestricted_grant_round_trips() -> None:
    unrestricted = metric_grant.MetricGrant(surface="ImportOsi", namespace="NS", allowed=None, strict=True)
    grant = metric_grant.from_record(unrestricted.to_record(), "NS", "ImportOsi")
    assert grant.allowed is None and grant.permits("margin")


def test_a_job_with_a_malformed_grant_permits_no_stored_metric() -> None:
    job = {"jobSchema": 2, "metricGrant": {"allowedMetrics": {"revenue": True}, "strict": True}}
    assert not metric_grant.for_job(job, "NS", "ImportOsi").permits("revenue")
