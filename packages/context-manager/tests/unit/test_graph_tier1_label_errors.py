# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A programming error behind Graph Tier 1's label reads declines like a failed read, and is logged as an error.

A registry outage is an expected failure (a warning). A TypeError from the registry or from the firewall on Tier 1's
own value query is a defect: the request still declines, so it falls through, but the log says it is a defect, with
its traceback, rather than reading as an outage or escaping the route.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from botocore.exceptions import CredentialRetrievalError
from coa_serve.clients.neptune import NeptuneGraphClient, SPARQLResponseTooLargeError
from coa_serve.clients.sparql_clients import SparqlClientCache
from coa_serve.tier1.graph import labels as labels_module
from coa_serve.tier1.graph.catalog import parse_catalog
from coa_serve.tier1.graph.labels import GraphLabelReader

from .graph_tier1_fakes import CATALOG_BODY, NAMESPACE, FakeEndpoint, client_cache, registry

pytestmark = pytest.mark.unit

_SEGMENTS = parse_catalog(CATALOG_BODY).segments[:1]


async def test_a_firewall_defect_on_the_label_query_declines_and_is_an_error(monkeypatch) -> None:
    firewall = MagicMock()
    firewall.check.side_effect = TypeError("unexpected keyword argument")
    log = MagicMock()
    monkeypatch.setattr(labels_module, "logger", log)
    reader = GraphLabelReader(registry(), client_cache=client_cache(FakeEndpoint()), firewall=firewall)
    index = await reader.index(NAMESPACE, _SEGMENTS)
    assert index.values() == frozenset()
    assert index.unread == labels_module.LABEL_QUERY_REFUSED
    assert log.error.call_args.kwargs.get("exc_info") is True


async def test_a_registry_defect_is_logged_as_an_error_not_an_outage(monkeypatch) -> None:
    reg = registry()
    reg.find_sole_graph_source = AsyncMock(side_effect=TypeError("'NoneType' object is not subscriptable"))
    log = MagicMock()
    monkeypatch.setattr(labels_module, "logger", log)
    index = await GraphLabelReader(reg, client_cache=client_cache(FakeEndpoint())).index(NAMESPACE, _SEGMENTS)
    assert index.unread == labels_module.SOURCE_UNREADABLE
    assert log.error.call_args.kwargs.get("exc_info") is True
    log.warning.assert_not_called()


async def test_a_defect_reading_the_endpoint_is_an_error_with_its_traceback_and_is_not_remembered(monkeypatch) -> None:
    endpoint = FakeEndpoint()
    endpoint.error = TypeError("'NoneType' object is not iterable")
    log = MagicMock()
    monkeypatch.setattr(labels_module, "logger", log)
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint))
    index = await reader.index(NAMESPACE, _SEGMENTS)
    assert index.values() == frozenset() and index.unread == labels_module.LABEL_READ_FAILED
    assert log.error.call_args.kwargs.get("exc_info") is True
    log.warning.assert_not_called()
    await reader.index(NAMESPACE, _SEGMENTS)
    assert len(endpoint.queries) == 2  # a defect is not cached as the source's failure


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("refused"),
        TimeoutError(),
        CredentialRetrievalError(provider="iam-role", error_msg="imds down"),
    ],
)
async def test_an_endpoint_failure_is_a_warning_and_is_remembered(monkeypatch, error) -> None:
    endpoint = FakeEndpoint()
    endpoint.error = error
    log = MagicMock()
    monkeypatch.setattr(labels_module, "logger", log)
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint))
    assert (await reader.index(NAMESPACE, _SEGMENTS)).unread == labels_module.LABEL_READ_FAILED
    log.warning.assert_called()
    log.error.assert_not_called()
    await reader.index(NAMESPACE, _SEGMENTS)
    assert len(endpoint.queries) == 1


async def test_a_defect_on_one_segment_does_not_hide_the_values_of_the_others(monkeypatch) -> None:
    segments = parse_catalog(CATALOG_BODY).segments[:2]
    endpoint = FakeEndpoint()
    real_query = endpoint.query

    async def one_defect(sparql: str, *, max_results: int = 1000):
        if segments[0].value_parameter.name in sparql and not endpoint.queries:
            endpoint.queries.append((sparql, max_results))
            raise TypeError("'NoneType' object is not iterable")
        return await real_query(sparql, max_results=max_results)

    endpoint.query = one_defect
    monkeypatch.setattr(labels_module, "logger", MagicMock())
    index = await GraphLabelReader(registry(), client_cache=client_cache(endpoint)).index(NAMESPACE, segments)
    assert index.values() != frozenset()
    assert index.unread == ""  # values were read: a decline keeps its own reason


async def test_a_value_error_from_our_own_code_is_a_defect_not_an_endpoint_failure(monkeypatch) -> None:
    endpoint = FakeEndpoint()
    endpoint.error = ValueError("a bug in our code")
    log = MagicMock()
    monkeypatch.setattr(labels_module, "logger", log)
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint))
    await reader.index(NAMESPACE, _SEGMENTS)
    assert log.error.call_args.kwargs.get("exc_info") is True
    log.warning.assert_not_called()
    await reader.index(NAMESPACE, _SEGMENTS)
    assert len(endpoint.queries) == 2  # not remembered as the source's failure


@pytest.mark.parametrize(
    "error", [SPARQLResponseTooLargeError("too large"), json.JSONDecodeError("not JSON", "<html>", 0)]
)
async def test_the_clients_own_answer_refusals_are_endpoint_failures(monkeypatch, error) -> None:
    endpoint = FakeEndpoint()
    endpoint.error = error
    log = MagicMock()
    monkeypatch.setattr(labels_module, "logger", log)
    await GraphLabelReader(registry(), client_cache=client_cache(endpoint)).index(NAMESPACE, _SEGMENTS)
    log.warning.assert_called()
    log.error.assert_not_called()


async def test_a_failure_to_lease_the_client_is_a_defect(monkeypatch) -> None:
    cache = client_cache(FakeEndpoint())
    monkeypatch.setattr(cache, "lease", MagicMock(side_effect=RuntimeError("the cache is closed")))
    log = MagicMock()
    monkeypatch.setattr(labels_module, "logger", log)
    index = await GraphLabelReader(registry(), client_cache=cache).index(NAMESPACE, _SEGMENTS)
    assert index.unread == labels_module.LABEL_READ_FAILED
    assert log.error.call_args.kwargs.get("exc_info") is True


@pytest.mark.parametrize("state", ["no-credentials", "closed"])
async def test_the_neptune_clients_unavailable_states_are_remembered(monkeypatch, state) -> None:
    client = NeptuneGraphClient(endpoint="db.cluster-abc.us-east-1.neptune.amazonaws.com", region="us-east-1")
    if state == "no-credentials":
        monkeypatch.setattr(client._session, "get_credentials", MagicMock(return_value=None))
    else:
        await client.close()
    query = AsyncMock(wraps=client.query)
    monkeypatch.setattr(client, "query", query)
    log = MagicMock()
    monkeypatch.setattr(labels_module, "logger", log)
    reader = GraphLabelReader(registry(), client_cache=SparqlClientCache(factory=lambda config: client))
    assert (await reader.index(NAMESPACE, _SEGMENTS)).unread == labels_module.LABEL_READ_FAILED
    log.warning.assert_called()
    log.error.assert_not_called()
    await reader.index(NAMESPACE, _SEGMENTS)
    assert query.await_count == 1
