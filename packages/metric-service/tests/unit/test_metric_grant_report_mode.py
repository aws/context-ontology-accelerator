# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Report mode is bounded in time, names no hidden metric in its logs, and is visible as a metric.

``METRIC_GRANT_MODE=report`` is in effect only until ``METRIC_GRANT_REPORT_UNTIL`` (an ISO-8601 UTC time); unset,
unreadable or past, the grant is strict. While it is in effect each request emits ``MetricGrantReportMode`` and what
strict mode would hide is logged as a count and digests, never names. A queued job admitted under report mode applies
strict once report mode has ended.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics import metric_grant

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants, pytest.mark.usefixtures("no_data_grant")]


EVENT = {"requestContext": {"authorizer": {"principalId": "caller", "email": "caller@example.com"}}}
LATER = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
EARLIER = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
LATER_DATE = (datetime.now(UTC) + timedelta(days=2)).strftime("%Y-%m-%d")
EARLIER_DATE = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")


def _grant(monkeypatch: pytest.MonkeyPatch, until: str | None) -> metric_grant.MetricGrant:
    monkeypatch.setenv("METRIC_GRANT_MODE", "report")
    if until is None:
        monkeypatch.delenv("METRIC_GRANT_REPORT_UNTIL", raising=False)
    else:
        monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", until)
    with patch.object(metric_grant, "_allowed_metrics", return_value=frozenset({"revenue"})):
        return metric_grant.for_caller(EVENT, "NS", "ListMetrics")


@pytest.mark.parametrize("until", [LATER, LATER_DATE], ids=["time", "date"])
def test_report_mode_hides_nothing_until_its_end_time(monkeypatch: pytest.MonkeyPatch, until: str) -> None:
    """The end is YYYY-MM-DDTHH:MM:SSZ, or YYYY-MM-DD read as 00:00 UTC."""
    grant = _grant(monkeypatch, until)
    assert grant.strict is False and grant.hidden(["revenue", "margin"]) == []


@pytest.mark.parametrize(
    "until",
    [EARLIER, EARLIER_DATE, None, "next tuesday", LATER.replace("Z", "+00:00"), LATER.replace("T", " ")],
    ids=["past-time", "past-date", "unset", "unreadable", "offset-form", "space-form"],
)
def test_report_mode_past_its_end_time_or_without_one_is_strict(monkeypatch: pytest.MonkeyPatch, until: str) -> None:
    grant = _grant(monkeypatch, until)
    assert grant.strict is True and grant.hidden(["revenue", "margin"]) == ["margin"]


def test_what_report_mode_would_hide_is_logged_as_a_count_and_digests_never_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grant = _grant(monkeypatch, LATER)
    log = MagicMock()
    with patch.object(metric_grant, "logger", log):
        grant.hidden(["revenue", "margin", "churn"])
    (call,) = [c for c in log.warning.call_args_list if c.args[0] == "metric_grant_would_hide"]
    digests = sorted(hashlib.sha256(f"NS/{n}".encode()).hexdigest()[:12] for n in ("churn", "margin"))
    assert call.kwargs["hidden_count"] == 2 and call.kwargs["hidden_digests"] == digests
    assert "margin" not in repr(call) and "churn" not in repr(call)


def test_each_report_mode_request_emits_the_alarm_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    with patch.object(metric_grant, "emit_metric") as emitted:
        grant = _grant(monkeypatch, LATER)
        grant.hidden(["revenue", "margin"])
    names = [
        (c.args[0], c.args[1], c.args[2], c.kwargs.get("Surface"), c.kwargs.get("rollup"))
        for c in emitted.call_args_list
    ]
    assert ("COA/MetricService", "MetricGrantReportMode", 1, "ListMetrics", True) in names
    assert ("COA/MetricService", "MetricGrantWouldHide", 1, "ListMetrics", True) in names


def test_a_strict_request_emits_no_report_metric(monkeypatch: pytest.MonkeyPatch) -> None:
    with patch.object(metric_grant, "emit_metric") as emitted:
        _grant(monkeypatch, EARLIER)
    assert not [c for c in emitted.call_args_list if c.args[1] == "MetricGrantReportMode"]


def test_a_job_admitted_under_report_mode_applies_strict_once_report_mode_has_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = {"allowedMetrics": ["revenue"], "strict": False}
    monkeypatch.setenv("METRIC_GRANT_MODE", "report")
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", LATER)
    assert metric_grant.from_record(record, "NS", "ImportOsi").strict is False
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", EARLIER)
    assert metric_grant.from_record(record, "NS", "ImportOsi").strict is True
    monkeypatch.delenv("METRIC_GRANT_MODE")
    assert metric_grant.from_record(record, "NS", "ImportOsi").strict is True
