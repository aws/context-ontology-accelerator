# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""No ontology route acts on the governed-metrics ontology id.

``urn:coa:vocab#GovernedMetrics`` names the metric service's governed-metrics graph (the same named graph). Deleting
it as an "ontology" ran ``DROP SILENT GRAPH`` on every governed metric and segment of the namespace, past the metric
grants and the in_use guards; writing it would replace them; downloading it would serialize them past the grants.
Every route that takes an ontology id refuses it with 400 before it touches a store. Over HTTP the id needs its ``#``
percent-encoded (a bare ``#`` starts the URL fragment); it is refused with only ``#`` encoded, fully encoded, and
encoded twice. A direct call (the local API, a direct invoke) passes it decoded, and is refused too.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import quote

import pytest
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID
from coa_ontology.catalog.routers import embeddings, ontologies
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

RESERVED = GOVERNED_METRICS_ONTOLOGY_ID
SPELLINGS = {
    "hash_encoded": RESERVED.replace("#", "%23"),
    "fully_encoded": quote(RESERVED, safe=""),
    "encoded_twice": quote(quote(RESERVED, safe=""), safe=""),
}


@pytest.fixture()
def client() -> Iterator[tuple[TestClient, MagicMock, MagicMock]]:
    with patch("coa_ontology.stores.build_stores") as build:
        graph, vector = MagicMock(), MagicMock()
        build.return_value = (graph, vector)
        from coa_ontology.main import app  # main calls build_stores at import, so its first import must be patched

        with patch.object(ontologies, "dynamo_store") as dynamo:
            yield TestClient(app), graph, dynamo


# A minimal body for each route that needs one, keyed by method and path template; any other route is sent none.
_BODIES: dict[tuple[str, str], dict[str, Any]] = {
    ("PATCH", "/ontologies/{ontology_id:path}"): {"json": {"title": "x"}},
    ("POST", "/ontologies/{ontology_id:path}/upload"): {
        "files": {"file": ("m.ttl", b"@prefix ex: <http://ex/> .", "text/turtle")}
    },
    ("POST", "/ontologies/{ontology_id:path}/fetch"): {"json": {}},
    ("POST", "/ontologies/{ontology_id:path}/ingest-from-s3"): {
        "json": {"s3Key": "ontology-uploads/default/abc/m.ttl"}
    },
}
# The value sent for each path parameter other than the ontology id.
_OTHER_PARAMETERS = {"job_id": "job-1"}
_KNOWN = {
    "/ontologies/{ontology_id:path}",
    "/ontologies/{ontology_id:path}/upload",
    "/ontologies/{ontology_id:path}/fetch",
    "/ontologies/{ontology_id:path}/ingest-from-s3",
    "/ontologies/{ontology_id:path}/download",
    "/ontologies/{ontology_id:path}/ingest-status/{job_id}",
    "/embeddings/by-ontology/{ontology_id:path}",
}


def _ontology_id_routes(app: Any) -> list[tuple[str, str]]:
    """Every (method, path template) of the app whose path takes an ontology id: a new route is checked unasked."""
    return sorted(
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and "ontology_id" in route.param_convertors
        for method in route.methods
    )


def _path(template: str, spelled: str) -> str:
    path = template.replace("{ontology_id:path}", spelled)
    for name, value in _OTHER_PARAMETERS.items():
        path = path.replace(f"{{{name}}}", value)
    assert "{" not in path, f"{template}: add a value for its other path parameters to _OTHER_PARAMETERS"
    return path


def _assert_no_writes(graph: MagicMock, dynamo: MagicMock) -> None:
    for store in (graph, dynamo):
        written = [c for c in store.mock_calls if c[0].split(".")[0].startswith(("delete", "put", "update", "load"))]
        assert written == [], written


def _assert_refused(response: Any, graph: MagicMock, dynamo: MagicMock) -> None:
    assert response.status_code == 400, (response.status_code, response.text)
    assert "reserved" in response.json()["detail"]
    _assert_no_writes(graph, dynamo)


def test_the_route_list_is_read_from_the_app(client: tuple[TestClient, MagicMock, MagicMock]) -> None:
    http, _, _ = client
    assert {path for _, path in _ontology_id_routes(http.app)} >= _KNOWN


@pytest.mark.parametrize("spelled", list(SPELLINGS.values()), ids=list(SPELLINGS))
def test_every_ontology_id_route_refuses_the_reserved_id(
    client: tuple[TestClient, MagicMock, MagicMock], spelled: str
) -> None:
    http, graph, dynamo = client
    for method, template in _ontology_id_routes(http.app):
        response = http.request(method, _path(template, spelled), **_BODIES.get((method, template), {}))
        assert response.status_code == 400 and "reserved" in response.text, (method, template, response.text)
    _assert_no_writes(graph, dynamo)


@pytest.mark.parametrize("spelled", list(SPELLINGS.values()), ids=list(SPELLINGS))
def test_the_query_parameter_delete_refuses_the_reserved_id(
    client: tuple[TestClient, MagicMock, MagicMock], spelled: str
) -> None:
    http, graph, dynamo = client
    dynamo.get_ontology_registry.return_value = {"uri": RESERVED}  # even when a row claims it exists
    _assert_refused(http.delete(f"/ontologies/?ontology_id={spelled}"), graph, dynamo)


def test_registering_an_ontology_under_the_reserved_uri_is_refused(
    client: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    http, graph, dynamo = client
    dynamo.get_ontology_registry.return_value = None
    graph.get_ontology_by_uri.return_value = None
    _assert_refused(http.post("/ontologies/", json={"uri": RESERVED, "title": "metrics"}), graph, dynamo)


def test_a_direct_call_with_the_decoded_id_is_refused(client: tuple[TestClient, MagicMock, MagicMock]) -> None:
    _, graph, dynamo = client
    with pytest.raises(HTTPException) as refused:
        ontologies.delete_ontology(RESERVED, namespace="ns-1")
    assert refused.value.status_code == 400 and "reserved" in str(refused.value.detail)
    graph.delete_ontology.assert_not_called()
    dynamo.delete_ontology_registry.assert_not_called()


def test_an_ordinary_ontology_id_still_reaches_the_store(client: tuple[TestClient, MagicMock, MagicMock]) -> None:
    http, graph, dynamo = client
    dynamo.delete_ontology_registry.return_value = True
    graph.delete_ontology.return_value = True
    assert http.delete(f"/ontologies/{quote('urn:coa:vocab#Other', safe='')}").status_code == 204
    graph.delete_ontology.assert_called_once_with("urn:coa:vocab#Other")


READS = [
    (f"{name}-{label}", method, path, kwargs)
    for name, spelled in SPELLINGS.items()
    for label, method, path, kwargs in [
        ("graph-search", "GET", f"/graph/search?q=metric&ontology_id={spelled}", {}),
        ("ontology-overview", "GET", f"/graph/ontology-overview?ontology_id={spelled}", {}),
        ("embeddings-by-ontology", "GET", f"/embeddings/by-ontology/{spelled}", {}),
    ]
] + [
    (
        "plain-embeddings-search",
        "POST",
        "/embeddings/search",
        {"json": {"vector": [0.1, 0.2], "embedding_type": "label", "model_id": "m", "ontology_id": RESERVED}},
    )
]


@pytest.mark.parametrize(("label", "method", "path", "kwargs"), READS, ids=[r[0] for r in READS])
def test_graph_and_embedding_reads_refuse_the_reserved_id(
    client: tuple[TestClient, MagicMock, MagicMock], label: str, method: str, path: str, kwargs: dict[str, Any]
) -> None:
    """Reading the governed-metrics graph as an ontology would show governed metrics past their grants."""
    http, graph, dynamo = client
    with (
        patch("coa_ontology.catalog.routers.graph._graph") as graph_router,
        patch("coa_ontology.catalog.routers.embeddings._vec") as vec,
    ):
        response = http.request(method, path, **kwargs)
    _assert_refused(response, graph, dynamo)
    graph_router.assert_not_called()
    vec.assert_not_called()


def test_excluding_the_governed_graph_from_a_search_still_works(
    client: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    """The console's one use of the reserved id is this read filter (MetricForm's entity picker)."""
    http, _, _ = client
    with (
        patch("coa_ontology.catalog.routers.graph._graph") as graph,
        patch("coa_ontology.catalog.routers.graph.label_preference_for", return_value=None),
    ):
        graph.return_value.search_entities.return_value = []
        graph.return_value.count_entities.return_value = 0
        response = http.get(f"/graph/search?q=metric&exclude_ontology_id={quote(RESERVED, safe='')}")
    assert response.status_code == 200, response.text
    assert graph.return_value.search_entities.call_args.kwargs["exclude_ontology_id"] == RESERVED


def _embedding(ontology_id: str) -> dict[str, Any]:
    return {
        "ontology_id": ontology_id,
        "entity_uri": "http://ex/C",
        "embedding_type": "lexical",
        "model_id": "m",
        "vector": [0.1],
        "dimensions": 1,
    }


@pytest.mark.parametrize("spelled", [RESERVED, *SPELLINGS.values()], ids=["plain", *SPELLINGS])
@pytest.mark.parametrize("route", ["single", "batch"])
def test_the_embedding_write_routes_refuse_the_reserved_id(
    client: tuple[TestClient, MagicMock, MagicMock], spelled: str, route: str
) -> None:
    http, graph, dynamo = client
    vector = MagicMock()
    body = (
        {"embeddings": [_embedding("http://ex/ok"), _embedding(spelled)]} if route == "batch" else _embedding(spelled)
    )
    with patch.object(embeddings, "_vec", return_value=vector):
        response = http.post("/embeddings/batch" if route == "batch" else "/embeddings/", json=body)
    _assert_refused(response, graph, dynamo)
    assert vector.mock_calls == []
