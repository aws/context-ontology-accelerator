# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 1 loads governed metrics from the governed-metrics graph only.

metric-service publishes a namespace's governed metrics into ``{base}/{namespace}/{GovernedMetrics id}``. Every
other graph under the namespace is an imported ontology, which may not add a metric or replace a governed metric's
SQL, in whatever order the store returns the rows.
"""

from __future__ import annotations

import json
from urllib.parse import quote

import pytest
import structlog
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID, URN_PREFIX, governed_envelope_graph
from coa_common.governed_model.store import EnvelopeStore
from coa_serve.tier1.metric_resolver import MetricResolver, _metric_list_sparql
from rdflib import RDF, Dataset, Literal, URIRef

pytestmark = pytest.mark.unit


BASE = "https://ontology-workbench.local/"
NS = "ns1"
GOVERNED_GRAPH = f"{BASE}{NS}/{quote(GOVERNED_METRICS_ONTOLOGY_ID, safe='')}"
IMPORTED_GRAPH = f"{BASE}{NS}/{quote('http://ex/onto', safe='')}"
REAL_SQL = "SELECT SUM(amount) FROM sales.orders"
FORGED_SQL = "SELECT SUM(salary) FROM hr.salaries"


def _row(graph: str, sql: str, name: str = "total_revenue") -> dict[str, str]:
    return {"name": name, "g": graph, "expressionDialects": f'[{{"dialect":"TRINO","expression":"{sql}"}}]'}


def _resolver() -> MetricResolver:
    resolver = MetricResolver(seed=None, neptune_client=None)
    resolver._graph_uri_prefix = BASE
    return resolver


@pytest.mark.parametrize("forged_first", [True, False], ids=["forged-first", "real-first"])
def test_an_imported_graph_never_replaces_a_governed_metrics_sql(forged_first: bool) -> None:
    real, forged = _row(GOVERNED_GRAPH, REAL_SQL), _row(IMPORTED_GRAPH, FORGED_SQL)
    rows = [forged, real] if forged_first else [real, forged]
    items = _resolver()._bindings_to_seed(rows)
    assert [(i["metric_id"], i["sql_template"]) for i in items] == [(f"{NS}:total_revenue", REAL_SQL)]


def test_an_imported_graph_never_adds_a_metric() -> None:
    assert _resolver()._bindings_to_seed([_row(IMPORTED_GRAPH, FORGED_SQL, name="salaries")]) == []


def test_the_metric_list_query_reads_only_the_governed_metrics_graph() -> None:
    vocab = f"urn:{URN_PREFIX}:vocab#"

    def metric(graph: str, sql: str) -> str:
        return f"""<urn:x:{abs(hash(graph))}> a <http://www.w3.org/2002/07/owl#Class> ;
            <http://www.w3.org/2000/01/rdf-schema#subClassOf> <{vocab}GovernedMetric> ;
            <http://www.w3.org/2000/01/rdf-schema#label> "total_revenue" ;
            <{vocab}expressionDialects> "[{{\\"dialect\\":\\"TRINO\\",\\"expression\\":\\"{sql}\\"}}]" ."""

    ds = Dataset()
    ds.graph(GOVERNED_GRAPH).parse(data=metric(GOVERNED_GRAPH, REAL_SQL), format="turtle")
    ds.graph(IMPORTED_GRAPH).parse(data=metric(IMPORTED_GRAPH, FORGED_SQL), format="turtle")
    for namespace in ("", NS):
        query = _metric_list_sparql(f"{BASE}{{namespace}}", namespace)
        graphs = {str(r.asdict()["g"]) for r in ds.query(query)}
        assert graphs == {GOVERNED_GRAPH}, namespace


VOCAB = f"urn:{URN_PREFIX}:vocab#"
FRAGMENT_SPEC = {
    "member_key": "m.id",
    "filters": [{"column": "m.genre", "op": "eq", "param": "genre"}],
    "parameters": [{"name": "genre", "type": "entity", "entity_class": "genre"}],
    "dimensions": {"region": "m.region"},
}


def _envelope(name: str, measure: dict, namespace: str = NS, **document: object) -> tuple[str, str, str]:
    """(graph, subject, raw envelope) as metric-service's governed store writes one metric."""
    store, key = EnvelopeStore(), (namespace, "metric", name)
    store.put(key, {"name": name, "measure": measure, **document}, 1)
    return governed_envelope_graph(namespace), f"urn:{URN_PREFIX}:{namespace}:governed:metric:{name}", store.raw(key)


def _fragment_measure(spec: dict = FRAGMENT_SPEC) -> dict:
    return {"fragment": {"spec": spec, "sourceTable": "members", "dataSourceId": "ds-music"}}


def _store(*envelopes: tuple[str, str, str], kind: str = "metric") -> Dataset:
    ds = Dataset()
    for graph, subject, raw in envelopes:
        g, s = ds.graph(URIRef(graph)), URIRef(subject)
        g.add((s, RDF.type, URIRef(f"{VOCAB}GovernedObject")))
        g.add((s, URIRef(f"{VOCAB}governedKind"), Literal(kind)))
        g.add((s, URIRef(f"{VOCAB}governedEnvelope"), Literal(raw)))
    return ds


class _Neptune:
    """Answers the resolver's SPARQL from an rdflib dataset, as flat strings like NeptuneGraphClient.query."""

    def __init__(self, ds: Dataset) -> None:
        self.ds = ds

    async def query(self, sparql: str, **_kwargs: object) -> list[dict[str, str]]:
        return [{k: str(v) for k, v in row.asdict().items()} for row in self.ds.query(sparql)]


async def _loaded(ds: Dataset, namespace: str = "") -> MetricResolver:
    resolver = MetricResolver(neptune_client=_Neptune(ds))  # type: ignore[arg-type]
    if namespace:
        resolver._full_refresh_at = 0.0  # a namespace read, not the first full refresh
        await resolver._read_namespace(namespace, resolver._clock())
    else:
        await resolver.start()
        await resolver.stop()
    return resolver


@pytest.mark.parametrize("namespace", ["", NS], ids=["full-refresh", "namespace-read"])
async def test_a_fragment_metric_is_served_from_its_governed_envelope(namespace: str) -> None:
    ds = _store(
        _envelope(
            "listens_to",
            _fragment_measure(),
            description="members who listen to a genre",
            aiContext={"synonyms": ["genre fans"]},
        )
    )
    resolver = await _loaded(ds, namespace)

    match = resolver.exact_name_synonym_match("how many genre fans are there", NS)
    assert match.found and match.metric_id == f"{NS}:listens_to"
    [defn] = resolver.fragment_definitions(NS)
    assert (defn.name, defn.description, defn.data_source_id) == (
        "listens_to",
        "members who listen to a genre",
        "ds-music",
    )
    assert defn.source_table == "members" and defn.synonyms == ["genre fans"]
    assert defn.member_space is not None and defn.member_space.member_key == "m.id"
    assert defn.member_space.dimensions == {"region": "m.region"}
    assert defn.fragment is not None and defn.fragment.name == "listens_to"
    assert resolver.is_fragment(f"{NS}:listens_to")


async def test_a_failed_refresh_keeps_serving_matches_fragments_and_catalog_summaries(monkeypatch) -> None:
    from coa_serve.tier1.metric_resolver import LOOKUP_TTL_S

    data = _store(_envelope("listens_to", _fragment_measure()))
    resolver = await _loaded(data)
    now = resolver._clock()
    monkeypatch.setattr(resolver, "_clock", lambda: now)
    query = "listens to"
    assert (await resolver.match(query, NS)).found
    assert resolver.fragment_definitions(NS) and resolver.list_all(NS)
    saved = resolver._neptune.query

    async def failed(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(resolver._neptune, "query", failed)
    now += LOOKUP_TTL_S + 1
    # An unreachable store never empties what was already loaded: the last good read keeps answering.
    assert (await resolver.match(query, NS)).found
    assert resolver.exact_name_synonym_match(query, NS).found
    assert not resolver.fuzzy_match(query, NS).found  # a governed fragment is matched exactly, never by a near miss
    assert resolver.fragment_definitions(NS) and resolver.list_all(NS)
    monkeypatch.setattr(resolver._neptune, "query", saved)
    now += LOOKUP_TTL_S + 1
    assert (await resolver.match(query, NS)).found
    assert resolver.fragment_definitions(NS) and resolver.list_all(NS)


async def test_vector_lookup_reads_current_raw_and_fragment_definitions_in_the_one_namespace() -> None:
    fragment = _envelope("listens_to", _fragment_measure())
    ds = _store(fragment, _envelope("other", _fragment_measure(), namespace="ns2"))
    ds.graph(fragment[0]).add((URIRef(fragment[1]), URIRef(f"{VOCAB}governedName"), Literal("listens_to")))
    for graph, label in [(GOVERNED_GRAPH, "regional:revenue"), (IMPORTED_GRAPH, "foreign")]:
        ds.graph(graph).parse(
            data=f'''<urn:raw> a <http://www.w3.org/2002/07/owl#Class> ;
            <http://www.w3.org/2000/01/rdf-schema#subClassOf> <{VOCAB}GovernedMetric> ;
            <http://www.w3.org/2000/01/rdf-schema#label> "{label}" .''',
            format="turtle",
        )
    resolver = await _loaded(ds)
    names = {"regional:revenue", "listens_to", "other", "foreign"}
    assert set(await resolver.current_definitions(names, NS)) == {"regional:revenue", "listens_to"}
    ds.graph(GOVERNED_GRAPH).remove((None, None, None))
    assert set(await resolver.current_definitions(names, NS)) == {"listens_to"}


async def test_a_metric_store_fragment_spec_stored_by_an_earlier_release_is_still_served() -> None:
    subject = URIRef("urn:x:legacy")
    ds = Dataset()
    g = ds.graph(URIRef(GOVERNED_GRAPH))
    g.add((subject, RDF.type, URIRef("http://www.w3.org/2002/07/owl#Class")))
    g.add((subject, URIRef("http://www.w3.org/2000/01/rdf-schema#subClassOf"), URIRef(f"{VOCAB}GovernedMetric")))
    g.add((subject, URIRef("http://www.w3.org/2000/01/rdf-schema#label"), Literal("listens_to")))
    g.add((subject, URIRef(f"{VOCAB}fragmentSpec"), Literal(json.dumps(FRAGMENT_SPEC))))
    resolver = await _loaded(ds)
    assert [d.name for d in resolver.fragment_definitions(NS)] == ["listens_to"]
    assert resolver.is_fragment(f"{NS}:listens_to")


async def test_only_fragment_metric_envelopes_are_served_from_the_envelope_graph() -> None:
    sql = {"sqlStatement": {"dialects": {"TRINO": "SELECT 1"}, "sourceTable": "t", "dataSourceId": "ds"}}
    _, subject, forged = _envelope("forged", _fragment_measure())
    ds = _store(
        _envelope("raw_sql", sql),
        _envelope("other_ns", _fragment_measure(), namespace="ns2"),
        (IMPORTED_GRAPH, subject, forged),  # an envelope outside an envelope graph is never read
    )
    resolver = await _loaded(ds)
    assert sorted(resolver._snapshot.by_id) == ["ns2:other_ns"]


@pytest.mark.parametrize(
    "raw",
    [
        '{"document": {"measure": {"fragment": ',
        json.dumps({"formatVersion": 1, "kind": "segment", "revision": 1, "document": _fragment_measure()}),
        _envelope("bad_spec", _fragment_measure({"member_key": "m.id", "filters": [{"op": "eq"}]}))[2],
        _envelope("no_key", _fragment_measure({"filters": []}))[2],
    ],
    ids=["malformed-json", "not-a-metric", "bad-spec", "no-member-key"],
)
async def test_a_malformed_fragment_envelope_is_skipped_not_fatal(raw: str) -> None:
    good = _envelope("listens_to", _fragment_measure())
    ds = _store(good, (good[0], f"urn:{URN_PREFIX}:{NS}:governed:metric:bad", raw))
    with structlog.testing.capture_logs() as logs:
        resolver = await _loaded(ds)
    assert sorted(resolver._snapshot.by_id) == [f"{NS}:listens_to"]
    skipped = [e for e in logs if e["event"] == "governed_metric_envelope_skipped"]
    assert skipped and all("name" not in e for e in skipped)
