# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for SPARQL validator URI extraction and filtering."""

from __future__ import annotations

import asyncio

import pytest
from coa_serve.query_utils import IS_MAPPED_IRI, NEPTUNE_HINT_PREFIX
from coa_serve.tier2.ontop import sparql_validator
from coa_serve.tier2.ontop.sparql_validator import SAFE_URI_RE, SPARQLValidator


@pytest.mark.unit
class TestSafeUriRegex:
    def test_rejects_a_trailing_newline(self):
        """`\\Z`, not `$`: `$` matches before a trailing newline, which would let a
        newline-bearing IRI reach SPARQL interpolation. A clean IRI still passes."""
        assert SAFE_URI_RE.match("https://example.org/ontology")
        assert not SAFE_URI_RE.match("https://example.org/ontology\n")
        assert not SAFE_URI_RE.match("https://example.org/o\ninjected")


@pytest.fixture
def validator():
    """Validator with a mock graph client (no Neptune needed)."""
    from unittest.mock import AsyncMock

    mock_graph = AsyncMock()
    return SPARQLValidator(graph_client=mock_graph)


_EX = "http://example.org/ontology#"
_P = f"PREFIX ex: <{_EX}>\n"


@pytest.mark.unit
class TestURIExtraction:
    """The vocabulary terms checked against the ontology: predicates and rdf:type classes of the parsed query."""

    def test_extracts_predicates_and_type_classes(self, validator):
        sparql = _P + "SELECT ?g WHERE { ?h a ex:Housemate ; ex:hasGenreAffinity ?a , ?b . ?a ex:forGenre ?g }"
        assert validator._vocabulary_iris(sparql) == [_EX + "Housemate", _EX + "forGenre", _EX + "hasGenreAffinity"]

    def test_a_misspelt_prefixed_name_is_checked(self, validator):
        """Prefixed names are what the prompt asks for; the old text scan only saw <http...> IRIs."""
        sparql = _P + "SELECT ?h WHERE { ?h ex:hasGenreAfinity ?a }"
        assert validator._vocabulary_iris(sparql) == [_EX + "hasGenreAfinity"]

    def test_predicates_in_paths_and_exists_bodies_are_checked(self, validator):
        sparql = _P + (
            "SELECT ?h WHERE { ?h ex:hasGenreAffinity/ex:forGenre ?g "
            "FILTER NOT EXISTS { ?h ex:hasNetworkAffinity|^ex:ofNetwork ?n } }"
        )
        assert set(validator._vocabulary_iris(sparql)) == {
            _EX + p for p in ("hasGenreAffinity", "forGenre", "hasNetworkAffinity", "ofNetwork")
        }

    def test_classes_bound_by_values_are_checked(self, validator):
        sparql = _P + "SELECT ?x WHERE { VALUES ?t { ex:Genre ex:Network } ?x a ?t }"
        assert validator._vocabulary_iris(sparql) == [_EX + "Genre", _EX + "Network"]

    def test_instances_in_subject_and_object_positions_are_not_checked(self, validator):
        """An entity IRI is data, not ontology: checking it against the ontology graph would always fail."""
        sparql = _P + (
            "SELECT ?a WHERE { <http://example.org/housemate/1> ex:hasGenreAffinity ?a . "
            "?a ex:forGenre <http://example.org/genre/comedy> }"
        )
        assert validator._vocabulary_iris(sparql) == [_EX + "forGenre", _EX + "hasGenreAffinity"]

    def test_excludes_standard_vocabularies(self, validator):
        sparql = _P + (
            "SELECT ?l WHERE { ?g a <http://www.w3.org/2002/07/owl#Class> ; "
            "<http://www.w3.org/2000/01/rdf-schema#label> ?l ; <http://xmlns.com/foaf/0.1/name> ?n ; "
            "<http://purl.org/dc/elements/1.1/title> ?t ; ex:genreLabel ?gl }"
        )
        assert validator._vocabulary_iris(sparql) == [_EX + "genreLabel"]

    def test_excludes_bare_namespaces_and_non_http_iris(self, validator):
        sparql = (
            "PREFIX ex: <http://example.org/> SELECT ?x WHERE { ?x <http://example.org/> ?y ; "
            "<urn:coa:vocab#governedMetricFor> ?m ; ex:forGenre ?g }"
        )
        assert validator._vocabulary_iris(sparql) == ["http://example.org/forGenre"]

    def test_a_query_without_fixed_terms_yields_nothing(self, validator):
        assert validator._vocabulary_iris("") == []
        assert validator._vocabulary_iris("SELECT ?x WHERE { ?x ?p ?o }") == []


# ── A property deploy marked unmapped is not part of the vocabulary ────────────


_IS_MAPPED = IS_MAPPED_IRI
_TEMPLATE = "https://ontology-workbench.local/{namespace}"
_PREFIXED = (
    "PREFIX ind: <http://example.org/o#>\n"
    "SELECT ?c ?tier WHERE { ?c a ind:Customer ; ind:customer_loyaltyTier ?tier . }"
)


@pytest.mark.unit
class TestUnmappedPropertyIsRefused:
    """An attribute or relationship the designer added to a mapped class has no mapping.

    Deploy marks it ``coa:isMapped false``. A generated query that uses it is refused
    with the feedback an unknown IRI gets, so the correction loop rewrites it; one
    that does not is judged exactly as before.
    """

    async def test_the_existence_check_counts_a_marked_iri_as_missing(self):
        from unittest.mock import AsyncMock

        client = AsyncMock()
        client.query.return_value = [{"found": "1"}]
        validator = SPARQLValidator(client, graph_uri_template=_TEMPLATE)

        await validator.validate("SELECT ?t WHERE { ?c <http://example.org/o#customer_loyaltyTier> ?t }", "ns")

        assert f"FILTER NOT EXISTS {{ ?s <{_IS_MAPPED}> false }}" in client.query.call_args_list[0][0][0]

    @staticmethod
    def _graph(*, marked=(), marker_error=None, delay=0.0):
        """A graph client: the existence batch finds every term; the marker read answers ``marked``.

        ``reads`` lists the marker reads (the queries that select the marked properties).
        """
        from unittest.mock import AsyncMock

        client = AsyncMock()
        client.reads = []

        async def query(text, *_args, **_kwargs):
            if "COUNT(DISTINCT ?s)" in text:  # the existence batch of the query's terms
                return [{"found": "2"}]
            if not text.startswith(NEPTUNE_HINT_PREFIX):  # the domain and range stage reads other things
                return []
            client.reads.append(text)
            if marker_error is not None:
                raise marker_error
            if delay:
                await asyncio.sleep(delay)
            return [{"s": iri} for iri in marked]

        client.query.side_effect = query
        client.ask.return_value = False
        return client

    async def test_a_prefixed_name_marked_unmapped_is_refused_like_an_unknown_iri(self):
        client = self._graph(marked=["http://example.org/o#customer_loyaltyTier"])
        validator = SPARQLValidator(client, graph_uri_template=_TEMPLATE)

        result = await validator.validate(_PREFIXED, "ns", graph_iris=["https://ontology-workbench.local/ns/g"])

        assert result.valid is False
        assert result.error == "URI not found in ontology"
        # The namespace's marked properties, read as a whole; the query's own names are not sent.
        (marker_query,) = client.reads
        assert f"?s <{_IS_MAPPED}> false" in marker_query
        assert "customer_loyaltyTier" not in marker_query
        assert 'STRSTARTS(STR(?g), "https://ontology-workbench.local/ns/")' in marker_query
        client.ask.assert_not_called()  # refused before the domain/range stage

    async def test_the_marker_read_tells_neptune_its_budget(self):
        """A read the validation stops waiting for stops on the cluster too, with Neptune's queryTimeout hint."""
        client = self._graph()
        validator = SPARQLValidator(client, graph_uri_template=_TEMPLATE)

        await validator.validate(_PREFIXED, "ns")

        (marker_query,) = client.reads
        assert marker_query.startswith(NEPTUNE_HINT_PREFIX)
        assert marker_query.count("hint:Query") == 1
        assert "SELECT DISTINCT ?s WHERE { hint:Query hint:queryTimeout 2000 . " in marker_query

    async def test_a_failed_marker_read_refuses_nothing_and_is_read_again_after_half_a_minute(self):
        """An answer validates up to three times: it waits for a failing read once, not three times."""
        client = self._graph(marker_error=RuntimeError("neptune down"))
        now = [0.0]
        validator = SPARQLValidator(client, graph_uri_template=_TEMPLATE, clock=lambda: now[0])

        assert (await validator.validate(_PREFIXED, "ns")).valid is True
        now[0] = 29.0
        assert (await validator.validate(_PREFIXED, "ns")).valid is True
        assert len(client.reads) == 1
        now[0] = 30.0
        assert (await validator.validate(_PREFIXED, "ns")).valid is True
        assert len(client.reads) == 2

    async def test_a_marker_read_slower_than_its_budget_refuses_nothing_and_is_kept_as_failed(self, monkeypatch):
        monkeypatch.setattr(sparql_validator, "_UNMAPPED_READ_TIMEOUT_S", 0.05)
        client = self._graph(marked=["http://example.org/o#customer_loyaltyTier"], delay=1)
        validator = SPARQLValidator(client, graph_uri_template=_TEMPLATE)

        # The marker would refuse the query, but it came too late.
        assert (await validator.validate(_PREFIXED, "ns")).valid is True
        assert (await validator.validate(_PREFIXED, "ns")).valid is True
        assert len(client.reads) == 1
        assert "hint:Query hint:queryTimeout 50 . " in client.reads[0]

    async def test_the_marked_properties_are_read_once_a_minute_per_namespace(self):
        """Every Ontop answer validates its SPARQL up to three times; the marker costs one read, not one each."""
        client = self._graph()
        now = [0.0]
        validator = SPARQLValidator(client, graph_uri_template=_TEMPLATE, clock=lambda: now[0])

        for _ in range(3):
            assert (await validator.validate(_PREFIXED, "ns")).valid is True
        await validator.validate(_PREFIXED, "other-ns")
        assert len(client.reads) == 2
        now[0] = 61.0  # a deploy is seen within a minute
        await validator.validate(_PREFIXED, "ns")
        assert len(client.reads) == 3

    async def test_a_graph_source_s_validator_reads_no_markers_and_refuses_nothing_for_them(self):
        """The ``coa:isMapped false`` marker comes from the R2RML: a native writer's queries are checked without it."""
        from coa_common.constants import StructuredBackend

        client = self._graph(marked=["http://example.org/o#customer_loyaltyTier"])
        validator = SPARQLValidator(client, graph_uri_template=_TEMPLATE, backend=StructuredBackend.RDF_SPARQL)

        assert (await validator.validate(_PREFIXED, "ns")).valid is True
        assert client.reads == []
        assert f"<{_IS_MAPPED}>" not in client.query.call_args_list[0][0][0]  # nor does the existence batch count them

    def test_every_spelling_of_an_iri_resolves_to_the_iri_sparql_gives_it(self, validator):
        """What the query names is read from the parsed query, never from its text."""
        base, empty = "http://example.org/o#", "http://example.org/e#"
        sparql = (
            f"BASE <{base[:-1]}>\n"
            f"PREFIX : <{empty}>\n"
            f"PREFIX ind: <{base}>\n"
            f"PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\n"
            "SELECT ?c WHERE {\n"
            "  ?c a :Customer ; ind:customers_会員-ランク ?r ; ind:customers_会員%E3%83%BBランク ?s ;\n"
            "     ind:loyalty.tier ?t ; ind:esc\\-aped ?u ; <#relative> ?v ; ind:p1|ind:p2/^ind:p3 ?w .\n"
            '  ?c rdfs:label "ind:notATerm" .\n'
            "  FILTER(?w != ind:inFilter)\n"
            "}"
        )
        named = validator._query_iris(sparql)
        assert empty + "Customer" in named
        assert {iri for iri in named if iri.startswith(base)} == {
            base + local
            for local in (
                "customers_会員-ランク",
                "customers_会員%E3%83%BBランク",
                "loyalty.tier",
                "esc-aped",
                "relative",
                "p1",
                "p2",
                "p3",
                "inFilter",
            )
        }
        assert not any("notATerm" in iri for iri in named)


@pytest.mark.unit
class TestUnmappedPropertyAgainstTheDeployedGraph:
    """The same, against the graph a deploy writes, through the real Neptune client."""

    # A designer attribute of the mapped class whose label has two words in Japanese: the designer
    # joins them with a hyphen when it mints the IRI.
    _MEMBER_RANK = "customers_会員-ランク"

    @classmethod
    def _validator(cls, **dataset_kwargs) -> SPARQLValidator:
        from rdflib import OWL, RDF, RDFS, URIRef
        from rdflib import Literal as RdfLiteral

        from . import deployed_graph

        ds = deployed_graph.designer_v2_dataset(**dataset_kwargs)
        rank = URIRef(deployed_graph.PREFIX + cls._MEMBER_RANK)
        g = ds.graph(URIRef(deployed_graph.GRAPH))
        g.add((rank, RDF.type, OWL.DatatypeProperty))
        g.add((rank, RDFS.domain, URIRef(deployed_graph.CUSTOMERS)))
        if dataset_kwargs.get("property_markers", True):
            g.add((rank, deployed_graph.IS_MAPPED, RdfLiteral(False)))
        return SPARQLValidator(deployed_graph.neptune_over(ds), graph_uri_template=deployed_graph.TEMPLATE)

    @classmethod
    def _queries(cls) -> dict[str, str]:
        from .deployed_graph import LOYALTY_TIER, ONTOLOGY_ID, PREFIX

        prefix = f"PREFIX ind: <{PREFIX}>\n"
        mapped = ("customers_id", "customers_name", "customers_email", "orders_id", "orders_status")
        # Ten distinct, existing, unmarked full IRIs fill the existence check before the marked one.
        ten = " ".join(f"?c{i} <{PREFIX}{mapped[i % 5]}> ?v{i} ." for i in range(5))
        ten += " " + " ".join(f"?k{i} a <{PREFIX}{name}> ." for i, name in enumerate(("Customers", "PurchaseOrder")))
        ten += f" ?x <{PREFIX}orders_totalAmount> ?y . ?x <{PREFIX}orders_customerId> ?z ."
        ten += f" ?q a <{PREFIX}PremiumCustomer> ."
        return {
            "prefixed": prefix + "SELECT ?c ?tier WHERE { ?c a ind:Customers ; ind:customers_loyaltyTier ?tier . }",
            "full_iri": f"SELECT ?tier WHERE {{ ?c <{LOYALTY_TIER}> ?tier . }}",
            "relationship": prefix + "SELECT ?o WHERE { ?c a ind:Customers ; ind:customers_preferredOrder ?o . }",
            "empty_prefix": f"PREFIX : <{PREFIX}>\nSELECT ?t WHERE {{ ?c a :Customers ; :customers_loyaltyTier ?t }}",
            "base_relative": f"BASE <{ONTOLOGY_ID}>\nSELECT ?t WHERE {{ ?c <#customers_loyaltyTier> ?t }}",
            "hyphenated": prefix + f"SELECT ?r WHERE {{ ?c a ind:Customers ; ind:{cls._MEMBER_RANK} ?r . }}",
            "eleventh_full_iri": f"SELECT * WHERE {{ {ten} ?c <{LOYALTY_TIER}> ?tier . }}",
            "mapped": prefix + "SELECT ?c ?email WHERE { ?c a ind:Customers ; ind:customers_email ?email . }",
        }

    @pytest.mark.parametrize(
        "name",
        ["prefixed", "full_iri", "relationship", "empty_prefix", "base_relative", "hyphenated", "eleventh_full_iri"],
    )
    async def test_a_query_on_a_marked_property_is_refused(self, name):
        from .deployed_graph import NS

        result = await self._validator().validate(self._queries()[name], NS)

        assert result.valid is False
        assert result.error.startswith("URI not found in ontology")  # the branch's refusal names the term

    async def test_a_query_on_mapped_properties_passes(self):
        from .deployed_graph import LOYALTY_TIER, NS

        validator = self._validator()
        queries = self._queries()
        ten = queries["eleventh_full_iri"].replace(f"?c <{LOYALTY_TIER}> ?tier .", "")

        assert (await validator.validate(queries["mapped"], NS)).valid is True
        assert (await validator.validate(ten, NS)).valid is True  # the eleventh full IRI is what is refused

    @pytest.mark.parametrize(
        "name",
        ["prefixed", "full_iri", "relationship", "empty_prefix", "base_relative", "hyphenated", "mapped"],
    )
    async def test_without_property_markers_every_verdict_is_today_s(self, name):
        from coa_serve.tier2.ontop.sparql_validator import ValidationResult

        from .deployed_graph import NS

        result = await self._validator(property_markers=False).validate(self._queries()[name], NS)

        assert result == ValidationResult(valid=True)
