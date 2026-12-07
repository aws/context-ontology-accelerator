# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph sources are reachable from their entry points: the Sources API, ontology import, the REST data layer and serve.

Each layer's own tests cover its behaviour in detail; this one walks the ways in together.
"""

from __future__ import annotations

import importlib
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_control_plane_server.models.sparql_configuration import SparqlConfiguration
from coa_ontology.catalog import ingest
from coa_ontology.catalog.graph_source_resolver import GraphSourceResolution
from coa_ontology.catalog.ingest import IngestValidationError
from coa_serve import main as serve_main
from coa_serve.orchestrator import Orchestrator
from coa_sources.api import sources_handler  # noqa: F401
from rdflib import Graph, URIRef

# sources_handler first: database_routes imports it back, so importing database_routes
# on its own is circular.
database_routes = importlib.import_module("coa_sources.api.database_routes")
# The REST data layer reads its settings at import.
with patch.dict(
    "os.environ",
    {
        "AGENTCORE_RUNTIME_ARN": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/test",
        "ONTOLOGY_PROXY_LAMBDA_ARN": "arn:aws:lambda:us-east-1:123456789012:function:test-ontology-proxy",
        "AWS_REGION": "us-east-1",
        "ALLOWED_ORIGIN": "https://test.example.com",
    },
):
    data_layer = importlib.import_module("coa_data_layer.handler")

pytestmark = pytest.mark.unit

_NS = "ns-1"
_SRC = "src-1"
_HOST = "my-graph.cluster-abc.us-east-1.neptune.amazonaws.com"
_DR = "coa_sources.api.database_routes"
_ONTOLOGY = """
@prefix owl:        <http://www.w3.org/2002/07/owl#> .
@prefix rdfs:       <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ex:         <http://example.org/o#> .
@prefix coa_import: <http://coa.amazon.com/vocab/coa_import#> .
<http://example.org/o#> a owl:Ontology .
ex:Person a owl:Class ; rdfs:label "Person" ; coa_import:dataSourceName "my-neptune" .
"""


@pytest.fixture(autouse=True)
def _api_env(monkeypatch):
    monkeypatch.setenv("ALLOWED_ORIGIN", "https://test.example.com")
    monkeypatch.setenv("AWS_REGION", "us-east-1")


def _body(response):
    return response["statusCode"], json.loads(response["body"]) if response.get("body") else {}


def _sparql_request():
    req = MagicMock()
    req.name = "support-graph"
    req.glue_configuration = None
    req.jdbc_configuration = None
    req.custom_connector_configuration = None
    req.databricks_sql_warehouse_configuration = None
    req.sparql_configuration = SparqlConfiguration.from_dict({"dataEndpoint": _HOST})
    req.metadata_enrichment_enabled = None
    return req


def _create():
    dao, sqs = MagicMock(), MagicMock()
    with (
        patch(f"{_DR}._get_dao", return_value=dao),
        patch(f"{_DR}._get_scan_dao", return_value=MagicMock()),
        patch(f"{_DR}._get_sqs", return_value=sqs),
        patch(f"{_DR}._GRAPH_VERIFY_QUEUE_URL", "https://sqs/verify"),
        patch(f"{_DR}.adjust_namespace_source_count"),
        # The deployment region is read at import; pin it so the graph host's region always matches.
        patch(f"{_DR}._AWS_REGION", "us-east-1"),
    ):
        response = database_routes._create_database_source(_sparql_request(), _NS, namespace_language="en")
    return response, dao, sqs


def _import_graph_bound_ontology():
    resolver = MagicMock(return_value={"my-neptune": GraphSourceResolution(source_id=_SRC)})
    graph = Graph().parse(data=_ONTOLOGY, format="turtle")
    classes = {URIRef("http://example.org/o#Person")}
    with patch.object(ingest, "resolve_graph_sources", resolver):
        try:
            return ingest._class_graphsource_map_from_payload(graph, classes, _NS, {}), resolver
        except IngestValidationError as exc:
            return exc, resolver


def _register_strategy():
    return serve_main._register_sparql_strategy(
        [],
        graph_client=AsyncMock(),
        llm_client=AsyncMock(),
        guardrail_id="",
        guardrail_id_provider=lambda: "",
        sources_registry=MagicMock(),
        vector_client=MagicMock(),
        oss_ontology_index="ont",
        firewall=MagicMock(),
    )


class TestTheEntryPointsAreOpen:
    def test_registering_a_graph_source_is_accepted(self):
        response, dao, sqs = _create()
        assert response["statusCode"] == 202
        sqs.send_message.assert_called_once()

    def test_importing_a_graph_bound_ontology_binds_the_class(self):
        result, resolver = _import_graph_bound_ontology()
        assert result == {"http://example.org/o#Person": _SRC}
        resolver.assert_called_once()

    def test_the_sparql_strategy_is_registered_and_pinnable(self):
        assert _register_strategy() is not None
        assert Orchestrator._has_explicit_strategy({"strategy": "nl_to_sparql"}) is True
        assert data_layer._parse_query_options({"strategy": "nl_to_sparql"}) == {"strategy": "nl_to_sparql"}
