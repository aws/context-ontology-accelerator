# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve's governed metric features: Tier 1 reads the fragment envelopes, builds its value index and loads spaCy."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from coa_serve import main
from coa_serve.tier1 import metric_resolver

pytestmark = pytest.mark.unit

_CATALOG_QUERIES = [
    ("", ""),
    ("https://ontology-workbench.local/{namespace}", ""),
    ("https://ontology-workbench.local/{namespace}", "sales"),
    ("https://x.example/{namespace}/graph", "sales"),
]


@pytest.mark.parametrize(("template", "namespace"), _CATALOG_QUERIES)
def test_the_catalog_query_also_reads_the_fragment_envelopes(template: str, namespace: str) -> None:
    sparql = metric_resolver._metric_list_sparql(template, namespace)
    assert "UNION" in sparql and "governedEnvelope" in sparql and "?sourceTable" in sparql


def test_the_spacy_model_loads_off_the_request_path() -> None:
    with patch.object(main.threading, "Thread") as thread:
        assert main._start_spacy_warm_up("cascade") is thread.return_value
    assert thread.call_args.kwargs["kwargs"] == {"entities": True}
    thread.return_value.start.assert_called_once_with()


# ── Tier 1 catalog hygiene ─────────────────────────────────────────────────────────────────────────────────────────

_OTHER_GRAPH_ROW = {
    "name": "imported_revenue",
    "description": "A metric an imported ontology holds",
    "expressionDialects": '[{"dialect":"TRINO","expression":"SELECT SUM(amount) AS value FROM orders"}]',
    "dataSourceId": "ds-1",
    "g": "https://ontology-workbench.local/sales/imported-ontology",
}


def _seeded_names(bindings: list[dict]) -> list[str]:
    resolver = metric_resolver.MetricResolver(neptune_client=MagicMock())
    resolver._graph_uri_prefix = "https://ontology-workbench.local/"
    return [item["name"] for item in resolver._bindings_to_seed(bindings)]


def test_only_the_governed_metrics_graph_is_listed() -> None:
    assert _seeded_names([_OTHER_GRAPH_ROW]) == []


@pytest.mark.parametrize(
    ("template", "dims"),
    [
        ("SELECT COUNT(*) FROM t -- {region}", []),
        ("SELECT COUNT(*) FROM t WHERE r = '{region}'", ValueError),
        ("SELECT COUNT(*) FROM t WHERE r = {region}", ["region"]),
    ],
    ids=["in-a-comment", "in-a-quoted-string", "live"],
)
def test_placeholders_are_read_lexically(template: str, dims: object) -> None:
    if dims is ValueError:
        with pytest.raises(ValueError):
            metric_resolver.declared_dimensions(template)
    else:
        assert metric_resolver.declared_dimensions(template) == dims


async def test_a_metric_that_declares_no_columns_takes_the_rows_keys() -> None:
    from coa_serve.models import InvokeRequest
    from coa_serve.tier1.metric_resolver import MetricMatch

    from .test_orchestrator import _make_orchestrator

    orch = _make_orchestrator(metric_found=True)
    match = orch._metric_resolver.match.return_value
    orch._metric_resolver.match.return_value = MetricMatch(
        found=True, metric_name=match.metric_name, sql_template=match.sql_template, columns=[],
        data_source_id=match.data_source_id,
    )  # fmt: skip
    response = await orch.resolve(InvokeRequest(query="what is revenue", namespace="demo"))
    assert response.result.tier == 1
    assert response.result.metadata["columns"] == ["total"]
