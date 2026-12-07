# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""EMF metrics for runtime SHACL validation.

Emits CloudWatch Embedded Metric Format (EMF) records so the serve component
publishes SHACL validation metrics without a synchronous PutMetricData call on
the request path — the metric log line is picked up by the CloudWatch agent /
Lambda EMF parser and turned into metrics asynchronously.

Metrics (namespace ``COA/Serve``):
  ShaclValidations   count=1 per validation, dimensioned by ``Reason`` (success or
                     any SkipReason value: no_shapes/no_constrained_column/pruned/
                     empty/disabled/row_cap/validator_error/validator_timeout/
                     validator_saturated)
  ShaclViolations    number of per-row conformance warnings for this validation
  ShaclLatencyMs     validation wall-clock in ms

The ``Reason`` dimension lets an alarm distinguish healthy skips (no_shapes) from
error/timeout/saturation reasons that indicate production trouble.

``ShaclMetrics`` is a Protocol so tests inject a capturing fake and the orchestrator
stays decoupled from CloudWatch.
"""

from __future__ import annotations

from typing import Protocol

from coa_common.shacl import ERROR_SKIP_REASONS

# Reason dimension values that indicate a production problem (for the alarm).
# Single-sourced from the SkipReason members in ``ERROR_SKIP_REASONS`` so the
# alarm's summed set can never drift from the merge logic's error set.
ERROR_REASONS = frozenset(r.value for r in ERROR_SKIP_REASONS)


class ShaclMetrics(Protocol):
    """Sink for SHACL validation metrics."""

    def emit(
        self,
        *,
        reason: str,
        namespace: str,
        violation_count: int,
        duration_ms: int,
    ) -> None:
        """Record one validation's metrics."""
        ...


class EmfShaclMetrics:
    """Emit SHACL metrics as CloudWatch EMF log records.

    Delegates to :func:`coa_common.metrics.emit_metric` — the same stdout-EMF
    transport the serve guardrail metrics use — so there is one EMF writer in the
    serve runtime and no synchronous ``PutMetricData`` call on the request path.
    The AgentCore runtime ships stdout to CloudWatch Logs, where the EMF parser
    turns the ``_aws`` block into metrics.
    """

    def __init__(self, namespace_dim: str = "COA/Serve") -> None:
        """Store the CloudWatch metric namespace to emit under."""
        self._ns = namespace_dim

    def emit(
        self,
        *,
        reason: str,
        namespace: str,
        violation_count: int,
        duration_ms: int,
    ) -> None:
        """Emit one validation's metrics as CloudWatch EMF log records.

        ``ShaclValidations`` carries the ``Reason`` dimension (what the CDK
        validation-error alarm sums over); ``ShaclViolations``/``ShaclLatencyMs``
        are emitted undimensioned to keep those series clean and low-cardinality.
        """
        from coa_common.metrics import emit_metric

        emit_metric(self._ns, "ShaclValidations", 1, "Count", Reason=reason)
        emit_metric(self._ns, "ShaclViolations", violation_count, "Count")
        emit_metric(self._ns, "ShaclLatencyMs", duration_ms, "Milliseconds")


__all__ = ["EmfShaclMetrics", "ShaclMetrics", "ERROR_REASONS"]
