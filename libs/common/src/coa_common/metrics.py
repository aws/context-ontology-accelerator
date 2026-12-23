# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Minimal CloudWatch metric emitter using Embedded Metric Format (EMF).

EMF JSON written to stdout is auto-extracted into CloudWatch metrics by the
Lambda log pipeline — no PutMetricData call, so no extra IAM grant or latency.

Shared across packages (e.g. ``sources``, ``control-plane``) that need
low-overhead custom metrics from within a Lambda handler. Package-specific
wrappers may set their own namespace and default dimensions on top of this.
"""

from __future__ import annotations

import json
import time


def emit_metric(
    namespace: str, name: str, value: float, unit: str = "None", *, rollup: bool = False, **dimensions: str | None
) -> None:
    """Emit one EMF metric; dimensions must be low-cardinality.

    ``rollup`` also declares the empty dimension set, so the no-dimension series exists for alarms to watch.
    """
    try:
        dims = {k: str(v) for k, v in dimensions.items() if v is not None}
        sets = [list(dims.keys()), []] if rollup and dims else [list(dims.keys())]
        doc = {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [
                    {
                        "Namespace": namespace,
                        "Dimensions": sets,
                        "Metrics": [{"Name": name, "Unit": unit}],
                    }
                ],
            },
            name: value,
            **dims,
        }
        # Flushed per line: stdout is block-buffered in the runtime, so without it a
        # metric waits for the next log line and the last request's metrics are lost.
        print(json.dumps(doc), flush=True)  # noqa: T201 - EMF metrics are read from stdout
    except Exception:  # noqa: BLE001
        pass
