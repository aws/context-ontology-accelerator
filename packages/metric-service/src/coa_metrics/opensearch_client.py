# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""OpenSearch Serverless client for metric vector embeddings.

Metrics are embedded alongside ontology classes and properties in the shared
per-namespace ontology vector index (same index the ontology-engine uses). This
module is a thin wrapper over the shared
:class:`coa_common.opensearch.AossVectorClient` — it owns only the
metric-specific concerns (embedding-text construction, the metric document
schema, and ``search_metrics`` result shaping). The AOSS client, SigV4 auth,
transient-fault retry, and the canonical index mapping live in the shared
library (see its package docstring). A write's upkeep here runs within its publish deadline
(``coa_metrics.publication``): every call is tried once, and the embedding, bulk and search calls are given at most
what is left of it.

Embedding generation via Bedrock Cohere Embed v4 (DEFAULT_EMBED_MODEL_ID).
"""

from __future__ import annotations

import os
from collections.abc import Collection, Iterator, Sequence
from functools import partial
from itertools import batched
from typing import Any

import structlog
from coa_common import (
    DEFAULT_EMBED_MODEL_ID,
    GOVERNED_METRICS_ONTOLOGY_ID,
    AossVectorClient,
    BedrockEmbedder,
    ontology_vector_index_name,
)
from opensearchpy.exceptions import NotFoundError

from coa_metrics import publication
from coa_metrics.neptune_client import MetricDefinition, _metric_uri
from coa_metrics.publication import Deadline, StepFailedError, step

logger = structlog.get_logger(__name__)

OSS_ENDPOINT = os.getenv("OPENSEARCH_ENDPOINT", "")
OSS_REGION = os.getenv("AWS_REGION", "us-east-1")
OSS_INDEX_PREFIX = os.getenv("OSS_INDEX_PREFIX", "ontology-workbench-embeddings")
OSS_DIMENSIONS = int(os.getenv("OSS_DIMENSIONS", "1024"))
DEFAULT_NAMESPACE = os.getenv("DYNAMODB_DEFAULT_NAMESPACE", "default")

BEDROCK_MODEL_ID = os.getenv("BEDROCK_EMBED_MODEL_ID", os.getenv("BEDROCK_MODEL_ID", DEFAULT_EMBED_MODEL_ID))
BEDROCK_REGION = os.getenv("BEDROCK_REGION", os.getenv("AWS_REGION", "us-east-1"))


def _make_embedder(*, read_timeout: float, retries: int) -> BedrockEmbedder:
    """An embedder with the same model/dimensions as ontology + serve, bounded for one write's upkeep."""
    return BedrockEmbedder(
        model_id=BEDROCK_MODEL_ID,
        dimensions=OSS_DIMENSIONS,
        region=BEDROCK_REGION,
        read_timeout=read_timeout,
        retries=retries,
    )


def _build_embedding_text(metric: MetricDefinition) -> str:
    """Build embedding text matching ontology-engine style: label + description + synonyms.

    A fragment metric's preset phrases (e.g. "interested in", "fanatics") are included
    so the matcher can retrieve the metric by a preset the user typed, not only by its
    name or synonyms.
    """
    parts = [metric.name, metric.description]
    if metric.ai_context:
        if metric.ai_context.synonyms:
            parts.append(" ".join(metric.ai_context.synonyms))
        if metric.ai_context.instructions:
            parts.append(metric.ai_context.instructions)
        if metric.ai_context.examples:
            parts.append(" ".join(metric.ai_context.examples))
    if metric.fragment and metric.fragment.presets:
        parts.append(" ".join(metric.fragment.presets))
    return " ".join(parts)


class MetricOpenSearchClient:
    """OpenSearch Serverless client for metric vector embeddings.

    Documents are stored in the shared ontology vector index with
    entity_type="metric", conforming to the ontology-engine's schema.
    """

    def __init__(self) -> None:
        """Initialize with a lazily constructed AOSS client."""
        self._client: AossVectorClient | None = None

    def _aoss(self) -> AossVectorClient:
        """The AOSS client: one try per call; a call given no timeout of its own times out at the publish budget."""
        if self._client is None:
            if not OSS_ENDPOINT:
                raise RuntimeError("OPENSEARCH_ENDPOINT not set")
            self._client = AossVectorClient(
                endpoint=OSS_ENDPOINT,
                region=OSS_REGION,
                dimensions=OSS_DIMENSIONS,
                timeout=publication.budget_s(),
                max_retries=0,
            )
        return self._client

    def _index_name(self, namespace: str) -> str:
        """Return the shared ontology vector index name for a namespace."""
        return ontology_vector_index_name(OSS_INDEX_PREFIX, namespace, default_namespace=DEFAULT_NAMESPACE)

    def embed_metrics(self, namespace: str, metrics: Sequence[MetricDefinition], until: Deadline) -> list[str]:
        """Embed and write the metrics' documents, then delete the documents they replace; the names not written.

        Retire only documents found before a successful replacement, so at least one survives overlapping writes.
        """
        latest = {_metric_uri(namespace, m.name): m for m in metrics}  # a name written twice: its last definition
        if not latest:
            return []
        texts = [_build_embedding_text(m) for m in latest.values()]
        try:
            vectors = step(
                "embedding", until, lambda left: _make_embedder(read_timeout=left, retries=0).embed_documents(texts)
            )
            index = step("ensure_index", until, lambda _left: self._aoss().ensure_index(self._index_name(namespace)))
            old: dict[str, str] = {}
            try:
                for page in self._document_pages(index, namespace, list(latest), until):
                    old.update(page)
            except StepFailedError as failure:
                publication.warn("opensearch_retire", namespace, failure, documents=None)
            body: list[dict[str, Any]] = []
            for uri, text, vector in zip(latest, texts, vectors, strict=True):
                body += [{"index": {"_index": index}}, _document(namespace, uri, text, vector)]
            items = step("bulk_write", until, lambda left: self._bulk(body, left))
        except StepFailedError as failure:
            publication.warn("opensearch_embed", namespace, failure, metrics=len(latest))
            return [m.name for m in latest.values()]
        results = [item.get("index", {}) for item in items]
        written = {uri for uri, result in zip(latest, results, strict=False) if _ok(result)}
        if len(written) < len(latest):
            refused = [result for result in results if not _ok(result)]
            write_error = StepFailedError("bulk_write", _error_type(refused[0]) if refused else "missing_items")
            publication.warn("opensearch_embed", namespace, write_error, metrics=len(latest) - len(written))
        replaced = [doc_id for doc_id, uri in old.items() if uri in written]
        try:
            for chunk in batched(replaced, 1000):
                self._delete_ids(index, chunk, until, namespace, "opensearch_retire")
        except StepFailedError as failure:
            publication.warn("opensearch_retire", namespace, failure, documents=None)
        return [m.name for uri, m in latest.items() if uri not in written]

    def delete_metric_embeddings(self, namespace: str, names: Sequence[str], until: Deadline) -> None:
        """Delete the metrics' search documents in pages within the single request deadline."""
        uris = [_metric_uri(namespace, name) for name in dict.fromkeys(names)]
        index = self._index_name(namespace)
        try:
            for page in self._document_pages(index, namespace, uris, until):
                self._delete_ids(index, page, until, namespace, "opensearch_delete")
        except StepFailedError as failure:
            publication.warn("opensearch_delete", namespace, failure, documents=None)

    def search_metrics(
        self,
        namespace: str,
        query_embedding: list[float],
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        """k-NN search for metrics by vector similarity (server-side filtered)."""
        index = self._index_name(namespace)
        raw_hits = self._aoss().knn_search(
            index,
            query_embedding,
            top_k=top_k,
            filters=[{"term": {"entity_type": "metric"}}, {"term": {"namespace": namespace}}],
        )
        return [
            {
                "entity_uri": s.get("entity_uri"),
                "metric_name": (s.get("entity_uri") or "").rsplit(":", 1)[-1],
                "namespace": s.get("namespace"),
                "text": s.get("text"),
                "score": s.get("_score"),
            }
            for s in raw_hits
        ]

    def _bulk(self, body: list[dict[str, Any]], left: float) -> list[dict[str, Any]]:
        return self._aoss().raw_client().bulk(body=body, request_timeout=left).get("items", [])

    def _delete_ids(self, index: str, ids: Collection[str], until: Deadline, namespace: str, label: str) -> None:
        results = step("bulk_delete", until, partial(self._bulk, _deletes(index, sorted(ids))))
        _report_deletes(results, len(ids), namespace, label)

    def _document_pages(self, index: str, namespace: str, uris: list[str], until: Deadline) -> Iterator[dict[str, str]]:
        for chunk in batched(uris, 1000):
            yield from self._search_pages(index, namespace, chunk, until)

    def _search_pages(
        self, index: str, namespace: str, uris: tuple[str, ...], until: Deadline
    ) -> Iterator[dict[str, str]]:
        filters = [
            {"terms": {"entity_uri": list(uris)}},
            {"term": {"namespace": namespace}},
            {"term": {"ontology_id": GOVERNED_METRICS_ONTOLOGY_ID}},
            {"term": {"entity_type": "metric"}},
        ]
        seen: set[str] = set()
        size = min(1000, 4 * len(uris))
        while True:
            query: dict[str, Any] = {"filter": filters}
            if seen:
                query["must_not"] = {"ids": {"values": sorted(seen)}}
            body = {"size": size, "_source": ["entity_uri"], "query": {"bool": query}}
            hits = step("search", until, partial(self._search, index, body))
            ids = {doc_id: uri for doc_id, uri in hits.items() if doc_id not in seen}
            if ids:
                yield ids
            if len(hits) < size:
                return
            if not ids:
                raise StepFailedError("search", "no_progress")
            seen.update(ids)

    def _search(self, index: str, body: dict[str, Any], left: float) -> dict[str, str]:
        try:
            answer = self._aoss().raw_client().search(index=index, body=body, request_timeout=left)
        except NotFoundError:  # no index yet: nothing to delete
            return {}
        return {hit["_id"]: hit["_source"]["entity_uri"] for hit in answer.get("hits", {}).get("hits", [])}


def _document(namespace: str, entity_uri: str, text: str, embedding: list[float]) -> dict[str, Any]:
    return {
        "entity_uri": entity_uri,
        "ontology_id": GOVERNED_METRICS_ONTOLOGY_ID,
        "entity_type": "metric",
        "embedding_type": "lexical",
        "model_id": BEDROCK_MODEL_ID,
        "namespace": namespace,
        "text": text,
        "embedding": embedding,
    }


def _deletes(index: str, ids: list[str]) -> list[dict[str, Any]]:
    return [{"delete": {"_index": index, "_id": doc_id}} for doc_id in ids]


def _report_deletes(items: list[dict[str, Any]], expected: int, namespace: str, label: str) -> None:
    results = [item.get("delete", {}) for item in items]
    refused = [r for r in results if not _ok(r) and r.get("status") != 404]
    missing = max(0, expected - len(results))
    if refused or missing:
        failure = StepFailedError("bulk_delete", _error_type(refused[0]) if refused else "missing_items")
        publication.warn(label, namespace, failure, documents=len(refused) + missing)


def _ok(result: dict[str, Any]) -> bool:
    return "error" not in result and 200 <= result.get("status", 0) < 300 and bool(result.get("_id"))


def _error_type(result: dict[str, Any]) -> str:
    """The error's type (an OpenSearch exception name), never its reason text."""
    error = result.get("error")
    return str(error.get("type", "unknown")) if isinstance(error, dict) else f"status_{result.get('status')}"
