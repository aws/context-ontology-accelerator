# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A failed lazy namespace lookup is logged with its message and traceback, not only its class name.

The lookup answers "no Tier 1 metric here" and backs off, so the log is the only trace of why: a Neptune throttle,
a SPARQL syntax error or a bug building the indexes must be told apart from the log alone.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_serve.tier1 import metric_resolver
from coa_serve.tier1.metric_resolver import MetricResolver

pytestmark = pytest.mark.unit


def _resolver(error: Exception) -> MetricResolver:
    resolver = object.__new__(MetricResolver)
    resolver._graph_uri_template = "https://example.test/graphs/{namespace}"
    resolver._neptune = MagicMock(query=AsyncMock(side_effect=error))
    resolver._read_slots = asyncio.Semaphore(1)
    resolver._full_refresh_at = 0.0
    resolver._namespace_landed_at = {}
    resolver._clock = lambda: 100.0
    return resolver


def test_a_failed_lazy_lookup_logs_its_message_type_and_traceback() -> None:
    log = MagicMock()
    with patch.object(metric_resolver, "logger", log):
        found = asyncio.run(_resolver(KeyError("metricId"))._read_namespace("N1", 100.0))
    assert found is False
    (event,), fields = log.warning.call_args
    assert event == "metric_resolver_lazy_lookup_failed"
    assert fields["error_type"] == "KeyError" and "metricId" in fields["error"]
    assert fields["exc_info"] is True
