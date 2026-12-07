# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for TBoxContextBuilder graph scoping, isMapped gating and join-path anchoring."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from coa_common.constants import GRAPH_BASE_URI
from coa_serve.tier2.ontop.tbox_context import TBoxContextBuilder
from coa_serve.tier2.ontop.types import VectorHit
from rdflib import URIRef


def _hit(uri: str, hit_type: str = "ontology_class", score: float = 0.9) -> VectorHit:
    return VectorHit(
        type=hit_type,
        score=score,
        entity_id=uri,
        uri=uri,
        metadata={"entity_uri": uri, "entity_type": "class"},
    )


@pytest.fixture
def graph_client():
    """Mock GraphClient returning predictable results."""
    client = AsyncMock()
    client.query = AsyncMock(return_value=[])
    return client


@pytest.fixture
def tbox_builder(graph_client):
    """TBoxContextBuilder with a known graph URI template."""
    return TBoxContextBuilder(graph_client, "https://ontology-workbench.local/{namespace}")


@pytest.mark.unit
@pytest.mark.asyncio
class TestFetchOntologyContextSTRSTARTS:
    """Verify STRSTARTS pattern in _fetch_ontology_context."""

    async def test_uses_strstarts_not_exact_graph(self, tbox_builder, graph_client):
        """Query must use GRAPH ?g + STRSTARTS, not GRAPH <exact_uri>."""
        hits = [_hit("https://example.org/ontology#Employee")]
        await tbox_builder._fetch_ontology_context(hits, "test-ns")

        graph_client.query.assert_called_once()
        sparql = graph_client.query.call_args[0][0]

        assert "STRSTARTS(STR(?g)" in sparql
        assert "GRAPH ?g" in sparql
        assert "GRAPH <" not in sparql

    async def test_includes_namespace_prefix_in_filter(self, tbox_builder, graph_client):
        """The STRSTARTS filter should include the namespace in the prefix."""
        hits = [_hit("https://example.org/retail/Product")]
        await tbox_builder._fetch_ontology_context(hits, "my-namespace")

        sparql = graph_client.query.call_args[0][0]
        assert "https://ontology-workbench.local/my-namespace/" in sparql

    async def test_handles_multi_ontology_hits(self, tbox_builder, graph_client):
        """Multi-ontology hits should still use STRSTARTS (covering all sub-graphs)."""
        hits = [
            _hit("https://example.org/hr#Employee"),
            _hit("https://example.org/retail#Product", score=0.8),
        ]
        await tbox_builder._fetch_ontology_context(hits, "test-ns")

        sparql = graph_client.query.call_args[0][0]
        # STRSTARTS covers ALL sub-graphs under the namespace prefix
        assert "STRSTARTS" in sparql
        assert "GRAPH <" not in sparql

    async def test_hash_namespace_not_in_graph_uri(self, tbox_builder, graph_client):
        """The derived ontology base (with #) must NOT appear as a percent-encoded graph URI.

        GRAPH <.../ontology%23> never matches the stored graph GRAPH <.../ontology>.
        """
        hits = [_hit("https://example.org/ontology#Employee")]
        await tbox_builder._fetch_ontology_context(hits, "test-ns")

        sparql = graph_client.query.call_args[0][0]
        assert "%23" not in sparql


_IS_MAPPED_IRI = f"{GRAPH_BASE_URI}/vocab/coa#isMapped"


@pytest.mark.unit
@pytest.mark.asyncio
class TestTBoxContextIsMappedFilter:
    """Tier-2 answerability filter: every class SELECT requires coa:isMapped true.

    Unmapped (unstructured / foundational) classes must not enter the
    structured-query T-Box context. The marker is REQUIRED (not OPTIONAL), so
    absence == hidden.
    """

    async def test_full_namespace_count_and_fetch_require_ismapped(self, tbox_builder, graph_client):
        # count returns a small mapped count so the full-fetch path runs.
        graph_client.query = AsyncMock(side_effect=[[{"cnt": "3"}], [{"class": "c", "label": "C"}], []])
        await tbox_builder._try_full_namespace_context("ns-x")

        count_sparql = graph_client.query.call_args_list[0][0][0]
        fetch_sparql = graph_client.query.call_args_list[1][0][0]
        # Both the threshold count and the class fetch gate on the mapped marker.
        assert f"<{_IS_MAPPED_IRI}> true" in count_sparql
        assert f"<{_IS_MAPPED_IRI}> true" in fetch_sparql

    async def test_fetch_ontology_context_requires_ismapped(self, tbox_builder, graph_client):
        await tbox_builder._fetch_ontology_context([_hit("https://example.org/o#Employee")], "ns-x")
        sparql = graph_client.query.call_args[0][0]
        assert f"<{_IS_MAPPED_IRI}> true" in sparql

    async def test_fetch_by_entities_requires_ismapped(self, tbox_builder, graph_client):
        await tbox_builder._fetch_by_entities("how many employees", "ns-x")
        sparql = graph_client.query.call_args[0][0]
        assert f"<{_IS_MAPPED_IRI}> true" in sparql

    async def test_fetch_by_entities_preserves_unicode_graphemes(self, tbox_builder, graph_client):
        await tbox_builder._fetch_by_entities("İstanbul कर्मचारी เครื่องปรับอากาศ", "ns-x")

        sparql = graph_client.query.call_args[0][0]
        assert 'CONTAINS(LCASE(?searchLabel), "i̇stanbul")' in sparql
        assert 'CONTAINS(LCASE(?searchLabel), "कर्मचारी")' in sparql
        assert 'CONTAINS(LCASE(?searchLabel), "เครื่องปรับอากาศ")' in sparql
        assert f"<{_IS_MAPPED_IRI}> true" in sparql

    async def test_fetch_by_entities_uses_bounded_reverse_containment_for_no_space_scripts(
        self, tbox_builder, graph_client
    ):
        await tbox_builder._fetch_by_entities("请告诉我这台空调设备的制造商和型号", "ns-x")

        sparql = graph_client.query.call_args[0][0]
        assert 'CONTAINS("请告诉我这台空调设备的制造商和型号", LCASE(STR(?searchLabel)))' in sparql
        assert "STRLEN(STR(?searchLabel)) >= 2" in sparql
        assert 'CONTAINS(LCASE(?searchLabel), "请告")' not in sparql

    async def test_fetch_by_entities_keeps_japanese_suffix_concepts(self, tbox_builder, graph_client):
        await tbox_builder._fetch_by_entities(
            "この施設に設置されているエレベーターのメーカーと型番を教えて",
            "ns-x",
        )

        sparql = graph_client.query.call_args[0][0]
        assert 'CONTAINS(LCASE(?searchLabel), "エレベーター")' in sparql
        assert 'CONTAINS(LCASE(?searchLabel), "メーカー")' in sparql
        assert 'CONTAINS(LCASE(?searchLabel), "型番")' in sparql

    async def test_fetch_by_entities_skips_the_query_when_no_candidate_survives(self, tbox_builder, graph_client):
        classes, properties = await tbox_builder._fetch_by_entities("of the", "ns-x")

        assert (classes, properties) == ([], [])
        graph_client.query.assert_not_called()

    async def test_fetch_by_entities_keeps_matched_classes_when_property_rows_would_truncate(
        self, tbox_builder, graph_client
    ):
        """A matched class must survive property-row volume.

        Joined against the datatype OPTIONAL, one class fans out to
        (properties x distinct values) rows; past the row cap, with no ORDER BY, a
        class vanished from the parsed result and therefore from the prompt.
        Reverse containment made that reachable by matching far more classes.
        """
        class_rows = [
            {"class": f"https://ex.org/o#C{index}", "label": f"C{index}", "parentClass": None} for index in range(40)
        ]
        prop_rows = [
            {"class": "https://ex.org/o#C0", "property": f"https://ex.org/o#p{index}", "propLabel": f"p{index}"}
            for index in range(2000)
        ]
        graph_client.query = AsyncMock(side_effect=[class_rows, prop_rows])

        classes, _properties = await tbox_builder._fetch_by_entities("空調設備型番", "ns-x")

        assert {c["uri"] for c in classes} == {f"https://ex.org/o#C{index}" for index in range(40)}

    async def test_fetch_by_entities_degrades_to_classes_when_property_fetch_fails(self, tbox_builder, graph_client):
        graph_client.query = AsyncMock(
            side_effect=[
                [{"class": "https://ex.org/o#Emp", "label": "Emp", "parentClass": None}],
                RuntimeError("neptune down"),
            ]
        )

        classes, properties = await tbox_builder._fetch_by_entities("how many employees", "ns-x")

        assert [c["uri"] for c in classes] == ["https://ex.org/o#Emp"]
        assert properties == []

    async def test_fetch_by_entities_deduplicates_classes_before_the_values_cap(self, tbox_builder, graph_client):
        """Multilingual labels must not collapse the property-fetch class list.

        The class query is DISTINCT over (class, label, parent), so a class with
        three language labels yields three rows. Capping raw rows at 50 covered only
        17 distinct classes and left the other 23 with no column hints — on exactly
        the namespaces this feature serves.
        """
        class_rows = [
            {"class": f"https://ex.org/o#C{index}", "label": label, "parentClass": None}
            for index in range(40)
            for label in (f"C{index}", f"クラス{index}", f"클래스{index}")
        ]
        graph_client.query = AsyncMock(side_effect=[class_rows, []])

        await tbox_builder._fetch_by_entities("空調設備型番", "ns-x")

        props_sparql = graph_client.query.call_args_list[1][0][0]
        distinct_in_values = {f"https://ex.org/o#C{index}" for index in range(40)}
        assert sum(uri in props_sparql for uri in distinct_in_values) == 40

    async def test_fetch_by_entities_logs_class_row_cap_truncation(self, tbox_builder, graph_client):
        """Past the class-query row cap, Neptune's row order decides what reaches
        the prompt, so the truncation must be observable."""
        from coa_serve.tier2.ontop import tbox_context as module

        class_rows = [
            {"class": f"https://ex.org/o#C{index}", "label": f"C{index}", "parentClass": None}
            for index in range(module._SPARQL_RESULT_LIMIT)
        ]
        graph_client.query = AsyncMock(side_effect=[class_rows, []])

        with patch.object(module, "logger") as log:
            await tbox_builder._fetch_by_entities("空調設備型番", "ns-x")

        assert any(call[0][0] == "tbox_entity_classes_truncated" for call in log.warning.call_args_list)

    async def test_fetch_by_entities_logs_property_uri_truncation(self, tbox_builder, graph_client):
        from coa_serve.tier2.ontop import tbox_context as module

        class_rows = [
            {"class": f"https://ex.org/o#C{index}", "label": f"C{index}", "parentClass": None}
            for index in range(module._MAX_SPARQL_VALUES_URIS + 10)
        ]
        graph_client.query = AsyncMock(side_effect=[class_rows, []])

        with patch.object(module, "logger") as log:
            classes, _properties = await tbox_builder._fetch_by_entities("空調設備型番", "ns-x")

        # Every matched class still surfaces; only the column hints are capped.
        assert len(classes) == module._MAX_SPARQL_VALUES_URIS + 10
        truncation = [c for c in log.info.call_args_list if c[0][0] == "tbox_entity_property_uris_truncated"]
        assert truncation and truncation[0][1]["matched"] == module._MAX_SPARQL_VALUES_URIS + 10

    async def test_object_properties_require_both_ends_mapped(self, tbox_builder, graph_client):
        await tbox_builder._fetch_object_properties("ns-x")
        sparql = graph_client.query.call_args[0][0]
        # Both domain and range must carry the mapped marker (mapped<->mapped only).
        assert f"?domain <{_IS_MAPPED_IRI}> true" in sparql
        assert f"?range <{_IS_MAPPED_IRI}> true" in sparql


def _class_gate_is_required(sparql: str) -> bool:
    """True iff the class-level ``?class <isMapped> true`` gate is a REQUIRED
    pattern (NOT wrapped in an OPTIONAL block).

    A plain substring check for ``<isMapped> true`` cannot tell a required gate
    from a fail-open ``OPTIONAL {{ ?class <isMapped> true }}``. This walks the
    brace structure: for each occurrence of the class-gate triple, it is required
    unless it sits inside an ``OPTIONAL {{ ... }}`` group. The parent gate
    intentionally lives inside an OPTIONAL (``?parentClass <isMapped> true``), so
    we match on the ``?class``-subject occurrence specifically.
    """
    import re

    gate = f"?class <{_IS_MAPPED_IRI}> true"
    # Find every OPTIONAL { ... } span (non-nested is sufficient for these queries).
    optional_spans = [
        (m.start(), _matching_brace_end(sparql, m.end() - 1)) for m in re.finditer(r"OPTIONAL\s*\{", sparql)
    ]
    for m in re.finditer(re.escape(gate), sparql):
        pos = m.start()
        inside_optional = any(start <= pos < end for start, end in optional_spans if end != -1)
        if not inside_optional:
            return True  # at least one occurrence is a required gate
    return False


def _matching_brace_end(s: str, open_idx: int) -> int:
    """Index just past the ``}`` matching the ``{`` at ``open_idx`` (or -1)."""
    depth = 0
    for i in range(open_idx, len(s)):
        if s[i] == "{":
            depth += 1
        elif s[i] == "}":
            depth -= 1
            if depth == 0:
                return i + 1
    return -1


@pytest.mark.unit
@pytest.mark.asyncio
class TestTBoxContextIsMappedRequiredNotOptional:
    """Regression guard: the class-level isMapped gate must be REQUIRED, not
    OPTIONAL. A substring assertion (``'<isMapped> true' in sparql``) passes even
    for a fail-open ``OPTIONAL {{ ?class <isMapped> true }}`` — which would silently
    re-expose every unmapped class to the structured prompt. These assert on the
    brace structure so that fail-open weakening is caught.
    """

    async def test_full_fetch_class_gate_is_required_not_optional(self, tbox_builder, graph_client):
        graph_client.query = AsyncMock(side_effect=[[{"cnt": "3"}], [{"class": "c", "label": "C"}], []])
        await tbox_builder._try_full_namespace_context("ns-x")
        fetch_sparql = graph_client.query.call_args_list[1][0][0]
        assert _class_gate_is_required(fetch_sparql), (
            "class isMapped gate must be a REQUIRED pattern; an OPTIONAL-wrapped "
            "gate is fail-open and re-exposes unmapped classes"
        )

    async def test_fetch_ontology_context_class_gate_is_required(self, tbox_builder, graph_client):
        await tbox_builder._fetch_ontology_context([_hit("https://example.org/o#Employee")], "ns-x")
        assert _class_gate_is_required(graph_client.query.call_args[0][0])

    async def test_fetch_by_entities_class_gate_is_required(self, tbox_builder, graph_client):
        await tbox_builder._fetch_by_entities("how many employees", "ns-x")
        assert _class_gate_is_required(graph_client.query.call_args[0][0])


@pytest.mark.unit
@pytest.mark.asyncio
class TestTBoxContextSubClassOfParentGated:
    """The rdfs:subClassOf parent is surfaced to the prompt (``subClassOf: X``),
    so it must be gated to mapped-only — otherwise a grounded class leaks its
    unmapped foundational parent IRI into the structured prompt.
    """

    async def test_parent_is_gated_on_ismapped_in_all_class_fetches(self, tbox_builder, graph_client):
        # full-namespace fetch
        graph_client.query = AsyncMock(side_effect=[[{"cnt": "3"}], [{"class": "c", "label": "C"}], []])
        await tbox_builder._try_full_namespace_context("ns-x")
        fetch_sparql = graph_client.query.call_args_list[1][0][0]
        # The subClassOf OPTIONAL must ALSO require the parent to be mapped.
        assert "rdfs:subClassOf ?parentClass" in fetch_sparql
        assert f"?parentClass <{_IS_MAPPED_IRI}> true" in fetch_sparql

    async def test_parent_gate_present_in_entity_fetch(self, tbox_builder, graph_client):
        await tbox_builder._fetch_by_entities("how many employees", "ns-x")
        sparql = graph_client.query.call_args[0][0]
        assert f"?parentClass <{_IS_MAPPED_IRI}> true" in sparql


@pytest.mark.unit
@pytest.mark.asyncio
class TestTBoxFullContextNoClassTruncation:
    """Full-namespace context must not silently drop mapped classes.

    Classes and properties are fetched by separate queries, so property volume
    cannot push class rows past the LIMIT.
    """

    async def test_all_classes_survive_when_join_would_exceed_row_cap(self, tbox_builder, graph_client):
        n_classes = 200
        # Class query: 200 distinct mapped classes (one row each — cannot exceed 2000).
        class_rows = [{"class": f"https://ex.org/o#C{i}", "label": f"C{i}"} for i in range(n_classes)]
        # Property query: 200 classes × 11 props = 2200 rows, past a 2000-row LIMIT.
        prop_rows = [
            {"class": f"https://ex.org/o#C{i}", "property": f"https://ex.org/o#p{i}_{j}", "propLabel": f"p{j}"}
            for i in range(n_classes)
            for j in range(11)
        ]
        graph_client.query = AsyncMock(side_effect=[[{"cnt": str(n_classes)}], class_rows, prop_rows])

        result = await tbox_builder._try_full_namespace_context("ns-x")
        assert result is not None
        classes, _properties = result
        # EVERY mapped class is present — none dropped by property-row volume.
        assert len(classes) == n_classes
        returned_uris = {c["uri"] for c in classes}
        assert returned_uris == {f"https://ex.org/o#C{i}" for i in range(n_classes)}

    async def test_class_query_is_separate_from_property_query(self, tbox_builder, graph_client):
        """Regression guard: the class list and property list are fetched by TWO
        distinct queries (a single joined query is what caused truncation)."""
        graph_client.query = AsyncMock(
            side_effect=[[{"cnt": "3"}], [{"class": "c", "label": "C"}], [{"class": "c", "property": "p"}]]
        )
        await tbox_builder._try_full_namespace_context("ns-x")
        # count + classes + properties == 3 queries.
        assert graph_client.query.call_count == 3
        classes_q = graph_client.query.call_args_list[1][0][0]
        props_q = graph_client.query.call_args_list[2][0][0]
        # The class query does NOT join properties (no ?property); the property
        # query is the one that carries ?property.
        assert "?property" not in classes_q
        assert "?property" in props_q


@pytest.mark.unit
@pytest.mark.asyncio
class TestTBoxContextDatatypePropertyGate:
    """The per-class property OPTIONAL must be restricted to owl:DatatypeProperty.

    An object property's rdfs:range is a class IRI; if that target class is
    unmapped, an ungated ``?property rdfs:range ?range`` leaks the unmapped class
    name into the prompt's Properties section. Datatype-property ranges are xsd:*
    terms, which can never name a class. Object-property join paths are surfaced
    separately (mapped-gated on both ends) by _fetch_object_properties.
    """

    async def test_full_fetch_property_gated_to_datatype(self, tbox_builder, graph_client):
        # Full-context path issues count, classes, properties; the datatype gate is in the third.
        graph_client.query = AsyncMock(side_effect=[[{"cnt": "3"}], [{"class": "c", "label": "C"}], []])
        await tbox_builder._try_full_namespace_context("ns-x")
        props_sparql = graph_client.query.call_args_list[2][0][0]
        assert "?property a owl:DatatypeProperty" in props_sparql

    async def test_full_fetch_property_query_gates_domain_class_on_ismapped(self, tbox_builder, graph_client):
        """The separate property query must ALSO require ?class isMapped — else a
        datatype property whose domain is an UNMAPPED class would make
        _parse_results register that unmapped class (with an empty label) in the
        class dict, reintroducing the unmapped-class leak."""
        graph_client.query = AsyncMock(side_effect=[[{"cnt": "3"}], [{"class": "c", "label": "C"}], []])
        await tbox_builder._try_full_namespace_context("ns-x")
        props_sparql = graph_client.query.call_args_list[2][0][0]
        assert f"<{_IS_MAPPED_IRI}> true" in props_sparql

    async def test_fetch_ontology_context_class_branch_gated_to_datatype(self, tbox_builder, graph_client):
        await tbox_builder._fetch_ontology_context([_hit("https://example.org/o#Employee")], "ns-x")
        sparql = graph_client.query.call_args[0][0]
        assert "?property a owl:DatatypeProperty" in sparql

    async def test_fetch_by_entities_gated_to_datatype(self, tbox_builder, graph_client):
        graph_client.query = AsyncMock(side_effect=[[{"class": "https://example.org/o#Emp", "label": "Emp"}], []])
        await tbox_builder._fetch_by_entities("how many employees", "ns-x")

        # The datatype gate lives in the second (property) query.
        props_sparql = graph_client.query.call_args_list[1][0][0]
        assert "?property a owl:DatatypeProperty" in props_sparql

    async def test_property_seeded_branch_gated_to_datatype(self, tbox_builder, graph_client):
        """A property-seeded hit branch must also require owl:DatatypeProperty, so a
        retrieved object property can't leak its class-IRI range into the prompt."""
        prop_hit = VectorHit(
            type="ontology_property",
            score=0.9,
            entity_id="p",
            uri="https://example.org/o#policyNumber",
            metadata={"entity_uri": "https://example.org/o#policyNumber", "entity_type": "property"},
        )
        await tbox_builder._fetch_ontology_context([prop_hit], "ns-x")
        sparql = graph_client.query.call_args[0][0]
        assert "?property a owl:DatatypeProperty" in sparql


_PROPERTY_GATE = f"FILTER NOT EXISTS {{ ?property <{_IS_MAPPED_IRI}> false }}"


@pytest.mark.unit
@pytest.mark.asyncio
class TestTBoxContextPropertyGate:
    """Every query that offers a property excludes one deploy marked ``coa:isMapped false``.

    That is an attribute or relationship added to a mapped class (in the Ontology
    designer) that no column or join maps. The behaviour against a real graph is in
    test_tbox_context_designer_edits.py; these pin that no fetch path lost the filter.
    """

    async def test_full_fetch_property_query_carries_the_gate(self, tbox_builder, graph_client):
        graph_client.query = AsyncMock(side_effect=[[{"cnt": "3"}], [{"class": "c", "label": "C"}], []])
        await tbox_builder._try_full_namespace_context("ns-x")
        assert _PROPERTY_GATE in graph_client.query.call_args_list[2][0][0]

    async def test_both_vector_hit_branches_carry_the_gate(self, tbox_builder, graph_client):
        hits = [
            _hit("https://example.org/o#Employee"),
            _hit("https://example.org/o#salary", hit_type="ontology_property"),
        ]
        await tbox_builder._fetch_ontology_context(hits, "ns-x")
        sparql = graph_client.query.call_args[0][0]
        # Once in the class branch's column OPTIONAL, once in the property-seeded branch.
        assert sparql.count(_PROPERTY_GATE) == 2

    async def test_entity_fallback_property_query_carries_the_gate(self, tbox_builder, graph_client):
        graph_client.query = AsyncMock(side_effect=[[{"class": "https://example.org/o#Emp", "label": "Emp"}], []])
        await tbox_builder._fetch_by_entities("how many employees", "ns-x")
        assert _PROPERTY_GATE in graph_client.query.call_args_list[1][0][0]

    async def test_join_path_query_carries_the_gate(self, tbox_builder, graph_client):
        await tbox_builder._fetch_object_properties("ns-x")
        assert f"FILTER NOT EXISTS {{ ?op <{_IS_MAPPED_IRI}> false }}" in graph_client.query.call_args[0][0]


@pytest.mark.unit
@pytest.mark.asyncio
class TestTBoxNoLegacyFallback:
    """A namespace without any ``coa:isMapped true`` class gets no structured context."""

    @pytest.mark.parametrize("version", ["v3", None])
    async def test_a_namespace_with_no_mapped_class_left_exposes_none_against_the_real_graph(self, version):
        """Through the real Neptune client: every mapped class deleted in the designer, then deployed.

        The class gate is strict whatever the namespace's version (the legacy fallback
        is gone), so the unmapped classes left, a designer subclass among them, stay out
        of the structured prompt.
        """
        from .deployed_graph import GRAPH, IS_MAPPED, NS, TEMPLATE, designer_v2_dataset, neptune_over

        ds = designer_v2_dataset(version=version)
        builder = TBoxContextBuilder(neptune_over(ds), TEMPLATE)
        before = await builder.build([], NS, query="how many premium customers")
        assert {c["label"] for c in before.classes} == {"Client", "orders"}

        ds.graph(URIRef(GRAPH)).remove((None, IS_MAPPED, None))
        after = await TBoxContextBuilder(neptune_over(ds), TEMPLATE).build([], NS, query="how many premium customers")

        assert after.classes == []


@pytest.mark.unit
@pytest.mark.asyncio
class TestTBoxGlossaryMappedGate:
    async def test_only_mapped_ontology_hits_reach_the_glossary(self, tbox_builder, graph_client):
        from coa_serve.tier1.metric_resolver import MetricResolver
        from rdflib import Dataset, Literal, URIRef

        ns = "ns-x"
        mapped_uri, unmapped_uri = "https://example.org/o#Employee", "https://example.org/o#Ghost"
        metric_uri = f"urn:coa:{ns}:metric:revenue"
        graph_uri = f"https://ontology-workbench.local/{ns}/imported"
        data = Dataset()
        graph = data.graph(URIRef(graph_uri))
        for uri, annotation in [(mapped_uri, "public"), (metric_uri, "overlapping"), (unmapped_uri, "unmapped")]:
            graph.add((URIRef(uri), URIRef("urn:coa:vocab#aiContext"), Literal(f'{{"instructions":"{annotation}"}}')))
        tbox_builder._metric_resolver = MetricResolver(seed=[{"name": "revenue", "metric_id": "m", "namespace": ns}])
        tbox_builder._resolve_graph_iris = AsyncMock(return_value=[graph_uri])
        tbox_builder._try_full_namespace_context = AsyncMock(return_value=([{"uri": mapped_uri}], []))
        tbox_builder._fetch_annotations = AsyncMock(return_value={})
        graph_client.query.side_effect = lambda sparql: [
            {str(k): str(v) for k, v in row.asdict().items()} for row in data.query(sparql)
        ]
        read_glossary = tbox_builder._fetch_ai_context = AsyncMock(wraps=tbox_builder._fetch_ai_context)
        mapped = _hit(mapped_uri)
        metric = VectorHit(type="metric", score=0.9, entity_id="m", uri=metric_uri, metadata={"entity_uri": metric_uri})
        context = await tbox_builder.build([mapped, _hit(unmapped_uri), metric], ns, allowed_metrics=["revenue"])
        assert [m.name for m in context.metrics] == ["revenue"]
        assert [term.instructions for term in context.glossary] == ["public"]
        assert read_glossary.await_args.args[0] == [mapped]


@pytest.mark.unit
class TestTBoxFormatForPrompt:
    """format_for_prompt rendering of the mapped-only subClassOf parent."""

    def test_format_for_prompt_emits_parent_only_when_present(self, tbox_builder):
        """format_for_prompt renders subClassOf only when parent is populated (mapped parents only)."""
        from coa_serve.tier2.ontop.tbox_context import TBoxContext

        ctx = TBoxContext(
            classes=[
                {"uri": "https://example.org/o#Orders", "label": "Orders", "parent": "https://example.org/o#Sales"},
                {"uri": "https://example.org/o#Refund", "label": "Refund", "parent": None},
            ],
            properties=[],
            object_properties=[],
            metrics=[],
        )
        out = tbox_builder.format_for_prompt(ctx, "ns-x")
        assert "subClassOf: ind:Sales" in out  # mapped parent surfaced
        # The parent-less class must NOT emit a subClassOf hint.
        refund_line = next(line for line in out.splitlines() if "Refund" in line)
        assert "subClassOf" not in refund_line


@pytest.mark.unit
@pytest.mark.asyncio
class TestTBoxGraphBinding:
    """The T-Box builder binds ``?g`` to the namespace's graphs.

    The assertions check for constant ``GRAPH <iri>`` blocks and the ABSENCE of
    ``VALUES ?g``: bare ``GRAPH ?g`` + ``STRSTARTS`` matches in every graph on the
    cluster, and a ``VALUES``-bound ``?g`` is a materialised solution sequence that
    Neptune does not use to select quads.
    """

    _EMP = "https://example.org/o#Emp"

    @staticmethod
    def _build_sequence(graphs: list[dict]) -> list[list[dict]]:
        """build()'s query sequence: resolve, count, classes, props, aiContext, annotations."""
        return [
            graphs,
            [{"cnt": "2"}],
            [{"class": TestTBoxGraphBinding._EMP, "label": "Emp", "parentClass": None}],
            [],
            [],
            [],
        ]

    async def test_resolved_graphs_are_named_in_every_query(self, tbox_builder, graph_client):
        graph_iri = "https://ontology-workbench.local/ns-x/induced"
        graph_client.query = AsyncMock(side_effect=self._build_sequence([{"g": graph_iri}]))

        await tbox_builder.build([_hit(self._EMP)], "ns-x", query="employees")

        # The resolution query itself is necessarily prefix-filtered — it is the
        # one that discovers the graphs — so skip it and check its beneficiaries.
        scoped = [c[0][0] for c in graph_client.query.call_args_list[1:]]
        assert scoped, "build() issued no scoped queries"
        graph_client.ask.assert_not_awaited()  # no per-request isMapped probe
        for sparql in scoped:
            assert f"GRAPH <{graph_iri}> {{" in sparql
            assert "VALUES ?g" not in sparql
            assert "STRSTARTS(STR(?g)" not in sparql

    async def test_unresolved_graphs_fall_back_to_prefix_filter(self, tbox_builder, graph_client):
        """An unexpected graph layout must degrade to SLOW, never to no T-Box."""
        graph_client.query = AsyncMock(side_effect=self._build_sequence([]))

        ctx = await tbox_builder.build([_hit(self._EMP)], "ns-x", query="employees")

        assert any(c["uri"] == self._EMP for c in ctx.classes)
        for call in graph_client.query.call_args_list[1:]:
            assert "STRSTARTS(STR(?g)" in call[0][0]
            assert "VALUES ?g" not in call[0][0]

    async def test_resolution_failure_falls_back_and_still_builds(self, tbox_builder, graph_client):
        """A raising resolution is caught: the build continues on the fallback."""
        seq = self._build_sequence([])
        seq[0] = RuntimeError("neptune down")
        graph_client.query = AsyncMock(side_effect=seq)

        ctx = await tbox_builder.build([_hit(self._EMP)], "ns-x", query="employees")

        assert any(c["uri"] == self._EMP for c in ctx.classes)
        assert "STRSTARTS(STR(?g)" in graph_client.query.call_args_list[1][0][0]

    async def test_unsafe_graph_iris_are_dropped(self, tbox_builder, graph_client):
        """A graph IRI that cannot be safely interpolated is not interpolated."""
        safe = "https://ontology-workbench.local/ns-x/induced"
        graph_client.query = AsyncMock(
            side_effect=self._build_sequence(
                [{"g": safe}, {"g": "https://ontology-workbench.local/ns-x/a> } INJECTED {"}, {"g": ""}]
            )
        )

        await tbox_builder.build([_hit(self._EMP)], "ns-x", query="employees")

        classes_sparql = graph_client.query.call_args_list[2][0][0]
        assert f"GRAPH <{safe}> {{" in classes_sparql
        assert "INJECTED" not in classes_sparql

    async def test_graphs_resolved_once_per_namespace(self, tbox_builder, graph_client):
        """The builder is process-lived, so resolution is cached, not per query.

        Two builds for one namespace must issue ONE resolution query; a second
        namespace must not reuse the first one's graphs.
        """
        graph_a = "https://ontology-workbench.local/ns-a/induced"
        graph_b = "https://ontology-workbench.local/ns-b/induced"
        graph_client.query = AsyncMock(
            side_effect=[
                *self._build_sequence([{"g": graph_a}]),
                *self._build_sequence([])[1:],  # second build on ns-a: NO resolution
                *self._build_sequence([{"g": graph_b}]),
            ]
        )

        await tbox_builder.build([_hit(self._EMP)], "ns-a", query="employees")
        await tbox_builder.build([_hit(self._EMP)], "ns-a", query="employees again")
        await tbox_builder.build([_hit(self._EMP)], "ns-b", query="employees")

        resolutions = [c[0][0] for c in graph_client.query.call_args_list if "owl:Ontology" in c[0][0]]
        assert len(resolutions) == 2  # once for ns-a, once for ns-b
        # The cached ns-a graphs did not leak into ns-b's queries. The classes query
        # is the last one selecting ?class rows (found by content, not position).
        last_classes = [c[0][0] for c in graph_client.query.call_args_list if "SELECT DISTINCT ?class" in c[0][0]][-1]
        assert graph_b in last_classes
        assert graph_a not in last_classes

    async def test_a_failed_resolution_is_not_cached(self, tbox_builder, graph_client):
        """Caching a FAILURE is self-amplifying, so only success is cached."""
        graph_iri = "https://ontology-workbench.local/ns-a/induced"
        failing = self._build_sequence([])
        failing[0] = RuntimeError("neptune busy")
        graph_client.query = AsyncMock(side_effect=[*failing, *self._build_sequence([{"g": graph_iri}])])

        await tbox_builder.build([_hit(self._EMP)], "ns-a", query="employees")
        await tbox_builder.build([_hit(self._EMP)], "ns-a", query="employees again")

        resolutions = [c[0][0] for c in graph_client.query.call_args_list if "owl:Ontology" in c[0][0]]
        assert len(resolutions) == 2, "the failure was cached — the second build did not retry"
        # And the retry's result is actually used, not just fetched.
        assert f"GRAPH <{graph_iri}> {{" in graph_client.query.call_args_list[-1][0][0]

    async def test_a_stale_cache_entry_is_re_resolved_after_ttl(self, tbox_builder, graph_client, monkeypatch):
        """Past the TTL, a namespace is re-resolved — the branch that catches a
        newly-published graph. Cache-hit and failure-not-cached are covered
        elsewhere; this is the expiry path between them.
        """
        import coa_serve.tier2.ontop.tbox_context as tb

        graph_iri = "https://ontology-workbench.local/ns-a/induced"
        clock = {"t": 1_000.0}
        monkeypatch.setattr(tb.time, "monotonic", lambda: clock["t"])
        graph_client.query = AsyncMock(
            side_effect=[*self._build_sequence([{"g": graph_iri}]), *self._build_sequence([{"g": graph_iri}])]
        )

        await tbox_builder.build([_hit(self._EMP)], "ns-a", query="employees")
        clock["t"] += tb._GRAPH_IRI_CACHE_TTL_S + 1  # let the entry lapse
        await tbox_builder.build([_hit(self._EMP)], "ns-a", query="employees again")

        resolutions = [c[0][0] for c in graph_client.query.call_args_list if "owl:Ontology" in c[0][0]]
        assert len(resolutions) == 2, "the stale entry was not re-resolved after the TTL"

    async def test_resolved_graphs_are_carried_out_on_the_context(self, tbox_builder, graph_client):
        """The build's own queries are not the only ones that need the graphs.

        ``SPARQLValidator`` runs AFTER this build, on the same namespace, and its
        checks are the only graph queries re-paid on every validate-and-retry
        attempt. It cannot resolve them itself without a second resolution query,
        so the build hands them over.
        """
        graph_iri = "https://ontology-workbench.local/ns-x/induced"
        graph_client.query = AsyncMock(side_effect=self._build_sequence([{"g": graph_iri}]))

        ctx = await tbox_builder.build([_hit(self._EMP)], "ns-x", query="employees")

        assert ctx.graph_iris == [graph_iri]

    async def test_unresolved_graphs_leave_the_context_empty(self, tbox_builder, graph_client):
        """Empty is the input ``graph_scoped_body`` reads as "use the prefix filter"."""
        graph_client.query = AsyncMock(side_effect=self._build_sequence([]))

        ctx = await tbox_builder.build([_hit(self._EMP)], "ns-x", query="employees")

        assert ctx.graph_iris == []

    async def test_truncation_preserves_the_graphs(self, tbox_builder):
        """A prompt budget does not change which graphs exist."""
        from coa_serve.tier2.ontop.tbox_context import TBoxContext

        graph_iri = "https://ontology-workbench.local/ns-x/induced"
        ctx = TBoxContext(
            classes=[{"uri": f"{self._EMP}{i}", "label": f"Emp{i}", "parent": None} for i in range(200)],
            properties=[
                {"uri": f"https://example.org/o#p{i}", "label": f"p{i}", "domain": self._EMP, "range": "xsd:string"}
                for i in range(2000)
            ],
            graph_iris=[graph_iri],
        )

        trimmed = tbox_builder._truncate(ctx, max_tokens=500)

        assert len(trimmed.classes) < len(ctx.classes) or len(trimmed.properties) < len(ctx.properties)
        assert trimmed.graph_iris == [graph_iri]


@pytest.mark.unit
class TestObjectPropertyDomainAnchor:
    """The join-path query is anchored to the classes already in the T-Box.

    With ``?domain`` unbound, ``?domain rdfs:label ?domainLabel`` scans every label
    in the graph; a join path leaving a class the writer never sees is unusable anyway.
    """

    _EMP = "https://example.org/o#Emp"
    _DEPT = "https://example.org/o#Dept"

    @classmethod
    def _sequence(cls) -> list[list[dict]]:
        """resolve, count, classes (TWO, so join paths are fetched), props, OP, aiContext."""
        return [
            [{"g": "https://ontology-workbench.local/ns-x/induced"}],
            [{"cnt": "2"}],
            [
                {"class": cls._EMP, "label": "Emp", "parentClass": None},
                {"class": cls._DEPT, "label": "Dept", "parentClass": None},
            ],
            [],
            [],
            [],
        ]

    @staticmethod
    def _op_query(graph_client) -> str:
        matches = [c[0][0] for c in graph_client.query.call_args_list if "owl:ObjectProperty" in c[0][0]]
        assert len(matches) == 1, f"expected one join-path query, got {len(matches)}"
        return matches[0]

    async def test_selected_classes_anchor_the_query(self, tbox_builder, graph_client):
        graph_client.query = AsyncMock(side_effect=self._sequence())

        await tbox_builder.build([_hit(self._EMP), _hit(self._DEPT)], "ns-x", query="employees by dept")

        sparql = self._op_query(graph_client)
        assert f"VALUES ?domain {{ <{self._EMP}> <{self._DEPT}> }}" in sparql
        # Still graph-scoped: the anchor is in addition to, not instead of, the graph.
        assert "GRAPH <" in sparql

    async def test_join_paths_still_reach_the_context(self, tbox_builder, graph_client):
        """The anchor must not filter out the edges between the anchored classes."""
        seq = self._sequence()
        seq[4] = [
            {
                "op": "https://example.org/o#worksIn",
                "opLabel": "works_in",
                "domain": self._EMP,
                "domainLabel": "Emp",
                "range": self._DEPT,
                "rangeLabel": "Dept",
            }
        ]
        graph_client.query = AsyncMock(side_effect=seq)

        ctx = await tbox_builder.build([_hit(self._EMP), _hit(self._DEPT)], "ns-x", query="employees by dept")

        assert [op["label"] for op in ctx.object_properties] == ["works_in"]

    async def test_unsafe_class_uris_are_dropped_not_interpolated(self, tbox_builder, graph_client):
        """Class URIs come from Neptune, but they land inside SPARQL text."""
        seq = self._sequence()
        seq[2] = [
            {"class": self._EMP, "label": "Emp", "parentClass": None},
            {"class": "https://x#A> } INJECTED { <y", "label": "Bad", "parentClass": None},
        ]
        graph_client.query = AsyncMock(side_effect=seq)

        await tbox_builder.build([_hit(self._EMP)], "ns-x", query="employees")

        sparql = self._op_query(graph_client)
        assert "INJECTED" not in sparql
        assert f"VALUES ?domain {{ <{self._EMP}> }}" in sparql

    async def test_a_full_context_tbox_anchors_every_class_not_the_first_fifty(self, tbox_builder, graph_client):
        """The anchor must cover the WHOLE class list; capping it at 50 drops join paths past the cut."""
        classes = [{"class": f"https://example.org/o#C{i}", "label": f"c{i}", "parentClass": None} for i in range(175)]
        seq = self._sequence()
        seq[2] = classes
        graph_client.query = AsyncMock(side_effect=seq)

        await tbox_builder.build([], "ns-x", query="anything")

        sparql = self._op_query(graph_client)
        for row in classes:
            assert f"<{row['class']}>" in sparql, f"{row['label']} lost its join paths to the anchor cap"


@pytest.mark.unit
class TestIsSafeSparqlUri:
    """`_is_safe_sparql_uri` backs the angle-bracket-interpolation guard used in
    ~9 places in tbox_context, so its rejection behaviour is worth pinning."""

    def test_rejects_a_trailing_newline(self):
        from coa_serve.tier2.ontop.tbox_context import _is_safe_sparql_uri

        # `\Z`, not `$`: `$` would match before the trailing newline and pass.
        assert _is_safe_sparql_uri("https://ontology-workbench.local/ns-x/induced")
        assert not _is_safe_sparql_uri("https://ontology-workbench.local/ns-x/induced\n")

    def test_rejects_an_angle_bracket_breakout(self):
        from coa_serve.tier2.ontop.tbox_context import _is_safe_sparql_uri

        assert not _is_safe_sparql_uri("https://g.local/o> } INJECT {")


@pytest.mark.unit
@pytest.mark.asyncio
class TestNoMappedClasses:
    """A namespace with zero coa:isMapped classes gets an empty structured
    context (no ungated fallback) and the dark-namespace canary fires."""

    async def test_build_returns_no_classes_and_warns(self, tbox_builder, graph_client):
        import structlog

        graph_client.query = AsyncMock(return_value=[])  # every gated query matches nothing

        with structlog.testing.capture_logs() as logs:
            ctx = await tbox_builder.build([_hit("https://example.org/o#Person")], "ns-docs", query="people")

        assert ctx.classes == []
        graph_client.ask.assert_not_awaited()
        warnings = [e for e in logs if e.get("event") == "tbox_context_no_mapped_classes"]
        assert len(warnings) == 1 and warnings[0]["namespace"] == "ns-docs"

    async def test_no_ungated_class_query_reaches_the_prompt(self, tbox_builder, graph_client):
        """A SPARQL-aware fake: any class query WITHOUT the isMapped gate returns an
        unmapped ``Person``. An ungated fallback of any shape (count == 0 or an ASK
        probe) would put it in the context; the strict gate never asks for it."""
        from coa_serve.tier2.ontop.tbox_context import _IS_MAPPED_IRI

        person = "https://example.org/o#Person"

        async def query(sparql: str, *_a, **_k):
            if "owl:Class" in sparql and _IS_MAPPED_IRI not in sparql:
                return [{"class": person, "label": "Person", "parentClass": None, "cnt": "1"}]
            return []

        graph_client.query = AsyncMock(side_effect=query)
        graph_client.ask = AsyncMock(return_value=False)

        ctx = await tbox_builder.build([_hit(person)], "ns-docs", query="people")

        assert ctx.classes == []

    async def test_zero_mapped_count_skips_the_guaranteed_empty_fetch(self, tbox_builder, graph_client):
        graph_client.query = AsyncMock(return_value=[{"cnt": "0"}])

        assert await tbox_builder._try_full_namespace_context("ns-docs") == ([], [])
        graph_client.query.assert_awaited_once()
