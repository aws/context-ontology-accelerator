# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""How the graph value reader reads an entity parameter's values: from its class's nodes, the facts only as a fallback.

A parameter that declares ``entityClass`` is read from that class's typed nodes (a small read); the segment's own
pattern (a walk over every member's facts) runs only when the class holds no typed node. A failed or empty read backs
off on a growing delay, a successful one is kept for the value TTL, and a read that reaches the row cap is logged.
"""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import rdflib
import rdflib.plugins.sparql
from coa_serve.clients.sparql_clients import SparqlClientCache
from coa_serve.tier1 import graph_values
from coa_serve.tier1.graph_values import RDFS_LABEL, GraphValueReader, value_reads
from coa_serve.tier1.matcher_catalog import CatalogBody
from coa_serve.tier2.sparql.firewall import SPARQLFirewall
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).parents[1] / "fixtures" / "graph_tier1"
CATALOG = json.loads((FIXTURES / "affinity_governed_catalog.json").read_text())
NS = "224f8966-246c-4d6f-beba-d601478660ee"
DATA_GRAPH = "https://example.test/affinity/graph"
ID = "https://example.test/affinity/id/"
SCHEMA = "https://example.test/affinity/schema/"
RDF_TYPE = rdflib.RDF.type
SOURCE = {
    "sourceId": "affinity_graph",
    "namespaceId": NS,
    "sourceSubType": "RDF_SPARQL",
    "queryable": True,
    "graphClusterClaim": "GRAPHCLUSTER#us-east-1#db",
    "configuration": json.dumps(
        {
            "store": "neptune",
            "dataEndpoint": "db.cluster-abc.us-east-1.neptune.amazonaws.com",
            "dataNamedGraph": DATA_GRAPH,
        }
    ),
}
_HINT = re.compile(r"<[^>]*QueryHints#Query> <[^>]*QueryHints#queryTimeout> \d+ \.")


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Endpoint:
    """The data endpoint over the demo graph (Neptune's timeout hint stripped, rdflib has none); records each query."""

    def __init__(self) -> None:
        self.dataset = rdflib.Dataset()
        self.graph = self.dataset.graph(rdflib.URIRef(DATA_GRAPH))
        self.graph.parse(FIXTURES / "affinity_graph.nt", format="nt")
        self.queries: list[str] = []
        self.error: Exception | None = None

    async def query(self, sparql: str, *, max_results: int = 1000) -> list[dict[str, Any]]:
        self.queries.append(sparql)
        if self.error is not None:
            raise self.error
        previous, rdflib.plugins.sparql.SPARQL_LOAD_GRAPHS = rdflib.plugins.sparql.SPARQL_LOAD_GRAPHS, False
        try:
            rows = self.dataset.query(_HINT.sub("", sparql))
            return [{str(k): str(v) for k, v in row.asdict().items()} for row in rows][:max_results]
        finally:
            rdflib.plugins.sparql.SPARQL_LOAD_GRAPHS = previous

    async def close(self) -> None:
        return None

    def untype(self, cls: str) -> None:
        for node in list(self.graph.subjects(RDF_TYPE, rdflib.URIRef(SCHEMA + cls))):
            self.graph.remove((node, RDF_TYPE, rdflib.URIRef(SCHEMA + cls)))


def _reader(endpoint: _Endpoint, clock: _Clock | None = None, **kwargs: Any) -> GraphValueReader:
    registry = MagicMock()
    registry.get_source = AsyncMock(return_value=SOURCE)
    registry.get_graph_cluster_claim = AsyncMock(return_value={"namespaceId": NS})
    return GraphValueReader(
        registry,
        client_cache=SparqlClientCache(factory=lambda config: endpoint),
        time_fn=clock or _Clock(),
        **kwargs,
    )


def _read(segment: str, catalog: dict[str, Any] = CATALOG) -> Any:
    return next(r for r in value_reads(CatalogBody.decode(catalog).segments(NS)) if r.segment == segment)


def _is_class_read(sparql: str) -> bool:
    return f"<{RDF_TYPE}> <{SCHEMA}" in sparql or f"<{RDF_TYPE}>/<{rdflib.RDFS.subClassOf}>* <{SCHEMA}" in sparql


def _walk(node: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(node, dict):
        out.append(node)
        for v in node.values():
            out.extend(_walk(v))
    elif isinstance(node, list):
        for v in node:
            out.extend(_walk(v))
    return out


def test_the_class_read_names_the_class_and_passes_the_firewall() -> None:
    read = _read("networkAffinity")
    assert read.class_query is not None and f"<{SCHEMA}Network>" in read.class_query
    safe = SPARQLFirewall().check(read.class_query, named_graph=DATA_GRAPH, max_results=100, query_timeout_ms=5000)
    assert f"FROM <{DATA_GRAPH}>" in safe.sparql and safe.limit == 100 and "queryTimeout> 5000" in safe.sparql


async def test_values_are_read_from_the_class_when_it_has_typed_nodes() -> None:
    endpoint = _Endpoint()
    rows, complete = await _reader(endpoint).values(NS, "affinity_graph", [_read("networkAffinity")])
    assert complete and {iri for iri, _ in rows["networkAffinity"]} == {
        f"{ID}network/{n}" for n in ("newsone", "dramahouse", "sportsnet")
    }
    (query,) = endpoint.queries
    assert _is_class_read(query)


async def test_a_class_member_no_fact_names_is_still_a_value() -> None:
    # The class read is the class's members, not only the members some fact reaches.
    endpoint = _Endpoint()
    endpoint.graph.add((rdflib.URIRef(f"{ID}network/quietone"), RDF_TYPE, rdflib.URIRef(SCHEMA + "Network")))
    rows, _ = await _reader(endpoint).values(NS, "affinity_graph", [_read("networkAffinity")])
    assert f"{ID}network/quietone" in {iri for iri, _ in rows["networkAffinity"]}


async def test_the_fallback_reads_the_pattern_only_when_the_class_is_empty() -> None:
    endpoint = _Endpoint()
    endpoint.untype("Network")
    with capture_logs() as logs:
        rows, complete = await _reader(endpoint).values(NS, "affinity_graph", [_read("networkAffinity")])
    assert complete and f"{ID}network/sportsnet" in {iri for iri, _ in rows["networkAffinity"]}
    first, second = endpoint.queries
    assert _is_class_read(first) and not _is_class_read(second)
    first_read, done = [e for e in logs if e["event"] == "governed_tier1_value_read"]
    assert (first_read["path"], first_read["rows"]) == ("class", 0)
    assert done["path"] == "fallback" and done["values"] == len(rows["networkAffinity"]) and "duration_ms" in done


async def test_a_read_records_its_path_rows_and_duration() -> None:
    with capture_logs() as logs:
        await _reader(_Endpoint()).values(NS, "affinity_graph", [_read("networkAffinity")])
    (done,) = [e for e in logs if e["event"] == "governed_tier1_value_read"]
    assert (done["path"], done["rows"], done["values"], done["capped"]) == ("class", 3, 3, False)
    assert done["duration_ms"] >= 0


async def test_a_read_without_a_class_query_reads_the_pattern_alone() -> None:
    # The model requires entityClass on an entity parameter; a read built without one still has its pattern.
    endpoint = _Endpoint()
    read = dataclasses.replace(_read("networkAffinity"), class_query=None)
    rows, _ = await _reader(endpoint).values(NS, "affinity_graph", [read])
    (query,) = endpoint.queries
    assert not _is_class_read(query) and rows["networkAffinity"]


def test_declared_values_issue_no_read() -> None:
    catalog = json.loads(json.dumps(CATALOG))
    for item in _walk(catalog):
        if item.get("name") == "networkAffinity":
            for p in item.get("parameters", []):
                if p.get("type") == "entity":
                    p["allowedValues"] = [f"{ID}network/newsone"]
    assert "networkAffinity" not in {r.segment for r in value_reads(CatalogBody.decode(catalog).segments(NS))}


async def test_a_failing_read_backs_off_on_a_growing_capped_delay() -> None:
    endpoint, clock = _Endpoint(), _Clock()
    endpoint.error = TimeoutError()
    reader = _reader(endpoint, clock, retry_base_s=30.0, retry_max_s=200.0)
    read = _read("networkAffinity")
    attempts: list[float] = []
    for _ in range(600):  # ten minutes, one ask a second
        before = len(endpoint.queries)
        _, complete = await reader.values(NS, "affinity_graph", [read])
        assert not complete
        if len(endpoint.queries) > before:
            attempts.append(clock.now)
        clock.now += 1.0
    delays = [b - a for a, b in zip(attempts, attempts[1:], strict=False)]
    assert delays == [30.0, 60.0, 120.0, 200.0]
    assert all(_is_class_read(q) for q in endpoint.queries)  # a failed class read does not fall back to the scan


async def test_an_empty_read_backs_off_too() -> None:
    endpoint, clock = _Endpoint(), _Clock()
    reader = _reader(endpoint, clock, retry_base_s=30.0, retry_max_s=600.0, ttl_s=3600.0)
    read = _read("networkAffinity")
    endpoint.untype("Network")
    endpoint.graph.remove((None, rdflib.URIRef(SCHEMA + "target"), None))
    await reader.values(NS, "affinity_graph", [read])
    assert len(endpoint.queries) == 2  # class, then fallback, both empty
    clock.now += 29.0
    await reader.values(NS, "affinity_graph", [read])
    assert len(endpoint.queries) == 2
    clock.now += 1.0
    await reader.values(NS, "affinity_graph", [read])
    assert len(endpoint.queries) == 4
    clock.now += 59.0
    await reader.values(NS, "affinity_graph", [read])
    assert len(endpoint.queries) == 4


async def test_a_successful_read_is_kept_for_the_value_ttl_and_a_success_resets_the_backoff() -> None:
    endpoint, clock = _Endpoint(), _Clock()
    reader = _reader(endpoint, clock, retry_base_s=30.0, retry_max_s=600.0, ttl_s=3600.0)
    read = _read("networkAffinity")
    endpoint.error = TimeoutError()
    await reader.values(NS, "affinity_graph", [read])
    clock.now += 30.0
    await reader.values(NS, "affinity_graph", [read])  # second strike: next try in 60 s
    endpoint.error = None
    clock.now += 60.0
    rows, complete = await reader.values(NS, "affinity_graph", [read])
    assert complete and rows["networkAffinity"] and len(endpoint.queries) == 3
    clock.now += 3599.0
    await reader.values(NS, "affinity_graph", [read])
    assert len(endpoint.queries) == 3
    clock.now += 1.0
    endpoint.error = TimeoutError()
    await reader.values(NS, "affinity_graph", [read])
    clock.now += 30.0  # strikes restarted at one: the base delay again
    await reader.values(NS, "affinity_graph", [read])
    assert len(endpoint.queries) == 5


async def test_more_values_than_the_old_cap_are_all_read() -> None:
    endpoint = _Endpoint()
    for i in range(1200):
        node = rdflib.URIRef(f"{ID}network/n{i:04d}")
        endpoint.graph.add((node, RDF_TYPE, rdflib.URIRef(SCHEMA + "Network")))
        endpoint.graph.add((node, rdflib.URIRef(RDFS_LABEL), rdflib.Literal(f"Net {i:04d}")))
    with capture_logs() as logs:
        rows, complete = await _reader(endpoint).values(NS, "affinity_graph", [_read("networkAffinity")])
    assert complete and len(rows["networkAffinity"]) == 1203
    assert not [e for e in logs if e["event"] == "governed_tier1_value_read_capped"]


async def test_a_read_past_the_cap_is_logged_binds_none_and_is_incomplete() -> None:
    endpoint = _Endpoint()
    reader = _reader(endpoint, limit=2)
    read = _read("networkAffinity")
    with capture_logs() as logs:
        rows, complete = await reader.values(NS, "affinity_graph", [read])
    assert rows["networkAffinity"] == () and not complete
    (capped,) = [e for e in logs if e["event"] == "governed_tier1_value_read_capped"]
    assert capped["cap"] == 2 and capped["path"] == "class" and capped["log_level"] == "warning"
    assert reader.notes(NS, "affinity_graph", [read]) == {
        "networkAffinity": "values for network exceed SERVE_GRAPH_VALUE_LIMIT (2)"
    }


async def test_a_class_of_exactly_the_cap_is_not_capped_however_many_labels() -> None:
    # Three networks, each named twice: six rows, three values; the cap counts values.
    endpoint = _Endpoint()
    for node in set(endpoint.graph.subjects(RDF_TYPE, rdflib.URIRef(SCHEMA + "Network"))):
        endpoint.graph.add((node, rdflib.URIRef(RDFS_LABEL), rdflib.Literal(f"{node} a")))
        endpoint.graph.add((node, rdflib.URIRef(RDFS_LABEL), rdflib.Literal(f"{node} b")))
    rows, complete = await _reader(endpoint, limit=3).values(NS, "affinity_graph", [_read("networkAffinity")])
    assert complete and len({iri for iri, _ in rows["networkAffinity"]}) == 3


async def test_the_class_read_is_the_plain_type_by_default() -> None:
    # The plain form is the one timed on a full-size graph; the subclass path is opt-in.
    endpoint = _Endpoint()
    sub = rdflib.URIRef(SCHEMA + "SportsNetwork")
    endpoint.graph.add((sub, rdflib.RDFS.subClassOf, rdflib.URIRef(SCHEMA + "Network")))
    endpoint.graph.add((rdflib.URIRef(f"{ID}network/racing"), RDF_TYPE, sub))
    rows, _ = await _reader(endpoint).values(NS, "affinity_graph", [_read("networkAffinity")])
    (query,) = endpoint.queries
    assert f"<{RDF_TYPE}> <{SCHEMA}Network>" in query and "subClassOf" not in query
    assert f"{ID}network/racing" not in {iri for iri, _ in rows["networkAffinity"]}


async def test_a_member_of_a_subclass_is_a_value_of_the_class_when_subclasses_are_on(monkeypatch) -> None:
    monkeypatch.setenv("SERVE_GRAPH_VALUE_SUBCLASSES", "true")
    endpoint = _Endpoint()
    sub = rdflib.URIRef(SCHEMA + "SportsNetwork")
    endpoint.graph.add((sub, rdflib.RDFS.subClassOf, rdflib.URIRef(SCHEMA + "Network")))
    endpoint.graph.add((rdflib.URIRef(f"{ID}network/racing"), RDF_TYPE, sub))
    rows, _ = await _reader(endpoint).values(NS, "affinity_graph", [_read("networkAffinity")])
    assert f"{ID}network/racing" in {iri for iri, _ in rows["networkAffinity"]}
    (query,) = endpoint.queries
    assert f"<{RDF_TYPE}>/<{rdflib.RDFS.subClassOf}>* <{SCHEMA}Network>" in query


async def test_a_failed_reread_keeps_serving_the_previous_values() -> None:
    endpoint, clock = _Endpoint(), _Clock()
    reader = _reader(endpoint, clock, ttl_s=3600.0, retry_base_s=30.0)
    read = _read("networkAffinity")
    first, _ = await reader.values(NS, "affinity_graph", [read])
    clock.now += 3600.0
    endpoint.error = TimeoutError()
    with capture_logs() as logs:
        rows, complete = await reader.values(NS, "affinity_graph", [read])
    assert complete and rows == first and len(endpoint.queries) == 2
    (backoff,) = [e for e in logs if e["event"] == "governed_tier1_value_read_backoff"]
    assert backoff["stale"] is True and backoff["retry_in_s"] == 30.0
    clock.now += 10.0
    rows, complete = await reader.values(NS, "affinity_graph", [read])
    assert complete and rows == first and len(endpoint.queries) == 2


class _Deadline:
    def __init__(self, remaining: float) -> None:
        self.remaining = remaining

    def remaining_s(self) -> float:
        return self.remaining


async def test_a_short_deadline_skips_the_read_and_records_no_miss() -> None:
    endpoint, clock = _Endpoint(), _Clock()
    reader = _reader(endpoint, clock, timeout_s=20.0)
    read = _read("networkAffinity")
    rows, complete = await reader.values(NS, "affinity_graph", [read], _Deadline(5.0))
    assert endpoint.queries == [] and not complete and rows["networkAffinity"] == ()
    rows, complete = await reader.values(NS, "affinity_graph", [read], _Deadline(60.0))  # still due, read at once
    assert len(endpoint.queries) == 1 and complete and rows["networkAffinity"]


async def test_each_read_carries_the_stores_own_timeout() -> None:
    endpoint = _Endpoint()
    await _reader(endpoint, timeout_s=20.0).values(NS, "affinity_graph", [_read("networkAffinity")])
    (query,) = endpoint.queries
    assert "QueryHints#queryTimeout> 20000" in query


async def test_a_success_is_kept_an_hour_by_default() -> None:
    assert graph_values.VALUE_TTL_S == 3600.0
    endpoint, clock = _Endpoint(), _Clock()
    reader = _reader(endpoint, clock)
    read = _read("networkAffinity")
    await reader.values(NS, "affinity_graph", [read])
    clock.now += 3599.0
    await reader.values(NS, "affinity_graph", [read])
    assert len(endpoint.queries) == 1
    clock.now += 1.0
    await reader.values(NS, "affinity_graph", [read])
    assert len(endpoint.queries) == 2


async def test_a_registry_miss_after_a_success_keeps_serving_the_previous_values() -> None:
    endpoint, clock = _Endpoint(), _Clock()
    reader = _reader(endpoint, clock, ttl_s=3600.0, retry_base_s=30.0)
    read = _read("networkAffinity")
    first, _ = await reader.values(NS, "affinity_graph", [read])
    clock.now += 3600.0
    reader._sources.get_source = AsyncMock(side_effect=RuntimeError("registry down"))
    with capture_logs() as logs:
        rows, complete = await reader.values(NS, "affinity_graph", [read])
    assert complete and rows == first
    (backoff,) = [e for e in logs if e["event"] == "governed_tier1_value_read_backoff"]
    assert backoff["stale"] is True and backoff["outcome"] == "no_source"


async def test_stale_values_are_served_only_up_to_the_stale_ttl_since_the_last_success() -> None:
    endpoint, clock = _Endpoint(), _Clock()
    reader = _reader(endpoint, clock, ttl_s=3600.0, retry_base_s=30.0, retry_max_s=1800.0, stale_ttl_s=14400.0)
    read = _read("networkAffinity")
    succeeded = clock.now
    first = (await reader.values(NS, "affinity_graph", [read]))[0]["networkAffinity"]
    assert first
    endpoint.graph.remove((None, None, None))  # the class and its facts are gone
    served: list[tuple[float, bool]] = []
    with capture_logs() as logs:
        while clock.now < succeeded + 20000.0:
            clock.now += 60.0
            rows, _ = await reader.values(NS, "affinity_graph", [read])
            served.append((clock.now - succeeded, rows["networkAffinity"] == first))
    assert all(kept for age, kept in served if age < 14400.0)
    assert not any(kept for age, kept in served if age >= 14400.0)
    assert len([e for e in logs if e["event"] == "governed_tier1_value_read_stale_expired"]) == 1
