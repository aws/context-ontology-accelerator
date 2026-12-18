# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A graph drop sent after the deadline its ontology delete set is never sent, its retries included."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from coa_ontology.catalog import na_store
from coa_ontology.stores import drop_deadline, neptune_db_graph
from coa_ontology.stores.neptune_db_graph import NeptuneDBGraphStore

pytestmark = pytest.mark.unit

ONTO = "https://example.com/onto"


def test_check_drop_deadline_without_a_deadline_lets_the_drop_go() -> None:
    drop_deadline.check_drop_deadline()


def test_drop_deadline_past_its_deadline_refuses_only_inside_its_block() -> None:
    with drop_deadline.drop_deadline(drop_deadline.drop_clock() - 1), pytest.raises(drop_deadline.DropDeadlinePassed):
        drop_deadline.check_drop_deadline()
    with drop_deadline.drop_deadline(drop_deadline.drop_clock() + 60):
        drop_deadline.check_drop_deadline()
    drop_deadline.check_drop_deadline()


def _neptune(responses: list[Any]) -> tuple[NeptuneDBGraphStore, MagicMock, Any]:
    """A store whose HTTP posts answer ``responses`` in turn (a callable is called first)."""
    store = NeptuneDBGraphStore(endpoint="https://ndb.example:8182", namespace="ns-test")
    client = MagicMock()
    client.__enter__.return_value = client

    def post(*args: Any, **kwargs: Any) -> httpx.Response:
        answer = responses.pop(0)
        return answer() if callable(answer) else answer

    client.post.side_effect = post
    return store, client, patch.object(neptune_db_graph.httpx, "Client", return_value=client)


def _ok() -> httpx.Response:
    return httpx.Response(200, json={}, request=httpx.Request("POST", "https://ndb.example:8182/sparql"))


@pytest.mark.parametrize("late", [True, False], ids=["past-the-deadline", "before-it"])
def test_neptune_delete_ontology_sends_its_drop_only_before_the_deadline(late: bool) -> None:
    store, client, http = _neptune([_ok()])
    with (
        http,
        patch.object(neptune_db_graph, "NDB_ENDPOINT", "https://ndb.example:8182"),
        patch.object(neptune_db_graph, "_sign", return_value={}),
        patch.object(store, "get_ontology_by_uri", return_value={"uri": ONTO}),
        drop_deadline.drop_deadline(drop_deadline.drop_clock() + (-1 if late else 60)),
    ):
        if late:
            with pytest.raises(drop_deadline.DropDeadlinePassed):
                store.delete_ontology(ONTO)
        else:
            assert store.delete_ontology(ONTO)
    assert client.post.call_count == (0 if late else 1)


def test_neptune_delete_ontology_sends_no_retry_of_its_drop_past_the_deadline(monkeypatch: Any) -> None:
    """The first send ran out of memory and took long enough for the deadline to pass: it is not sent again."""
    deadline = drop_deadline.drop_clock() + 60

    def out_of_memory_late() -> httpx.Response:
        monkeypatch.setattr(drop_deadline, "drop_clock", lambda: deadline + 1)
        return httpx.Response(
            500,
            json={"code": neptune_db_graph._NDB_OOM_CODE},
            request=httpx.Request("POST", "https://ndb.example:8182/sparql"),
        )

    store, client, http = _neptune([out_of_memory_late, _ok()])
    with (
        http,
        patch.object(neptune_db_graph, "NDB_ENDPOINT", "https://ndb.example:8182"),
        patch.object(neptune_db_graph, "_sign", return_value={}),
        patch.object(neptune_db_graph, "_NDB_MAX_BACKOFF_S", 0.0),
        patch.object(store, "get_ontology_by_uri", return_value={"uri": ONTO}),
        drop_deadline.drop_deadline(deadline),
        pytest.raises(drop_deadline.DropDeadlinePassed),
    ):
        store.delete_ontology(ONTO)
    assert client.post.call_count == 1


def test_na_delete_ontology_past_the_deadline_sends_no_query() -> None:
    client = MagicMock()
    with (
        patch.object(na_store, "_get_client", return_value=client),
        drop_deadline.drop_deadline(drop_deadline.drop_clock() - 1),
        pytest.raises(drop_deadline.DropDeadlinePassed),
    ):
        na_store.delete_ontology(ONTO, namespace="ns-test")
    client.execute_query.assert_not_called()
