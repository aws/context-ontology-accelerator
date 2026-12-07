# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The native (RDF_SPARQL) translator: backend gating, prompt, calibration."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

import pytest
from coa_common.constants import StructuredBackend
from coa_serve.clients.base import ConverseResult
from coa_serve.query_utils import QUERY_BACKEND_IRI
from coa_serve.tier2.ontop.nl_to_sparql import _SYSTEM_PROMPT, NLtoSPARQL, TranslationError
from coa_serve.tier2.ontop.sparql_validator import ValidationResult
from coa_serve.tier2.ontop.tbox_context import TBoxContext
from coa_serve.tier2.ontop.types import VectorHit
from coa_serve.tier2.sparql.nl_to_sparql import NATIVE_SPARQL_SYSTEM_PROMPT, NativeNLtoSPARQL
from rdflib import OWL, RDF, RDFS, XSD, Dataset, Literal, URIRef

from . import deployed_graph

pytestmark = pytest.mark.unit

_RESPONSE = """```sparql
PREFIX ex: <http://example.org/o#>
SELECT ?ticket WHERE { ?ticket a ex:Ticket . }
```
Confidence: 0.8
"""


def _hit(score=0.9) -> VectorHit:
    uri = "http://example.org/o#Ticket"
    return VectorHit(type="ontology_class", score=score, entity_id=uri, uri=uri, metadata={})


def _wire(translator):
    """Replace the T-Box builder and validator so only the plumbing is exercised."""
    tbox = TBoxContext(
        classes=[{"uri": "http://example.org/o#Ticket", "label": "Ticket", "parent": None}], properties=[]
    )
    builder = MagicMock()
    builder.build = AsyncMock(return_value=tbox)
    builder.format_for_prompt = MagicMock(return_value="schema")
    translator._tbox_builder = builder
    translator._validator = MagicMock(validate=AsyncMock(return_value=ValidationResult(valid=True)))
    return builder


def _llm():
    llm = AsyncMock()
    llm.converse.return_value = ConverseResult(text=_RESPONSE)
    return llm


class TestBackendPlumbing:
    async def test_ontop_translator_defaults_to_the_sql_backend_and_prompt(self):
        llm = _llm()
        translator = NLtoSPARQL(AsyncMock(), llm)
        builder = _wire(translator)
        await translator.translate("tickets", "ns", vector_hits=[_hit()])
        assert builder.build.call_args.kwargs["backend"] is StructuredBackend.SQL
        assert llm.converse.call_args.kwargs["system"] == _SYSTEM_PROMPT

    async def test_native_translator_gates_to_rdf_sparql_with_the_full_prompt(self):
        llm = _llm()
        translator = NativeNLtoSPARQL(AsyncMock(), llm)
        builder = _wire(translator)
        result = await translator.translate("tickets", "ns", vector_hits=[_hit()])
        assert result.valid
        assert "SELECT ?ticket" in result.sparql
        assert builder.build.call_args.kwargs["backend"] is StructuredBackend.RDF_SPARQL
        assert llm.converse.call_args.kwargs["system"] == NATIVE_SPARQL_SYSTEM_PROMPT

    def test_native_translator_loads_no_ontop_few_shots(self):
        assert NativeNLtoSPARQL(AsyncMock(), AsyncMock())._few_shot_loader is None

    def test_native_translator_forwards_the_live_guardrail_provider(self):
        translator = NativeNLtoSPARQL(AsyncMock(), AsyncMock(), guardrail_id_provider=lambda: "gr-live")
        assert translator._effective_guardrail_id() == "gr-live"


class TestExcludedProperties:
    async def test_excluded_properties_never_reach_the_schema_or_the_result(self):
        llm = _llm()
        translator = NativeNLtoSPARQL(AsyncMock(), llm)
        builder = _wire(translator)
        title, name = "http://example.org/o#title", "http://example.org/o#name"
        builder.build.return_value = TBoxContext(
            classes=[{"uri": "http://example.org/o#Ticket", "label": "Ticket", "parent": None}],
            properties=[{"uri": title, "label": "title"}, {"uri": name, "label": "name"}],
            object_properties=[{"uri": title, "label": "title"}],
        )
        result = await translator.translate(
            "tickets", "ns", vector_hits=[_hit()], exclude_properties=frozenset({title})
        )
        (shown,) = builder.format_for_prompt.call_args.args[:1]
        assert [p["uri"] for p in shown.properties] == [name] and shown.object_properties == []
        assert [p["uri"] for p in result.tbox_context.properties] == [name]

    async def test_native_catalog_enrichment_sees_only_permitted_properties(self) -> None:
        translator = NativeNLtoSPARQL(AsyncMock(), _llm())
        builder = _wire(translator)
        title, name = "http://example.org/o#title", "http://example.org/o#name"
        builder.build.return_value.properties = [{"uri": title}, {"uri": name}]

        async def enrich(context: TBoxContext) -> TBoxContext:
            assert [p["uri"] for p in context.properties] == [name]
            context.properties = [{**p, "stored_values": ["Example"]} for p in context.properties]
            return context

        result = await translator.translate("tickets", "ns", exclude_properties=frozenset({title}), tbox_hook=enrich)
        assert result.valid
        shown = builder.format_for_prompt.call_args.args[0]
        assert shown.properties == [{"uri": name, "stored_values": ["Example"]}]

    async def test_ontop_does_not_use_native_catalog_enrichment(self) -> None:
        translator = NLtoSPARQL(AsyncMock(), _llm())
        _wire(translator)
        enrich = AsyncMock()
        await translator.translate("tickets", "ns", tbox_hook=enrich)
        enrich.assert_not_awaited()


class TestNativePrompt:
    def test_prompt_allows_graph_native_constructs_and_forbids_updates(self):
        assert "Property paths" in NATIVE_SPARQL_SYSTEM_PROMPT
        assert "NEVER emit INSERT/DELETE" in NATIVE_SPARQL_SYSTEM_PROMPT
        assert "NEVER use { SELECT" not in NATIVE_SPARQL_SYSTEM_PROMPT  # the Ontop-only rule

    def test_prompt_tells_the_model_not_to_name_a_graph(self):
        assert "NEVER use GRAPH, FROM or FROM NAMED" in NATIVE_SPARQL_SYSTEM_PROMPT

    def test_prompt_is_engine_agnostic(self):
        assert "Neptune" not in NATIVE_SPARQL_SYSTEM_PROMPT


class TestNativeCalibration:
    def _calibrate(self, sparql, score=0.9, base=0.8):
        return NativeNLtoSPARQL(AsyncMock(), AsyncMock())._calibrate_confidence(
            base, validation_passed=True, vector_hits=[_hit(score)], sparql=sparql
        )

    def test_a_moderately_complex_query_is_not_penalised(self):
        """Six triples would cost 0.05 on the Ontop path; a triple store runs them natively."""
        sparql = "SELECT * WHERE { ?a ?b ?c . ?a ?d ?e . ?e ?f ?g . ?g ?h ?i . ?i ?j ?k . ?k ?l ?m . }"
        assert self._calibrate(sparql) == pytest.approx(0.9)

    def test_a_very_complex_query_is_penalised(self):
        sparql = "SELECT * WHERE { " + " ".join(f"?a{i} ?p ?b{i} ." for i in range(14)) + " }"
        assert self._calibrate(sparql) == pytest.approx(0.85)

    def test_weak_retrieval_is_penalised(self):
        assert self._calibrate("SELECT * WHERE { ?a ?b ?c . }", score=0.3) == pytest.approx(0.75)


_SUPPORT = "http://example.org/support#"
_STATUS_SPELLINGS = pytest.mark.parametrize(
    "status", ["ex:status", f"<{_SUPPORT}status>"], ids=["prefixed", "full IRI"]
)


def _shared_attribute() -> Dataset:
    """One upload maps Account by R2RML and binds Ticket to a graph source.

    No column maps their attribute ``status``, and Account is mapped, so ingest marks it
    ``coa:isMapped false``. The marker comes from the R2RML, which maps no graph class.
    """
    ds = Dataset()
    g = ds.graph(URIRef(f"https://ontology-workbench.local/{deployed_graph.NS}/{quote(_SUPPORT, safe='')}"))
    g.add((URIRef(_SUPPORT), RDF.type, OWL.Ontology))
    status = URIRef(_SUPPORT + "status")
    g.add((status, RDF.type, OWL.DatatypeProperty))
    g.add((status, RDFS.label, Literal("status")))
    g.add((status, RDFS.range, XSD.string))
    g.add((status, deployed_graph.IS_MAPPED, Literal(False)))
    for name in ("Account", "Ticket"):
        cls = URIRef(_SUPPORT + name)
        g.add((cls, RDF.type, OWL.Class))
        g.add((cls, RDFS.label, Literal(name)))
        g.add((cls, deployed_graph.IS_MAPPED, Literal(True)))
        g.add((status, RDFS.domain, cls))
    g.add((URIRef(_SUPPORT + "Ticket"), URIRef(QUERY_BACKEND_IRI), Literal("RDF_SPARQL")))
    return ds


def _writer_naming(cls: str, status: str) -> AsyncMock:
    llm = AsyncMock()
    llm.converse.return_value = ConverseResult(
        text=f"```sparql\nPREFIX ex: <{_SUPPORT}>\nSELECT ?x ?s WHERE {{ ?x a ex:{cls} ; {status} ?s . }}\n```\n"
        "Confidence: 0.8\n"
    )
    return llm


class TestThePropertyMarkerActsOnSqlOnly:
    """The real T-Box builder and validator, over the stored graph through the real Neptune client."""

    @_STATUS_SPELLINGS
    async def test_the_native_writer_gets_and_may_use_a_graph_class_s_marked_attribute(self, status):
        llm = _writer_naming("Ticket", status)
        graph = deployed_graph.neptune_over(_shared_attribute())
        translator = NativeNLtoSPARQL(graph, llm, graph_uri_template=deployed_graph.TEMPLATE)

        result = await translator.translate("the status of each ticket", deployed_graph.NS)

        assert (result.valid, result.error) == (True, None)
        assert llm.converse.await_count == 1  # no validation retry
        assert "(label: status)" in llm.converse.call_args.kwargs["prompt"]

    @_STATUS_SPELLINGS
    async def test_the_ontop_writer_is_still_refused_the_column_it_lacks(self, status):
        llm = _writer_naming("Account", status)
        graph = deployed_graph.neptune_over(_shared_attribute())
        translator = NLtoSPARQL(graph, llm, graph_uri_template=deployed_graph.TEMPLATE)

        result = await translator.translate("the status of each account", deployed_graph.NS)

        assert (result.valid, result.error) == (False, TranslationError.VALIDATION_FAILED)
        assert "(label: status)" not in llm.converse.call_args_list[0].kwargs["prompt"]
