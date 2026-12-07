# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-definition admission and native refresh/orchestration containment."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from coa_serve.models import InvokeRequest
from coa_serve.tier1.metric_resolver import MetricResolver, MetricSeedItem

from .test_orchestrator import _make_orchestrator

BAD_TEMPLATES = [
    "SELECT ':region FROM orders",
    "SELECT E'it\\'s' AS note, sum(amount) FROM orders WHERE region = :region",
]
BAD_ID = "other:total_revenue"
pytestmark = pytest.mark.unit


def _good_seed() -> MetricSeedItem:
    return {"metric_id": "demo:good", "name": "good", "namespace": "demo", "sql_template": "SELECT 1"}


def _bad_seed(template: str) -> MetricSeedItem:
    return {
        "metric_id": BAD_ID,
        "name": "total_revenue",
        "namespace": "other",
        "sql_template": template,
        "synonyms": ["revenue"],
        "data_source_id": "ds-orders",
    }


def _neptune_rows(template: str, *, include_good: bool = True) -> list[dict[str, str]]:
    rows = [
        {
            "name": "total_revenue",
            "namespace": "other",
            "expressionDialects": json.dumps([{"dialect": "POSTGRESQL", "expression": template}]),
            "dataSourceId": "ds-orders",
        }
    ]
    if include_good:
        rows.insert(
            0,
            {
                "name": "good",
                "namespace": "demo",
                "expressionDialects": json.dumps([{"dialect": "TRINO", "expression": "SELECT 1"}]),
            },
        )
    return rows


async def _load_catalog(template: str, mode: str, *, include_good: bool = True) -> MetricResolver:
    if mode == "seed":
        items = [_bad_seed(template)]
        if include_good:
            items.insert(0, _good_seed())
        return MetricResolver(seed=items)
    neptune = AsyncMock()
    neptune.query.return_value = _neptune_rows(template, include_good=include_good)
    resolver = MetricResolver(neptune_client=neptune)
    await resolver._refresh_from_neptune()
    return resolver


@pytest.mark.parametrize("template", BAD_TEMPLATES)
@pytest.mark.parametrize("mode", ["seed", "refresh"])
async def test_bad_metric_is_not_admitted_and_has_per_definition_diagnostic(template: str, mode: str) -> None:
    with patch("coa_serve.tier1.metric_resolver.logger") as logger:
        resolver = await _load_catalog(template, mode)

    assert resolver.loaded
    assert resolver.exact_name_synonym_match("good", "demo").found
    assert resolver.lookup(BAD_ID) is None
    assert not resolver.exact_name_synonym_match("revenue", "other").found
    assert not resolver.fuzzy_match("total_revenu", "other").found
    assert resolver.list_all("other") == []
    diagnostics = [call for call in logger.warning.call_args_list if call.args[0] == "metric_template_rejected"]
    assert len(diagnostics) == 1
    assert diagnostics[0].kwargs == {
        "metric_id": BAD_ID,
        "namespace": "other",
        "reason": "sql_lexical_failure",
        "error": "Metric template cannot be tokenized as SQL",
    }


@pytest.mark.parametrize("template", BAD_TEMPLATES)
@pytest.mark.parametrize("mode", ["seed", "refresh"])
@pytest.mark.parametrize("query", ["revenue", "total_revenu"])
async def test_rejected_metric_never_reaches_tier1_executor(template: str, mode: str, query: str) -> None:
    resolver = await _load_catalog(template, mode)
    assert resolver.exact_name_synonym_match("good", "demo").found
    orchestrator = _make_orchestrator()
    orchestrator._metric_resolver = resolver

    response = await orchestrator.resolve(InvokeRequest(query=query, namespace="other"))

    assert response.result.tier == 2
    orchestrator._query_executor.execute.assert_not_awaited()


@pytest.mark.parametrize("template", BAD_TEMPLATES)
@pytest.mark.parametrize("mode", ["seed", "refresh"])
async def test_catalog_with_only_rejected_metrics_is_loaded_and_empty(template: str, mode: str) -> None:
    resolver = await _load_catalog(template, mode, include_good=False)

    assert resolver.loaded
    assert resolver.lookup(BAD_ID) is None
    assert resolver.list_all("other") == []
    assert not resolver.exact_name_synonym_match("revenue", "other").found
    assert not resolver.fuzzy_match("total_revenu", "other").found


@pytest.mark.parametrize("template", BAD_TEMPLATES)
async def test_refresh_removes_previously_admitted_version_of_rejected_metric(template: str) -> None:
    neptune = AsyncMock()
    resolver = MetricResolver(seed=[_good_seed(), _bad_seed("SELECT 2")], neptune_client=neptune)
    assert resolver.lookup(BAD_ID) is not None
    neptune.query.return_value = _neptune_rows(template)

    await resolver._refresh_from_neptune()

    assert resolver.loaded
    assert resolver.lookup(BAD_ID) is None
    assert not resolver.exact_name_synonym_match("revenue", "other").found
    assert resolver.exact_name_synonym_match("good", "demo").found
