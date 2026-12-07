# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-document vision-model usage, logged and published with PutMetricData.

The preprocessing task runs on Fargate with a plain log driver, so Embedded
Metric Format lines on stdout would not become metrics.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

METRICS_NAMESPACE = "COA/Sources"


class VisionUsage:
    """Totals of the Converse calls made for one PDF. Safe to record from several threads."""

    def __init__(self) -> None:
        """Start every total at zero."""
        self._lock = threading.Lock()
        self.invocations = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def record(self, response: dict[str, Any] | None) -> None:
        """Count one Converse call. Pass ``None`` for a call that raised."""
        usage = (response or {}).get("usage") or {}
        with self._lock:
            self.invocations += 1
            self.input_tokens += int(usage.get("inputTokens") or 0)
            self.output_tokens += int(usage.get("outputTokens") or 0)


def publish_vision_usage(
    usage: VisionUsage,
    cloudwatch_client: Any,
    *,
    namespace_id: str,
    source_id: str,
    log_extra: dict[str, Any],
) -> None:
    """Log one line and publish one datum per metric for one PDF.

    A publish failure is logged and swallowed: telemetry must not fail the document.
    """
    logger.info(
        "Vision model usage",
        extra={
            **log_extra,
            "vision_invocations": usage.invocations,
            "vision_input_tokens": usage.input_tokens,
            "vision_output_tokens": usage.output_tokens,
        },
    )
    dimensions = [
        {"Name": "NamespaceId", "Value": namespace_id},
        {"Name": "SourceId", "Value": source_id},
    ]
    metric_data = [
        {"MetricName": name, "Unit": "Count", "Dimensions": dimensions, "Value": float(value)}
        for name, value in (
            ("VisionInputTokens", usage.input_tokens),
            ("VisionOutputTokens", usage.output_tokens),
            ("VisionInvocations", usage.invocations),
        )
    ]
    try:
        cloudwatch_client.put_metric_data(Namespace=METRICS_NAMESPACE, MetricData=metric_data)
    except Exception as exc:  # noqa: BLE001 - telemetry must not fail the document
        logger.warning(
            "Could not publish vision usage metrics",
            extra={**log_extra, "error": type(exc).__name__, "error_msg": str(exc)[:200]},
        )
