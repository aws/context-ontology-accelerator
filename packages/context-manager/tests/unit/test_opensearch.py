# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the serve OpenSearch VectorClient (async wrapper over the
shared AossVectorClient).

The serve client owns the async surface, ``VectorHit`` shaping, hybrid search,
and the proxy transport; the shared client owns the actual query building /
filtering / retry (tested in ``coa_common``'s
``test_opensearch_client.py``). So here we inject a mock shared client via
``client._aoss`` and assert delegation + hit shaping.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from coa_common.constants import StructuredBackend
from coa_serve.clients.opensearch import _SOURCE_FIELDS


def _client(**aoss_attrs):
    """Build a serve client with a mocked shared AossVectorClient."""
    from coa_serve.clients.opensearch import OpenSearchVectorClient

    client = OpenSearchVectorClient(endpoint="test.aoss.amazonaws.com")
    aoss = MagicMock()
    for k, v in aoss_attrs.items():
        getattr(aoss, k).return_value = v
    client._aoss = aoss
    return client, aoss


@pytest.mark.unit
class TestParseHits:
    def test_parse_hits(self):
        client, _ = _client()
        raw = {
            "hits": {
                "hits": [
                    {
                        "_id": "c1",
                        "_score": 0.92,
                        "_source": {
                            "text": "Claims SLA is 10 days",
                            "source_doc": "policy.pdf",
                            "label": "Policy.pdf",
                            "chunk_index": 3,
                            "type": "document",
                        },
                    }
                ]
            }
        }
        hits = client._parse_hits(raw)
        assert len(hits) == 1
        assert hits[0].id == "c1"
        assert hits[0].score == 0.92
        assert hits[0].text == "Claims SLA is 10 days"
        assert hits[0].metadata["label"] == "Policy.pdf"

    def test_parse_hits_empty_results(self):
        client, _ = _client()
        assert client._parse_hits({"hits": {"hits": []}}) == []

    def test_parse_hits_missing_fields(self):
        client, _ = _client()
        raw = {"hits": {"hits": [{"_id": "c2", "_score": 0.5, "_source": {"text": "some text"}}]}}
        hits = client._parse_hits(raw)
        assert hits[0].metadata["source_doc"] == ""
        assert hits[0].metadata["type"] == ""

    def test_parse_hits_keeps_missing_source_as_empty(self):
        client, _ = _client()
        raw = {
            "hits": {"hits": [{"_id": "c3", "_score": 0.8}, {"_id": "c4", "_score": 0.7, "_source": {"text": "valid"}}]}
        }
        hits = client._parse_hits(raw)
        assert len(hits) == 2
        assert hits[0].id == "c3" and hits[0].text == ""
        assert hits[1].id == "c4" and hits[1].text == "valid"


@pytest.mark.unit
class TestSourceDocumentIdentity:
    """Document identity/name resolution for GraphRAG chunk hits (#985).

    The nested fixture shape below is a real ``chunk_{tenant}`` document
    captured live from a deployed ap-northeast-1 environment, trimmed to the
    fields the ``_source`` projection requests.
    """

    _CHUNK_SOURCE = {
        "value": "外形図: 全高 98mm、レンズ部 φ120…",
        "metadata": {
            "source": {
                "sourceId": "aws:7ef12381488a4c3e9822c735d:8ca598df:2037",
                "metadata": {
                    # Staging artifact name — preprocessing converted the
                    # uploaded PDF to markdown, so this is NOT the name the
                    # user recognizes.
                    "filename": "nwcamera-NC-2600_dimensions.md",
                    "source_s3_key": "7ef12381/raw/320d3d58/nwcamera-NC-2600_dimensions.pdf",
                },
            },
        },
    }

    def test_chunk_hit_resolves_unique_id_and_display_name(self):
        """A retrieved chunk names its document: unique id + the UPLOADED
        document's name (raw-key basename), not the staging artifact's."""
        client, _ = _client()
        raw = {"hits": {"hits": [{"_id": "c1", "_score": 0.9, "_source": dict(self._CHUNK_SOURCE)}]}}

        hits = client._parse_hits(raw)

        assert hits[0].metadata["source_doc"] == "aws:7ef12381488a4c3e9822c735d:8ca598df:2037"
        assert hits[0].metadata["source_doc_name"] == "nwcamera-NC-2600_dimensions.pdf"
        assert hits[0].text == "外形図: 全高 98mm、レンズ部 φ120…"

    def test_staging_filename_is_only_the_fallback_name(self):
        """Without a raw key, the staging filename is better than nothing."""
        from coa_serve.clients.opensearch import _source_document_name

        source = {"metadata": {"source": {"sourceId": "aws:x:y:z", "metadata": {"filename": "report.md"}}}}
        assert _source_document_name(source) == "report.md"

    def test_same_path_in_two_sources_never_fuses_ids(self):
        """Regression: path-shaped metadata is NOT identity.

        Two document sources can each hold ``reports/annual.pdf``; their
        toolkit sourceIds differ, and the resolved ids must too. The shared
        path may only surface as the display name.
        """
        from coa_serve.clients.opensearch import _source_document_id, _source_document_name

        def _chunk(source_id: str) -> dict:
            return {
                "metadata": {
                    "source": {
                        "sourceId": source_id,
                        "metadata": {
                            "filename": "annual.pdf",
                            "source_s3_key": "reports/annual.pdf",
                        },
                    }
                }
            }

        chunk_a = _chunk("aws:tenant:1111:1")
        chunk_b = _chunk("aws:tenant:2222:9")

        assert _source_document_id(chunk_a) != _source_document_id(chunk_b)
        assert _source_document_id(chunk_a) == "aws:tenant:1111:1"
        assert _source_document_name(chunk_a) == _source_document_name(chunk_b) == "annual.pdf"

    def test_flat_source_doc_still_wins(self):
        from coa_serve.clients.opensearch import _source_document_id

        source = {"source_doc": "flat.pdf", **self._CHUNK_SOURCE}
        assert _source_document_id(source) == "flat.pdf"

    @pytest.mark.parametrize(
        "source",
        [
            {},
            {"metadata": None},
            {"metadata": "not-a-dict"},
            {"metadata": {"source": "bare-string"}},
            {"metadata": {"source": {"sourceId": 42, "metadata": {"filename": 7}}}},
        ],
    )
    def test_unknown_shapes_stay_empty(self, source):
        from coa_serve.clients.opensearch import _source_document_id, _source_document_name

        assert _source_document_id(source) == ""
        assert _source_document_name(source) == ""

    def test_projection_requests_the_nested_identity_fields(self):
        """The identity/name fields must be in the ``_source`` projection, or
        the resolvers never see them regardless of what the index holds."""
        from coa_serve.clients.opensearch import _SOURCE_FIELDS

        for path in (
            "metadata.source.sourceId",
            "metadata.source.metadata.source_s3_key",
            "metadata.source.metadata.filename",
        ):
            assert path in _SOURCE_FIELDS


@pytest.mark.unit
class TestConstruction:
    def test_missing_endpoint_raises(self):
        from coa_serve.clients.opensearch import OpenSearchVectorClient

        with pytest.raises(ValueError, match="OpenSearch endpoint must be provided"):
            OpenSearchVectorClient(endpoint="")


@pytest.mark.unit
class TestSearchDelegation:
    async def test_entity_type_becomes_server_side_filter_and_shapes_hits(self):
        client, aoss = _client(
            knn_search=[
                {"_id": "cls1", "_score": 0.9, "text": "Claim", "entity_type": "class"},
                {"_id": "cls2", "_score": 0.85, "text": "Policy", "entity_type": "class"},
            ]
        )
        hits = await client.search([0.1] * 8, top_k=2, index="ont-idx", entity_type="class")

        # Delegates to the shared client's knn_search with the term filter + top_k.
        kwargs = aoss.knn_search.call_args.kwargs
        assert kwargs["top_k"] == 2
        assert kwargs["filters"] == [{"term": {"entity_type": "class"}}]
        assert aoss.knn_search.call_args.args[0] == "ont-idx"
        assert [h.id for h in hits] == ["cls1", "cls2"]
        assert hits[0].metadata["entity_type"] == "class"

    async def test_require_mapped_adds_exists_filter(self):
        client, aoss = _client(knn_search=[])
        await client.search([0.1] * 8, top_k=5, entity_type="class", require_mapped=True)
        assert aoss.knn_search.call_args.kwargs["filters"] == [
            {"term": {"entity_type": "class"}},
            {"exists": {"field": "data_source_id"}},
        ]

    async def test_ontology_ids_adds_terms_filter(self):
        client, aoss = _client(knn_search=[])
        await client.search([0.1] * 8, top_k=5, entity_type="class", ontology_ids=["https://ex.org/up"])
        assert aoss.knn_search.call_args.kwargs["filters"] == [
            {"term": {"entity_type": "class"}},
            {"terms": {"ontology_id": ["https://ex.org/up"]}},
        ]

    async def test_no_filters_passes_none(self):
        client, aoss = _client(knn_search=[])
        await client.search([0.1] * 8, top_k=7)
        assert aoss.knn_search.call_args.kwargs["filters"] is None
        assert aoss.knn_search.call_args.kwargs["top_k"] == 7


@pytest.mark.unit
class TestQueryBackendFilter:
    """Absent query_backend == SQL; graph documents are matched on keyword or .keyword."""

    _IS_GRAPH = [
        {"term": {"query_backend": "RDF_SPARQL"}},
        {"term": {"query_backend.keyword": "RDF_SPARQL"}},
    ]

    async def test_rdf_sparql_backend_requires_the_graph_marker(self):
        client, aoss = _client(knn_search=[])
        await client.search([0.1] * 8, entity_type="class", query_backend=StructuredBackend.RDF_SPARQL)
        assert aoss.knn_search.call_args.kwargs["filters"] == [
            {"term": {"entity_type": "class"}},
            {"bool": {"should": self._IS_GRAPH, "minimum_should_match": 1}},
        ]

    async def test_sql_backend_excludes_graph_documents_and_keeps_unmarked_ones(self):
        client, aoss = _client(knn_search=[])
        await client.search([0.1] * 8, query_backend=StructuredBackend.SQL)
        assert aoss.knn_search.call_args.kwargs["filters"] == [{"bool": {"must_not": self._IS_GRAPH}}]

    async def test_hit_metadata_carries_query_backend(self):
        client, _ = _client(
            knn_search=[
                {"_id": "g", "text": "Ticket", "data_source_id": "src-g", "query_backend": "RDF_SPARQL"},
                {"_id": "s", "text": "Order", "data_source_id": "ds-s"},
            ]
        )
        graph_hit, sql_hit = await client.search([0.1] * 8)
        assert graph_hit.metadata["query_backend"] == "RDF_SPARQL"
        assert graph_hit.metadata["data_source_id"] == "src-g"
        assert sql_hit.metadata["query_backend"] == ""

    def test_projection_requests_query_backend(self):
        assert "query_backend" in _SOURCE_FIELDS


@pytest.mark.unit
class TestHybridAndHealth:
    async def test_search_documents_by_keys_filters_on_key_and_ranks_by_condition(self):
        client, aoss = _client(
            search_raw={
                "hits": {
                    "hits": [
                        {
                            "_id": "c9",
                            "_score": 0.4,
                            "_source": {
                                "value": "spatial disorientation led to loss of control",
                                "metadata": {
                                    "source": {
                                        "sourceId": "aws:doc:900",
                                        "metadata": {"source_s3_key": "reports/20001206X01950.md"},
                                    }
                                },
                            },
                        }
                    ]
                }
            }
        )

        hits = await client.search_documents_by_keys(
            "spatial disorientation", ["20001206X01950", "20020314X00344"], index="chunk_x", size=50
        )

        index, body = aoss.search_raw.call_args.args
        assert index == "chunk_x"
        bool_q = body["query"]["bool"]
        # Candidate documents are a server-side FILTER (match_phrase per id on the key),
        # so every candidate is reachable; the condition is a should used for ranking.
        key_should = bool_q["filter"][0]["bool"]["should"]
        matched_keys = {clause["match_phrase"]["metadata.source.metadata.source_s3_key"] for clause in key_should}
        assert matched_keys == {"20001206X01950", "20020314X00344"}
        assert any("match" in clause and "value" in clause["match"] for clause in bool_q["should"])
        # Hits are shaped like any other chunk (unique id + uploaded-file basename).
        assert hits[0].metadata["source_doc"] == "aws:doc:900"
        assert hits[0].metadata["source_doc_name"] == "20001206X01950.md"

    async def test_search_documents_by_keys_no_keys_skips_search(self):
        client, aoss = _client(search_raw={"hits": {"hits": []}})
        assert await client.search_documents_by_keys("q", [], index="chunk_x") == []
        aoss.search_raw.assert_not_called()

    async def test_health_check_ok_maps_to_healthy(self):
        client, aoss = _client(health_check={"status": "ok", "index": "document-chunks"})
        result = await client.health_check()
        assert result["status"] == "healthy"

    async def test_health_check_error_maps_to_unhealthy(self):
        client, aoss = _client(health_check={"status": "error", "error": "boom"})
        result = await client.health_check()
        assert result["status"] == "unhealthy"

    async def test_close_is_noop(self):
        client, _ = _client()
        await client.close()  # must not raise


# ── committed-run filter on chunk searches ───────────────────────────────

_SOURCE_FILTER = {"bool": {"should": [{"terms": {"metadata.source.metadata.coa_run_id.keyword": ["r1"]}}]}}
_NMSLIB_REFUSAL = "Internal search error: RequestError(400, 'Engine [NMSLIB] does not support filters')"


@pytest.mark.unit
class TestSourceFilter:
    async def test_search_source_filter_is_anded_with_the_other_filters(self):
        client, aoss = _client(knn_search=[])

        await client.search([0.1] * 8, index="chunk_x", entity_type="class", source_filter=_SOURCE_FILTER)

        assert aoss.knn_search.call_args.kwargs["filters"] == [{"term": {"entity_type": "class"}}, _SOURCE_FILTER]

    async def test_search_index_refusing_knn_filter_is_searched_exactly_from_then_on(self, monkeypatch):
        from coa_serve.clients import opensearch
        from coa_serve.clients.opensearch import VectorSearchProxyError

        metrics: list[tuple] = []
        monkeypatch.setattr(opensearch, "emit_metric", lambda *args: metrics.append(args))
        client, aoss = _client(exact_knn_search=[{"_id": "c1", "_score": 0.4, "value": "text"}])
        aoss.knn_search.side_effect = VectorSearchProxyError(_NMSLIB_REFUSAL)

        first = await client.search([0.1] * 8, top_k=3, index="chunk_x", source_filter=_SOURCE_FILTER)
        second = await client.search([0.1] * 8, top_k=3, index="chunk_x", source_filter=_SOURCE_FILTER)

        counts = [m for m in metrics if m[1] == "ChunkFilterFallback"]
        latencies = [m for m in metrics if m[1] == "ChunkFilterFallbackLatency"]
        assert counts == [("COA/Serve", "ChunkFilterFallback", 1, "Count")] * 2
        assert [(m[0], m[3]) for m in latencies] == [("COA/Serve", "Milliseconds")] * 2
        assert all(m[2] >= 0 for m in latencies)
        assert aoss.knn_search.call_count == 1
        assert aoss.exact_knn_search.call_count == 2
        assert aoss.exact_knn_search.call_args.args[0] == "chunk_x"
        assert aoss.exact_knn_search.call_args.kwargs["filters"] == [_SOURCE_FILTER]
        assert aoss.exact_knn_search.call_args.kwargs["top_k"] == 3
        assert [h.id for h in first] == [h.id for h in second] == ["c1"]

    @pytest.mark.parametrize(
        ("elapsed", "recheck", "knn_calls", "expected"),
        [
            (899.0, None, 1, "c1"),
            (900.0, [{"_id": "c2", "_score": 0.9}], 2, "c2"),
            (900.0, "refused", 2, "c1"),
            (900.0, RuntimeError("Vector search proxy returned an error"), 2, "c1"),
        ],
        ids=["within-recheck", "recheck-accepted", "recheck-refused-again", "recheck-other-error"],
    )
    async def test_search_refused_index_is_tried_filtered_again_after_the_recheck_period(
        self, elapsed, recheck, knn_calls, expected
    ):
        from coa_serve.clients.opensearch import VectorSearchProxyError

        client, aoss = _client(exact_knn_search=[{"_id": "c1", "_score": 0.4, "value": "text"}])
        refusal = VectorSearchProxyError(_NMSLIB_REFUSAL)
        aoss.knn_search.side_effect = [refusal, refusal if recheck == "refused" else recheck]

        await client.search([0.1] * 8, index="chunk_x", source_filter=_SOURCE_FILTER)
        # As if the refusal had been seen ``elapsed`` seconds ago.
        client._knn_filter_refused["chunk_x"] -= elapsed
        stale = client._knn_filter_refused["chunk_x"]
        hits = await client.search([0.1] * 8, index="chunk_x", source_filter=_SOURCE_FILTER)

        assert aoss.knn_search.call_count == knn_calls
        assert [h.id for h in hits] == [expected]
        if knn_calls == 2 and expected == "c1":
            # Searched exactly again, and not re-checked for another period.
            assert client._knn_filter_refused["chunk_x"] > stale

    async def test_exact_search_latency_is_emitted_when_the_search_fails(self, monkeypatch):
        from coa_serve.clients import opensearch
        from coa_serve.clients.opensearch import VectorSearchProxyError

        metrics: list[tuple] = []
        monkeypatch.setattr(opensearch, "emit_metric", lambda *args: metrics.append(args))
        client, aoss = _client()
        aoss.knn_search.side_effect = VectorSearchProxyError(_NMSLIB_REFUSAL)
        aoss.exact_knn_search.side_effect = RuntimeError("Vector search proxy returned an error")

        with pytest.raises(RuntimeError):
            await client.search([0.1] * 8, index="chunk_x", source_filter=_SOURCE_FILTER)

        assert [m[1] for m in metrics] == ["ChunkFilterFallback", "ChunkFilterFallbackLatency"]

    @pytest.mark.parametrize(
        ("error", "source_filter"),
        [
            (RuntimeError("Vector search proxy returned an error"), _SOURCE_FILTER),
            (RuntimeError(_NMSLIB_REFUSAL), None),
        ],
        ids=["other-error", "no-source-filter"],
    )
    async def test_search_other_failure_is_raised_not_retried(self, error, source_filter):
        client, aoss = _client()
        aoss.knn_search.side_effect = error

        with pytest.raises(RuntimeError):
            await client.search([0.1] * 8, index="chunk_x", source_filter=source_filter)
        aoss.exact_knn_search.assert_not_called()

    def test_proxy_transport_error_keeps_proxy_text_off_the_message(self):
        import json
        from types import SimpleNamespace

        from coa_serve.clients.opensearch import OpenSearchVectorClient, VectorSearchProxyError

        client = OpenSearchVectorClient.__new__(OpenSearchVectorClient)
        client._proxy_lambda_arn = "arn:aws:lambda:ap-northeast-1:123456789012:function:proxy"
        payload = json.dumps({"statusCode": 500, "error": "Internal search error: host refused"}).encode()
        client._lambda_client = MagicMock()
        client._lambda_client.invoke.return_value = {"Payload": SimpleNamespace(read=lambda: payload)}

        with pytest.raises(VectorSearchProxyError) as caught:
            client._proxy_transport("search", "chunk_x", {})

        assert str(caught.value) == "Vector search proxy returned an error"
        assert caught.value.error == "Internal search error: host refused"

    async def test_phrase_search_source_filter_restricts_without_scoring(self):
        client, aoss = _client(search_raw={"hits": {"hits": []}})

        await client.phrase_search(["Dispute 17601"], index="chunk_x", source_filter=_SOURCE_FILTER)
        filtered = aoss.search_raw.call_args.args[1]["query"]["bool"]
        await client.phrase_search(["Dispute 17601"], index="chunk_x")
        unfiltered = aoss.search_raw.call_args.args[1]["query"]["bool"]

        assert filtered["filter"] == [_SOURCE_FILTER]
        assert filtered["minimum_should_match"] == 1 and len(filtered["should"]) == 1
        assert "filter" not in unfiltered
