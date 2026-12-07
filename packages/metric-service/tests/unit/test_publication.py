# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Publication after a durable write runs against one deadline and never raises into the response."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import boto3
import pytest
from coa_metrics import publication
from coa_metrics.publication import Deadline, StepFailedError

pytestmark = pytest.mark.unit


@pytest.fixture
def log() -> Iterator[MagicMock]:
    publication._budget.cache_clear()
    with patch.object(publication, "logger") as logger:
        yield logger


@pytest.mark.parametrize(
    "raw, expected",
    [("", 3.0), ("1.5", 1.5), ("0.1", 0.1), ("10", 10.0), ("0", 3.0), ("-1", 3.0), ("11", 3.0), ("nan", 3.0)]
    + [("inf", 3.0), ("soon", 3.0)],
)
def test_the_budget_is_a_few_seconds_unless_set_within_its_range(
    monkeypatch: pytest.MonkeyPatch, log: MagicMock, raw: str, expected: float
) -> None:
    monkeypatch.setenv(publication.BUDGET_ENV, raw)
    assert publication.budget_s() == expected


def test_an_ignored_budget_is_logged_once(monkeypatch: pytest.MonkeyPatch, log: MagicMock) -> None:
    monkeypatch.setenv(publication.BUDGET_ENV, "soon")
    for _ in range(3):
        publication.budget_s()
    log.warning.assert_called_once_with("publish_budget_ignored", value="soon", default=3.0)


def test_the_deadline_is_cut_to_the_lambda_s_remaining_time_less_a_margin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(publication.BUDGET_ENV, "3")
    assert 2.9 < publication.deadline().remaining() <= 3.0
    with publication.within(SimpleNamespace(get_remaining_time_in_millis=lambda: 4_500)):
        assert 1.4 < publication.deadline().remaining() <= 1.5
    with publication.within(SimpleNamespace(get_remaining_time_in_millis=lambda: 2_500)):
        assert publication.deadline().remaining() == 0
    assert publication.deadline().remaining() > 2.9


def test_a_step_gets_the_seconds_left_and_names_itself_on_failure() -> None:
    until = Deadline(time.monotonic() + 2)
    assert 1.9 < publication.step("search", until, lambda left: left) <= 2

    def boom(_left: float) -> None:
        raise TimeoutError("https://x sig=abc")

    with pytest.raises(StepFailedError) as failed:
        publication.step("bulk_write", until, boom)
    assert (failed.value.step, failed.value.error) == ("bulk_write", "TimeoutError")
    with pytest.raises(StepFailedError) as spent:
        publication.step("search", Deadline(0), lambda _left: pytest.fail("a spent deadline starts nothing"))
    assert spent.value.error == "budget_spent"


def _entries(count: int) -> list[dict]:
    return [publication.event_entry("ns", "CREATE", f"m{i}", dataSourceId="ds") for i in range(count)]


def test_events_go_ten_to_a_call_and_a_refused_entry_is_logged(log: MagicMock) -> None:
    events = MagicMock()
    events.put_events.side_effect = [
        {"FailedEntryCount": 0, "Entries": [{"EventId": "e"}] * 10},
        {"FailedEntryCount": 1, "Entries": [{"EventId": "e"}, {"ErrorCode": "ThrottlingException"}]},
    ]
    publication.announce(events, "ns", _entries(12), Deadline(time.monotonic() + 3))
    assert [len(call.kwargs["Entries"]) for call in events.put_events.call_args_list] == [10, 2]
    assert json.loads(events.put_events.call_args_list[1].kwargs["Entries"][1]["Detail"]) == {
        "action": "CREATE",
        "namespace": "ns",
        "metricName": "m11",
        "dataSourceId": "ds",
    }
    log.warning.assert_called_once_with(
        "eventbridge_emit_failed", namespace="ns", step="put_events", error="ThrottlingException", events=1
    )


def test_a_failed_event_call_stops_the_rest_and_says_how_many_were_not_sent(log: MagicMock) -> None:
    events = MagicMock()
    events.put_events.side_effect = [{"FailedEntryCount": 0}, ConnectionError("endpoint")]
    publication.announce(events, "ns", _entries(25), Deadline(time.monotonic() + 3))
    assert events.put_events.call_count == 2
    log.warning.assert_called_once_with(
        "eventbridge_emit_failed", namespace="ns", step="put_events", error="ConnectionError", events=15
    )


def test_the_event_client_tries_once_with_short_timeouts() -> None:
    config = boto3.client("events", region_name="us-east-1", config=publication.EVENTS_CONFIG).meta.config
    assert config.retries["total_max_attempts"] == 1
    assert (config.connect_timeout, config.read_timeout) == (1, 2)


def test_an_unreadable_put_events_answer_is_logged_not_raised(log: MagicMock) -> None:
    events = MagicMock()
    events.put_events.return_value = Mock()
    publication.announce(events, "ns", _entries(1), Deadline(time.monotonic() + 3))
    log.warning.assert_called_once_with(
        "eventbridge_emit_failed", namespace="ns", step="put_events", error="TypeError", events=1
    )
