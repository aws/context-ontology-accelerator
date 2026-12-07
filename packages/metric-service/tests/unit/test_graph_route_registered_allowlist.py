# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The deployed graph route answers any namespace whose graph source declares its allowlist.

Until now the deployed route served one namespace (COA_GRAPH_NAMESPACE) from a bundled catalog and source policy.
A namespace whose registered RDF_SPARQL source carries allowedPredicates (and its named graph) is now answered with
a source policy built from that registration: the graph, the allowed predicates and the predicate policy are the
registration's, the segments the store's. Fail closed: no allowlist, no named graph, or an endpoint other than the
cluster this Lambda queries, and the call is refused graph_source_unusable with no execution.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_metric_graph.admission import load_catalog, load_sources
from coa_metric_graph.measure_catalog import load_measure_catalog

from .registered_graph_source import (
    AFFINITY,
    BUNDLED_SOURCES,
    GRAPH,
    HOST,
    REPO,
    SCHEMA,
    SOURCE_ID,
    _documents,
    _recording_entry_point,
    _row,
    _send,
)
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

T1A = json.loads((REPO / "tests" / "unit" / "fixtures" / "t1a-catalog-and-calls.json").read_text())


def _deployed_env(bundled_namespace: str = "OTHER") -> dict[str, str]:
    return {
        "AWS_LAMBDA_FUNCTION_NAME": "coa-dev-metric-api",
        "COA_GRAPH_CATALOG_DIR": str(AFFINITY / "prototype"),
        "COA_GRAPH_NAMESPACE": bundled_namespace,
        "COA_GRAPH_NEPTUNE_ENDPOINT": f"https://{HOST}:8182",
        "NEPTUNE_ENDPOINT": "https://coa-dev-platform.cluster-p1.us-west-2.neptune.amazonaws.com:8182",
    }


def _evaluate(tmp_path: Path, row: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Path]]]:
    status, answer = _send("/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents",
                           {"dataSourceId": SOURCE_ID, "documents": _documents(), "loss": []}, row)  # fmt: skip
    assert status == 200, answer
    request = {
        "entity": "household",
        "segments": [{"segment": "appAffinity", "params": {"app": "https://example.test/affinity/id/app/youtube"}}],
        "read": "members",
        "maxMembers": 40,
    }
    module, calls = _recording_entry_point(tmp_path)
    with patch.dict("sys.modules", {"coa_metric_graph.deployed": module}):
        status, answer = _send("/namespaces/{namespaceId}/evaluate-metrics", request, row, _deployed_env())
    return {"statusCode": status, **answer}, calls


def test_a_registered_source_with_an_allowlist_is_answered_from_its_registration(tmp_path: Path) -> None:
    answer, calls = _evaluate(tmp_path, _row())
    assert (answer["statusCode"], answer["status"], len(calls)) == (200, "ok", 1), answer
    (call,) = calls
    sources = load_sources(call["sources"])  # the prototype's own admission
    (source,) = sources.values()
    assert source.id == SOURCE_ID and source.graph == GRAPH
    assert source.predicates == tuple(BUNDLED_SOURCES["allowed_predicates"])
    assert {p.predicate for p in source.predicate_policy} == set(BUNDLED_SOURCES["predicate_policy"])
    catalog = load_catalog(call["metrics"])
    assert (catalog.source_id, catalog.graph) == (SOURCE_ID, GRAPH)
    assert [m.name for m in catalog.metrics] == ["appAffinity"]
    measures = load_measure_catalog(call["measures"])
    assert measures.member_class == SCHEMA + "Household"
    assert [d.predicate for d in measures.dimensions] == [SCHEMA + "dma"]


@pytest.mark.parametrize(
    "row",
    [
        _row(allowedPredicates=None, predicatePolicy=None),  # no allowlist: never answered
        _row(dataNamedGraph=None),  # the default graph is never read
        _row(dataEndpoint="other.cluster-abc.us-west-2.neptune.amazonaws.com"),  # not the cluster this Lambda queries
    ],
    ids=["no-allowlist", "no-named-graph", "other-cluster"],
)
def test_a_source_the_route_cannot_confine_is_refused_with_no_execution(tmp_path: Path, row: dict[str, Any]) -> None:
    answer, calls = _evaluate(tmp_path, row)
    assert (answer["status"], answer["code"], answer["answerExecutions"], calls) == (
        "refused",
        "graph_source_unusable",
        0,
        [],
    )


def test_the_registered_path_hands_the_engine_the_filterable_target_of_a_graph_aggregate_metric(tmp_path: Path) -> None:
    """The target is the call's filter, so the engine gets the fact field as filterable, and allowedFilters."""
    documents = json.loads(json.dumps(T1A["documents"]).replace('"affinity_graph"', json.dumps(SOURCE_ID)))
    for docs in (_documents(), documents):
        status, answer = _send("/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents",
                               {"dataSourceId": SOURCE_ID, "documents": docs, "loss": []}, _row())  # fmt: skip
        assert status == 200, answer
    module, calls = _recording_entry_point(tmp_path)
    with patch.dict("sys.modules", {"coa_metric_graph.deployed": module}):
        status, answer = _send(
            "/namespaces/{namespaceId}/evaluate-metrics", T1A["questions"][0]["call"], _row(), _deployed_env()
        )
    assert status == 200, answer
    written = json.loads(calls[0]["measures"].read_text())
    assert written["filterable"]["app_affinity_records.target"] == {
        "predicate": SCHEMA + "target",
        "subject": "fact",
        "datatype": "iri",
    }
    assert written["measures"]["app_affinity_score_avg"]["allowedFilters"] == ["app_affinity_records.target"]


@pytest.mark.parametrize(
    ("setting", "caller", "lower", "upper", "direct"),
    [
        ("60", None, 30, 60, False),
        ("60", 5000, 1, 5, False),
        ("29", None, 10, 29, False),
        ("29", None, 30, 60, True),
        ("29", 5000, 1, 5, True),
    ],
)
def test_registered_source_passes_remaining_route_deadline_to_executor(
    monkeypatch, setting, caller, lower, upper, direct
):
    from unittest.mock import Mock

    from coa_metrics.api import graph_source

    from . import registered_graph_source as registered

    monkeypatch.setenv("AWS_REGION", "us-west-2")
    monkeypatch.setenv("QUERY_INTEGRATION_TIMEOUT_S", setting)
    row = _row()
    status, reply = _send(
        "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents",
        {"dataSourceId": SOURCE_ID, "documents": _documents(), "loss": []},
        row,
    )
    assert status == 200, reply
    engine = Mock()
    engine.row_cap = 1000
    engine.select.return_value = b'{"head":{"vars":["member"]},"results":{"bindings":[]}}'
    monkeypatch.setattr(graph_source, "_executor", lambda _files: engine)
    call = {
        "entity": "household",
        "segments": [{"segment": "appAffinity", "params": {"app": "https://example.test/affinity/id/app/youtube"}}],
        "read": "members",
        "maxMembers": 40,
    }
    if direct:
        dispatch = registered.dispatch

        def direct_dispatch(event, context):
            event["requestContext"]["stage"] = "mcp"
            return dispatch(event, context)

        monkeypatch.setattr(registered, "dispatch", direct_dispatch)
        monkeypatch.setenv("METRIC_MCP_BUDGET_S", "60")
    if caller:
        call["timeoutMs"] = caller
    status, answer = _send("/namespaces/{namespaceId}/evaluate-metrics", call, row, _deployed_env())
    assert status == 200, answer
    engine.select.assert_called_once()
    assert lower < engine.select.call_args.args[1] <= upper
