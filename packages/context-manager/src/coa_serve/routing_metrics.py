# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""CloudWatch metrics for query routing, emitted as stdout EMF like serve's other metrics.

Every metric is in the ``COA/Serve`` namespace and carries only low-cardinality
dimensions: the plan type, the outcome label and the scope (``request`` for a
caller's request, ``part`` for a compound part or task step). No namespace, query
text or error message is ever a dimension. Emission never raises:
:func:`coa_common.metrics.emit_metric` swallows its own errors, and these helpers
only build plain values, so a metrics problem can never affect a request.
"""

from __future__ import annotations

from enum import StrEnum

from coa_common.metrics import emit_metric

METRICS_NAMESPACE = "COA/Serve"


class OutcomeLabel(StrEnum):
    """How a routed request or part ended: the ``Outcome`` dimension.

    The one list of outcome labels: the orchestrator returns and logs these
    members, never bare strings (a unit test enforces it), so a new outcome cannot
    silently report as ``other``. A label may carry a ``:<ErrorKind>`` suffix
    (:func:`with_kind`), which goes to the log record only, never to the metric.
    """

    METRIC = "metric"
    STRUCTURED = "structured"
    KNOWLEDGE = "knowledge"
    AGENTIC = "agentic"
    COMPOUND = "compound"
    HYBRID = "hybrid"
    TASK = "task"
    CONFIDENT_EMPTY = "confident-empty"
    EMPTY_ANSWER_FALLBACK = "empty-answer-fallback"
    EXECUTION_ERROR_FALLBACK = "execution-error-fallback"
    ROUTER_ERROR = "router-error"
    CLARIFY = "clarify"
    NO_SOURCE = "no_source"
    # The plan raised: a client outcome the routed path re-raises on purpose (a
    # ``ServeError`` below 500: denied, invalid, no result), a server fault, or a
    # cancellation (a part cut off at the deadline, or a client that went away).
    CLIENT_ERROR = "client-error"
    EXCEPTION = "exception"
    CANCELLED = "cancelled"


def with_kind(label: OutcomeLabel, kind: str) -> str:
    """``label`` with an error kind for the log record (``execution-error-fallback:TimeoutError``)."""
    return f"{label}:{kind}"


# Any label outside the enum is reported as ``other``, so the dimension stays bounded.
_OUTCOMES = frozenset(OutcomeLabel)


def _scope(part: bool) -> str:
    return "part" if part else "request"


def _outcome(label: str) -> str:
    name = label.partition(":")[0]
    return name if name in _OUTCOMES else "other"


def record_routed(plan_type: str | None, outcome_label: str, *, part: bool, fast_path: bool) -> None:
    """One routed request (or part): ``RoutedRequests`` by plan type, outcome and scope.

    ``FastPathRequests`` counts requests or parts the metric fast path planned
    without the classifier, ``ExecutionErrorFallbacks`` those whose planned tier
    raised, and ``DeepReasoningEscalations`` single-tier plans whose empty answer was
    handed to deep reasoning (``empty-answer-fallback``).
    """
    outcome = _outcome(outcome_label)
    emit_metric(
        METRICS_NAMESPACE,
        "RoutedRequests",
        1,
        unit="Count",
        rollup=True,
        PlanType=plan_type or "none",
        Outcome=outcome,
        Scope=_scope(part),
    )
    if fast_path:
        emit_metric(METRICS_NAMESPACE, "FastPathRequests", 1, unit="Count", Scope=_scope(part))
    if outcome == "execution-error-fallback":
        emit_metric(METRICS_NAMESPACE, "ExecutionErrorFallbacks", 1, unit="Count", Scope=_scope(part))
    if outcome == "empty-answer-fallback":
        emit_metric(METRICS_NAMESPACE, "DeepReasoningEscalations", 1, unit="Count", Scope=_scope(part))


def record_pinned() -> None:
    """A request that pinned a path, so the router was bypassed for the cascade."""
    emit_metric(METRICS_NAMESPACE, "PinnedRequests", 1, unit="Count")


def record_latency(plan_type: str | None, *, route_ms: float, total_ms: float, part: bool) -> None:
    """``RouteLatency`` (routing only) and ``RoutedRequestLatency`` (routing plus the plan), by plan type."""
    dims = {"PlanType": plan_type or "none", "Scope": _scope(part)}
    emit_metric(METRICS_NAMESPACE, "RouteLatency", route_ms, unit="Milliseconds", rollup=True, **dims)
    emit_metric(METRICS_NAMESPACE, "RoutedRequestLatency", total_ms, unit="Milliseconds", rollup=True, **dims)


def record_classifier(latency_ms: float, *, failed: bool, part: bool) -> None:
    """One intent-classifier call: ``ClassifierLatency``, and ``ClassifierFailures`` when it raised.

    ``Scope`` keeps a compound part's or task step's classification apart from the
    caller's request, as the other routing metrics do.
    """
    emit_metric(METRICS_NAMESPACE, "ClassifierLatency", latency_ms, unit="Milliseconds", Scope=_scope(part))
    if failed:
        emit_metric(METRICS_NAMESPACE, "ClassifierFailures", 1, unit="Count", Scope=_scope(part))


def record_plan_size(plan_type: str, size: int) -> None:
    """How many parts a compound plan, or steps a task plan, ran (``PlanSize``)."""
    emit_metric(METRICS_NAMESPACE, "PlanSize", size, unit="Count", PlanType=plan_type)
