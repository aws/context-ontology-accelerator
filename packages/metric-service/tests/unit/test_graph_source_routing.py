# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Registered graph sources route to their own IAM-granted, Neptune-resolved cluster."""

from __future__ import annotations

import importlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock, patch

import boto3
import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.retries.standard import ExponentialBackoff
from coa_metric_graph.neptune_executor import NeptuneExecutor
from coa_metrics.api import graph_source_config

from .registered_graph_source import CLUSTER_DOMAIN, HOST, NS, SOURCE_ID, _documents, _row, _send
from .test_governed_store import neptune  # noqa: F401
from .test_graph_source_usable import LAMBDA, REQUEST, _evaluate

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

OTHER = f"second.cluster-{CLUSTER_DOMAIN}"
ENV = {
    **LAMBDA,
    "AWS_REGION": "us-west-2",
    "NEPTUNE_ENDPOINT": f"https://catalog.cluster-{CLUSTER_DOMAIN}:8182",
    "COA_GRAPH_NEPTUNE_CLUSTERS": "cluster-FIRST,cluster-SECOND",
}
CLUSTERS = {
    "coa-dev-neptune": {
        "Engine": "neptune",
        "DBClusterIdentifier": "coa-dev-neptune",
        "DbClusterResourceId": "cluster-FIRST",
        "Endpoint": HOST,
        "ReaderEndpoint": HOST.replace(".cluster-", ".cluster-ro-"),
        "IAMDatabaseAuthenticationEnabled": True,
        "Port": 8182,
    },
    "second": {
        "Engine": "neptune",
        "DBClusterIdentifier": "second",
        "DbClusterResourceId": "cluster-SECOND",
        "Endpoint": OTHER,
        "IAMDatabaseAuthenticationEnabled": True,
        "Port": 8182,
    },
}


@pytest.fixture
def clusters() -> Iterator[Mock]:
    """Only the Neptune control-plane boundary is replaced; query compilation/firewall still run."""
    client = Mock()
    client.describe_db_clusters.side_effect = lambda **kw: {"DBClusters": [CLUSTERS[kw["DBClusterIdentifier"]]]}
    client.get_paginator.return_value.paginate.return_value = [{"DBClusterEndpoints": []}]
    original = boto3.client
    graph_source_config._cluster_endpoints.cache_clear()

    def aws_client(service: str, **kw: Any) -> Any:
        return client if service == "neptune" else original(service, **kw)

    with patch("boto3.client", side_effect=aws_client):
        yield client
    graph_source_config._cluster_endpoints.cache_clear()


def _source(host: str, cluster: str) -> dict[str, Any]:
    return {
        **_row(dataEndpoint=host),
        "graphClusterClaim": f"GRAPHCLUSTER#us-west-2#{cluster}",
    }


@pytest.mark.parametrize("host, cluster", [(HOST, "coa-dev-neptune"), (OTHER, "second")])
def test_each_of_two_allowed_clusters_evaluates_on_its_own_endpoint(
    tmp_path: Path,
    clusters: Mock,
    host: str,
    cluster: str,
) -> None:
    routed: list[str] = []
    entry = importlib.import_module("coa_metric_graph.deployed")

    def select(executor: NeptuneExecutor, *_: Any) -> bytes:
        routed.append(executor.endpoint)
        return json.dumps({"head": {"vars": ["member", "invalid"]}, "results": {"bindings": []}}).encode()

    original_endpoint = os.environ.get("COA_GRAPH_NEPTUNE_ENDPOINT")
    with patch.object(NeptuneExecutor, "select", select):
        answer, _ = _evaluate(tmp_path, _source(host, cluster), ENV, (entry, []))
        assert (answer["status"], answer["answerExecutions"]) == ("ok", 1), answer
    assert routed == [f"https://{host}:8182"]
    assert os.environ.get("COA_GRAPH_NEPTUNE_ENDPOINT") == original_endpoint


@pytest.mark.parametrize(
    "row, environment",
    [
        pytest.param(
            _source(OTHER, "second"), {**ENV, "COA_GRAPH_NEPTUNE_CLUSTERS": "cluster-FIRST"}, id="unlisted-resource-id"
        ),
        pytest.param(_source(OTHER, "coa-dev-neptune"), ENV, id="listed-id-with-spoofed-host"),
        pytest.param(
            _source(HOST, "coa-dev-neptune"), {**ENV, "COA_GRAPH_NEPTUNE_CLUSTERS": ""}, id="explicitly-empty-allowlist"
        ),
        pytest.param(_source(HOST, "coa-dev-neptune"), {**ENV, "AWS_REGION": "us-east-1"}, id="different-region"),
    ],
)
def test_unlisted_or_spoofed_cluster_is_refused_before_a_query(
    tmp_path: Path, clusters: Mock, row: dict[str, Any], environment: dict[str, str]
) -> None:
    entry = importlib.import_module("coa_metric_graph.deployed")
    with patch.object(
        NeptuneExecutor,
        "select",
        return_value=b'{"head":{"vars":["member","invalid"]},"results":{"bindings":[]}}',
    ) as select:
        answer, _ = _evaluate(tmp_path, row, environment, (entry, []))
    assert (answer["status"], answer.get("code"), answer["answerExecutions"]) == (
        "refused",
        "graph_source_unusable",
        0,
    ), answer
    assert answer["message"]
    select.assert_not_called()


def test_a_claim_for_another_namespace_still_refuses(tmp_path: Path, clusters: Mock) -> None:
    from .test_evaluate_metrics_handler import _Sources

    entry = importlib.import_module("coa_metric_graph.deployed")
    with (
        patch.object(_Sources, "get_graph_cluster_claim", return_value={"namespaceId": f"{NS}-other"}),
        patch.object(NeptuneExecutor, "select") as select,
    ):
        answer, _ = _evaluate(tmp_path, _source(HOST, "coa-dev-neptune"), ENV, (entry, []))
    assert (answer["code"], answer["answerExecutions"]) == ("graph_source_unusable", 0), answer
    select.assert_not_called()


@pytest.mark.parametrize("host, cluster", [(HOST, "coa-dev-neptune"), (OTHER, "second")])
def test_compilation_uses_the_same_source_endpoint_without_a_query(clusters: Mock, host: str, cluster: str) -> None:
    row = _source(host, cluster)
    code, imported = _send(
        "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents",
        {"dataSourceId": SOURCE_ID, "documents": _documents(), "loss": []},
        row,
    )
    assert code == 200, imported
    entry = importlib.import_module("coa_metric_graph.deployed")
    with (
        patch.object(entry, "compile_graph", wraps=entry.compile_graph) as compiled,
        patch.object(NeptuneExecutor, "select") as select,
    ):
        code, answer = _send("/namespaces/{namespaceId}/evaluate-metrics/compile", REQUEST, row, ENV)
    assert code == 200 and answer["status"] == "ok" and answer["language"] == "SPARQL", answer
    assert compiled.call_args.kwargs["executor"].endpoint == f"https://{host}:8182"
    select.assert_not_called()


@pytest.mark.parametrize("kind", ["reader", "custom"])
def test_verified_reader_and_custom_endpoints_route_to_the_same_allowed_cluster(
    tmp_path: Path,
    clusters: Mock,
    kind: str,
) -> None:
    host = (
        HOST.replace(".cluster-", ".cluster-ro-") if kind == "reader" else f"analytics.cluster-custom-{CLUSTER_DOMAIN}"
    )
    clusters.get_paginator.return_value.paginate.return_value = [
        {"DBClusterEndpoints": [{"DBClusterIdentifier": "coa-dev-neptune", "Endpoint": host}]}
    ]
    entry = importlib.import_module("coa_metric_graph.deployed")
    routed: list[str] = []

    def select(executor: NeptuneExecutor, *_: Any) -> bytes:
        routed.append(executor.endpoint)
        return b'{"head":{"vars":["member","invalid"]},"results":{"bindings":[]}}'

    with patch.object(NeptuneExecutor, "select", select):
        answer, _ = _evaluate(
            tmp_path, _source(host, "coa-dev-neptune"), {**ENV, "COA_GRAPH_NEPTUNE_ENDPOINT": ""}, (entry, [])
        )
    assert (answer["status"], answer["answerExecutions"]) == ("ok", 1), answer
    assert routed == [f"https://{host}:8182"]


@pytest.mark.parametrize(
    "failure",
    [
        ClientError({"Error": {"Code": "AccessDenied"}}, "DescribeDBClusters"),
        ClientError({"Error": {"Code": "DBClusterNotFoundFault"}}, "DescribeDBClusters"),
        EndpointConnectionError(endpoint_url="https://neptune.us-west-2.amazonaws.com"),
    ],
)
def test_lookup_failure_never_falls_back_to_the_legacy_endpoint(
    tmp_path: Path,
    clusters: Mock,
    failure: Exception,
) -> None:
    clusters.describe_db_clusters.side_effect = failure
    entry = importlib.import_module("coa_metric_graph.deployed")
    with patch.object(NeptuneExecutor, "select") as select:
        answer, _ = _evaluate(tmp_path, _source(HOST, "coa-dev-neptune"), ENV, (entry, []))
    assert (answer["code"], answer["answerExecutions"]) == ("graph_source_unusable", 0), answer
    select.assert_not_called()


def test_resolution_cache_expires_and_current_allowlist_is_always_checked(clusters: Mock) -> None:
    row = _source(HOST, "coa-dev-neptune")
    with patch.dict(os.environ, ENV), patch.object(graph_source_config.time, "monotonic") as now:
        config = graph_source_config.usable_config(row, row["sourceId"], NS, {})
        now.return_value = 61
        graph_source_config.require_endpoint(config, row)
        now.return_value = 90
        graph_source_config.require_endpoint(config, row)
        assert clusters.describe_db_clusters.call_count == 1
        with (
            patch.dict(os.environ, {"COA_GRAPH_NEPTUNE_CLUSTERS": "cluster-SECOND"}),
            pytest.raises(graph_source_config.GraphSourceUnusable, match="allowed"),
        ):
            graph_source_config.require_endpoint(config, row)
        now.return_value = 121
        graph_source_config.require_endpoint(config, row)
        assert clusters.describe_db_clusters.call_count == 2


_CLUSTER_XML = (
    "<DescribeDBClustersResponse><DescribeDBClustersResult><DBClusters><DBCluster>"
    "<Engine>neptune</Engine><DBClusterIdentifier>coa-dev-neptune</DBClusterIdentifier>"
    f"<DbClusterResourceId>cluster-FIRST</DbClusterResourceId><Endpoint>{HOST}</Endpoint>"
    "<IAMDatabaseAuthenticationEnabled>true</IAMDatabaseAuthenticationEnabled><Port>8182</Port>"
    "</DBCluster></DBClusters></DescribeDBClustersResult></DescribeDBClustersResponse>"
)
_ENDPOINTS_XML = (
    "<DescribeDBClusterEndpointsResponse><DescribeDBClusterEndpointsResult><DBClusterEndpoints/>"
    "</DescribeDBClusterEndpointsResult></DescribeDBClusterEndpointsResponse>"
)
_DENIED_ARN = "arn:aws:sts::123456789012:assumed-role/metric-service/session"


def _error(status: int, code: str, message: str = "") -> tuple[int, str]:
    error = f"<Type>Sender</Type><Code>{code}</Code><Message>{message}</Message>"
    return status, f"<ErrorResponse><Error>{error}</Error></ErrorResponse>"


def _reply(status: int, body: str) -> AWSResponse:
    return AWSResponse("https://neptune.us-west-2.amazonaws.com/", status, {}, Mock(stream=lambda: [body.encode()]))


@pytest.fixture
def neptune_wire() -> Iterator[list[Any]]:
    """A real botocore Neptune client (as production configures it) whose DescribeDBClusters replies are queued."""
    queued: list[Any] = []
    calls: list[str] = []
    original = boto3.client

    def send(request: Any, **_: Any) -> AWSResponse:
        if "Action=DescribeDBClusterEndpoints" in str(request.body):
            return _reply(200, _ENDPOINTS_XML)
        calls.append("DescribeDBClusters")
        reply = queued.pop(0) if queued else (200, _CLUSTER_XML)
        if isinstance(reply, Exception):
            raise reply
        return _reply(*reply)

    def aws_client(service: str, **kw: Any) -> Any:
        if service != "neptune":
            return original(service, **kw)
        client = original(service, aws_access_key_id="testing", aws_secret_access_key="testing", **kw)
        client.meta.events.register("before-send.neptune", send)
        return client

    graph_source_config._cluster_endpoints.cache_clear()
    with (
        patch("boto3.client", side_effect=aws_client),
        patch.object(ExponentialBackoff, "delay_amount", return_value=0),
        patch.object(graph_source_config, "logger", MagicMock()) as logger,
    ):
        yield [queued, calls, logger]
    graph_source_config._cluster_endpoints.cache_clear()


@pytest.mark.parametrize(
    "transient",
    [
        _error(400, "Throttling", "Rate exceeded"),
        _error(503, "ServiceUnavailable"),
        EndpointConnectionError(endpoint_url="https://neptune.us-west-2.amazonaws.com"),
    ],
    ids=["throttled", "unavailable", "connection"],
)
def test_a_transient_cluster_check_failure_is_retried_and_the_source_stays_usable(
    neptune_wire: list[Any], transient: Any
) -> None:
    queued, calls, _ = neptune_wire
    queued.append(transient)
    row = _source(HOST, "coa-dev-neptune")
    with patch.dict(os.environ, ENV):
        graph_source_config.require_endpoint(graph_source_config.usable_config(row, row["sourceId"], NS, {}), row)
    assert calls == ["DescribeDBClusters", "DescribeDBClusters"]


def test_a_cluster_check_retries_a_transient_failure_once_and_never_a_second_time(neptune_wire: list[Any]) -> None:
    """``sync_boto_config(max_attempts=1)`` is botocore's client-config count of retries: one retry, two attempts."""
    queued, calls, _ = neptune_wire
    queued.extend([_error(503, "ServiceUnavailable"), _error(503, "ServiceUnavailable"), (200, _CLUSTER_XML)])
    row = _source(HOST, "coa-dev-neptune")
    with (
        patch.dict(os.environ, ENV),
        pytest.raises(graph_source_config.GraphSourceUnusable, match="could not have its cluster checked"),
    ):
        graph_source_config.require_endpoint(graph_source_config.usable_config(row, row["sourceId"], NS, {}), row)
    assert calls == ["DescribeDBClusters", "DescribeDBClusters"]


def test_access_denied_refuses_at_once_and_logs_only_its_code(neptune_wire: list[Any]) -> None:
    queued, calls, logger = neptune_wire
    queued.append(_error(403, "AccessDenied", f"User: {_DENIED_ARN} is not authorized"))
    row = _source(HOST, "coa-dev-neptune")
    with (
        patch.dict(os.environ, ENV),
        pytest.raises(graph_source_config.GraphSourceUnusable, match="could not have its cluster checked"),
    ):
        graph_source_config.require_endpoint(graph_source_config.usable_config(row, row["sourceId"], NS, {}), row)
    assert calls == ["DescribeDBClusters"]
    logger.warning.assert_called_once_with(
        "graph_source_cluster_check_failed", source_id=SOURCE_ID, aws_error_code="AccessDenied", cause="ClientError"
    )
    assert _DENIED_ARN not in str(logger.mock_calls)
