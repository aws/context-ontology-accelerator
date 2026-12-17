# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed Tier 1 over a graph whose segments take member IRIs (``entity`` parameters), on the affinity demo.

The values are read from the view's own graph source, one firewall-checked SELECT per segment, and a question naming
one by its label or local name is sent as the member IRI. A surface two IRIs share names neither; a failed read binds
no value and is retried, not cached with the catalog.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import rdflib
import rdflib.plugins.sparql
from coa_serve.clients.sparql_clients import SparqlClientCache
from coa_serve.models import InvokeRequest
from coa_serve.tier1.governed_route import GovernedCatalogReader, GovernedTier1
from coa_serve.tier1.graph_values import RDFS_LABEL, VALUE_LIMIT, GraphValueReader, value_reads
from coa_serve.tier1.matcher.llm import LLMMatcher, ProposedIntent
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.tier1.matcher_catalog import CatalogBody, matcher_view
from coa_serve.tier1.metric_types import Op, ParamType
from coa_serve.tier2.sparql.firewall import SPARQLFirewall
from coa_serve.trace import TraceCollector

from .metric_route_stub import route_client

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).parents[1] / "fixtures" / "graph_tier1"
CATALOG = json.loads((FIXTURES / "affinity_governed_catalog.json").read_text())
NS = "224f8966-246c-4d6f-beba-d601478660ee"
API = "https://abc123def4.execute-api.us-east-1.amazonaws.com/prod/"
TOKEN = "Bearer caller-token"
DATA_GRAPH = "https://example.test/affinity/graph"
ID = "https://example.test/affinity/id/"
CLAIM = "GRAPHCLUSTER#us-east-1#db"
SOURCE = {
    "sourceId": "affinity_graph",
    "namespaceId": NS,
    "sourceSubType": "RDF_SPARQL",
    "queryable": True,
    "graphClusterClaim": CLAIM,
    "configuration": json.dumps(
        {
            "store": "neptune",
            "dataEndpoint": "db.cluster-abc.us-east-1.neptune.amazonaws.com",
            "dataNamedGraph": DATA_GRAPH,
        }
    ),
}
# Neptune's own timeout hint on each value read: rdflib reads it as a pattern that matches nothing.
_HINT = re.compile(r"<[^>]*QueryHints#Query> <[^>]*QueryHints#queryTimeout> \d+ \.")


def _graph() -> rdflib.Dataset:
    dataset = rdflib.Dataset()
    dataset.graph(rdflib.URIRef(DATA_GRAPH)).parse(FIXTURES / "affinity_graph.nt", format="nt")
    return dataset


class _Endpoint:
    """The graph source's data endpoint: evaluates each query on the demo graph and records it."""

    def __init__(self) -> None:
        self.dataset = _graph()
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


class _Route:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.catalog_reads = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.catalog_reads += 1
            return httpx.Response(200, json=CATALOG)
        self.calls.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "ok", "value": 3, "answerExecutions": 1})


def _tier1(
    route: _Route,
    endpoint: _Endpoint,
    source: dict[str, Any] | None = SOURCE,
    matcher: Any = None,
    claim_namespace: str = NS,
    **value_options: Any,
) -> GovernedTier1:
    client = route_client(route, API)
    registry = MagicMock()
    registry.get_source = AsyncMock(return_value=source or {})
    registry.get_graph_cluster_claim = AsyncMock(return_value={"namespaceId": claim_namespace})
    values = GraphValueReader(
        registry, client_cache=SparqlClientCache(factory=lambda config: endpoint), **value_options
    )
    return GovernedTier1(client, GovernedCatalogReader(client, values), matcher or SpacyMatcher())


async def _ask(tier1: GovernedTier1, question: str) -> TraceCollector:
    trace = TraceCollector()
    await tier1.resolve(InvokeRequest(query=question, namespace=NS), TOKEN, trace)
    return trace


def _segments() -> list[Any]:
    return CatalogBody.decode(CATALOG).segments(NS)


def test_each_entity_segment_is_read_once_through_the_firewall() -> None:
    reads = value_reads(_segments())
    assert sorted((r.segment, r.parameter) for r in reads) == [
        ("appAffinity", "app"),
        ("appAffinityAtLeast", "app"),
        ("brandAffinity", "brand"),
        ("genreAffinity", "genre"),
        ("networkAffinity", "network"),
    ]
    for read in reads:
        safe = SPARQLFirewall().check(
            read.query, named_graph=DATA_GRAPH, max_results=VALUE_LIMIT, query_timeout_ms=5000
        )
        # The segment's own FILTERs are dropped; the only FILTER is the label's, over the bound value's label.
        assert f"FROM <{DATA_GRAPH}>" in safe.sparql and read.query.count("FILTER") == 1


@pytest.mark.parametrize(
    ("question", "segment", "params", "read"),
    [
        (
            "how many housemates have app affinity for shortclips",
            "appAffinity",
            {"app": f"{ID}app/shortclips"},
            "count",
        ),
        ("housemates with a brand affinity for citycars", "brandAffinity", {"brand": f"{ID}brand/citycars"}, "members"),
        (
            "housemates with an affinity for the sportsnet network",
            "networkAffinity",
            {"network": f"{ID}network/sportsnet"},
            "members",
        ),
    ],
    ids=["count-local-name", "members-brand", "class-word"],
)
async def test_a_named_value_is_sent_as_its_member_iri(question: str, segment: str, params: dict, read: str) -> None:
    route = _Route()
    await _ask(_tier1(route, _Endpoint()), question)
    (call,) = route.calls
    assert call["segments"] == [{"segment": segment, "params": params}]
    assert call.get("read") == read


async def test_a_grouped_question_names_the_member_dimension() -> None:
    route = _Route()
    await _ask(_tier1(route, _Endpoint()), "count housemates in each dma with genre affinity for comedy")
    assert route.calls == [
        {
            "entity": "housemate",
            "segments": [{"segment": "genreAffinity", "params": {"genre": f"{ID}genre/comedy"}}],
            "metrics": ["member_count"],
            "groupBy": [{"field": "housemates.dma"}],
        }
    ]


async def test_values_are_read_once_and_cached() -> None:
    route, endpoint = _Route(), _Endpoint()
    tier1 = _tier1(route, endpoint)
    await _ask(tier1, "housemates with a brand affinity for citycars")
    await _ask(tier1, "how many housemates have app affinity for shortclips")
    assert len(endpoint.queries) == len(value_reads(_segments())) and route.catalog_reads == 1


async def test_a_failed_read_binds_no_value_and_is_not_cached_with_the_catalog() -> None:
    route, endpoint = _Route(), _Endpoint()
    endpoint.error = TimeoutError()
    now = [1000.0]
    tier1 = _tier1(route, endpoint, time_fn=lambda: now[0], retry_base_s=10.0, retry_max_s=10.0)
    key = (NS, hashlib.sha256(TOKEN.encode()).hexdigest())
    question = "housemates with a brand affinity for citycars"
    trace = await _ask(tier1, question)
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert step.status == "declined" and route.calls == []
    first = len(endpoint.queries)
    assert first > 0 and tier1._reader._cache.get(key) is None  # an incomplete view is not cached
    await _ask(tier1, question)
    assert len(endpoint.queries) == first  # within the value back-off nothing is asked again
    now[0] += 11.0  # past the back-off
    await _ask(tier1, question)
    assert len(endpoint.queries) > first  # the values are retried
    assert route.catalog_reads == 1  # the catalog itself is not read a second time within its TTL
    assert tier1._reader._cache.get(key) is None  # still incomplete: still not cached
    endpoint.error = None
    now[0] += 100.0
    await _ask(tier1, question)
    assert tier1._reader._cache.get(key) is not None  # every value read: the view is cached


async def test_a_source_that_is_not_a_readable_graph_binds_no_value() -> None:
    route, endpoint = _Route(), _Endpoint()
    await _ask(_tier1(route, endpoint, {**SOURCE, "queryable": False}), "housemates with a brand affinity for citycars")
    assert route.calls == [] and endpoint.queries == []


@pytest.mark.parametrize(
    ("source", "claim_namespace"),
    [
        pytest.param(SOURCE, "another-namespace", id="cluster-claimed-by-another-namespace"),
        pytest.param({**SOURCE, "graphClusterClaim": None}, NS, id="no-claim-noted"),
        pytest.param({**SOURCE, "status": "DELETING"}, NS, id="being-deleted"),
    ],
)
async def test_a_source_tier2_would_refuse_binds_no_value(source: dict[str, Any], claim_namespace: str) -> None:
    """Graph Tier 1 reads a source's cluster only as Tier 2's SPARQL strategy would."""
    route, endpoint = _Route(), _Endpoint()
    await _ask(_tier1(route, endpoint, source, claim_namespace=claim_namespace), "housemates with a brand affinity")
    assert route.calls == [] and endpoint.queries == []


def test_a_surface_two_member_iris_share_names_neither() -> None:
    read = {"brandAffinity": [(f"{ID}brand/a", "City Cars"), (f"{ID}brand/b", "City Cars"), (f"{ID}brand/c", None)]}
    view = matcher_view(CatalogBody.decode(CATALOG), NS, "housemate", read)
    assert view is not None
    assert view.segments["brandAffinity"].stored == {"a": f"{ID}brand/a", "b": f"{ID}brand/b", "c": f"{ID}brand/c"}


def test_a_surface_two_classes_claim_resolves_only_in_context() -> None:
    read = {"appAffinity": [(f"{ID}app/sportsnet", None)], "networkAffinity": [(f"{ID}network/sportsnet", None)]}
    view = matcher_view(CatalogBody.decode(CATALOG), NS, "housemate", read)
    assert view is not None
    assert view.values.resolve(["sportsnet"]) is None
    assert view.values.resolve_as(["sportsnet"], "Network") is not None


async def test_a_read_past_the_cap_binds_no_value_and_says_why() -> None:
    # A name shared by a member inside the cap and one past it would bind the first: with part of the values, none.
    # The decline names the cap, not only the unrecognised word.
    route, endpoint = _Route(), _Endpoint()
    real = endpoint.query

    async def capped(sparql: str, *, max_results: int = 1000) -> list[dict[str, Any]]:
        if "brand" not in sparql:
            return await real(sparql, max_results=max_results)
        return [{"brand": f"{ID}brand/b{i}"} for i in range(VALUE_LIMIT + 1)]

    endpoint.query = capped  # type: ignore[method-assign]
    trace = await _ask(_tier1(route, endpoint), "housemates with a brand affinity for citycars")
    assert route.calls == []
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert "values for brand exceed SERVE_GRAPH_VALUE_LIMIT" in step.detail["reason"]
    await _ask(_tier1(route, endpoint), "how many housemates have app affinity for shortclips")
    assert route.calls and route.calls[0]["segments"][0]["segment"] == "appAffinity"


SAMPLES = json.loads((FIXTURES / "structured_samples.json").read_text())["samples"]


class _Proposes:
    """A model stand-in that proposes one intent, whatever the question."""

    def __init__(self, intent: dict[str, Any]) -> None:
        self.intent = ProposedIntent.model_validate(intent)

    async def extract(self, question: str, catalog: object, values: object, language: str) -> ProposedIntent:
        return self.intent


def _youtube(segment: str, comparator: str, quote: str) -> dict[str, Any]:
    score = {"value": 0.8, "quote": quote, "comparator": comparator}
    return {"conditions": [{"metric": segment, "params": {"app": "youtube", "minScore": score}}], "read": "count"}


def test_a_segment_threshold_is_a_number_parameter_with_its_comparison_bounds_and_default() -> None:
    view = matcher_view(CatalogBody.decode(CATALOG), NS, "housemate", {})
    assert view is not None
    fragment = next(d.fragment for d in view.definitions if d.name == "appAffinity")
    score = fragment.parameters["minScore"]
    assert (score.type, score.minimum, score.maximum, str(score.default)) == (ParamType.NUMBER, 0.0, 1.0, "0.5")
    assert [f.op for f in fragment.filters if f.param == "minScore"] == [Op.GT]
    assert view.segments["appAffinity"].numbers == ("minScore",)


async def test_a_stated_threshold_is_sent_as_the_sample_call_sends_it() -> None:
    sample = SAMPLES[0]  # "How many housemates have a YouTube app affinity above 0.8?"
    route = _Route()
    matcher = LLMMatcher(_Proposes(_youtube("appAffinity", "gt", "above 0.8")))
    await _ask(_tier1(route, _Endpoint(), matcher=matcher), sample["question"])
    (call,) = route.calls
    assert call["segments"] == sample["request"]["segments"]


@pytest.mark.parametrize(
    ("segment", "answered"), [("appAffinity", False), ("appAffinityAtLeast", True)], ids=["gt-segment", "gte-segment"]
)
async def test_at_least_binds_only_the_segment_that_compares_at_least(segment: str, answered: bool) -> None:
    route = _Route()
    matcher = LLMMatcher(_Proposes(_youtube(segment, "gte", "at least 0.8")))
    await _ask(_tier1(route, _Endpoint(), matcher=matcher), "How many housemates have YouTube at least 0.8?")
    assert bool(route.calls) is answered


async def test_any_declines_rather_than_answer_at_the_default_threshold() -> None:
    route = _Route()
    trace = await _ask(_tier1(route, _Endpoint()), "how many housemates have any app affinity for shortclips")
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert route.calls == [] and "default" in step.detail["reason"]


@pytest.mark.parametrize("sample", SAMPLES, ids=[s["label"] for s in SAMPLES])
async def test_the_playground_samples_decline_in_the_deterministic_mode(sample: dict[str, Any]) -> None:
    # Known gap: spaCy binds no stated threshold ("above 0.8"), "or", or "fans of"; the LLM mode binds thresholds.
    # These pin today's decline so the gap stays visible until the deterministic mode reads thresholds.
    route = _Route()
    await _ask(_tier1(route, _Endpoint()), sample["question"])
    assert route.calls == []


async def test_a_value_is_named_by_rdfs_label_or_by_a_label_named_predicate() -> None:
    """A graph may name its values with ind:genreLabel-style predicates, not only rdfs:label (Tier 2 reads both)."""
    read = next(r for r in value_reads(_segments()) if r.segment == "genreAffinity")
    safe = SPARQLFirewall().check(read.query, named_graph=DATA_GRAPH, max_results=VALUE_LIMIT, query_timeout_ms=5000)
    endpoint = _Endpoint()
    graph = endpoint.dataset.graph(rdflib.URIRef(DATA_GRAPH))
    graph.add((rdflib.URIRef(f"{ID}genre/sports"), rdflib.URIRef(f"{ID}schema/genreLabel"), rdflib.Literal("Sports")))
    graph.add((rdflib.URIRef(f"{ID}genre/news"), rdflib.URIRef(RDFS_LABEL), rdflib.Literal("News", lang="en")))
    rows = await endpoint.query(safe.sparql)
    labels = {(r["genre"], r["label"]) for r in rows if r.get("label")}
    assert (f"{ID}genre/sports", "Sports") in labels
    assert (f"{ID}genre/news", "News") in labels


async def test_typed_value_without_facts_is_read_from_its_class():
    endpoint, route = _Endpoint(), _Route()
    segment = next(s for s in _segments() if s.name == "appAffinity")
    cls = next(p.entity_class for p in segment.parameters if p.name == "app")
    iri = ID + "app/futurebox"
    endpoint.dataset.graph(rdflib.URIRef(DATA_GRAPH)).add((rdflib.URIRef(iri), rdflib.RDF.type, rdflib.URIRef(cls)))
    await _ask(_tier1(route, endpoint), "how many housemates have app affinity for futurebox")
    assert route.calls and route.calls[0]["segments"][0]["params"]["app"] == iri
    assert all("?member" not in q for q in endpoint.queries)


async def test_only_a_complete_empty_class_read_falls_back_to_the_segment_pattern():
    endpoint, route = _Endpoint(), _Route()
    graph = endpoint.dataset.graph(rdflib.URIRef(DATA_GRAPH))
    segment = next(s for s in _segments() if s.name == "brandAffinity")
    cls = next(p.entity_class for p in segment.parameters if p.name == "brand")
    graph.remove((None, rdflib.RDF.type, rdflib.URIRef(cls)))
    tier1 = _tier1(route, endpoint)
    await _ask(tier1, "housemates with a brand affinity for citycars")
    assert route.calls and route.calls[0]["segments"][0]["params"]["brand"] == ID + "brand/citycars"
    assert any(f"<{cls}>" in q for q in endpoint.queries)
    assert sum("?member" in q for q in endpoint.queries) == 1
    count = len(endpoint.queries)
    await _ask(tier1, "housemates with a brand affinity for citycars")
    assert len(endpoint.queries) == count


@pytest.mark.parametrize("read_status", ["complete", "unavailable", "capped"])
async def test_an_unqualified_label_requires_complete_competing_classes(read_status: str, monkeypatch) -> None:
    route, endpoint = _Route(), _Endpoint()

    async def read(sparql: str, **_) -> list[dict[str, str]]:
        if "SELECT DISTINCT ?app " in sparql:
            return [{"app": ID + "app/orange", "label": "Orange"}]
        if "SELECT DISTINCT ?brand " in sparql:
            if read_status == "unavailable":
                raise TimeoutError
            count = VALUE_LIMIT + 1 if read_status == "capped" else 1
            return [{"brand": ID + "brand/orange", "label": "Orange"}] * count
        return []

    for segment in CATALOG["segments"]:
        if segment["name"] in {"appAffinity", "brandAffinity"}:
            monkeypatch.setitem(segment, "matching", {"triggers": ["fans of"]})
    endpoint.query = read  # type: ignore[method-assign]
    tier1 = _tier1(route, endpoint)
    await _ask(tier1, "give me fans of Orange")
    assert route.calls == []
    await _ask(tier1, "how many housemates have app affinity for Orange?")
    assert [c["segments"] for c in route.calls] == [[{"segment": "appAffinity", "params": {"app": ID + "app/orange"}}]]


async def test_a_value_is_also_named_by_its_alt_hidden_and_short_labels() -> None:
    """A short form is authored on the node (skos:altLabel, skos:hiddenLabel, a shortLabel predicate), then read."""
    read = next(r for r in value_reads(_segments()) if r.segment == "genreAffinity")
    safe = SPARQLFirewall().check(read.query, named_graph=DATA_GRAPH, max_results=VALUE_LIMIT, query_timeout_ms=5000)
    endpoint = _Endpoint()
    graph = endpoint.dataset.graph(rdflib.URIRef(DATA_GRAPH))
    skos = "http://www.w3.org/2004/02/skos/core#"
    node = rdflib.URIRef(f"{ID}genre/sports")
    graph.add((node, rdflib.URIRef(f"{skos}altLabel"), rdflib.Literal("Athletics")))
    graph.add((node, rdflib.URIRef(f"{skos}hiddenLabel"), rdflib.Literal("Sportz")))
    graph.add((node, rdflib.URIRef(f"{ID}schema/shortLabel"), rdflib.Literal("SPT")))
    graph.add((node, rdflib.URIRef(f"{ID}schema/note"), rdflib.Literal("not a label")))
    rows = await endpoint.query(safe.sparql)
    labels = {r["label"] for r in rows if r.get("genre") == str(node) and r.get("label")}
    assert {"Athletics", "Sportz", "SPT"} <= labels
    assert "not a label" not in labels
    assert f"<{skos}altLabel>" in read.query and f"<{skos}hiddenLabel>" in read.query


def _genre_view(rows: list[tuple[str, str | None]]) -> Any:
    view = matcher_view(CatalogBody.decode(CATALOG), NS, "housemate", {"genreAffinity": rows})
    assert view is not None
    return view


def test_a_short_form_read_as_a_label_binds_the_same_member_as_the_name() -> None:
    iri = f"{ID}genre/dance"
    view = _genre_view([(iri, "Electronic Dance Music (EDM)"), (iri, "EDM")])
    stored = view.segments["genreAffinity"].stored
    assert stored["edm"] == stored["electronic dance music (edm)"] == iri
    assert view.values.resolve(["edm"]) is not None


def test_the_same_short_form_without_a_label_on_the_node_binds_nothing() -> None:
    view = _genre_view([(f"{ID}genre/dance", "Electronic Dance Music (EDM)")])
    assert "edm" not in view.segments["genreAffinity"].stored
    assert view.values.resolve(["edm"]) is None


def test_a_value_read_takes_what_a_customer_s_class_holds_and_the_cap_on_model_queries_stays() -> None:
    """A class of tens of thousands of members is read whole; a query a model writes is still capped at 10,000."""
    from coa_serve.clients.limits import DEFAULT_MAX_RESULTS
    from coa_serve.tier1.graph_values import ROW_LIMIT

    assert VALUE_LIMIT >= 50_000 and ROW_LIMIT >= 100_000 and VALUE_LIMIT < ROW_LIMIT
    reader = GraphValueReader(MagicMock())
    assert (
        reader._firewall.check("SELECT ?s WHERE { ?s ?p ?o }", named_graph=DATA_GRAPH, max_results=ROW_LIMIT).limit
        == ROW_LIMIT
    )
    assert (
        SPARQLFirewall().check("SELECT ?s WHERE { ?s ?p ?o }", named_graph=DATA_GRAPH, max_results=ROW_LIMIT).limit
        == DEFAULT_MAX_RESULTS
    )


def test_the_default_byte_cap_holds_a_full_value_read_of_indented_rows() -> None:
    """100,000 rows of a URI and a language-tagged label, as an indented SPARQL JSON answer, fit the body cap."""
    from coa_serve.clients.sparql_clients import MAX_RESPONSE_BYTES
    from coa_serve.tier1.graph_values import ROW_LIMIT

    row = {
        "brand": {"type": "uri", "value": "http://example.com/data/identity/v1/brand/0123456789abcdef0123"},
        "label": {"type": "literal", "xml:lang": "en", "value": "A fairly long brand label of forty chars"},
    }
    body = json.dumps({"head": {"vars": ["brand", "label"]}, "results": {"bindings": [row] * ROW_LIMIT}}, indent=2)
    assert len(body.encode()) < MAX_RESPONSE_BYTES / 1.2, "the cap keeps a margin over a full read"


async def test_value_reads_in_flight_stay_within_the_bound() -> None:
    import asyncio

    from coa_serve.tier1 import graph_values

    reader = GraphValueReader(MagicMock())
    live = peak = 0

    async def slow(*_a: Any, **_k: Any) -> Any:
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await asyncio.sleep(0.01)
        live -= 1
        return graph_values._Outcome(())

    reader._read = slow  # type: ignore[method-assign]
    reads = [object() for _ in range(8)]
    await asyncio.gather(*(reader._bounded("N", "src", MagicMock(), r) for r in reads))
    assert peak == graph_values.MAX_CONCURRENT_READS == 2


def test_a_lowered_row_limit_lowers_the_value_limit_below_it(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    from coa_serve.tier1 import graph_values

    monkeypatch.setenv("SERVE_GRAPH_VALUE_ROW_LIMIT", "20000")
    monkeypatch.setenv("SERVE_GRAPH_VALUE_LIMIT", "90000")
    try:
        reloaded = importlib.reload(graph_values)
        assert reloaded.ROW_LIMIT == 20_000 and reloaded.VALUE_LIMIT == 19_999
        monkeypatch.setenv("SERVE_GRAPH_VALUE_ROW_LIMIT", "100")
        assert importlib.reload(graph_values).ROW_LIMIT == 10_000, "never below the cap on a model-written query"
    finally:
        monkeypatch.undo()
        importlib.reload(graph_values)


async def test_a_rest_request_still_reads_values_at_the_default_timeout() -> None:
    """A request whose deadline leaves less than the read timeout reads nothing, and a REST call (API Gateway ends it
    at 29 s) has about 28 s: the default read timeout must fit inside that, or every REST request skips its reads."""
    from coa_serve.deadline import Deadline

    endpoint = _Endpoint()
    registry = MagicMock()
    registry.get_source = AsyncMock(return_value=SOURCE)
    registry.get_graph_cluster_claim = AsyncMock(return_value={"namespaceId": NS})
    reader = GraphValueReader(registry, client_cache=SparqlClientCache(factory=lambda config: endpoint))
    reads = [r for r in value_reads(_segments()) if r.segment == "genreAffinity"]
    await reader.values(NS, "affinity_graph", reads, Deadline.from_budget(28.0))
    assert endpoint.queries, "the read was deferred: the default value-read timeout exceeds a REST request's budget"
