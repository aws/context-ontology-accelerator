# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Running a governed metric: the checks and the execution Tier 1 applies, in one place.

Tier 1 (``Orchestrator._run_tier1``) and deep reasoning's ``metric_lookup`` tool
both answer with a governed metric, so both run it through these functions and a
metric gets the same checks whichever path asks for it:

1. :func:`metric_allowed`: the caller's ``allowedMetrics`` grant (an absent grant
   permits every metric; an empty one permits none).
2. :func:`metric_sql`: the metric's SQL with caller dimensions bound as literals,
   never interpolated; a template that needs a value it was not given fails.
3. :func:`run_metric_sql`: the SQL firewall (and its Cedar gate) on that SQL, then
   the authorized SQL run against the metric's data source.

The caller records its own trace and decides what a denial or failure means.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..clients.base import QueryExecutor, QueryResult
from ..tier2.sql_firewall import FirewallResult, SQLFirewall
from .metric_resolver import MetricMatch, MetricResolver


def metric_allowed(match: MetricMatch, profile: dict | None) -> bool:
    """Whether the caller's grant permits the matched metric."""
    return metric_name_allowed(match.metric_id, match.metric_name, profile)


def metric_name_allowed(metric_id: object, name: object, profile: dict | None) -> bool:
    """Whether the caller's grant permits the metric with this id or name.

    ``is not None`` rather than truthiness: an absent ``allowedMetrics`` means no
    metric constraint, but an empty one means no metric is permitted.
    """
    allowed = (profile or {}).get("allowedMetrics")
    return allowed is None or metric_id in allowed or name in allowed


def metric_sql(match: MetricMatch, dimensions: dict[str, Any]) -> str:
    """The metric's SQL with ``dimensions`` bound; raises ``ValueError`` when they do not fit the template."""
    sql = match.sql_template
    if dimensions or "{" in sql or ":" in sql:
        sql = MetricResolver.substitute_dimensions(match.sql_template, dimensions, match.dimensions)
    return sql


class MetricRunError(Exception):
    """The firewall or the executor failed while running a metric; ``stage`` says which.

    The original exception is the ``__cause__``; ``elapsed_ms`` is the time the
    failed stage took. When the executor failed, the firewall had allowed the SQL:
    ``firewall_ms`` is its time and ``timeout_seconds`` the execution limit.
    """

    def __init__(
        self, stage: str, elapsed_ms: int, *, firewall_ms: int = 0, timeout_seconds: int | None = None
    ) -> None:
        """Record which stage failed and how long it ran."""
        super().__init__(stage)
        self.stage = stage
        self.elapsed_ms = elapsed_ms
        self.firewall_ms = firewall_ms
        self.timeout_seconds = timeout_seconds


@dataclass(frozen=True)
class MetricRun:
    """What running a metric's SQL produced.

    ``firewall`` is always set. When it denied, nothing ran (``result`` is
    ``None``); otherwise, unless skipped, ``result`` is set. ``skipped`` means
    the time left (``remaining_s``) was too short to start the query.
    """

    firewall: FirewallResult
    firewall_ms: int
    result: QueryResult | None = None
    execute_ms: int = 0
    timeout_seconds: int | None = None
    skipped: bool = False
    remaining_s: float | None = None


async def run_metric_sql(
    match: MetricMatch,
    sql: str,
    *,
    profile: dict,
    namespace: str,
    firewall: SQLFirewall,
    executor: QueryExecutor,
    max_timeout_s: int,
    remaining_s: Callable[[], float | None] = lambda: None,
) -> MetricRun:
    """Check ``sql`` with the firewall, then run the authorized SQL on the metric's data source.

    ``remaining_s`` (the request's time left, ``None`` for no deadline) is asked
    after the firewall, so the time it took counts. Under a second left, the query
    is not started; otherwise it runs with the smaller of ``max_timeout_s`` and the
    whole seconds left (at least 1). Raises :class:`MetricRunError` when the
    firewall or the executor raises.
    """
    start = time.perf_counter()
    try:
        verdict = firewall.evaluate(sql, profile, namespace=namespace)
    except Exception as exc:
        raise MetricRunError("firewall", int((time.perf_counter() - start) * 1000)) from exc
    firewall_ms = int((time.perf_counter() - start) * 1000)
    if verdict.denied:
        return MetricRun(firewall=verdict, firewall_ms=firewall_ms)
    left = remaining_s()
    if left is not None and left < 1:
        return MetricRun(firewall=verdict, firewall_ms=firewall_ms, skipped=True, remaining_s=left)
    # Executors require a positive whole number of seconds; past the skip, left >= 1.
    timeout = max_timeout_s if left is None else min(max_timeout_s, int(left))
    start = time.perf_counter()
    try:
        result = await executor.execute(
            verdict.authorized_sql,
            data_source_id=match.data_source_id,
            namespace=namespace,
            timeout_seconds=timeout,
        )
    except Exception as exc:
        elapsed = int((time.perf_counter() - start) * 1000)
        raise MetricRunError("execute", elapsed, firewall_ms=firewall_ms, timeout_seconds=timeout) from exc
    if result is None:  # a broken executor; treated as a failed execution
        elapsed = int((time.perf_counter() - start) * 1000)
        raise MetricRunError("execute", elapsed, firewall_ms=firewall_ms, timeout_seconds=timeout) from TypeError(
            "executor returned no result"
        )
    return MetricRun(
        firewall=verdict,
        firewall_ms=firewall_ms,
        result=result,
        execute_ms=int((time.perf_counter() - start) * 1000),
        timeout_seconds=timeout,
    )
