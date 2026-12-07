# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 reads: the governed graph catalog from GetEvaluateCatalog, and value labels from the graph source.

The catalog fixture is the GetEvaluateCatalog body for the affinity graph demo
(``prototypes/parameterized-sparql/demo/affinity/demo_catalog.json``). The values an entity parameter takes are the
distinct bindings of that parameter in the segment's own pattern (its FILTERs dropped), read through the firewall and
evaluated here by rdflib on metric-graph's ``tests/fixtures/affinity/graph.nt``; ``affinity_values.json``
lists the target IRIs expected per class.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import rdflib
from coa_serve import structured_request
from coa_serve.deadline import Deadline
from coa_serve.tier1.graph import catalog as catalog_module
from coa_serve.tier1.graph import labels as labels_module
from coa_serve.tier1.graph.catalog import (
    CATALOG_READ_TIMEOUT_S,
    CATALOG_RETRY_TIMEOUT_S,
    GraphCatalogReader,
    parse_catalog,
)
from coa_serve.tier1.graph.labels import (
    CLASS_LIMIT,
    LABEL_LIMIT,
    RDFS_LABEL,
    SKOS_PREF_LABEL,
    GraphLabelReader,
    GraphValue,
    LabelIndex,
    value_query,
    value_surfaces,
)
from coa_serve.tier1.graph.lexicon_en import tokenize
from coa_serve.tier2.sparql.firewall import FirewallRule, UnsafeSPARQLError

from .graph_tier1_fakes import (
    API,
    CATALOG_BODY,
    DATA_GRAPH,
    HOST,
    ID,
    NAMESPACE,
    SCHEMA,
    TOKEN,
    VALUES,
    FakeEndpoint,
    Route,
    client_cache,
    graph_source,
    registry,
)

pytestmark = pytest.mark.unit

APP = SCHEMA + "App"
DEMO = Path(__file__).parents[4] / "packages/metric-graph/tests/fixtures/affinity"


def _client(route: Route) -> structured_request.EvaluateMetricsClient:
    return structured_request.EvaluateMetricsClient(API, transport=httpx.MockTransport(route))


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class TestParseCatalog:
    def test_keeps_every_graph_segment_with_its_value_class_and_threshold(self):
        catalog = parse_catalog(CATALOG_BODY)
        assert [s.name for s in catalog.segments] == [
            "appAffinity",
            "brandAffinity",
            "genreAffinity",
            "networkAffinity",
            "appAffinityAtLeast",
        ]
        app = catalog.segments[0]
        assert (app.segment_id, app.entity, app.value_parameter.name, app.value_class) == (
            "appAffinity",
            "household",
            "app",
            APP,
        )
        threshold = app.threshold_parameter
        assert (threshold.name, threshold.operator, threshold.minimum, threshold.maximum) == (
            "minScore",
            ">",
            Decimal("0"),
            Decimal("1"),
        )
        assert catalog.segments[-1].threshold_parameter.operator == ">="

    def test_renders_each_segment_body_as_sparql_text(self):
        app = parse_catalog(CATALOG_BODY).segments[0]
        assert app.sparql.splitlines() == [
            f"?member <{SCHEMA}appAffinity> ?a .",
            f"?a <{SCHEMA}target> ?app .",
            f"?a <{SCHEMA}score> ?score .",
            "FILTER (?score > ?minScore)",
        ]

    def test_entities_carry_their_group_by_dimensions(self):
        (entity,) = parse_catalog(CATALOG_BODY).entities
        assert (entity.entity_id, entity.name, entity.dimensions) == ("household", "household", ("households.dma",))

    def test_a_sql_segment_is_left_out(self):
        body = copy.deepcopy(CATALOG_BODY)
        body["segments"][0]["body"] = {
            "sql": {"predicate": {"all": [{"field": "score", "op": "GT", "value": {"param": "minScore"}}]}}
        }
        body["segments"][0]["parameters"] = [body["segments"][0]["parameters"][1]]
        assert "appAffinity" not in [s.name for s in parse_catalog(body).segments]

    def test_a_threshold_without_a_declared_operator_is_left_out(self):
        body = copy.deepcopy(CATALOG_BODY)
        del body["segments"][1]["parameters"][1]["operator"]
        body["segments"][1]["body"]["sparql"]["filters"] = []
        assert "brandAffinity" not in [s.name for s in parse_catalog(body).segments]

    def test_a_malformed_segment_is_left_out_not_raised(self):
        body = copy.deepcopy(CATALOG_BODY)
        del body["segments"][2]["body"]
        body["segments"].append("not a document")
        assert [s.name for s in parse_catalog(body).segments] == [
            "appAffinity",
            "brandAffinity",
            "networkAffinity",
            "appAffinityAtLeast",
        ]

    def test_a_body_that_is_not_a_catalog_is_empty(self):
        catalog = parse_catalog(["not", "a", "catalog"])
        assert (catalog.entities, catalog.segments) == ((), ())


class TestCatalogReader:
    async def test_reads_the_catalog_route_with_the_callers_token(self):
        route = Route()
        catalog = await GraphCatalogReader(_client(route)).read(NAMESPACE, TOKEN)
        assert catalog is not None and len(catalog.segments) == 5
        (sent,) = route.requests
        assert sent.method == "GET"
        assert str(sent.url) == f"{API}namespaces/{NAMESPACE}/evaluate-metrics/catalog"
        assert sent.headers["authorization"] == TOKEN

    async def test_cached_per_namespace_and_token_until_the_ttl(self):
        route, clock = Route(), _Clock()
        reader = GraphCatalogReader(_client(route), ttl_s=60, time_fn=clock)
        await reader.read(NAMESPACE, TOKEN)
        await reader.read(NAMESPACE, TOKEN)
        assert len(route.requests) == 1
        await reader.read(NAMESPACE, "Bearer eyJ.another.caller")
        assert len(route.requests) == 2
        clock.now = 61
        await reader.read(NAMESPACE, TOKEN)
        assert len(route.requests) == 3

    @pytest.mark.parametrize("status", [401, 403, 404])
    async def test_a_refused_read_is_none_and_not_cached(self, status):
        route = Route(catalog_status=status, catalog={"message": "no"})
        reader = GraphCatalogReader(_client(route))
        assert await reader.read(NAMESPACE, TOKEN) is None
        assert len(route.requests) == 1
        route.catalog_status, route.catalog = 200, CATALOG_BODY
        assert await reader.read(NAMESPACE, TOKEN) is not None

    @pytest.mark.parametrize(
        ("status", "level"), [(401, "warning"), (500, "warning"), (503, "warning"), (403, "info"), (404, "info")]
    )
    async def test_a_server_or_token_refusal_is_a_warning_and_a_grant_or_namespace_one_is_not(
        self, status, level, monkeypatch
    ):
        log = MagicMock()
        monkeypatch.setattr(catalog_module, "logger", log)
        await GraphCatalogReader(_client(Route(catalog_status=status, catalog={}))).read(NAMESPACE, TOKEN)
        logged = getattr(log, level)
        assert logged.call_args.args[0] == "graph_tier1_catalog_refused"
        assert logged.call_args.kwargs["http_status"] == status

    async def test_an_unreachable_route_is_none_and_not_retried(self):
        sent: list[httpx.Request] = []

        def down(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            raise httpx.ConnectError("down", request=request)

        reader = GraphCatalogReader(structured_request.EvaluateMetricsClient(API, transport=httpx.MockTransport(down)))
        assert await reader.read(NAMESPACE, TOKEN) is None
        assert len(sent) == 1

    async def test_a_cold_first_read_that_times_out_is_retried_once_with_the_longer_bound(self):
        route = Route(catalog_timeouts=1)
        catalog = await GraphCatalogReader(_client(route)).read(NAMESPACE, TOKEN)
        assert catalog is not None and len(catalog.segments) == 5
        first, retry = route.requests
        assert first.extensions["timeout"]["read"] == CATALOG_READ_TIMEOUT_S
        assert retry.extensions["timeout"]["read"] == CATALOG_RETRY_TIMEOUT_S > CATALOG_READ_TIMEOUT_S
        assert retry.headers["authorization"] == TOKEN

    @pytest.mark.parametrize("status", [500, 503])
    async def test_server_failures_are_cached_for_a_short_time_per_caller(self, status):
        route, clock = Route(catalog_status=status), _Clock()
        reader = GraphCatalogReader(_client(route), time_fn=clock)
        assert await reader.read(NAMESPACE, TOKEN) is None
        route.catalog_status = 200
        assert await reader.read(NAMESPACE, TOKEN) is None
        assert len(route.requests) == 1
        assert await reader.read(NAMESPACE, "Bearer another-caller") is not None
        clock.now = 11
        assert await reader.read(NAMESPACE, TOKEN) is not None
        assert len(route.requests) == 3

    async def test_a_retry_that_times_out_too_is_remembered_briefly(self):
        route, clock = Route(catalog_timeouts=2), _Clock()
        reader = GraphCatalogReader(_client(route), time_fn=clock)
        assert await reader.read(NAMESPACE, TOKEN) is None
        assert len(route.requests) == 2
        assert await reader.read(NAMESPACE, TOKEN) is None
        assert len(route.requests) == 2
        clock.now = 11
        assert await reader.read(NAMESPACE, TOKEN) is not None
        assert len(route.requests) == 3

    async def test_neither_read_outlives_the_request_deadline(self):
        route = Route(catalog_timeouts=1)
        assert await GraphCatalogReader(_client(route)).read(NAMESPACE, TOKEN, Deadline(budget_s=3.0)) is not None
        assert all(r.extensions["timeout"]["read"] <= 3.0 for r in route.requests)

    async def test_no_retry_once_the_deadline_is_nearly_spent(self):
        route = Route(catalog_timeouts=1)
        assert await GraphCatalogReader(_client(route)).read(NAMESPACE, TOKEN, Deadline(budget_s=0.5)) is None
        assert len(route.requests) == 1


class TestSurfaces:
    @pytest.mark.parametrize(
        ("iri", "surface"),
        [
            (ID + "app/youtube", ("youtube",)),
            (ID + "app/youtube_tv", ("youtube", "tv")),
            (ID + "brand/chatgpt_ad", ("chatgpt", "ad")),
            (ID + "brand/runfast-shoes", ("runfast", "shoes")),
            ("https://example.test/o#SportsNet", ("sports", "net")),
        ],
    )
    def test_the_iri_local_name_is_the_fallback_label(self, iri, surface):
        assert value_surfaces(iri, None) == {surface}

    def test_a_graph_label_is_a_surface_beside_the_local_name(self):
        assert value_surfaces(ID + "app/yt", "YouTube") == {("yt",), ("youtube",)}

    def test_the_question_and_the_label_tokenize_alike(self):
        assert tokenize("How many households have YouTube TV above 0.8, or not?") == [
            "how",
            "many",
            "households",
            "have",
            "youtube",
            "tv",
            "above",
            "0.8",
            ",",
            "or",
            "not",
        ]


class TestLabelIndex:
    def _segments(self):
        return parse_catalog(CATALOG_BODY).segments

    def test_longest_match_wins(self):
        rows = {"appAffinity": [(ID + "app/youtube", None), (ID + "app/youtube_tv", None)]}
        index = LabelIndex.from_rows(self._segments(), rows)
        tv = GraphValue(ID + "app/youtube_tv", APP, "appAffinity")
        assert index.longest(["youtube", "tv", "above"], 0) == (2, frozenset({tv}))
        assert index.longest(["youtube", "above"], 0) == (
            1,
            frozenset({GraphValue(ID + "app/youtube", APP, "appAffinity")}),
        )
        assert index.longest(["tiktok"], 0) == (0, frozenset())

    def test_a_surface_two_segments_read_keeps_both(self):
        rows = {"genreAffinity": [(ID + "genre/news", None)], "networkAffinity": [(ID + "network/news", None)]}
        _, values = LabelIndex.from_rows(self._segments(), rows).longest(["news"], 0)
        assert {(v.segment, v.entity_class) for v in values} == {
            ("genreAffinity", SCHEMA + "Genre"),
            ("networkAffinity", SCHEMA + "Network"),
        }


class TestValueQuery:
    def test_is_the_segments_own_pattern_without_its_filters_projecting_the_parameter(self):
        app = parse_catalog(CATALOG_BODY).segments[0]
        assert value_query(app) == (
            "SELECT DISTINCT ?app ?label WHERE { "
            f"?member <{SCHEMA}appAffinity> ?a .\n?a <{SCHEMA}target> ?app .\n?a <{SCHEMA}score> ?score . "
            f"OPTIONAL {{ ?app <{RDFS_LABEL}>|<{SKOS_PREF_LABEL}> ?label "
            f'FILTER(lang(?label) = "" || langMatches(lang(?label), "en")) }} }} '
            f"ORDER BY ?app ?label LIMIT {LABEL_LIMIT}"
        )

    @pytest.mark.parametrize("segment", parse_catalog(CATALOG_BODY).segments, ids=lambda s: s.name)
    def test_no_filter_and_no_threshold_reach_the_read(self, segment):
        query = value_query(segment)
        assert "minScore" not in query and "?score >" not in query


_PLATFORM = "coa-platform.cluster-abc.us-east-1.neptune.amazonaws.com"


@pytest.fixture(autouse=True)
def _platform_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve names COA's own catalog cluster (NEPTUNE_ENDPOINT); the fake source is another cluster."""
    monkeypatch.setenv("NEPTUNE_ENDPOINT", _PLATFORM)


class TestLabelReader:
    async def test_one_firewall_scoped_read_only_select_per_segment_parameter(self):
        endpoint = FakeEndpoint()
        app = parse_catalog(CATALOG_BODY).segments[0]
        await GraphLabelReader(registry(), client_cache=client_cache(endpoint)).index(NAMESPACE, [app])
        ((sparql, max_results),) = endpoint.queries
        assert sparql.startswith("SELECT DISTINCT ?app ?label")
        assert f"FROM <{DATA_GRAPH}>" in sparql
        assert sparql.rstrip().endswith(f"LIMIT {CLASS_LIMIT}") and max_results == CLASS_LIMIT

    @pytest.mark.parametrize("segment", parse_catalog(CATALOG_BODY).segments, ids=lambda s: s.name)
    async def test_each_demo_segment_reads_its_targets_from_the_demo_graph(self, segment):
        reader = GraphLabelReader(registry(), client_cache=client_cache(FakeEndpoint()))
        values = (await reader.index(NAMESPACE, [segment])).values()
        assert {v.iri for v in values} == set(VALUES[segment.value_class])
        assert {(v.segment, v.entity_class) for v in values} == {(segment.name, segment.value_class)}

    async def test_the_demo_segments_together_read_the_fourteen_targets_the_samples_use(self):
        reader = GraphLabelReader(registry(), client_cache=client_cache(FakeEndpoint()))
        values = (await reader.index(NAMESPACE, parse_catalog(CATALOG_BODY).segments)).values()
        assert len({v.iri for v in values}) == 14
        for target in ("app/youtube", "app/youtube_tv", "brand/chatgpt_ad", "network/sportsnet", "genre/sports"):
            assert ID + target in {v.iri for v in values}

    async def test_labels_from_the_graph_are_surfaces(self):
        label = (rdflib.URIRef(ID + "app/youtube"), rdflib.URIRef(RDFS_LABEL), rdflib.Literal("YT Main"))
        reader = GraphLabelReader(registry(), client_cache=client_cache(FakeEndpoint(extra=(label,))))
        index = await reader.index(NAMESPACE, parse_catalog(CATALOG_BODY).segments[:1])
        assert index.longest(["yt", "main"], 0) == (2, frozenset({GraphValue(ID + "app/youtube", APP, "appAffinity")}))
        assert index.longest(["youtube"], 0)[0] == 1

    async def test_only_english_and_untagged_labels_are_bound(self):
        target = rdflib.URIRef(ID + "app/youtube")
        extra = tuple(
            (target, rdflib.URIRef(RDFS_LABEL), rdflib.Literal(label, lang=language))
            for label, language in [("English alias", "en-GB"), ("Untagged alias", None), ("French alias", "fr")]
        )
        reader = GraphLabelReader(registry(), client_cache=client_cache(FakeEndpoint(extra=extra)))
        index = await reader.index(NAMESPACE, parse_catalog(CATALOG_BODY).segments[:1])
        assert index.longest(["english", "alias"], 0)[0] == 2
        assert index.longest(["untagged", "alias"], 0)[0] == 2
        assert index.longest(["french", "alias"], 0)[0] == 0

    async def test_a_full_class_page_binds_no_ambiguous_values_and_logs_its_cap(self, monkeypatch):
        endpoint = FakeEndpoint()
        endpoint.query = AsyncMock(return_value=[{"app": ID + f"app/target_{i}"} for i in range(CLASS_LIMIT)])
        log = MagicMock()
        monkeypatch.setattr(labels_module, "logger", log)
        reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint))
        index = await reader.index(NAMESPACE, parse_catalog(CATALOG_BODY).segments[:1])
        assert not index.values() and index.unread == labels_module.LABEL_READ_FAILED
        endpoint.query.assert_awaited_once()
        log.warning.assert_called_once_with(
            "graph_tier1_label_limit_hit", namespace=NAMESPACE, segment="appAffinity", limit=CLASS_LIMIT
        )

    async def test_cached_per_namespace_segment_and_parameter_until_the_ttl(self):
        endpoint, clock = FakeEndpoint(), _Clock()
        segments = parse_catalog(CATALOG_BODY).segments
        reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint), ttl_s=300, time_fn=clock)
        await reader.index(NAMESPACE, segments[:2])
        await reader.index(NAMESPACE, segments[:1])
        assert len(endpoint.queries) == 2
        clock.now = 301
        await reader.index(NAMESPACE, segments[:1])
        assert len(endpoint.queries) == 3

    @pytest.mark.parametrize(
        "source",
        [{}, graph_source(queryable=False), graph_source(sub_type="POSTGRES")],
        ids=["no-sole-graph-source", "unverified", "not-a-graph-source"],
    )
    async def test_no_verified_graph_source_reads_nothing(self, source):
        endpoint = FakeEndpoint()
        reader = GraphLabelReader(registry(source), client_cache=client_cache(endpoint))
        index = await reader.index(NAMESPACE, parse_catalog(CATALOG_BODY).segments)
        assert endpoint.queries == []
        assert index.values() == frozenset()

    @pytest.mark.parametrize(
        "host",
        [
            _PLATFORM,
            "coa-platform.cluster-ro-abc.us-east-1.neptune.amazonaws.com",
            "x.cluster-custom-abc.us-east-1.neptune.amazonaws.com",
        ],
        ids=["writer", "reader", "custom"],
    )
    async def test_a_verified_source_on_the_platform_cluster_reads_nothing(self, host):
        """label reads never go to COA's own catalog cluster, whatever graph the source names."""
        endpoint = FakeEndpoint()
        source = graph_source()
        source["configuration"] = source["configuration"].replace(HOST, host)
        reader = GraphLabelReader(registry(source), client_cache=client_cache(endpoint))
        index = await reader.index(NAMESPACE, parse_catalog(CATALOG_BODY).segments)
        assert endpoint.queries == []
        assert index.values() == frozenset()

    async def test_without_a_named_platform_cluster_label_reads_read_nothing(self, monkeypatch):
        monkeypatch.delenv("NEPTUNE_ENDPOINT", raising=False)
        endpoint = FakeEndpoint()
        reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint))
        assert (await reader.index(NAMESPACE, parse_catalog(CATALOG_BODY).segments)).values() == frozenset()
        assert endpoint.queries == []

    async def test_a_source_that_names_no_graph_reads_nothing(self):
        """Without a named graph the read would run on the endpoint's default graph, the union of every graph on it."""
        endpoint = FakeEndpoint()
        source = graph_source()
        source["configuration"] = json.dumps({"store": "neptune", "dataEndpoint": HOST})
        reader = GraphLabelReader(registry(source), client_cache=client_cache(endpoint))
        index = await reader.index(NAMESPACE, parse_catalog(CATALOG_BODY).segments)
        assert endpoint.queries == []
        assert index.values() == frozenset()

    async def test_an_endpoint_error_is_no_values_and_read_again_after_a_short_wait(self):
        endpoint = FakeEndpoint()
        request = httpx.Request("POST", "https://db.cluster-abc.us-east-1.neptune.amazonaws.com:8182/sparql")
        endpoint.error = httpx.HTTPStatusError("throttled", request=request, response=httpx.Response(429))
        app = parse_catalog(CATALOG_BODY).segments[:1]
        clock = [0.0]
        reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint), time_fn=lambda: clock[0])
        assert (await reader.index(NAMESPACE, app)).values() == frozenset()
        endpoint.error = None
        assert (await reader.index(NAMESPACE, app)).values() == frozenset()  # the failure is remembered briefly
        clock[0] = 10.0
        assert len((await reader.index(NAMESPACE, app)).values()) == 4

    async def test_a_registry_outage_says_why_no_value_was_read(self):
        """A failed source lookup is no values, and the decline names the outage, not an unrecognised term."""
        reg = registry()
        reg.find_sole_graph_source = AsyncMock(side_effect=RuntimeError("throttled"))
        reader = GraphLabelReader(reg, client_cache=client_cache(FakeEndpoint()))
        index = await reader.index(NAMESPACE, parse_catalog(CATALOG_BODY).segments)
        assert index.values() == frozenset()
        assert index.unread == labels_module.SOURCE_UNREADABLE

    async def test_a_label_query_the_firewall_refuses_says_why_no_value_was_read(self, monkeypatch):
        """Tier 1's own value query refused by the firewall is a defect: it is logged as an error and named."""
        firewall = MagicMock()
        firewall.check.side_effect = UnsafeSPARQLError(FirewallRule.FAIL_CLOSED, "refused")
        endpoint = FakeEndpoint()
        reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint), firewall=firewall)
        log = MagicMock()
        monkeypatch.setattr(labels_module, "logger", log)
        index = await reader.index(NAMESPACE, parse_catalog(CATALOG_BODY).segments[:1])
        assert index.values() == frozenset() and endpoint.queries == []
        assert index.unread == labels_module.LABEL_QUERY_REFUSED
        assert log.error.call_args.args[0] == "graph_tier1_label_query_refused"


def test_the_graph_fixture_is_the_demo_graph_and_types_each_target_with_its_value_class():
    """The graph is metric-graph's tests/fixtures/affinity/graph.nt; each target is typed with its value class
    and aff:Target, but values are still read by each segment's own pattern, not by type."""
    from .graph_tier1_fakes import load

    assert (DEMO / "graph.nt").exists(), f"the demo graph moved from {DEMO}: point DEMO at it"
    raw = (DEMO / "graph.nt").read_bytes()
    assert load("affinity_values.json")["_source"]["sha256"] == hashlib.sha256(raw).hexdigest()
    lines = raw.decode().splitlines()
    targets = {line.split()[2][1:-1] for line in lines if line.split()[1:2] == [f"<{SCHEMA}target>"]}
    assert targets == {iri for iris in VALUES.values() for iri in iris}
    type_lines = [line.split() for line in lines if line.split()[1:2] == [f"<{rdflib.RDF.type}>"]]
    typed: dict[str, set[str]] = {}
    for words in type_lines:
        typed.setdefault(words[0][1:-1], set()).add(words[2][1:-1])
    assert all(typed[iri] == {cls, f"{SCHEMA}Target"} for cls, iris in VALUES.items() for iri in iris)


async def test_typed_value_without_facts_is_read_from_its_class():
    app = parse_catalog(CATALOG_BODY).segments[0]
    iri = ID + "app/future_app"
    typed = (rdflib.URIRef(iri), rdflib.RDF.type, rdflib.URIRef(app.value_class))
    endpoint = FakeEndpoint(extra=(typed,))
    index = await GraphLabelReader(registry(), client_cache=client_cache(endpoint)).index(NAMESPACE, [app])
    assert iri in {value.iri for value in index.values()}
    ((query, _),) = endpoint.queries
    assert f"<{app.value_class}>" in query and "?member" not in query


async def test_only_a_complete_empty_class_read_falls_back_to_the_segment_pattern():
    app = parse_catalog(CATALOG_BODY).segments[0]
    endpoint = FakeEndpoint()
    endpoint.query = AsyncMock(side_effect=[[], [{"app": ID + "app/legacy"}]])
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint))
    index = await reader.index(NAMESPACE, [app])
    assert {v.iri for v in index.values()} == {ID + "app/legacy"}
    first, second = endpoint.query.await_args_list
    assert f"<{app.value_class}>" in first.args[0] and "?member" in second.args[0]
    await reader.index(NAMESPACE, [app])
    assert endpoint.query.await_count == 2


@pytest.mark.parametrize("typed_recovery", [True, False], ids=["typed-labels-recover", "pattern-retry"])
async def test_expensive_pattern_failures_have_their_own_retry_window(typed_recovery):
    clock, endpoint = _Clock(), FakeEndpoint()
    segments = parse_catalog(CATALOG_BODY).segments[:1]
    found = [{"app": "https://example.test/app/recovered"}]
    endpoint.query = AsyncMock(side_effect=[[], TimeoutError(), found if typed_recovery else [], [], found])
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint), time_fn=clock)
    first = await reader.index(NAMESPACE, segments)
    assert not first.complete and not first.values()
    clock.now = 30
    recovered = await reader.index(NAMESPACE, segments)
    assert endpoint.query.await_count == 3
    assert "?member" not in endpoint.query.await_args.args[0]
    if not typed_recovery:
        assert not recovered.complete and not recovered.values()
        clock.now = 300
        recovered = await reader.index(NAMESPACE, segments)
        assert endpoint.query.await_count == 5 and "?member" in endpoint.query.await_args.args[0]
    assert recovered.complete and {v.iri for v in recovered.values()} == {found[0]["app"]}


async def test_cache_only_reads_respect_source_grants_and_never_query_the_graph():
    endpoint = FakeEndpoint()
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint))
    segments = parse_catalog(CATALOG_BODY).segments[:1]
    assert not (await reader.index(NAMESPACE, segments, cache_only=True)).values()
    assert not endpoint.queries
    expected = (await reader.index(NAMESPACE, segments)).values()
    assert expected == (await reader.index(NAMESPACE, segments, cache_only=True)).values()
    restricted = await reader.index(NAMESPACE, segments, profile={"tableAllowlist": []}, cache_only=True)
    assert not restricted.values() and restricted.unread == labels_module.GRANT_RESTRICTED
    assert len(endpoint.queries) == 1


async def test_declared_allowed_values_narrow_the_class_dictionary() -> None:
    from dataclasses import replace

    app = parse_catalog(CATALOG_BODY).segments[0]
    member = ID + "app/youtube"
    restricted = replace(app, value_parameter=replace(app.value_parameter, allowed_values=(member,)))
    endpoint = FakeEndpoint()
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint))
    other = replace(app, name="other")
    cold = await reader.index(NAMESPACE, [other, restricted], cache_only=True)
    assert {value.iri for value in cold.values()} == {member}
    assert cold.missing == (other,)
    denied = await reader.index(NAMESPACE, [restricted], profile={"tableAllowlist": []}, cache_only=True)
    assert not denied.values() and denied.unread == labels_module.GRANT_RESTRICTED
    assert not endpoint.queries
    assert len((await reader.index(NAMESPACE, [app])).values()) > 1
    assert {value.iri for value in (await reader.index(NAMESPACE, [restricted])).values()} == {member}


@pytest.mark.parametrize("typed", [True, False])
async def test_segments_share_one_class_lookup_but_keep_their_declared_values_and_fact_patterns(typed: bool) -> None:
    body = copy.deepcopy(CATALOG_BODY)
    first, second, restricted = body["segments"][:3]
    for doc in (second, restricted):
        doc["parameters"][0]["entityClass"] = APP
    restricted["parameters"][0]["allowedValues"] = [ID + "app/declared"]
    segments = parse_catalog({**body, "segments": [first, second, restricted]}).segments
    assert len(segments) == 3
    endpoint = FakeEndpoint()

    async def query(statement: str, *, max_results: int) -> list[dict[str, str]]:
        variable = statement.split("?", 1)[1].split()[0]
        if "?member" in statement:
            return [{variable: ID + f"app/{variable}_fact"}]
        return [{variable: ID + "app/shared"}] if typed else []

    endpoint.query = AsyncMock(side_effect=query)
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint))
    index = await reader.index(NAMESPACE, segments)
    calls = [c.args[0] for c in endpoint.query.await_args_list]
    assert sum("?member" not in q for q in calls) == 1
    assert sum("?member" in q for q in calls) == (0 if typed else 2)
    assert {(v.segment, v.iri) for v in index.values()} == {
        (segments[0].name, ID + ("app/shared" if typed else "app/app_fact")),
        (segments[1].name, ID + ("app/shared" if typed else "app/brand_fact")),
        (segments[2].name, ID + "app/declared"),
    }
    warm = await reader.index(NAMESPACE, segments, cache_only=True)
    assert warm.complete and warm.values() == index.values()
    assert endpoint.query.await_count == len(calls)


@pytest.mark.parametrize("collision", [False, True, None], ids=["unique", "collision", "last-page-timeout"])
async def test_large_value_class_checks_aliases_beyond_the_first_page(collision: bool | None) -> None:
    endpoint = FakeEndpoint()
    first = {"app": ID + "app/youtube"}
    second = {"app": ID + "app/zulu", "label": "YouTube" if collision else "Zebra"}

    async def page(statement: str, *, max_results: int) -> list[dict[str, str]]:
        endpoint.queries.append((statement, max_results))
        offset = re.search(r"OFFSET (\d+)", statement, re.IGNORECASE)
        start = int(offset.group(1)) if offset else 0
        if start == CLASS_LIMIT * 3:
            if collision is None:
                raise TimeoutError
            return [second]
        rows = [{"app": ID + f"app/ordinary_{start + n}"} for n in range(CLASS_LIMIT)]
        if not start:
            rows[0] = first
        return rows

    endpoint.query = page
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint))
    segments = parse_catalog(CATALOG_BODY).segments[:1]
    question = "how many households with YouTube above 0.8?"
    index = await reader.index(NAMESPACE, segments, question=question)
    size, matches = index.longest(["youtube"], 0)
    if collision is None:
        assert size == 0 and not matches and not index.complete
    else:
        assert size == 1 and index.complete
        assert {m.iri for m in matches} == ({first["app"], second["app"]} if collision else {first["app"]})
    assert len(endpoint.queries) == 4
    other = await reader.index(NAMESPACE, segments, question="which zebra?", cache_only=True)
    assert not other.complete


async def test_declared_values_outnumbering_cache_entries_are_all_available_on_a_cold_preview() -> None:
    body = copy.deepcopy(CATALOG_BODY)
    for doc in body["segments"][:2]:
        doc["parameters"][0]["allowedValues"] = [ID + doc["name"]]
    segments = parse_catalog(body).segments[:2]
    endpoint = FakeEndpoint()
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint), max_size=1)
    index = await reader.index(NAMESPACE, segments, cache_only=True)
    assert {v.iri for v in index.values()} == {ID + s.name for s in segments}
    assert index.complete and not endpoint.queries


async def test_large_class_with_an_unchanged_page_frontier_declines_without_another_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    monkeypatch.setattr(labels_module, "time", SimpleNamespace(monotonic=clock))
    endpoint = FakeEndpoint()
    rows = [{"app": ID + f"app/target_{i:05}"} for i in range(CLASS_LIMIT)]
    endpoint.query = AsyncMock(side_effect=[rows, rows, TimeoutError()])
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint), time_fn=clock)
    segments = parse_catalog(CATALOG_BODY).segments[:1]
    index = await reader.index(NAMESPACE, segments, question="how many households have target 00001?")
    assert not index.complete and not index.values()
    assert endpoint.query.await_count == 2


async def test_saturated_pattern_waits_for_its_long_retry_window() -> None:
    clock = _Clock()
    endpoint = FakeEndpoint()
    saturated = [{"app": ID + f"app/{i}"} for i in range(LABEL_LIMIT)]
    endpoint.query = AsyncMock(side_effect=[[], saturated, [], [], [{"app": ID + "app/found"}]])
    segments = parse_catalog(CATALOG_BODY).segments[:1]
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint), time_fn=clock)
    first = await reader.index(NAMESPACE, segments)
    assert not first.complete and not first.values()
    clock.now = 11
    waiting = await reader.index(NAMESPACE, segments)
    assert not waiting.complete and endpoint.query.await_count == 3
    clock.now = 300
    recovered = await reader.index(NAMESPACE, segments)
    assert {v.iri for v in recovered.values()} == {ID + "app/found"}


async def test_three_distinct_iris_report_ambiguity_without_an_exact_witness_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coa_serve.tier1.graph.binder import bind

    monkeypatch.setattr(labels_module, "CLASS_LIMIT", 2)
    endpoint = FakeEndpoint()
    rows = [{"app": ID + f"app/{name}", "label": "Coin"} for name in ("alpha", "bravo", "charlie")]
    endpoint.query = AsyncMock(side_effect=[rows[:2], rows[2:]])
    catalog = parse_catalog(CATALOG_BODY)
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint))
    question = "how many households with Coin above 0.8?"
    index = await reader.index(NAMESPACE, catalog.segments[:1], question=question)
    result = bind(question, catalog, index)
    assert result.reason == "'coin' is ambiguous: it names multiple values"


async def test_distinct_large_class_questions_preserve_the_complete_small_class_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(labels_module, "CLASS_LIMIT", 2)
    small, large = parse_catalog(CATALOG_BODY).segments[:2]
    endpoint = FakeEndpoint()
    first = [{"brand": ID + "brand/alpha"}, {"brand": ID + "brand/bravo"}]
    last = [{"brand": ID + "brand/charlie"}]
    endpoint.query = AsyncMock(side_effect=[[{"app": ID + "app/piano"}], first, last, first, last])
    reader = GraphLabelReader(registry(), client_cache=client_cache(endpoint), max_size=1)
    assert (await reader.index(NAMESPACE, [small])).complete
    for n, name in enumerate(("alpha", "charlie"), start=1):
        question = f"which households use {name}?"
        index = await reader.index(NAMESPACE, [large], question=question)
        assert {v.iri for v in index.values()} == {ID + "brand/" + name}
        warm = await reader.index(NAMESPACE, [large], question=question)
        assert warm.values() == index.values()
        assert endpoint.query.await_count == 1 + 2 * n
    small_preview = await reader.index(NAMESPACE, [small], cache_only=True)
    assert small_preview.complete and {v.iri for v in small_preview.values()} == {ID + "app/piano"}
