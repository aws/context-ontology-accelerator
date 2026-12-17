# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Admission and confinement of a registered graph source."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import boto3
import structlog
from botocore.exceptions import BotoCoreError, ClientError
from coa_common.aws_config import sync_boto_config
from coa_common.neptune_endpoints import (
    GRAPH_CLUSTER_CLAIM_ATTR,
    endpoint_host,
    graph_cluster_refusal,
    is_graph_cluster_claim_pk,
    is_platform_endpoint,
)
from coa_common.sparql_config import SparqlConfigurationError, SparqlSourceConfig, parse_sparql_configuration

from coa_metrics.api.graph_contract import (
    CATALOG_GRAPH_BASE,
    NEPTUNE_CLUSTERS_ENV,
    NEPTUNE_ENDPOINT_ENV,
    PLATFORM_ENDPOINT_ENV,
    GraphSourceUnusable,
)
from coa_metrics.neptune_client import _resolve_graph_base

logger = structlog.get_logger(__name__)


def _registered(item: dict[str, Any] | None, source_id: str, namespace: str) -> str:
    """The source's name once it is a registered RDF_SPARQL source of ``namespace``."""
    if not item:
        raise GraphSourceUnusable(
            f"graph source {source_id!r} is not registered in namespace {namespace!r}; register it to evaluate its"
            " metrics"
        )
    name = str(item.get("name") or source_id)
    kind = item.get("sourceSubType")
    if kind != "RDF_SPARQL":
        raise GraphSourceUnusable(
            f"graph source {name!r} is a {kind} source, not an RDF_SPARQL graph source; bind the entity's dataset to"
            " a graph source to evaluate its metrics"
        )
    return name


def _admitted(item: dict[str, Any] | None, source_id: str, namespace: str) -> str:
    """The source's name once it is a registered, APPROVED, queryable RDF_SPARQL source of ``namespace``."""
    name = _registered(item, source_id, namespace)
    assert item is not None  # _registered refuses a missing record
    status = item.get("status") or "unverified"
    if status != "APPROVED":
        raise GraphSourceUnusable(
            f"graph source {name!r} is {status}, not APPROVED; verify the source to evaluate its metrics"
        )
    if item.get("queryable") is not True:
        raise GraphSourceUnusable(
            f"graph source {name!r} is not queryable yet; evaluate its metrics once its verification finishes"
        )
    return name


def _in_catalog_graphs(graph: str) -> bool:
    """Whether ``graph`` is in COA's own store/ontology graph space (``NDB_GRAPH_URI_BASE``), on any scheme or port."""
    return endpoint_host(graph) in {endpoint_host(_resolve_graph_base()), endpoint_host(CATALOG_GRAPH_BASE)}


def _scoped(config: SparqlSourceConfig, name: str) -> SparqlSourceConfig:
    """``config`` once its named graph (outside COA's own graph space) confines every query, else refused."""
    if not config.data_named_graph:
        raise GraphSourceUnusable(
            f"graph source {name!r} declares no named graph; add one on the source to evaluate its metrics"
        )
    if _in_catalog_graphs(config.data_named_graph):
        raise GraphSourceUnusable(
            f"graph source {name!r} names a graph inside COA's own catalog graphs; point it at its own data graph"
        )
    return config


def _confined(config: SparqlSourceConfig, name: str, endpoint: str, claim_pk: str | None) -> SparqlSourceConfig:
    """``config`` once its named graph and cluster confine every query, else ``GraphSourceUnusable``."""
    platform = endpoint_host(os.environ.get(PLATFORM_ENDPOINT_ENV, "").strip())
    if not platform:  # fail closed when the deployment does not say which cluster is COA's own (no host either)
        raise GraphSourceUnusable(
            f"this deployment does not name COA's own catalog cluster, so graph source {name!r} cannot be checked"
            " against it and is not evaluated"
        )
    if is_platform_endpoint(config.host, platform, claim_pk):  # no endpoint of COA's own cluster
        raise GraphSourceUnusable(
            f"graph source {name!r} is on COA's own catalog cluster, which graph sources may not read; register it on"
            " a graph data cluster"
        )
    _scoped(config, name)
    # Older deployments have only a trusted endpoint. New ones authorize by resource id and resolve its hosts
    # against Neptune before any executor is built (require_endpoint); an explicitly empty list fails closed.
    if NEPTUNE_CLUSTERS_ENV not in os.environ and config.host.lower() != endpoint_host(endpoint):
        raise GraphSourceUnusable(
            f"graph source {name!r} is not on this deployment's graph cluster; only sources on that cluster can be"
            " evaluated here"
        )
    return config


@dataclass(frozen=True)
class ClusterEndpoints:
    """Neptune's current resource id and endpoints, cached for at most one minute."""

    resource_id: str
    hosts: frozenset[str]
    port: int
    iam_enabled: bool


@lru_cache(maxsize=128)
def _cluster_endpoints(region: str, cluster_id: str, minute: int) -> ClusterEndpoints:
    """Resolve one cluster in the runtime's account; the monotonic minute bounds cache lifetime."""
    client = boto3.client("neptune", region_name=region, config=sync_boto_config(max_attempts=1))
    clusters = client.describe_db_clusters(DBClusterIdentifier=cluster_id).get("DBClusters", [])
    cluster: dict[str, Any] = next(
        (row for row in clusters if row.get("DBClusterIdentifier") == cluster_id and row.get("Engine") == "neptune"), {}
    )
    hosts = {
        endpoint_host(host)
        for host in (cluster.get("Endpoint"), cluster.get("ReaderEndpoint"), *cluster.get("CustomEndpoints", []))
        if host
    }
    # Neptune may omit custom endpoints from DescribeDBClusters; read those from this same cluster.
    if cluster:
        for page in client.get_paginator("describe_db_cluster_endpoints").paginate(DBClusterIdentifier=cluster_id):
            hosts.update(
                endpoint_host(row["Endpoint"])
                for row in page.get("DBClusterEndpoints", [])
                if row.get("DBClusterIdentifier") == cluster_id and row.get("Endpoint")
            )
    return ClusterEndpoints(
        resource_id=str(cluster.get("DbClusterResourceId", "")),
        hosts=frozenset(hosts),
        port=cluster.get("Port", 0),
        iam_enabled=cluster.get("IAMDatabaseAuthenticationEnabled") is True,
    )


def require_endpoint(config: SparqlSourceConfig, item: dict[str, Any]) -> None:
    """Bind this source's host and namespace claim to an IAM-granted cluster in this account and region.

    A claimed identifier or a resource id in a stored configuration is not authority for a host: Neptune's
    control-plane response supplies both its resource id and endpoints, cached for at most one minute. The
    namespace claim and deployment's current allowlist are checked on every request.
    Older deployments without the allowlist variable retain their trusted, single-endpoint confinement.
    """
    if NEPTUNE_CLUSTERS_ENV not in os.environ:
        return
    name = str(item.get("name") or item["sourceId"])
    allowed = {value.strip() for value in os.environ[NEPTUNE_CLUSTERS_ENV].split(",") if value.strip()}
    claim = cluster_claim_pk(item)
    region = os.environ.get("AWS_REGION", "")
    parts = claim.split("#") if claim else []
    if not allowed or len(parts) != 3 or parts[1] != region or config.signing_region(region) != region:
        raise GraphSourceUnusable(
            f"graph source {name!r} is not on an allowed cluster in this deployment's region; "
            "verify its cluster and graph_source_neptune_clusters"
        )
    cluster_id = parts[2]
    try:
        cluster = _cluster_endpoints(region, cluster_id, int(time.monotonic() // 60))
        if cluster.resource_id not in allowed or not cluster.iam_enabled or cluster.port != config.effective_port:
            raise GraphSourceUnusable(
                f"graph source {name!r} is not on an IAM-enabled cluster allowed by "
                "graph_source_neptune_clusters; list its cluster resource id and verify the source"
            )
        if config.host.lower() not in cluster.hosts:
            raise GraphSourceUnusable(
                f"graph source {name!r} has an endpoint that does not belong to its verified cluster; "
                "correct its endpoint and verify the source again"
            )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        logger.warning(
            "graph_source_cluster_check_failed", source_id=item["sourceId"], aws_error_code=code, cause="ClientError"
        )
        if code == "DBClusterNotFoundFault":
            raise GraphSourceUnusable(
                f"graph source {name!r} names a cluster that no longer exists; verify it"
            ) from exc
        raise GraphSourceUnusable(
            f"graph source {name!r} could not have its cluster checked; try again or verify the source"
        ) from exc
    except (BotoCoreError, OSError) as exc:
        logger.warning("graph_source_cluster_check_failed", source_id=item["sourceId"], cause=type(exc).__name__)
        raise GraphSourceUnusable(
            f"graph source {name!r} could not have its cluster checked; try again or verify the source"
        ) from exc


def _declared_for(config: Any, name: str, request: dict[str, Any]) -> None:
    """A split, a filter or a measure needs the source's predicate declarations; members and counts do not."""
    measured = any(ref != "member_count" for ref in request.get("metrics") or [])
    if config.predicate_policy or not (request.get("groupBy") or request.get("filters") or measured):
        return
    raise GraphSourceUnusable(
        f"graph source {name!r} does not declare how its properties relate (no predicatePolicy), so splits, filters"
        " and measures cannot run on it; declare them on the source, or ask for its members or a count"
    )


def cluster_claim_pk(item: dict[str, Any] | None) -> str | None:
    """The key of the cluster claim the source's verification noted, or None when it noted none."""
    pk = (item or {}).get(GRAPH_CLUSTER_CLAIM_ATTR)
    return pk if is_graph_cluster_claim_pk(pk) else None


def require_claim(item: dict[str, Any] | None, source_id: str, claim: dict[str, Any] | None) -> None:
    """Refuse a source whose namespace does not hold its cluster's claim, as serve does before every query."""
    refusal = graph_cluster_refusal(claim, str((item or {}).get("namespaceId", "")))
    if refusal:
        name = str((item or {}).get("name") or source_id)
        raise GraphSourceUnusable(f"graph source {name!r} cannot be evaluated: {refusal}")


def usable_config(
    item: dict[str, Any] | None, source_id: str, namespace: str, request: dict[str, Any]
) -> SparqlSourceConfig:
    """The registered graph source's configuration once the deployed route can answer ``request`` from it.

    It must be registered here, RDF_SPARQL, APPROVED (and queryable when the record says), off COA's own catalog
    cluster, declare its named graph (outside COA's own graph space; the default graph is never read). Its host must
    resolve to an allowed cluster before an executor is built; older deployments confine it to their configured
    endpoint. A split, a filter or a measure also needs its predicate declarations. Otherwise ``GraphSourceUnusable``
    names the source and the fix.
    """
    name = _admitted(item, source_id, namespace)
    endpoint = os.environ.get(NEPTUNE_ENDPOINT_ENV, "")
    if NEPTUNE_CLUSTERS_ENV not in os.environ and not endpoint:
        raise GraphSourceUnusable(
            f"this deployment has no graph cluster configured, so graph source {name!r} cannot be evaluated"
        )
    try:
        config = parse_sparql_configuration((item or {}).get("configuration"))
    except SparqlConfigurationError as exc:
        raise GraphSourceUnusable(
            f"graph source {name!r} has an invalid SPARQL configuration; fix it on the source to evaluate its metrics"
        ) from exc
    claim = cluster_claim_pk(item) if NEPTUNE_CLUSTERS_ENV in os.environ else None
    _declared_for(_confined(config, name, endpoint, claim), name, request)
    return config


def compilable_config(
    item: dict[str, Any] | None, source_id: str, namespace: str, request: dict[str, Any]
) -> SparqlSourceConfig:
    """The registered graph source's configuration once a query can be compiled for ``request`` (CompileMetrics).

    It must be registered here, RDF_SPARQL, with a valid configuration that names its own data graph (outside COA's
    graph space): the compiled SPARQL is confined to it. Nothing is sent, so neither the source's verification
    state nor its cluster is checked; ``usable_config`` adds those before an evaluation.
    """
    name = _registered(item, source_id, namespace)
    try:
        config = parse_sparql_configuration((item or {}).get("configuration"))
    except SparqlConfigurationError as exc:
        raise GraphSourceUnusable(
            f"graph source {name!r} has an invalid SPARQL configuration; fix it on the source to evaluate its metrics"
        ) from exc
    _declared_for(_scoped(config, name), name, request)
    return config
