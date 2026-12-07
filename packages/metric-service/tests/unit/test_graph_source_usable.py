# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""In the metric Lambda a graph metric answers in any namespace whose source is usable.

The demo seam (``COA_GRAPH_NAMESPACE`` with the bundled ``COA_GRAPH_CATALOG_DIR``) no longer decides: every graph
call goes through the entity's registered source. Before anything compiles, one usability gate checks that source:
registered here, RDF_SPARQL, APPROVED and explicitly queryable, a named graph, allowed predicates, and
this deployment's graph cluster. Each failure is ``graph_source_unusable`` with a plain-English ``message`` that names
the source and the fix, with no execution. The local demo (``COA_LOCAL_DEMO``, outside a Lambda) is unchanged.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.refusal_registry import public_code
from coa_control_plane_server.models.evaluate_metrics_response_content import (  # type: ignore[import-untyped]
    EvaluateMetricsResponseContent,
)
from coa_metric_graph.neptune_executor import NeptuneConfigError
from coa_metrics.api import evaluate_metrics, graph_source

from .interchange_fixtures import dispatch
from .registered_graph_source import (
    BUNDLED_SOURCES,
    CLUSTER_DOMAIN,
    GRAPH,
    HOST,
    SOURCE_ID,
    _documents,
    _recording_entry_point,
    _row,
    _send,
)
from .test_evaluate_metrics_handler import _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

ENDPOINT = f"https://{HOST}:8182"
REQUEST = {
    "entity": "household",
    "segments": [{"segment": "appAffinity", "params": {"app": "https://example.test/affinity/id/app/youtube"}}],
    "read": "members",
    "maxMembers": 40,
}
PLATFORM = "coa-dev-neptune.cluster-platform.us-west-2.neptune.amazonaws.com"  # COA's own catalog cluster
LAMBDA = {
    "AWS_LAMBDA_FUNCTION_NAME": "coa-dev-metric-api",
    "COA_GRAPH_NEPTUNE_ENDPOINT": ENDPOINT,
    "NEPTUNE_ENDPOINT": f"https://{PLATFORM}:8182",  # always set by metric-service-stack.ts
}


def _evaluate(
    tmp_path: Path,
    row: dict[str, Any] | None,
    env: dict[str, str],
    entry: tuple[ModuleType, list[Any]] | None = None,
    request: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[Any]]:
    """Import the demo documents with a usable registration, then evaluate with ``row`` registered (None: none)."""
    status, answer = _send("/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents",
                           {"dataSourceId": SOURCE_ID, "documents": _documents(), "loss": []}, _row())  # fmt: skip
    assert status == 200, answer
    module, calls = entry or _recording_entry_point(tmp_path)
    event = {
        "httpMethod": "POST",
        "resource": "/namespaces/{namespaceId}/evaluate-metrics",
        "pathParameters": {"namespaceId": "N1"},
        "body": json.dumps(request or REQUEST),
        "requestContext": {"authorizer": {"principalId": "console-user"}},
    }
    registry = _Sources({} if row is None else {SOURCE_ID: row})
    with (
        patch.dict("sys.modules", {"coa_metric_graph.deployed": module}),
        patch.object(evaluate_metrics, "_sources_registry", return_value=registry),
        patch.dict("os.environ", env),
    ):
        response = dispatch(event, None)
    return {"statusCode": response["statusCode"], **json.loads(response["body"])}, calls


def _answered_from_the_registration(answer: dict[str, Any], calls: list[dict[str, Path]]) -> None:
    assert (answer["statusCode"], answer["status"], len(calls)) == (200, "ok", 1), answer
    # the source policy handed to the engine, read as the file registered_files writes (no prototype: A-N1)
    (source_id, source), *rest = json.loads(calls[0]["sources"].read_text())["sources"].items()
    assert (rest, source_id, source["graph"], source["allowed_predicates"]) == (
        [],
        SOURCE_ID,
        GRAPH,
        BUNDLED_SOURCES["allowed_predicates"],
    )


def test_a_namespace_with_a_usable_source_answers_with_no_seam_variables(tmp_path: Path) -> None:
    answer, calls = _evaluate(tmp_path, _row(), LAMBDA)
    _answered_from_the_registration(answer, calls)


@pytest.mark.parametrize("seam_namespace", ["N1", "OTHER"], ids=["seam-names-this-namespace", "seam-names-another"])
def test_the_seam_variables_no_longer_decide(tmp_path: Path, seam_namespace: str) -> None:
    """Even the namespace the seam names answers from its registration, never from the bundled folder."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    for name in ("segments.yaml", "sources.json", "measures.json"):
        (bundle / name).write_text("{}")  # a bundle that would fail if it were read
    env = {**LAMBDA, "COA_GRAPH_CATALOG_DIR": str(bundle), "COA_GRAPH_NAMESPACE": seam_namespace}
    answer, calls = _evaluate(tmp_path, _row(), env)
    _answered_from_the_registration(answer, calls)


def _refusal(tmp_path: Path, row: dict[str, Any] | None, env: dict[str, str] = LAMBDA) -> tuple[str, str]:
    answer, calls = _evaluate(tmp_path, row, env)
    assert (answer["statusCode"], answer["status"], answer["answerExecutions"], calls) == (200, "refused", 0, [])
    EvaluateMetricsResponseContent.model_validate({k: v for k, v in answer.items() if k != "statusCode"})
    return answer["code"], answer["message"]


UNUSABLE = [
    pytest.param({**_row(), "status": "PENDING"}, "'affinity-graph' is PENDING, not APPROVED", id="not-approved"),
    pytest.param({**_row(), "status": "FAILED"}, "'affinity-graph' is FAILED, not APPROVED", id="failed"),
    pytest.param({**_row(), "queryable": False}, "'affinity-graph' is not queryable", id="not-queryable"),
    pytest.param(
        {k: v for k, v in _row().items() if k != "queryable"},
        "'affinity-graph' is not queryable",
        id="queryable-missing",
    ),
    *[
        pytest.param({**_row(), "queryable": value}, "'affinity-graph' is not queryable", id=f"queryable-{label}")
        for label, value in (("null", None), ("string", "true"), ("integer", 1))
    ],
    pytest.param(
        _row(allowedPredicates=None, predicatePolicy=None),
        "'affinity-graph' declares no allowed predicates",
        id="no-allowlist",
    ),
    pytest.param(_row(dataNamedGraph=None), "'affinity-graph' declares no named graph", id="no-named-graph"),
    pytest.param(
        _row(dataEndpoint="other.cluster-abc.us-west-2.neptune.amazonaws.com"),
        "'affinity-graph' is not on this deployment's graph cluster",
        id="other-cluster",
    ),
    pytest.param(
        {**_row(), "configuration": "{not json"},
        "'affinity-graph' has an invalid SPARQL configuration",
        id="unreadable-configuration",
    ),
    pytest.param(
        {**_row(), "sourceSubType": "GLUE_DATABASE"},
        "'affinity-graph' is a GLUE_DATABASE source, not an RDF_SPARQL graph source",
        id="not-a-graph-source",
    ),
]


@pytest.mark.parametrize("row, says", UNUSABLE)
def test_an_unusable_source_is_refused_by_its_reason_before_any_execution(
    tmp_path: Path, row: dict[str, Any], says: str
) -> None:
    code, message = _refusal(tmp_path, row)
    assert code == "graph_source_unusable"
    assert f"graph source {says}" in message, message
    assert "seam" not in message and "unsupported_kind" not in message


@pytest.mark.parametrize(
    "row, message",
    [
        pytest.param(
            _row(allowedPredicates=None, predicatePolicy=None),
            "graph source 'affinity-graph' declares no allowed predicates; add them on the source to evaluate its"
            " metrics",
            id="no-allowlist",
        ),
        pytest.param(
            {**_row(), "status": "PENDING"},
            "graph source 'affinity-graph' is PENDING, not APPROVED; verify the source to evaluate its metrics",
            id="not-approved",
        ),
    ],
)
def test_each_reason_names_the_fix(tmp_path: Path, row: dict[str, Any], message: str) -> None:
    assert _refusal(tmp_path, row)[1] == message


def test_a_source_that_is_not_registered_here_is_refused_by_name(tmp_path: Path) -> None:
    code, message = _refusal(tmp_path, None)
    assert code == "graph_source_unusable"
    assert message == (
        f"graph source {SOURCE_ID!r} is not registered in namespace 'N1'; register it to evaluate its metrics"
    )


def test_a_deployment_with_no_graph_cluster_says_so(tmp_path: Path) -> None:
    code, message = _refusal(tmp_path, _row(), {"AWS_LAMBDA_FUNCTION_NAME": "coa-dev-metric-api"})
    assert code == "graph_source_unusable"
    assert message == (
        "this deployment has no graph cluster configured, so graph source 'affinity-graph' cannot be evaluated"
    )


def test_graph_source_unusable_is_a_public_code() -> None:
    assert public_code("graph_source_unusable") == "graph_source_unusable"


def _keyword_entry_point(answer: dict[str, Any] | Exception) -> tuple[ModuleType, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    module = ModuleType("coa_metric_graph.deployed")

    def evaluate_graph(*paths: Path, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        if isinstance(answer, Exception):
            raise answer
        return answer

    module.evaluate_graph = evaluate_graph  # type: ignore[attr-defined]
    return module, calls


def test_the_entry_point_gets_the_prototype_request_and_less_than_the_rest_budget(tmp_path: Path) -> None:
    """Moved from test_graph_deployed_route.py: the registered route hands over the same request."""
    entry = _keyword_entry_point({"status": "ok", "members": [], "query": "SELECT ?member {}"})
    answer, calls = _evaluate(tmp_path, _row(), LAMBDA, entry)
    assert answer["status"] == "ok" and len(calls) == 1, answer
    assert calls[0]["request"] == graph_source.graph_request(REQUEST)  # REQUEST names no metric, so no name rewrite
    assert 0 < calls[0]["budget_seconds"] < 29.0


def test_a_missing_neptune_configuration_is_service_unavailable(tmp_path: Path) -> None:
    """Moved from test_graph_deployed_route.py."""
    entry = _keyword_entry_point(NeptuneConfigError("COA_GRAPH_NEPTUNE_ENDPOINT"))
    answer, calls = _evaluate(tmp_path, _row(), LAMBDA, entry)
    assert answer["statusCode"] == 503 and len(calls) == 1


# A graph source never reads COA's own store/ontology cluster or graph space.
STORE_GRAPH = "https://ontology-workbench.local/OTHER-NAMESPACE/some-ontology"


def _platform_env(graph_endpoint: str = HOST, platform: str = PLATFORM) -> dict[str, str]:
    return {**LAMBDA, "COA_GRAPH_NEPTUNE_ENDPOINT": f"https://{graph_endpoint}:8182",
            "NEPTUNE_ENDPOINT": f"https://{platform}:8182"}  # fmt: skip


def test_the_reviewer_s_case_another_namespace_s_store_graph_on_the_platform_cluster_is_refused(
    tmp_path: Path,
) -> None:
    """No demo graph serving: the graph endpoint IS the platform cluster, and the source names another store graph."""
    row = _row(dataEndpoint=PLATFORM, dataNamedGraph=STORE_GRAPH)
    code, message = _refusal(tmp_path, row, _platform_env(graph_endpoint=PLATFORM))
    assert code == "graph_source_unusable"
    assert message == (
        "graph source 'affinity-graph' is on COA's own catalog cluster, which graph sources may not read; register"
        " it on a graph data cluster"
    )


def test_a_source_on_the_platform_cluster_is_refused_whatever_the_graph_endpoint(tmp_path: Path) -> None:
    code, message = _refusal(tmp_path, _row(dataEndpoint=PLATFORM), _platform_env(graph_endpoint=HOST))
    assert code == "graph_source_unusable"
    assert "is on COA's own catalog cluster" in message


@pytest.mark.parametrize(
    "graph, env",
    [
        pytest.param(STORE_GRAPH, {}, id="store-graph"),
        pytest.param("https://ontology-workbench.local/", {}, id="the-base-itself"),
        pytest.param("https://Ontology-Workbench.LOCAL/OTHER/x", {}, id="host-case-spelling"),
        pytest.param("http://ontology-workbench.local:443/OTHER/x", {}, id="scheme-and-port"),
    ],
)
def test_a_named_graph_inside_coa_s_graph_space_is_refused(tmp_path: Path, graph: str, env: dict[str, str]) -> None:
    code, message = _refusal(tmp_path, _row(dataNamedGraph=graph), {**_platform_env(), **env})
    assert code == "graph_source_unusable"
    assert message == (
        "graph source 'affinity-graph' names a graph inside COA's own catalog graphs; point it at its own data graph"
    )


def test_a_usable_source_still_answers_with_the_platform_known(tmp_path: Path) -> None:
    answer, calls = _evaluate(tmp_path, _row(), _platform_env())
    _answered_from_the_registration(answer, calls)


# A record with no predicatePolicy says why a split or measure cannot run, not fan_out_refused.
NO_POLICY = "graph source 'affinity-graph' does not declare how its properties relate (no predicatePolicy), so"


def test_a_split_on_a_source_with_no_predicate_policy_is_refused_in_plain_words(tmp_path: Path) -> None:
    request = {  # the by-DMA call, as serve sends it
        "entity": "household",
        "segments": REQUEST["segments"],
        "metrics": ["member_count"],
        "groupBy": [{"field": "households.dma"}],
    }
    answer, calls = _evaluate(tmp_path, _row(predicatePolicy=None), LAMBDA, request=request)
    assert (answer["status"], answer["code"], answer["answerExecutions"], calls) == (
        "refused",
        "graph_source_unusable",
        0,
        [],
    )
    assert answer["message"] == (
        f"{NO_POLICY} splits, filters and measures cannot run on it; declare them on the source, or ask for its"
        " members or a count"
    )


def test_members_on_a_source_with_no_predicate_policy_still_answer(tmp_path: Path) -> None:
    answer, calls = _evaluate(tmp_path, _row(predicatePolicy=None), LAMBDA)
    assert (answer["statusCode"], answer["status"], len(calls)) == (200, "ok", 1), answer


def test_a_member_count_on_a_source_with_no_predicate_policy_is_not_refused_by_the_gate(tmp_path: Path) -> None:
    request = {"entity": "household", "segments": REQUEST["segments"], "metrics": ["member_count"]}
    answer, _ = _evaluate(tmp_path, _row(predicatePolicy=None), LAMBDA, request=request)
    assert answer.get("code") != "graph_source_unusable", answer


def test_a_named_graph_under_a_configured_store_base_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """NDB_GRAPH_URI_BASE also moves the store's own graph, so this is checked on the gate itself, not the route."""
    for key, value in {**_platform_env(), "NDB_GRAPH_URI_BASE": "https://graphs.coa.example/catalog"}.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(graph_source.GraphSourceUnusable) as refused:
        graph_source.usable_config(
            _row(dataNamedGraph="https://graphs.coa.example/catalog/OTHER/x"), SOURCE_ID, "N1", {}
        )
    assert "names a graph inside COA's own catalog graphs" in str(refused.value)


# the platform check fails closed and compares by cluster, not by exact host.
HASH = CLUSTER_DOMAIN


def test_an_unset_platform_endpoint_fails_closed(tmp_path: Path) -> None:
    env = {k: v for k, v in LAMBDA.items() if k != "NEPTUNE_ENDPOINT"}
    os.environ.pop("NEPTUNE_ENDPOINT", None)
    code, message = _refusal(tmp_path, _row(), env)
    assert code == "graph_source_unusable"
    assert message == (
        "this deployment does not name COA's own catalog cluster, so graph source 'affinity-graph' cannot be checked"
        " against it and is not evaluated"
    )


@pytest.mark.parametrize("prefix", ["cluster-ro-", "cluster-custom-", "cluster-"], ids=["reader", "custom", "writer"])
def test_any_endpoint_of_the_platform_cluster_is_refused_as_the_platform(tmp_path: Path, prefix: str) -> None:
    """The nit: the platform's reader (or a custom) endpoint is the same cluster, so the same refusal."""
    env = _platform_env(graph_endpoint=f"coa-dev-demo-graph.cluster-{HASH}", platform=f"coa-dev-neptune.cluster-{HASH}")
    code, message = _refusal(tmp_path, _row(dataEndpoint=f"coa-dev-neptune.{prefix}{HASH}"), env)
    assert code == "graph_source_unusable"
    assert "is on COA's own catalog cluster" in message, message


def test_another_cluster_of_the_same_account_and_region_is_not_the_platform(tmp_path: Path) -> None:
    """The demo graph cluster shares the platform's account-and-region suffix; only its name tells them apart."""
    demo = f"coa-dev-demo-graph.cluster-{HASH}"
    env = _platform_env(graph_endpoint=demo, platform=f"coa-dev-neptune.cluster-{HASH}")
    answer, calls = _evaluate(tmp_path, _row(dataEndpoint=demo), env)
    assert (answer["statusCode"], answer["status"], len(calls)) == (200, "ok", 1), answer


# a real custom endpoint, and a host-less platform endpoint.
@pytest.mark.parametrize("graph_endpoint", ["same-as-source", "demo-writer"])
def test_a_real_shaped_custom_endpoint_in_the_platform_s_account_is_refused(
    tmp_path: Path, graph_endpoint: str
) -> None:
    """AWS custom endpoints are <endpointName>.cluster-custom-<hash>…, with no cluster name to compare (fail closed)."""
    custom = f"analytics-ro.cluster-custom-{HASH}"
    endpoint = custom if graph_endpoint == "same-as-source" else f"coa-dev-demo-graph.cluster-{HASH}"
    env = _platform_env(graph_endpoint=endpoint, platform=f"coa-dev-neptune.cluster-{HASH}")
    code, message = _refusal(tmp_path, _row(dataEndpoint=custom), env)
    assert code == "graph_source_unusable"
    assert "is on COA's own catalog cluster" in message, message


@pytest.mark.parametrize("platform", [" ", "https://", "https:// "], ids=["blank", "scheme-only", "scheme-blank"])
def test_a_platform_endpoint_with_no_host_counts_as_unset(tmp_path: Path, platform: str) -> None:
    env = {**LAMBDA, "NEPTUNE_ENDPOINT": platform}
    code, message = _refusal(tmp_path, _row(), env)
    assert code == "graph_source_unusable"
    assert message.startswith("this deployment does not name COA's own catalog cluster"), message
