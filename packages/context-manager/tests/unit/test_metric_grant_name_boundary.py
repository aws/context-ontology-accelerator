# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The trusted request boundary resolves current metric names before legacy Serve authorization."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from coa_common.constants import governed_envelope_graph
from coa_common.governed_model.ids import derived_ulid
from coa_serve import main
from coa_serve.role_resolver import ResolvedProfile, metric_allowed

pytestmark = pytest.mark.unit
NS = "NS"
ID = "01K00000000000000000000000"


def _row(kind: str = "metric") -> dict:
    return {
        "g": governed_envelope_graph(NS),
        "key": ID,
        "kind": kind,
        "envelope": json.dumps({"formatVersion": 1, "revision": 1, "kind": kind, "document": {"name": "revenue"}}),
    }


async def _gate(allowed: list[str], graph: AsyncMock, monkeypatch: pytest.MonkeyPatch):
    resolved = ResolvedProfile(user_id="owner", allowed_metrics=allowed)
    monkeypatch.setattr(main, "resolve_profile", Mock(return_value=resolved))
    monkeypatch.setattr(
        main, "_orchestrator", SimpleNamespace(authorize_namespace=Mock(return_value=SimpleNamespace(denied=False)))
    )
    monkeypatch.setattr(main, "_metric_grant_graph", graph, raising=False)
    return await main._authorize_namespace_access(NS, "owner", "", [], {}, "request")


@pytest.mark.asyncio
async def test_current_governed_id_authorizes_legacy_metric_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = AsyncMock()
    graph.query.return_value = [_row()]
    resolved, error = await _gate([ID], graph, monkeypatch)
    assert error is None
    profile: dict = {}
    resolved.inject_into(profile)
    assert metric_allowed(profile, f"{NS}:revenue", "revenue")
    assert not metric_allowed(profile, f"{NS}:cost", "cost")
    graph.query.assert_awaited()
    assert governed_envelope_graph(NS) in graph.query.call_args.args[0]


@pytest.mark.asyncio
async def test_current_legacy_projection_id_authorizes_legacy_metric_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRAPH_URI_TEMPLATE", "https://graph.example/{namespace}")
    graph = AsyncMock()
    graph.query.side_effect = [
        [],
        [{"g": "https://graph.example/NS/urn%3Acoa%3Avocab%23GovernedMetrics", "name": "revenue"}],
    ]
    resolved, error = await _gate([derived_ulid("coa:metric-store-metric", NS, "revenue")], graph, monkeypatch)
    assert error is None
    profile: dict = {}
    resolved.inject_into(profile)
    assert metric_allowed(profile, f"{NS}:revenue", "revenue")


@pytest.mark.asyncio
async def test_segment_id_does_not_authorize_an_unrelated_metric_name(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = AsyncMock()
    graph.query.return_value = [_row("segment")]
    resolved, error = await _gate([ID], graph, monkeypatch)
    assert error is None
    profile: dict = {}
    resolved.inject_into(profile)
    assert not metric_allowed(profile, f"{NS}:revenue", "revenue")


@pytest.mark.asyncio
async def test_name_resolution_read_failure_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = AsyncMock()
    graph.query.side_effect = RuntimeError("private lookup failure")
    resolved, error = await _gate([ID], graph, monkeypatch)
    assert resolved is None and error["statusCode"] == 503
    assert "private lookup" not in json.dumps(error)


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [[], ["revenue"]])
async def test_empty_grants_skip_lookup_and_names_do_not_accept_forged_aliases(
    allowed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = AsyncMock()
    graph.query.return_value = []
    resolved, error = await _gate(allowed, graph, monkeypatch)
    assert error is None
    profile = {"_coa_metric_names": ["cost"]}
    resolved.inject_into(profile)
    assert not metric_allowed(profile, f"{NS}:cost", "cost")
    assert "_coa_metric_names" not in profile
    if not allowed:
        graph.query.assert_not_awaited()
    else:
        graph.query.assert_awaited_once()
