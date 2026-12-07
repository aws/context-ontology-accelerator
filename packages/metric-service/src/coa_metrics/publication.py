# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Publish events and update search after a durable write. Publication errors must leave the write successful.

The shared deadline limits new work; an SDK call already in flight can outlast it.
"""

from __future__ import annotations

import contextlib
import functools
import json
import math
import os
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import boto3
import structlog
from coa_common.aws_config import sync_boto_config
from coa_common.constants import EVENT_SOURCE_PREFIX

logger = structlog.get_logger(__name__)

BUDGET_ENV = "METRIC_PUBLISH_BUDGET_S"
DEFAULT_BUDGET_S = 3.0
_BUDGET_RANGE_S = (0.1, 10.0)
_LAMBDA_MARGIN_S = 3.0  # an event call may take up to 3 s once started
_EVENTS_PER_REQUEST = 10  # PutEvents' limit

EVENTS_CONFIG = sync_boto_config(connect_timeout=1, read_timeout=2, max_attempts=0)
"""The EventBridge client's: one attempt, up to 1 s to connect and 2 s to read."""

_lambda_context: ContextVar[Any] = ContextVar("metric_lambda_context", default=None)


@functools.cache
def eventbridge_client() -> Any:
    """Reuse the bounded EventBridge client across metric operations in a Lambda runtime."""
    return boto3.client("events", region_name=os.environ.get("AWS_REGION", "us-east-1"), config=EVENTS_CONFIG)


def budget_s() -> float:
    """``METRIC_PUBLISH_BUDGET_S`` when it is a number of seconds in [0.1, 10], else 3."""
    return _budget(os.environ.get(BUDGET_ENV, "").strip())


@functools.lru_cache(maxsize=4)
def _budget(raw: str) -> float:
    try:
        value = float(raw) if raw else DEFAULT_BUDGET_S
    except ValueError:
        value = math.nan
    low, high = _BUDGET_RANGE_S
    if math.isfinite(value) and low <= value <= high:
        return value
    logger.warning("publish_budget_ignored", value=raw, default=DEFAULT_BUDGET_S)
    return DEFAULT_BUDGET_S


@contextlib.contextmanager
def within(context: Any) -> Iterator[None]:
    """Bound the publications of the request ``context`` (the Lambda's) answers by its remaining time."""
    token = _lambda_context.set(context)
    try:
        yield
    finally:
        _lambda_context.reset(token)


@dataclass(frozen=True)
class Deadline:
    """A monotonic time after which no publication call starts."""

    at: float

    def remaining(self) -> float:
        """Seconds left, never negative."""
        return max(0.0, self.at - time.monotonic())


def deadline() -> Deadline:
    """The publish budget from now, cut to the Lambda's remaining time less a margin."""
    budget = budget_s()
    remaining_ms = getattr(_lambda_context.get(), "get_remaining_time_in_millis", None)
    if callable(remaining_ms):
        budget = min(budget, remaining_ms() / 1000 - _LAMBDA_MARGIN_S)
    return Deadline(time.monotonic() + max(0.0, budget))


class StepFailedError(Exception):
    """A publication call that failed or was never started; ``error`` names why without the error's text."""

    def __init__(self, step: str, error: str) -> None:
        """Name the step and why it failed: an exception class, an OpenSearch error type or ``budget_spent``."""
        super().__init__(f"{step}: {error}")
        self.step, self.error = step, error


def step[T](name: str, until: Deadline, call: Callable[[float], T]) -> T:
    """``call`` with the seconds left, unless none are; any failure is a :class:`StepFailedError` naming ``name``."""
    left = until.remaining()
    if left <= 0:
        raise StepFailedError(name, "budget_spent")
    try:
        return call(left)
    except StepFailedError:
        raise
    except Exception as exc:  # noqa: BLE001 — the error's text may carry endpoints or signatures
        raise StepFailedError(name, type(exc).__name__) from exc


def warn(label: str, namespace: str, failure: StepFailedError, **fields: Any) -> None:
    """Log ``<label>_failed`` with the step and its error, never the error's text."""
    logger.warning(f"{label}_failed", namespace=namespace, step=failure.step, error=failure.error, **fields)


def announce(events: Any, namespace: str, entries: list[dict[str, Any]], until: Deadline) -> None:
    """Send the lifecycle events, ten to a PutEvents call; log the entries EventBridge refused or never got."""
    for start in range(0, len(entries), _EVENTS_PER_REQUEST):

        def put_batch(
            _left: float, batch: list[dict[str, Any]] = entries[start : start + _EVENTS_PER_REQUEST]
        ) -> tuple[int, str]:
            return _refused(events.put_events(Entries=batch))

        try:
            failed, error = step("put_events", until, put_batch)
        except StepFailedError as failure:
            warn("eventbridge_emit", namespace, failure, events=len(entries) - start)
            return
        if failed:
            warn("eventbridge_emit", namespace, StepFailedError("put_events", error), events=failed)


def _refused(answer: dict[str, Any]) -> tuple[int, str]:
    codes = [entry["ErrorCode"] for entry in answer.get("Entries", []) if entry.get("ErrorCode")]
    return int(answer.get("FailedEntryCount", 0)), codes[0] if codes else "failed_entries"


def event_entry(namespace: str, action: str, name: str, **detail: Any) -> dict[str, Any]:
    """The ``coa.metric.published`` PutEvents entry for one metric's lifecycle change."""
    return {
        "Source": f"{EVENT_SOURCE_PREFIX}.metric-service",
        "DetailType": f"{EVENT_SOURCE_PREFIX}.metric.published",
        "Detail": json.dumps({"action": action, "namespace": namespace, "metricName": name, **detail}),
        "EventBusName": os.environ.get("EVENTBRIDGE_BUS_NAME", "default"),
    }
