# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for MetricOpenSearchClient with mocked OpenSearch and Bedrock."""

from __future__ import annotations

import time
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from coa_common.constants import URN_PREFIX
from coa_metrics import opensearch_client, publication
from coa_metrics.neptune_client import MetricAiContext, MetricDefinition, MetricDialect
from coa_metrics.opensearch_client import (
    MetricOpenSearchClient,
    _build_embedding_text,
)
from opensearchpy.exceptions import ConnectionTimeout, NotFoundError

pytestmark = pytest.mark.unit


@pytest.fixture
def sample_metric() -> MetricDefinition:
    return MetricDefinition(
        name="monthly_revenue",
        description="Total revenue from all orders",
        expression_dialects=[
            MetricDialect(dialect="trino", expression="SUM(orders.total_amount)"),
        ],
        data_source_id="ds-abc123",
        source_table="orders",
        ai_context=MetricAiContext(
            synonyms=["total sales", "revenue"],
            instructions="Use with order_date as time dimension.",
            examples=["What was revenue last month?"],
        ),
    )


@pytest.fixture
def metric_no_ai_context() -> MetricDefinition:
    return MetricDefinition(
        name="order_count",
        description="Number of orders",
        expression_dialects=[
            MetricDialect(dialect="trino", expression="COUNT(*)"),
        ],
        data_source_id="ds-abc123",
        source_table="orders",
    )


def test_the_publish_client_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opensearch_client, "OSS_ENDPOINT", "https://x.aoss.us-east-1.on.aws")
    monkeypatch.setenv(publication.BUDGET_ENV, "2.5")
    with patch.object(opensearch_client, "AossVectorClient") as aoss:
        MetricOpenSearchClient()._aoss()
    assert aoss.call_args.kwargs["max_retries"] == 0
    assert aoss.call_args.kwargs["timeout"] == 2.5


class TestHelpers:
    def test_build_embedding_text_with_ai_context(self, sample_metric: MetricDefinition) -> None:
        text = _build_embedding_text(sample_metric)
        assert "monthly_revenue" in text
        assert "Total revenue from all orders" in text
        assert "total sales revenue" in text
        assert "Use with order_date" in text
        assert "What was revenue last month?" in text

    def test_build_embedding_text_without_ai_context(self, metric_no_ai_context: MetricDefinition) -> None:
        text = _build_embedding_text(metric_no_ai_context)
        assert "order_count" in text
        assert "Number of orders" in text
        assert text == "order_count Number of orders"

    def test_build_embedding_text_includes_preset_phrases(self) -> None:
        from coa_common.fragment_contract import FragmentSpec

        metric = MetricDefinition(
            name="affinity_to",
            description="members with an affinity to a topic",
            expression_dialects=[],
            data_source_id="ds-1",
            source_table="members",
            fragment=FragmentSpec(
                member_key="m.id",
                presets={"interested in": {"threshold": "0.5"}, "fanatics": {"threshold": "0.8"}},
            ),
        )
        text = _build_embedding_text(metric)
        assert "interested in" in text
        assert "fanatics" in text


def _uri(name: str) -> str:
    return f"urn:{URN_PREFIX}:test-ns:metric:{name}"


class FakeAoss:
    """AOSS as the publish path calls it: one search, and bulk requests that write or delete by ``_id``."""

    def __init__(self, *existing: tuple[str, str], refuse: dict[str, int] | None = None) -> None:
        self.origins: dict[str, dict[str, str]] = {}
        self.calls: list[str] = []
        self.docs = dict(existing)  # _id -> entity_uri
        self.refuse = refuse or {}  # _id (or "write") -> status
        self.search_error: Exception | None = None
        self.raw = MagicMock()
        self.raw.search.side_effect = self._search
        self.raw.bulk.side_effect = self._bulk

    def ensure_index(self, index: str) -> str:
        return index

    def raw_client(self) -> MagicMock:
        return self.raw

    def _search(self, index: str, body: dict, request_timeout: float) -> dict:
        self.calls.append("search")
        if self.search_error is not None:
            raise self.search_error
        query = body["query"]
        filters = query.get("bool", {}).get("filter", [query])
        uris = next(set(f["terms"]["entity_uri"]) for f in filters if "terms" in f)
        terms = {k: v for f in filters for k, v in f.get("term", {}).items()}
        excluded = set(query.get("bool", {}).get("must_not", {}).get("ids", {}).get("values", []))
        hits = []
        for key, uri in self.docs.items():
            origin = {
                "namespace": "test-ns",
                "entity_type": "metric",
                "ontology_id": opensearch_client.GOVERNED_METRICS_ONTOLOGY_ID,
            }
            origin.update(self.origins.get(key, {}))
            if uri in uris and key not in excluded and all(origin[k] == v for k, v in terms.items()):
                hits.append({"_id": key, "_source": {"entity_uri": uri}})
        return {"hits": {"hits": hits[: body["size"]]}}

    def _bulk(self, body: list[dict], request_timeout: float) -> dict:
        assert 0 < request_timeout <= 3
        if "delete" in body[0]:
            ids = [action["delete"]["_id"] for action in body]
            self.calls.append(f"delete {ids}")
            return {
                "items": [{"delete": self._result(i, self.refuse.get(i, 200 if i in self.docs else 404))} for i in ids]
            }
        self.calls.append("write")
        return {"items": [{"index": self._write(doc)} for doc in body[1::2]]}

    def _write(self, doc: dict) -> dict:
        new_id = f"new-{len(self.docs)}"
        status = self.refuse.pop("write", 201)
        if status == 201:
            self.docs[new_id] = doc["entity_uri"]
        return self._result(new_id, status)

    def _result(self, doc_id: str, status: int) -> dict:
        if status == 200:
            del self.docs[doc_id]
        if status < 300:
            return {"_id": doc_id, "status": status}
        return {"_id": doc_id, "status": status, "error": {"type": f"error_{status}", "reason": "arn:aws:iam::1"}}


@pytest.fixture
def embedder() -> Iterator[MagicMock]:
    fake = MagicMock()
    fake.embed_documents.side_effect = lambda texts: [[0.1, 0.2, 0.3] for _ in texts]
    with patch.object(opensearch_client, "_make_embedder", return_value=fake) as make:
        fake.make = make
        yield fake


@pytest.fixture
def log() -> Iterator[MagicMock]:
    with patch.object(publication, "logger") as logger:
        yield logger


def _run(aoss: FakeAoss, call: str, *args: object, seconds: float = 3.0) -> object:
    client = MetricOpenSearchClient()
    client._client = aoss  # type: ignore[assignment]
    return getattr(client, call)("test-ns", *args, publication.Deadline(time.monotonic() + seconds))


def _warned(log: MagicMock, event: str, step: str, error: str, **counts: object) -> None:
    log.warning.assert_called_once_with(event, namespace="test-ns", step=step, error=error, **counts)
    assert "arn:aws" not in str(log.mock_calls)


class TestEmbedMetrics:
    @pytest.mark.usefixtures("embedder")
    def test_overlapping_successful_publications_keep_the_later_document(self, sample_metric: MetricDefinition) -> None:
        aoss = FakeAoss(("old", _uri(sample_metric.name)))

        def interleave(body: list[dict], request_timeout: float) -> dict:
            result = aoss._bulk(body, request_timeout)
            if "index" in body[0]:
                aoss.raw.bulk.side_effect = aoss._bulk
                assert _run(aoss, "embed_metrics", [sample_metric]) == []
            return result

        aoss.raw.bulk.side_effect = interleave
        assert _run(aoss, "embed_metrics", [sample_metric]) == []
        assert aoss.docs == {"new-2": _uri(sample_metric.name)}

    def test_a_metric_is_written_as_the_ontology_schema_before_its_old_document_is_deleted(
        self, embedder: MagicMock, sample_metric: MetricDefinition
    ) -> None:
        aoss = FakeAoss(("old", _uri("monthly_revenue")), ("other", _uri("other")))
        assert _run(aoss, "embed_metrics", [sample_metric], seconds=2.0) == []
        assert aoss.calls == ["search", "write", "delete ['old']"]
        assert aoss.docs == {"other": _uri("other"), "new-2": _uri("monthly_revenue")}
        (text,) = embedder.embed_documents.call_args.args[0]
        body = aoss.raw.bulk.call_args_list[0].kwargs["body"]
        assert body == [
            {"index": {"_index": "ontology-workbench-embeddings-test-ns"}},
            {
                "entity_uri": _uri("monthly_revenue"),
                "ontology_id": f"urn:{URN_PREFIX}:vocab#GovernedMetrics",
                "entity_type": "metric",
                "embedding_type": "lexical",
                "model_id": opensearch_client.BEDROCK_MODEL_ID,
                "namespace": "test-ns",
                "text": text,
                "embedding": [0.1, 0.2, 0.3],
            },
        ]
        kwargs = embedder.make.call_args.kwargs
        assert kwargs["retries"] == 0 and 1.5 < kwargs["read_timeout"] <= 2.0

    def test_many_metrics_take_one_embedding_call_one_write_one_search_and_one_delete(
        self, embedder: MagicMock
    ) -> None:
        aoss = FakeAoss(*[(f"old{i}", _uri(f"m{i}")) for i in range(3)])
        metrics = [MetricDefinition(f"m{i}", "d", [], "ds-1", "t") for i in range(3)]
        _run(aoss, "embed_metrics", [*metrics, metrics[0]])  # a repeated name is embedded once
        assert embedder.embed_documents.call_count == 1
        assert aoss.calls == ["search", "write", "delete ['old0', 'old1', 'old2']"]

    @pytest.mark.usefixtures("embedder")
    def test_a_refused_write_keeps_the_old_document_and_names_the_metric(
        self, log: MagicMock, sample_metric: MetricDefinition, metric_no_ai_context: MetricDefinition
    ) -> None:
        aoss = FakeAoss(
            ("old", _uri(sample_metric.name)), ("replaced", _uri(metric_no_ai_context.name)), refuse={"write": 429}
        )
        assert _run(aoss, "embed_metrics", [sample_metric, metric_no_ai_context]) == [sample_metric.name]
        assert aoss.docs == {"old": _uri(sample_metric.name), "new-2": _uri(metric_no_ai_context.name)}
        _warned(log, "opensearch_embed_failed", "bulk_write", "error_429", metrics=1)

    @pytest.mark.usefixtures("embedder")
    def test_a_replaced_document_left_behind_is_a_retire_failure_not_an_embed_failure(
        self, log: MagicMock, sample_metric: MetricDefinition
    ) -> None:
        aoss = FakeAoss(("old", _uri("monthly_revenue")), refuse={"old": 403})
        assert _run(aoss, "embed_metrics", [sample_metric]) == []
        _warned(log, "opensearch_retire_failed", "bulk_delete", "error_403", documents=1)

    def test_a_spent_deadline_starts_nothing(
        self, embedder: MagicMock, log: MagicMock, sample_metric: MetricDefinition
    ) -> None:
        aoss = FakeAoss()
        assert _run(aoss, "embed_metrics", [sample_metric], seconds=0) == ["monthly_revenue"]
        assert not embedder.embed_documents.called and aoss.calls == []
        _warned(log, "opensearch_embed_failed", "embedding", "budget_spent", metrics=1)


class TestDeleteMetricEmbeddings:
    def test_only_metric_documents_are_retired_across_pages(self) -> None:
        aoss = FakeAoss(*[(str(i), _uri("same")) for i in range(12)])
        aoss.origins = {"0": {"entity_type": "class"}, "1": {"ontology_id": "other"}, "2": {"namespace": "another"}}
        _run(aoss, "delete_metric_embeddings", ["same"])
        assert set(aoss.docs) == set(aoss.origins)

    def test_one_search_and_one_bulk_delete_where_only_a_refusal_is_a_failure(self, log: MagicMock) -> None:
        docs = [("a", _uri("revenue")), ("b", _uri("cost")), ("c", _uri("cost")), ("k", "x")]
        aoss = FakeAoss(*docs, refuse={"b": 404, "c": 403})
        _run(aoss, "delete_metric_embeddings", ["revenue", "cost"])
        assert aoss.calls == ["search", "delete ['a', 'b', 'c']"]
        assert aoss.docs == {"b": _uri("cost"), "c": _uri("cost"), "k": "x"}
        _warned(log, "opensearch_delete_failed", "bulk_delete", "error_403", documents=1)

    @pytest.mark.parametrize(
        "error, warned",
        [(NotFoundError(404, "index_not_found_exception", {}), False), (ConnectionTimeout("TIMEOUT", "x", None), True)],
        ids=["no-index", "timeout"],
    )
    def test_a_failed_search_is_logged_unless_there_is_no_index(
        self, log: MagicMock, error: Exception, warned: bool
    ) -> None:
        aoss = FakeAoss(("a", _uri("revenue")))
        aoss.search_error = error
        _run(aoss, "delete_metric_embeddings", ["revenue"])
        assert aoss.calls == ["search"]
        if warned:
            _warned(log, "opensearch_delete_failed", "search", "ConnectionTimeout", documents=None)
        else:
            log.warning.assert_not_called()


class TestSearchMetrics:
    def test_search_returns_results_with_entity_uri(self) -> None:
        client = MetricOpenSearchClient()
        aoss = MagicMock()
        aoss.knn_search.return_value = [
            {
                "entity_uri": f"urn:{URN_PREFIX}:test-ns:metric:revenue",
                "namespace": "test-ns",
                "text": "revenue Total revenue",
                "_score": 0.95,
            },
            {
                "entity_uri": f"urn:{URN_PREFIX}:test-ns:metric:cost",
                "namespace": "test-ns",
                "text": "cost Total cost",
                "_score": 0.82,
            },
        ]
        client._client = aoss
        results = client.search_metrics("test-ns", [0.1, 0.2, 0.3], top_k=5)

        assert len(results) == 2
        assert results[0]["metric_name"] == "revenue"
        assert results[0]["entity_uri"] == f"urn:{URN_PREFIX}:test-ns:metric:revenue"
        assert results[0]["score"] == 0.95

        kwargs = aoss.knn_search.call_args.kwargs
        assert kwargs["top_k"] == 5
        assert {"term": {"entity_type": "metric"}} in kwargs["filters"]
        assert {"term": {"namespace": "test-ns"}} in kwargs["filters"]
