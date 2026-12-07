# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A full refresh counts as a read of every namespace it loads, on the fragment path as on match()."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from coa_serve.tier1.metric_resolver import MetricResolver

pytestmark = pytest.mark.unit


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _binding(ns: str = "insurance", name: str = "open_claims") -> dict:
    return {
        "name": name,
        "aiContext": json.dumps({"synonyms": [name.replace("_", " ")]}),
        "expressionDialects": json.dumps([{"dialect": "TRINO", "expression": "SELECT COUNT(*) FROM claim"}]),
        "g": f"https://ontology-workbench.local/{ns}/urn%3Acoa%3Avocab%23GovernedMetrics",
    }


def _namespace_reads(neptune: AsyncMock) -> int:
    """Queries with a constant GRAPH IRI; a full refresh filters graphs by prefix (STRSTARTS)."""
    return sum(1 for c in neptune.query.await_args_list if "STRSTARTS" not in c.args[0])


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("GRAPH_URI_TEMPLATE", raising=False)


@pytest.mark.parametrize("path", ["fragment_ensure", "legacy_match_hit"])
async def test_a_60s_full_refresh_needs_no_extra_namespace_read_within_the_ttl(path):
    neptune = AsyncMock()
    neptune.query.return_value = [_binding()]
    clock = _Clock()
    resolver = MetricResolver(neptune_client=neptune, clock=clock)
    await resolver._refresh_from_neptune()
    assert resolver.loaded
    # Five minutes of traffic, one question a second, with a full refresh every 60 s.
    for second in range(1, 301):
        clock.now = 1000.0 + second
        if second % 60 == 0:
            await resolver._refresh_from_neptune()
        if path == "fragment_ensure":
            await resolver.ensure_namespace_loaded("insurance")
        else:
            assert (await resolver.match("How many open claims do we have?", "insurance")).found
    assert _namespace_reads(neptune) == 0
