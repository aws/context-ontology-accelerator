# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for MetricNeptuneClient with mocked SPARQL transport."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from coa_common.constants import GRAPH_BASE_URI, URN_PREFIX
from coa_common.fragment_contract import Filter, FragmentSpec, Join, JoinOn, MetricMeasure, MetricParameter
from coa_common.read_deadline import read_deadline
from coa_metrics import neptune_client
from coa_metrics.neptune_client import (
    COA_VOCAB,
    OWL,
    RDFS,
    MetricAiContext,
    MetricDefinition,
    MetricDialect,
    MetricNeptuneClient,
    _esc,
    _iri,
    _metric_uri,
    _named_graph,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def client() -> MetricNeptuneClient:
    return MetricNeptuneClient()


@pytest.fixture
def sample_metric() -> MetricDefinition:
    return MetricDefinition(
        name="monthly_revenue",
        description="Total revenue from all orders in a calendar month",
        expression_dialects=[
            MetricDialect(dialect="trino", expression="SUM(orders.total_amount)"),
            MetricDialect(dialect="postgresql", expression="SUM(orders.total_amount)"),
        ],
        data_source_id="ds-abc123",
        source_table="orders",
        default_time_grain="MONTH",
        unit="currency",
        return_type="decimal",
        ai_context=MetricAiContext(
            synonyms=["total sales", "revenue"],
            instructions="Use with order_date as time dimension.",
            examples=["What was revenue last month?"],
        ),
        ontology_concepts=[f"{GRAPH_BASE_URI}/namespace/test-ns/ontology/insurance/Order"],
        defined_by="steward@example.com",
        effective_from="2026-05-01",
    )


class TestHelpers:
    def test_iri_valid(self) -> None:
        assert _iri(f"urn:{URN_PREFIX}:test:metric/foo") == "<urn:coa:test:metric/foo>"

    def test_iri_rejects_empty(self) -> None:
        with pytest.raises(ValueError, match="non-empty"):
            _iri("")

    def test_iri_rejects_injection(self) -> None:
        with pytest.raises(ValueError, match="forbidden"):
            _iri(f"urn:{URN_PREFIX}:test> ?s ?p ?o")

    def test_esc_special_chars(self) -> None:
        assert _esc('hello "world"\nnewline') == 'hello \\"world\\"\\nnewline'

    def test_named_graph_uses_ontology_engine_scheme(self) -> None:
        # Named graph should use {base}/{namespace}/{encoded ontology_id}
        graph = _named_graph("my-ns")
        assert "my-ns" in graph
        assert "GovernedMetrics" in graph
        # Should NOT be the old format
        assert graph != f"urn:{URN_PREFIX}:my-ns:published"

    def test_metric_uri(self) -> None:
        assert _metric_uri("my-ns", "revenue") == f"urn:{URN_PREFIX}:my-ns:metric:revenue"

    def test_non_ascii_text_in_a_query_is_stored_unchanged_and_without_an_8_digit_escape(self) -> None:
        """The literal decodes to the non-ASCII text, and holds no 8-digit escape (Neptune refuses one)."""
        import json  # noqa: PLC0415

        import pyoxigraph  # noqa: PLC0415

        query = 'SELECT ?x WHERE { BIND("caf\u00e9 \U0001f600 \\u00e9" AS ?x) }'
        metric = MetricDefinition(
            name="cafe_count",
            description="d",
            expression_dialects=[MetricDialect(dialect="", expression=query)],
            data_source_id="ds",
            source_table="",
            ai_context=MetricAiContext(synonyms=["caf\u00e9"], instructions="", examples=[]),
        )
        triples = MetricNeptuneClient()._build_triples("test-ns", metric)
        assert not any("\\U" in triple for triple in triples)
        store = pyoxigraph.Store()
        store.update("INSERT DATA { " + "\n".join(triples) + " }")
        stored = {str(q.predicate.value): q.object.value for q in store}
        assert json.loads(stored[f"{COA_VOCAB}expressionDialects"]) == [{"dialect": "", "expression": query}]
        assert json.loads(stored[f"{COA_VOCAB}aiContext"])["synonyms"] == ["caf\u00e9"]


class TestCreateMetric:
    @patch("coa_metrics.neptune_client._sparql_query")
    @patch("coa_metrics.neptune_client._sparql_update")
    def test_create_builds_correct_sparql(
        self, mock_update: patch, mock_query: patch, client: MetricNeptuneClient, sample_metric: MetricDefinition
    ) -> None:
        mock_query.return_value = {"boolean": True}  # base vocabulary already seeded
        client.create_metric("test-ns", sample_metric)

        insert, release = (call.args[0] for call in mock_update.call_args_list)  # the write, then its token dropped
        assert release.startswith("DELETE DATA") and "writeToken" in release
        sparql = insert

        assert "GRAPH" in sparql
        assert "test-ns" in sparql
        assert f"urn:{URN_PREFIX}:test-ns:metric:monthly_revenue" in sparql
        assert OWL + "Class" in sparql
        assert COA_VOCAB + "GovernedMetric" in sparql
        assert "dataSourceId" in sparql
        assert "ds-abc123" in sparql
        assert "sourceTable" in sparql
        assert "orders" in sparql
        assert "defaultTimeGrain" in sparql
        assert "MONTH" in sparql
        assert "definedBy" in sparql
        assert "effectiveFrom" in sparql
        assert "governedMetricFor" in sparql
        assert f"<{GRAPH_BASE_URI}/namespace/test-ns/ontology/insurance/Order>" in sparql

    @patch("coa_metrics.neptune_client._sparql_query")
    @patch("coa_metrics.neptune_client._sparql_update")
    def test_create_skips_non_iri_ontology_concepts(
        self, mock_update: patch, mock_query: patch, client: MetricNeptuneClient
    ) -> None:
        """ontology_concepts that aren't full IRIs are skipped (they should be resolved before write)."""
        mock_query.return_value = {"boolean": True}
        metric = MetricDefinition(
            name="test",
            description="desc",
            expression_dialects=[MetricDialect(dialect="trino", expression="COUNT(*)")],
            data_source_id="ds-1",
            source_table="t",
            ontology_concepts=["Order", "not-a-uri"],
        )
        client.create_metric("ns", metric)

        sparql = mock_update.call_args[0][0]
        # Non-IRI concepts should NOT appear as governedMetricFor triples
        assert "governedMetricFor" not in sparql


class TestGetMetric:
    @patch("coa_metrics.neptune_client._sparql_query")
    def test_get_returns_metric_with_iri_concepts(self, mock_query: patch, client: MetricNeptuneClient) -> None:
        mock_query.return_value = {
            "results": {
                "bindings": [
                    {"p": {"value": RDFS + "comment"}, "o": {"value": "A test metric"}},
                    {"p": {"value": COA_VOCAB + "dataSourceId"}, "o": {"value": "ds-123"}},
                    {"p": {"value": COA_VOCAB + "sourceTable"}, "o": {"value": "orders"}},
                    {
                        "p": {"value": COA_VOCAB + "expressionDialects"},
                        "o": {"value": '[{"dialect": "trino", "expression": "SUM(x)"}]'},
                    },
                    {"p": {"value": COA_VOCAB + "unit"}, "o": {"value": "count"}},
                    {
                        "p": {"value": COA_VOCAB + "governedMetricFor"},
                        "o": {"value": f"{GRAPH_BASE_URI}/namespace/ns/ontology/x/Order"},
                    },
                ]
            }
        }

        metric = client.get_metric("test-ns", "test_metric")

        assert metric is not None
        assert metric.name == "test_metric"
        assert metric.description == "A test metric"
        assert metric.data_source_id == "ds-123"
        assert metric.source_table == "orders"
        assert len(metric.expression_dialects) == 1
        assert metric.unit == "count"
        assert metric.ontology_concepts == [f"{GRAPH_BASE_URI}/namespace/ns/ontology/x/Order"]

    @patch("coa_metrics.neptune_client._sparql_query")
    def test_get_returns_none_when_not_found(self, mock_query: patch, client: MetricNeptuneClient) -> None:
        mock_query.return_value = {"results": {"bindings": []}}
        assert client.get_metric("test-ns", "nonexistent") is None

    @patch("coa_metrics.neptune_client._sparql_query")
    def test_an_unparseable_fragment_is_logged_without_the_metric_name(
        self, mock_query: patch, client: MetricNeptuneClient
    ) -> None:
        """Every reader (an export among them) parses a metric before any grant screens it, so the log must not
        name a metric the caller may not see."""
        mock_query.return_value = {
            "results": {
                "bindings": [
                    {"p": {"value": COA_VOCAB + "dataSourceId"}, "o": {"value": "ds-1"}},
                    {"p": {"value": COA_VOCAB + "fragmentSpec"}, "o": {"value": "{not json"}},
                ]
            }
        }
        with patch.object(neptune_client, "logger", MagicMock()) as log:
            metric = client.get_metric("test-ns", "hidden_margin")
        assert metric is not None
        assert metric.fragment is None
        assert [c.args[0] for c in log.method_calls] == ["metric_fragment_unparseable"]
        assert "hidden_margin" not in repr(log.method_calls)


class TestListMetrics:
    @patch("coa_metrics.neptune_client._sparql_query")
    def test_delete_all_lists_full_names(self, query: MagicMock, client: MetricNeptuneClient) -> None:
        names = ["revenue", "regional:revenue"]
        query.return_value = {
            "results": {"bindings": [{"s": {"value": f"urn:{URN_PREFIX}:ns:metric:{n}"}} for n in names]}
        }
        assert client.list_metric_names("ns") == names
        client.list_metric_names("ns", name=names[1], limit=1)
        assert f"VALUES ?s {{ <urn:{URN_PREFIX}:ns:metric:regional:revenue> }}" in query.call_args.args[0]

    @patch("coa_metrics.neptune_client._sparql_query")
    def test_list_with_no_filters(self, mock_query: patch, client: MetricNeptuneClient) -> None:
        mock_query.side_effect = [
            {"results": {"bindings": [{"s": {"value": f"urn:{URN_PREFIX}:test-ns:metric:regional:revenue"}}]}},
            {
                "results": {
                    "bindings": [
                        {"p": {"value": RDFS + "comment"}, "o": {"value": "Revenue"}},
                        {"p": {"value": COA_VOCAB + "dataSourceId"}, "o": {"value": "ds-1"}},
                        {"p": {"value": COA_VOCAB + "sourceTable"}, "o": {"value": "orders"}},
                        {
                            "p": {"value": COA_VOCAB + "expressionDialects"},
                            "o": {"value": '[{"dialect": "trino", "expression": "SUM(x)"}]'},
                        },
                    ]
                }
            },
        ]

        metrics = client.list_metrics("test-ns")
        assert len(metrics) == 1
        assert metrics[0].name == "regional:revenue"


class TestGetMetricsBulk:
    @patch("coa_metrics.neptune_client._sparql_query")
    def test_an_empty_selection_reads_nothing(self, query: MagicMock, client: MetricNeptuneClient) -> None:
        assert client.get_metrics_bulk("test-ns", names=[]) == []
        query.assert_not_called()

    @patch("coa_metrics.neptune_client._sparql_query")
    def test_bulk_issues_single_query_for_multiple_metrics(
        self, mock_query: patch, client: MetricNeptuneClient
    ) -> None:
        """Single SPARQL round-trip fetches + groups triples for N metrics."""
        mock_query.return_value = {
            "results": {
                "bindings": [
                    {
                        "s": {"value": f"urn:{URN_PREFIX}:test-ns:metric:regional:revenue"},
                        "p": {"value": RDFS + "comment"},
                        "o": {"value": "Revenue"},
                    },
                    {
                        "s": {"value": f"urn:{URN_PREFIX}:test-ns:metric:regional:revenue"},
                        "p": {"value": COA_VOCAB + "dataSourceId"},
                        "o": {"value": "ds-1"},
                    },
                    {
                        "s": {"value": f"urn:{URN_PREFIX}:test-ns:metric:regional:revenue"},
                        "p": {"value": COA_VOCAB + "expressionDialects"},
                        "o": {"value": '[{"dialect": "trino", "expression": "SUM(x)"}]'},
                    },
                    {
                        "s": {"value": f"urn:{URN_PREFIX}:test-ns:metric:orders_count"},
                        "p": {"value": RDFS + "comment"},
                        "o": {"value": "Order count"},
                    },
                    {
                        "s": {"value": f"urn:{URN_PREFIX}:test-ns:metric:orders_count"},
                        "p": {"value": COA_VOCAB + "dataSourceId"},
                        "o": {"value": "ds-1"},
                    },
                    {
                        "s": {"value": f"urn:{URN_PREFIX}:test-ns:metric:orders_count"},
                        "p": {"value": COA_VOCAB + "expressionDialects"},
                        "o": {"value": '[{"dialect": "trino", "expression": "COUNT(*)"}]'},
                    },
                ]
            }
        }

        metrics = client.get_metrics_bulk("test-ns")

        # Exactly one round-trip regardless of metric count.
        mock_query.assert_called_once()
        names = {m.name for m in metrics}
        assert names == {"regional:revenue", "orders_count"}
        by_name = {m.name: m for m in metrics}
        assert by_name["regional:revenue"].description == "Revenue"
        assert by_name["orders_count"].description == "Order count"

    @patch("coa_metrics.neptune_client._sparql_query")
    def test_bulk_with_names_filter_adds_values_clause(self, mock_query: patch, client: MetricNeptuneClient) -> None:
        mock_query.return_value = {"results": {"bindings": []}}

        client.get_metrics_bulk("test-ns", names=["revenue", "orders_count"])

        sparql = mock_query.call_args[0][0]
        assert "VALUES ?s" in sparql
        assert f"urn:{URN_PREFIX}:test-ns:metric:revenue" in sparql
        assert f"urn:{URN_PREFIX}:test-ns:metric:orders_count" in sparql

    @patch("coa_metrics.neptune_client._sparql_query")
    def test_bulk_without_names_omits_values_clause(self, mock_query: patch, client: MetricNeptuneClient) -> None:
        mock_query.return_value = {"results": {"bindings": []}}

        client.get_metrics_bulk("test-ns")

        sparql = mock_query.call_args[0][0]
        assert "VALUES ?s" not in sparql

    @patch("coa_metrics.neptune_client._sparql_query")
    def test_bulk_returns_empty_list_when_no_matches(self, mock_query: patch, client: MetricNeptuneClient) -> None:
        mock_query.return_value = {"results": {"bindings": []}}
        assert client.get_metrics_bulk("test-ns") == []


class TestUpdateMetric:
    @patch("coa_metrics.neptune_client._sparql_update")
    def test_update_is_atomic_delete_insert(
        self, mock_update: patch, client: MetricNeptuneClient, sample_metric: MetricDefinition
    ) -> None:
        client.update_metric("test-ns", "monthly_revenue", sample_metric)

        mock_update.assert_called_once()
        sparql = mock_update.call_args[0][0]

        assert "WITH" in sparql
        assert "DELETE" in sparql
        assert "INSERT" in sparql
        assert "WHERE" in sparql


class TestDeleteMetric:
    @patch("coa_metrics.neptune_client._sparql_update")
    @patch("coa_metrics.neptune_client._sparql_query")
    def test_delete_existing_metric(self, mock_query: patch, mock_update: patch, client: MetricNeptuneClient) -> None:
        mock_query.return_value = {
            "results": {
                "bindings": [
                    {"p": {"value": RDFS + "comment"}, "o": {"value": "test"}},
                    {"p": {"value": COA_VOCAB + "dataSourceId"}, "o": {"value": "ds-1"}},
                    {"p": {"value": COA_VOCAB + "sourceTable"}, "o": {"value": "t"}},
                    {
                        "p": {"value": COA_VOCAB + "expressionDialects"},
                        "o": {"value": '[{"dialect": "x", "expression": "y"}]'},
                    },
                ]
            }
        }

        result = client.delete_metric("test-ns", "to_delete")
        assert result is True
        mock_update.assert_called_once()
        sparql = mock_update.call_args[0][0]
        assert "DELETE" in sparql
        assert f"urn:{URN_PREFIX}:test-ns:metric:to_delete" in sparql

    @patch("coa_metrics.neptune_client._sparql_query")
    def test_delete_nonexistent_returns_false(self, mock_query: patch, client: MetricNeptuneClient) -> None:
        mock_query.return_value = {"results": {"bindings": []}}
        assert client.delete_metric("test-ns", "nonexistent") is False


class TestDeleteAllMetricsForNamespace:
    @patch("coa_metrics.neptune_client._sparql_update")
    @patch("coa_metrics.neptune_client._sparql_query")
    def test_deletes_all_metrics_without_enumeration(
        self, mock_query: patch, mock_update: patch, client: MetricNeptuneClient
    ) -> None:
        """Namespace-scoped bulk delete does not call get_metric per metric."""
        mock_query.return_value = {"results": {"bindings": [{"count": {"value": "3"}}]}}

        deleted = client.delete_all_metrics_for_namespace("test-ns")

        assert deleted == 3
        mock_query.assert_called_once()
        count_query = mock_query.call_args[0][0]
        assert "COUNT(DISTINCT ?s)" in count_query
        assert "GovernedMetric" in count_query

        mock_update.assert_called_once()
        delete_sparql = mock_update.call_args[0][0]
        assert "DELETE" in delete_sparql
        assert "GovernedMetric" in delete_sparql
        # Should delete all triples for all metrics in one SPARQL update
        assert "?s ?p ?o" in delete_sparql

    @patch("coa_metrics.neptune_client._sparql_update")
    @patch("coa_metrics.neptune_client._sparql_query")
    def test_returns_zero_when_no_metrics_exist(
        self, mock_query: patch, mock_update: patch, client: MetricNeptuneClient
    ) -> None:
        """Idempotent: safe to call on empty namespace."""
        mock_query.return_value = {"results": {"bindings": [{"count": {"value": "0"}}]}}

        deleted = client.delete_all_metrics_for_namespace("empty-ns")

        assert deleted == 0
        mock_query.assert_called_once()
        mock_update.assert_not_called()

    @patch("coa_metrics.neptune_client._sparql_update")
    @patch("coa_metrics.neptune_client._sparql_query")
    def test_uses_correct_namespace_graph(
        self, mock_query: patch, mock_update: patch, client: MetricNeptuneClient
    ) -> None:
        """Deletion is scoped to the namespace's metric graph."""
        mock_query.return_value = {"results": {"bindings": [{"count": {"value": "1"}}]}}

        client.delete_all_metrics_for_namespace("my-namespace")

        count_query = mock_query.call_args[0][0]
        assert "my-namespace" in count_query
        assert "GovernedMetrics" in count_query

        delete_sparql = mock_update.call_args[0][0]
        assert "my-namespace" in delete_sparql
        assert "GovernedMetrics" in delete_sparql


class TestResolveClassUris:
    @patch("coa_metrics.neptune_client._sparql_query")
    def test_resolve_passes_full_iris_through(self, mock_query: patch, client: MetricNeptuneClient) -> None:
        result = client.resolve_class_uris("ns", ["http://example.org/Class", f"urn:{URN_PREFIX}:ns:class:X"])
        mock_query.assert_not_called()
        assert result == ["http://example.org/Class", f"urn:{URN_PREFIX}:ns:class:X"]

    @patch("coa_metrics.neptune_client._sparql_query")
    def test_resolve_looks_up_labels_in_batch(self, mock_query: patch, client: MetricNeptuneClient) -> None:
        mock_query.return_value = {
            "results": {
                "bindings": [
                    {
                        "label": {"value": "Order"},
                        "cls": {"type": "uri", "value": f"{GRAPH_BASE_URI}/namespace/ns/ontology/x/Order"},
                    },
                ]
            }
        }
        result = client.resolve_class_uris("ns", ["Order"])
        mock_query.assert_called_once()
        assert result == [f"{GRAPH_BASE_URI}/namespace/ns/ontology/x/Order"]

    @pytest.mark.parametrize(
        "class_binding",
        [
            {"type": "uri", "value": "not-an-absolute-iri"},
            {"type": "uri", "value": "ftp://example.org/Order"},
            {"type": "literal", "value": "http://example.org/Order"},
            {"type": "uri", "value": 123},
            {"type": "uri", "value": "http://example.org/not a valid iri"},
        ],
        ids=["relative", "unsupported-scheme", "wrong-binding-type", "non-string", "unsafe"],
    )
    @patch("coa_metrics.neptune_client._sparql_query")
    def test_resolve_rejects_malformed_neptune_uri_as_protocol_error(
        self,
        mock_query: patch,
        client: MetricNeptuneClient,
        class_binding: dict[str, object],
    ) -> None:
        mock_query.return_value = {
            "results": {
                "bindings": [
                    {
                        "label": {"value": "Order"},
                        "cls": class_binding,
                    },
                ]
            }
        }

        with pytest.raises(ValueError, match="ontology resolver") as raised:
            client.resolve_class_uris("ns", ["Order"])

        assert raised.value.__class__ is ValueError

    @pytest.fixture
    def rdf_dataset(self, monkeypatch: pytest.MonkeyPatch):
        """An in-memory RDF dataset that answers the resolver's SPARQL, with the ``ns`` and ``other-ns`` graphs."""
        import json

        from rdflib import Dataset, URIRef

        monkeypatch.delenv("NDB_GRAPH_URI_BASE", raising=False)
        monkeypatch.delenv("NDB_GRAPH_URI", raising=False)
        base = "https://ontology-workbench.local"
        dataset = Dataset()
        graphs = SimpleNamespace(
            own=dataset.graph(URIRef(f"{base}/ns/ontology")), other=dataset.graph(URIRef(f"{base}/other-ns/ontology"))
        )

        def run(query: str) -> dict:
            return json.loads(dataset.query(query).serialize(format="json"))

        with patch("coa_metrics.neptune_client._sparql_query", side_effect=run):
            yield graphs

    def test_resolve_matches_language_tagged_labels_by_lexical_form(
        self, client: MetricNeptuneClient, rdf_dataset: SimpleNamespace
    ) -> None:
        """A plain concept name resolves a class whose label is language-tagged.

        Runs the generated query on an in-memory RDF dataset, so it is the SPARQL
        semantics — not a string shape — that is pinned: ``"空調設備"@ja`` and the
        plain ``"空調設備"`` are different RDF terms and only compare equal by
        ``STR()``. A label in another namespace's graph still does not match.
        """
        from rdflib import OWL, RDF, RDFS, Literal, URIRef

        own, other = rdf_dataset.own, rdf_dataset.other
        tagged = URIRef("http://example.org/AirConditioner")
        plain = URIRef("http://example.org/Order")
        foreign = URIRef("http://example.org/Foreign")
        own.add((tagged, RDF.type, OWL.Class))
        own.add((tagged, RDFS.label, Literal("空調設備", lang="ja")))
        own.add((plain, RDF.type, OWL.Class))
        own.add((plain, RDFS.label, Literal("Order")))
        other.add((foreign, RDF.type, OWL.Class))
        other.add((foreign, RDFS.label, Literal("Foreign", lang="ja")))

        result = client.resolve_class_uris("ns", ["空調設備", "Order", "Foreign"])

        assert result == [str(tagged), str(plain)]

    def test_resolve_matches_synonyms_and_prefers_rdfs_label(
        self, client: MetricNeptuneClient, rdf_dataset: SimpleNamespace
    ) -> None:
        """A metric's ontology concept may name a class by a synonym.

        ``skos:altLabel`` and ``skos:prefLabel`` resolve like ``rdfs:label``. When one
        word is the ``rdfs:label`` of one class and a synonym of another, the
        ``rdfs:label`` class wins, whatever the URIs sort like.
        """
        from rdflib import OWL, RDF, RDFS, SKOS, Literal, URIRef

        own, other = rdf_dataset.own, rdf_dataset.other
        customer = URIRef("http://example.org/Customer")
        pref = URIRef("http://example.org/Partner")
        # The synonym holder sorts first by URI; the label holder must still win.
        synonym_holder = URIRef("http://example.org/A_Account")
        label_holder = URIRef("http://example.org/Z_Client")
        foreign = URIRef("http://example.org/Foreign")
        for cls in (customer, pref, synonym_holder, label_holder):
            own.add((cls, RDF.type, OWL.Class))
        own.add((customer, RDFS.label, Literal("Customer")))
        own.add((customer, SKOS.altLabel, Literal("顧客", lang="ja")))
        own.add((pref, SKOS.prefLabel, Literal("Partner")))
        own.add((synonym_holder, RDFS.label, Literal("Account")))
        own.add((synonym_holder, SKOS.altLabel, Literal("Client")))
        own.add((label_holder, RDFS.label, Literal("Client")))
        other.add((foreign, RDF.type, OWL.Class))
        other.add((foreign, SKOS.altLabel, Literal("Outsider")))

        result = client.resolve_class_uris("ns", ["顧客", "Partner", "Client", "Outsider"])

        assert result == [str(customer), str(pref), str(label_holder)]

    def test_resolve_prefers_pref_label_over_alt_label(
        self, client: MetricNeptuneClient, rdf_dataset: SimpleNamespace
    ) -> None:
        from rdflib import OWL, RDF, SKOS, Literal, URIRef

        alt_holder = URIRef("http://example.org/A_Alt")  # sorts first, so only the rank can make the other win
        pref_holder = URIRef("http://example.org/Z_Pref")
        for cls in (alt_holder, pref_holder):
            rdf_dataset.own.add((cls, RDF.type, OWL.Class))
        rdf_dataset.own.add((alt_holder, SKOS.altLabel, Literal("Buyer")))
        rdf_dataset.own.add((pref_holder, SKOS.prefLabel, Literal("Buyer")))

        assert client.resolve_class_uris("ns", ["Buyer"]) == [str(pref_holder)]

    def test_resolve_warns_when_a_name_matches_several_classes_at_the_same_rank(
        self, client: MetricNeptuneClient, rdf_dataset: SimpleNamespace
    ) -> None:
        from rdflib import OWL, RDF, SKOS, Literal, URIRef

        first, second = URIRef("http://example.org/A_One"), URIRef("http://example.org/B_Two")
        for cls in (first, second):
            rdf_dataset.own.add((cls, RDF.type, OWL.Class))
            rdf_dataset.own.add((cls, SKOS.altLabel, Literal("Shared")))

        with patch.object(neptune_client.logger, "warning") as warning:
            result = client.resolve_class_uris("ns", ["Shared"])

        assert result == [str(first)]
        warning.assert_called_once_with(
            "ontology_concept_ambiguous",
            concept="Shared",
            chosen=str(first),
            candidates=[str(first), str(second)],
            namespace="ns",
        )

    @patch("coa_metrics.neptune_client._sparql_query")
    def test_resolve_drops_unresolvable(self, mock_query: patch, client: MetricNeptuneClient) -> None:
        mock_query.return_value = {"results": {"bindings": []}}
        result = client.resolve_class_uris("ns", ["NonExistentClass"])
        assert result == []

    @patch("coa_metrics.neptune_client._sparql_query")
    def test_resolve_mixes_iris_and_labels(self, mock_query: patch, client: MetricNeptuneClient) -> None:
        mock_query.return_value = {
            "results": {
                "bindings": [{"label": {"value": "Order"}, "cls": {"type": "uri", "value": "http://example.org/Order"}}]
            }
        }
        result = client.resolve_class_uris("ns", ["http://full.uri/X", "Order"])
        assert result == ["http://full.uri/X", "http://example.org/Order"]


class TestFragmentSpecRoundTrip:
    """A fragment metric survives _build_triples -> _parse_metric unchanged."""

    def _fragment_metric(self) -> MetricDefinition:
        return MetricDefinition(
            name="affinity_to",
            description="members with affinity to a topic",
            expression_dialects=[],
            data_source_id="ds-abc123",
            source_table="members",
            fragment=FragmentSpec(
                member_key="m.id",
                joins=[Join("affinities", "a", [JoinOn("a.member_id", "m.id")], "many_to_one")],
                filters=[
                    Filter(column="a.topic_id", op="eq", param="topic"),
                    Filter(column="a.score", op="gt", param="threshold"),
                ],
                parameters=[
                    MetricParameter(name="topic", type="entity", entity_class="topic"),
                    # Values travel as strings on the real wire path (Smithy String), not Python floats.
                    MetricParameter(name="threshold", type="number", default="0.5", minimum=0, maximum=1),
                ],
                presets={"interested in": {"threshold": "0.5"}, "fanatics": {"threshold": "0.8"}},
                dimensions={"region": "m.region", "studio_city": "w.studio_city"},
                dimension_joins={"studio_city": Join("workouts", "w", [JoinOn("w.member_id", "m.id")], "one_to_many")},
                subject=["subscribers"],
                numeric=["age"],
                measures=[
                    MetricMeasure(
                        name="orders",
                        agg="count",
                        joins=[Join("orders", "o", [JoinOn("o.member_id", "m.id")])],
                        filters=[Filter(column="o.status", op="eq", value="paid")],
                    )
                ],
            ),
        )

    def _reparse(self, client: MetricNeptuneClient, metric: MetricDefinition) -> MetricDefinition:
        """Turn the metric's triples ("<s> <p> o .") back into SELECT bindings and parse them."""
        bindings: list[dict] = []
        for t in client._build_triples("test-ns", metric):
            _, rest = t[:-2].split(" ", 1)
            p_iri, o_raw = rest.split(" ", 1)
            if o_raw.startswith('"'):
                lit = o_raw[1 : o_raw.rindex('"')]
                o_val = lit.replace('\\"', '"').replace("\\\\", "\\").replace("\\n", "\n")
            else:
                o_val = o_raw[1:-1]
            bindings.append({"p": {"value": p_iri[1:-1]}, "o": {"value": o_val}})
        return client._parse_metric(metric.name, bindings)

    def test_fragment_survives_round_trip(self, client: MetricNeptuneClient) -> None:
        original = self._fragment_metric()
        parsed = self._reparse(client, original)
        assert parsed.fragment == original.fragment

    def test_full_metric_has_no_fragment(self, client: MetricNeptuneClient, sample_metric: MetricDefinition) -> None:
        parsed = self._reparse(client, sample_metric)
        assert parsed.fragment is None

    def test_unparseable_fragment_is_dropped_not_raised(self, client: MetricNeptuneClient) -> None:
        skewed = '{"member_key": "m.id", "joins": [{"x": 1}]}'
        parsed = client._parse_metric("skewed", [{"p": {"value": COA_VOCAB + "fragmentSpec"}, "o": {"value": skewed}}])
        assert parsed.fragment is None


def test_scoped_catalog_read_spends_the_remaining_transport_budget(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(neptune_client, "NEPTUNE_ENDPOINT", "https://example.invalid")
    monkeypatch.setattr(neptune_client, "_sign", lambda *_: {})
    monkeypatch.setattr(neptune_client.httpx, "Client", client)
    response = client.return_value.__enter__.return_value.post.return_value
    response.status_code = 200
    remaining = 0.05
    with read_deadline(lambda: remaining):
        neptune_client._sparql_query("ASK {}")
        timeout = client.call_args.kwargs["timeout"]
        assert timeout.connect == timeout.read == 0.05
        remaining = 0
        with pytest.raises(TimeoutError):
            neptune_client._sparql_query("ASK {}")
    client.assert_called_once()
