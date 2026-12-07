# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bounded numeric settings read from the environment: an unset or invalid value falls back to its default."""

from __future__ import annotations

import math
import os
import time
from collections.abc import Mapping
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


def env_seconds(name: str, default: float) -> float:
    """A positive, finite duration in seconds from ``name``; ``default`` when unset or invalid (logged)."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value <= 0:
        logger.warning("timeout_setting_invalid", setting=name, value=raw, default=default)
        return default
    return value


def env_count(name: str, default: int) -> int:
    """A non-negative whole number from ``name``; ``default`` when unset or invalid (logged)."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        logger.warning("count_setting_invalid", setting=name, value=raw, default=default)
        return default
    return value


DEFAULT_QUERY_INTEGRATION_TIMEOUT_S = 29
MAX_QUERY_INTEGRATION_TIMEOUT_S = 120
QUERY_BUDGET_HEADER = "X-Coa-Query-Budget-Ms"


def gateway_elapsed_s(request_context: Mapping[str, Any]) -> float:
    """Seconds spent since Gateway started the integration, including Lambda initialization."""
    received = request_context.get("requestTimeEpoch")
    if isinstance(received, bool) or not isinstance(received, (int, float)) or not math.isfinite(received):
        return 0.0
    latency = (request_context.get("authorizer") or {}).get("integrationLatency")
    if isinstance(latency, (int, float)) and not isinstance(latency, bool) and math.isfinite(latency) and latency > 0:
        received += latency
    return max(0.0, time.time() - received / 1000)


def query_integration_timeout_s() -> int:
    """Regional query integration duration, in whole seconds, defaulting to 29 on invalid settings."""
    value = env_count("QUERY_INTEGRATION_TIMEOUT_S", DEFAULT_QUERY_INTEGRATION_TIMEOUT_S)
    return (
        value
        if DEFAULT_QUERY_INTEGRATION_TIMEOUT_S <= value <= MAX_QUERY_INTEGRATION_TIMEOUT_S
        else DEFAULT_QUERY_INTEGRATION_TIMEOUT_S
    )
