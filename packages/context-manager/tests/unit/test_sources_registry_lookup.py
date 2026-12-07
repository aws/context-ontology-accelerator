# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SourcesRegistry.lookup_source tells a source the registry does not hold from a registry that did not answer.

get_source answers {} for both (and keeps doing so: its callers fail open on {}). lookup_source, the governed
deletes' read, answers {} only for an unknown source and raises SourceRegistryUnavailableError on a timeout, a
DynamoDB error, or no table configured, so the delete answers 503 for those and treats an unknown source as gone.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock, call, patch

import pytest
from botocore.exceptions import ClientError
from coa_common import namespace_resolver
from coa_serve.clients import sources_registry
from coa_serve.clients.sources_registry import SourcesRegistry

pytestmark = pytest.mark.unit
CANONICAL_NAMESPACE_ID = "11111111-1111-4111-8111-111111111111"


def _registry(get_item: MagicMock) -> SourcesRegistry:
    with patch("boto3.resource") as resource:
        resource.return_value.Table.return_value.get_item = get_item
        return SourcesRegistry(table_name="test-sources", region="us-west-2")


@pytest.mark.asyncio
async def test_a_held_source_is_its_record() -> None:
    registry = _registry(MagicMock(return_value={"Item": {"sourceId": "S1"}}))
    assert await registry.lookup_source("ns-1", "S1") == {"sourceId": "S1"}


@pytest.mark.asyncio
async def test_an_unknown_source_is_empty() -> None:
    registry = _registry(MagicMock(return_value={}))
    assert await registry.lookup_source("ns-1", "S_GONE") == {}


@pytest.mark.asyncio
async def test_admission_source_is_a_strongly_consistent_point_read() -> None:
    get_item = MagicMock(return_value={"Item": {"sourceId": "S1"}})
    registry = _registry(get_item)

    assert await registry.admission_source("ns-1", "S1") == {"sourceId": "S1"}

    get_item.assert_called_once_with(
        Key={"PK": "NS#ns-1", "SK": "SRC#S1"},
        ConsistentRead=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "error"])
async def test_a_registry_that_did_not_answer_raises(failure: str) -> None:
    get_item = MagicMock(side_effect=RuntimeError("DynamoDB unavailable"))
    registry = _registry(get_item)
    unavailable = getattr(sources_registry, "SourceRegistryUnavailableError", RuntimeError)
    timeout = patch("asyncio.wait_for", side_effect=TimeoutError("timed out")) if failure == "timeout" else None
    with pytest.raises(unavailable) as raised:
        if timeout:
            with timeout:
                await registry.lookup_source("ns-1", "S1")
        else:
            await registry.lookup_source("ns-1", "S1")
    assert raised.type.__name__ == "SourceRegistryUnavailableError"


@pytest.mark.asyncio
async def test_no_table_configured_raises() -> None:
    registry = SourcesRegistry(table_name="", region="us-west-2")
    with pytest.raises(Exception) as raised:
        await registry.lookup_source("ns-1", "S1")
    assert raised.type.__name__ == "SourceRegistryUnavailableError"


@pytest.mark.asyncio
async def test_get_source_still_answers_empty_on_a_timeout() -> None:
    registry = _registry(MagicMock(side_effect=TimeoutError("timed out")))
    assert await registry.get_source("ns-1", "S1") == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_lookup_resolves_names_before_reading_a_source(failed: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(namespace_resolver, "_RESOLVE_CACHE", {})
    registry = _registry(MagicMock())
    registry._namespaces_table = "fixture-names"
    name = "strict-registry-failed" if failed else "strict-registry-found"
    names, sources = MagicMock(), MagicMock()
    names.get_item.return_value = {"Item": {"namespaceId": CANONICAL_NAMESPACE_ID}}
    sources.get_item.return_value = {"Item": {"sourceId": "S1"}}
    registry._dynamodb.Table.side_effect = {"fixture-names": names, "test-sources": sources}.__getitem__
    if failed:
        names.get_item.side_effect = TimeoutError
        with pytest.raises(sources_registry.SourceRegistryUnavailableError):
            await registry.lookup_source(name, "S1")
        sources.get_item.assert_not_called()
    else:
        assert await registry.lookup_source(name, "S1") == {"sourceId": "S1"}
        sources.get_item.assert_called_once_with(Key={"PK": f"NS#{CANONICAL_NAMESPACE_ID}", "SK": "SRC#S1"})
    assert names.get_item.call_args_list == [call(Key={"PK": f"NS_NAME#{name}", "SK": "RESERVATION"})]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get_source", "list_sources", "resolve_workgroup"])
@pytest.mark.parametrize("unreadable", [False, True], ids=["absent", "unreadable"])
async def test_registry_consumers_only_use_legacy_name_after_a_confirmed_miss(operation: str, unreadable: bool) -> None:
    registry = _registry(MagicMock())
    registry._namespaces_table = "fixture-names"
    names, sources = MagicMock(), MagicMock()
    names.get_item.side_effect = TimeoutError if unreadable else [{}, {"Item": {"athenaWorkgroupName": "legacy-wg"}}]
    sources.get_item.return_value = {"Item": {"sourceId": "S1"}}
    sources.query.return_value = {"Items": [{"sourceId": "S1"}]}
    registry._dynamodb.Table.side_effect = {"fixture-names": names, "test-sources": sources}.__getitem__
    alias = "legacy-registry"
    if operation == "get_source":
        result = await registry.get_source(alias, "S1")
        assert result == ({"sourceId": "S1"} if not unreadable else {})
    elif operation == "list_sources":
        result = await registry.list_sources(alias)
        assert result == ([{"sourceId": "S1"}] if not unreadable else None)
    else:
        result = await registry.resolve_workgroup(alias)
        assert result == ("legacy-wg" if not unreadable else "")
    if unreadable:
        sources.get_item.assert_not_called()
        sources.query.assert_not_called()
        names.get_item.assert_called_once_with(Key={"PK": f"NS_NAME#{alias}", "SK": "RESERVATION"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    ["get_source", "list_sources", "lookup_source", "admission_source", "admission_source_inventory"],
)
@pytest.mark.parametrize("failure", ["throttle", "incomplete"])
async def test_unresolved_reservation_stops_before_any_source_read(operation: str, failure: str) -> None:
    registry = _registry(MagicMock())
    registry._namespaces_table = "fixture-names"
    names, sources = MagicMock(), MagicMock()
    registry._dynamodb.Table.side_effect = {"fixture-names": names, "test-sources": sources}.__getitem__
    if failure == "throttle":
        names.get_item.side_effect = ClientError({"Error": {"Code": "ThrottlingException"}}, "GetItem")
    else:
        names.get_item.return_value = {"Item": {"PK": "NS_NAME#pending"}}
    if operation in {"lookup_source", "admission_source"}:
        with pytest.raises(sources_registry.SourceRegistryUnavailableError):
            await getattr(registry, operation)("pending", "S1")
    elif operation == "get_source":
        assert await registry.get_source("pending", "S1") == {}
    else:
        assert await getattr(registry, operation)("pending") is None
    sources.get_item.assert_not_called()
    sources.query.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_table", ["fixture-names", "test-sources"])
async def test_registry_deadline_interrupts_either_blocked_read(
    monkeypatch: pytest.MonkeyPatch, blocked_table: str
) -> None:
    monkeypatch.setattr(namespace_resolver, "_RESOLVE_CACHE", {})
    monkeypatch.setattr(sources_registry, "_RESOLVE_TIMEOUT_S", 0.1)
    registry = _registry(MagicMock())
    registry._namespaces_table = "fixture-names"
    names, sources = MagicMock(), MagicMock()
    tables = {"fixture-names": names, "test-sources": sources}
    registry._dynamodb.Table.side_effect = tables.__getitem__
    names.get_item.return_value = {"Item": {"namespaceId": CANONICAL_NAMESPACE_ID}}
    entered, release = threading.Event(), threading.Event()

    def held(**kwargs: object) -> dict[str, object]:
        entered.set()
        release.wait(3)
        return {}

    tables[blocked_table].get_item.side_effect = held
    task = asyncio.create_task(registry.lookup_source("timed-alias", "S1"))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        with pytest.raises(sources_registry.SourceRegistryUnavailableError):
            await asyncio.wait_for(task, 1)
        if blocked_table == "fixture-names":
            sources.get_item.assert_not_called()
    finally:
        release.set()
