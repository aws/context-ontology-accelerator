# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The per-call timeouts of serve's internal reads, each settable through an environment variable.

Every value bounds one call inside a request; the request's own budget (``RESOLVE_TIMEOUT_S``, up to 300 s) and the
deadline it carries still bound the whole answer, so a longer call timeout never makes a request run past its budget.
The defaults leave room for a Lambda cold start (about 7 s for the metric API) and a busy graph store. Limits imposed
by a service (API Gateway's 29 s on the REST path) are not settings: they cannot be raised from here.

| Variable | Default (s) | Bounds |
|---|---|---|
| ``SERVE_GOVERNED_CATALOG_TIMEOUT_S`` | 20 | Tier 1 reading the governed catalog (EvaluateMetrics catalog route) |
| ``SERVE_GRAPH_VALUE_TIMEOUT_S`` | 20 | Tier 1 reading a graph segment's entity values from the source |
| ``SERVE_METRIC_INLINE_READ_TIMEOUT_S`` | 10 | Tier 1 reading a metric's definition inline |
| ``SERVE_FRAGMENT_RESOLVE_BUDGET_S`` | 30 | Tier 1 resolving a fragment question |
| ``SERVE_SOURCE_RESOLVE_TIMEOUT_S`` | 15 | Reading a source record from the sources registry |
| ``SERVE_GRAPH_RESOLVE_TIMEOUT_S`` | 20 | Resolving a namespace's ontology graphs |
| ``SERVE_GRAPH_TOOL_QUERY_TIMEOUT_S`` | 60 | One graph tool query (Tier 2 tools) |
| ``NEPTUNE_TIMEOUT`` (in ``clients.neptune``) | 30 | One Neptune query; the server-side timeout is 1 s less |
"""

from __future__ import annotations

import math
import os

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


def env_fraction(name: str, default: float) -> float:
    """A number above 0 and below 1 from ``name``; ``default`` when unset or invalid (logged)."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not 0.0 < value < 1.0:
        logger.warning("fraction_setting_invalid", setting=name, value=raw, default=default)
        return default
    return value


GOVERNED_CATALOG_TIMEOUT_S = env_seconds("SERVE_GOVERNED_CATALOG_TIMEOUT_S", 20.0)
GRAPH_VALUE_TIMEOUT_S = env_seconds("SERVE_GRAPH_VALUE_TIMEOUT_S", 20.0)
METRIC_INLINE_READ_TIMEOUT_S = env_seconds("SERVE_METRIC_INLINE_READ_TIMEOUT_S", 10.0)
FRAGMENT_RESOLVE_BUDGET_S = env_seconds("SERVE_FRAGMENT_RESOLVE_BUDGET_S", 30.0)
SOURCE_RESOLVE_TIMEOUT_S = env_seconds("SERVE_SOURCE_RESOLVE_TIMEOUT_S", 15.0)
GRAPH_RESOLVE_TIMEOUT_S = env_seconds("SERVE_GRAPH_RESOLVE_TIMEOUT_S", 20.0)
GRAPH_TOOL_QUERY_TIMEOUT_S = env_seconds("SERVE_GRAPH_TOOL_QUERY_TIMEOUT_S", 60.0)
