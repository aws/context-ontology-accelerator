# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""OpenSearch Serverless client — VectorClient implementation.

Thin async wrapper over the shared
:class:`coa_common.opensearch.AossVectorClient`. This module owns
only the serve-specific concerns:

  - async surface (the shared client is sync — calls run in a thread executor);
  - the proxy-Lambda transport for AgentCore containers that cannot reach AOSS
    directly;
  - ``VectorHit`` shaping and the ``_SOURCE_FIELDS`` projection;
  - the serve health-check contract.

Server-side filtering (Faiss/HNSW ``knn.embedding.filter``), SigV4 auth,
transient-fault retry, and the canonical mapping live in the shared library —
see its package docstring.

TODO(aoss-proxy): When AgentCore natively supports AOSS, remove the proxy path
by unsetting OPENSEARCH_PROXY_LAMBDA_ARN.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import boto3
import structlog
from coa_common import AossVectorClient, resolve_region, sync_boto_config
from coa_common.constants import StructuredBackend
from coa_common.metrics import emit_metric
from coa_common.opensearch import knn_filter_unsupported

from .base import VectorClient, VectorHit

logger = structlog.get_logger(__name__)

_METRIC_NAMESPACE = "COA/Serve"
# How long an index that refused ``knn.filter`` is searched exactly before the
# filtered query is tried again, so an index rebuilt on Faiss or Lucene goes back
# to it without a restart.
_KNN_FILTER_RECHECK_SECONDS = 900.0

_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="opensearch")


_SOURCE_FIELDS = [
    "text",
    "context_text",
    "value",
    "source_doc",
    "chunk_index",
    "namespace",
    "uri",
    "type",
    "label",
    "description",
    "entity_type",
    "entity_uri",
    "data_source_id",
    "query_backend",
    # GraphRAG chunk indexes (``chunk_{tenant}``) carry the document identity
    # nested inside the toolkit's node metadata, not as a flat ``source_doc``
    # key. Project only the identity fields — pulling ``metadata`` whole would
    # drag the serialized ``_node_content`` node (chunk text duplicated as
    # JSON) into every hit.
    "metadata.source.sourceId",
    "metadata.source.metadata.source_s3_key",
    "metadata.source.metadata.filename",
]


def _source_document_id(source: dict) -> str:
    """Resolve the unique document identity of a GraphRAG chunk hit.

    A flat ``source_doc`` field wins when present. GraphRAG chunk documents
    written by the ingest pipeline have no such field; their unique identity is
    the toolkit's ``sourceId`` at ``metadata.source.sourceId``. Path-shaped
    metadata (``source_s3_key``, ``filename``) is deliberately NOT used as the
    identity: it is not unique — two document sources can hold the same
    ``reports/annual.pdf`` key in different buckets — so it would fuse distinct
    documents under one id. The human-readable name is a separate field (see
    :func:`_source_document_name`), matching the API's
    ``sourceDocumentId`` / ``sourceDocumentName`` split.
    """
    flat = source.get("source_doc", "")
    if isinstance(flat, str) and flat:
        return flat
    nested_source = _nested_source(source)
    source_id = nested_source.get("sourceId")
    return source_id if isinstance(source_id, str) else ""


def _source_document_name(source: dict) -> str:
    """Resolve the human-readable document name of a chunk hit.

    The name users recognize is the UPLOADED document's — the basename of the
    raw ``source_s3_key``. The ingest ``filename`` is the STAGING artifact's
    name and changes extension when preprocessing converts the document
    (``report.pdf`` is staged as ``report.md``), so it is only the fallback.
    A display name, not an identity — distinct documents may share it.
    """
    nested_metadata = _nested_source(source).get("metadata")
    if not isinstance(nested_metadata, dict):
        return ""
    s3_key = nested_metadata.get("source_s3_key")
    if isinstance(s3_key, str) and s3_key:
        return s3_key.rsplit("/", 1)[-1]
    filename = nested_metadata.get("filename")
    return filename if isinstance(filename, str) else ""


def _nested_source(source: dict) -> dict:
    """The toolkit's nested ``metadata.source`` dict, or ``{}`` off-shape."""
    metadata = source.get("metadata")
    if isinstance(metadata, dict):
        nested_source = metadata.get("source")
        if isinstance(nested_source, dict):
            return nested_source
    return {}


class VectorSearchProxyError(RuntimeError):
    """The search proxy Lambda reported a failure.

    ``error`` keeps the proxy's error text for classification and logs only: it
    can name backend detail, so the message stays generic. It is empty for a
    Lambda ``FunctionError``, whose raw payload is only logged, so only a failure
    the proxy reports with a status code can be classified.
    """

    def __init__(self, error: str = "") -> None:
        """Keep the proxy's error text off the message."""
        super().__init__("Vector search proxy returned an error")
        self.error = error


class OpenSearchVectorClient(VectorClient):
    """OpenSearch Serverless k-NN + hybrid search client (async)."""

    def __init__(
        self,
        endpoint: str | None = None,
        region: str | None = None,
        index: str = "document-chunks",
        timeout: int = 60,
    ):
        """Configure the AOSS endpoint, region, index, and optional search proxy.

        Args:
            endpoint: AOSS collection host. Defaults to the ``OPENSEARCH_ENDPOINT`` env var.
            region: AWS region for SigV4 signing. Defaults to the resolved region.
            index: Default index name for searches and counts.
            timeout: Request timeout in seconds.

        Raises:
            ValueError: If no endpoint is provided via arg or env var.
        """
        self._endpoint = endpoint or os.environ.get("OPENSEARCH_ENDPOINT", "")
        self._region = region or resolve_region()
        self._index = index
        self._timeout = timeout
        # Indexes seen refusing ``knn.filter`` (NMSLIB), with when: searched exactly
        # until ``_KNN_FILTER_RECHECK_SECONDS`` later.
        self._knn_filter_refused: dict[str, float] = {}
        if not self._endpoint:
            raise ValueError("OpenSearch endpoint must be provided via constructor arg or OPENSEARCH_ENDPOINT env var")
        self._proxy_lambda_arn = os.environ.get("OPENSEARCH_PROXY_LAMBDA_ARN", "")
        self._lambda_client: Any = None
        if self._proxy_lambda_arn:
            self._lambda_client = boto3.client("lambda", region_name=self._region, config=sync_boto_config())
        # Shared AOSS client. When a proxy is configured it becomes search-only
        # (the transport routes every search through the Lambda); otherwise it's
        # a direct SigV4 client. The store dimension is irrelevant for reads.
        self._aoss = AossVectorClient(
            endpoint=self._endpoint,
            region=self._region,
            timeout=self._timeout,
            transport=self._proxy_transport if self._proxy_lambda_arn else None,
        )

    def _proxy_transport(self, action: str, index: str, body: dict) -> dict:
        """Synchronous search-proxy Lambda call (runs inside the thread executor)."""
        payload = json.dumps({"action": action, "index": index, "body": body or {}})
        response = self._lambda_client.invoke(
            FunctionName=self._proxy_lambda_arn,
            InvocationType="RequestResponse",
            Payload=payload.encode(),
        )
        raw = response["Payload"].read()
        if response.get("FunctionError"):
            logger.error("lambda_proxy_function_error", raw=raw.decode())
            raise VectorSearchProxyError()
        response_payload = json.loads(raw)
        if response_payload.get("statusCode") != 200:
            error = str(response_payload.get("error", "unknown"))
            logger.error("lambda_proxy_error", status=response_payload.get("statusCode"), error=error)
            raise VectorSearchProxyError(error)
        return response_payload.get("body", {})

    async def _run(self, fn, *args, **kwargs):
        """Run a sync shared-client call in the thread executor."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(_EXECUTOR, lambda: fn(*args, **kwargs))

    @staticmethod
    def _backend_filter(backend: StructuredBackend) -> dict[str, Any]:
        """k-NN filter keeping only documents answered by ``backend``.

        Import writes ``query_backend`` on graph (``RDF_SPARQL``) class documents only,
        so an ABSENT field means SQL and pre-existing documents need no re-index. The
        value is matched on both ``query_backend`` (keyword on indexes created with
        it) and ``query_backend.keyword`` (its dynamic sub-field on older indexes, where
        the top-level field is analyzed text and an exact ``term`` cannot match).
        """
        value = StructuredBackend.RDF_SPARQL.value
        is_graph = [{"term": {"query_backend": value}}, {"term": {"query_backend.keyword": value}}]
        if backend == StructuredBackend.RDF_SPARQL:
            return {"bool": {"should": is_graph, "minimum_should_match": 1}}
        return {"bool": {"must_not": is_graph}}

    async def search(
        self,
        query_vector: list[float],
        *,
        namespace: str = "",
        top_k: int = 5,
        index: str | None = None,
        entity_type: str | None = None,
        require_mapped: bool = False,
        ontology_ids: list[str] | None = None,
        query_backend: StructuredBackend | None = None,
        source_filter: dict | None = None,
    ) -> list[VectorHit]:
        """k-NN vector search, optionally filtered by entity_type / mapped-only / ontology / backend / source.

        Filters are pushed SERVER-SIDE into the k-NN ``filter`` clause, which a
        Faiss or Lucene index applies, so the engine returns the true top-``k``
        within the filtered subset in one round-trip. An NMSLIB index refuses the
        clause; see ``source_filter`` below.

        - ``entity_type`` → ``term`` on the ``entity_type`` keyword field.
        - ``require_mapped`` → ``exists`` on ``data_source_id`` (written only for
          R2RML-mapped, Tier-2-capable classes).
        - ``ontology_ids`` → ``terms`` on the ``ontology_id`` keyword field.
        - ``query_backend`` → only documents answered by that backend; absent is SQL
          (see :meth:`_backend_filter`). Keeps graph classes out of the SQL
          strategies' retrieval and SQL classes out of the SPARQL strategy's.
        - ``source_filter`` → a ready clause on chunk source metadata (the
          committed-run predicate). An index that refuses ``knn.filter``
          (NMSLIB) is searched exactly for ``_KNN_FILTER_RECHECK_SECONDS``, then
          the filtered query is tried again.
        """
        filters: list[dict[str, Any]] = []
        if entity_type:
            filters.append({"term": {"entity_type": entity_type}})
        if require_mapped:
            filters.append({"exists": {"field": "data_source_id"}})
        if ontology_ids:
            filters.append({"terms": {"ontology_id": list(ontology_ids)}})
        if query_backend is not None:
            filters.append(self._backend_filter(query_backend))
        if source_filter is not None:
            filters.append(source_filter)
        target = index or self._index
        refused_at = self._knn_filter_refused.get(target)
        if (
            source_filter is not None
            and refused_at is not None
            and time.monotonic() - refused_at < _KNN_FILTER_RECHECK_SECONDS
        ):
            return await self._exact_search(target, query_vector, top_k, filters)
        try:
            raw = await self._run(
                self._aoss.knn_search,
                target,
                query_vector,
                top_k=top_k,
                filters=filters or None,
                source=_SOURCE_FIELDS,
            )
        except Exception as exc:
            refused = knn_filter_unsupported(f"{getattr(exc, 'error', '')} {exc}")
            # A re-check that fails for another reason still has the exact search,
            # which serves any engine, so it does not fail the request.
            if source_filter is None or not (refused or refused_at is not None):
                raise
            logger.warning("knn_filter_refused_exact_search", index=target, refused=refused)
            self._knn_filter_refused[target] = time.monotonic()
            return await self._exact_search(target, query_vector, top_k, filters)
        return [self._to_hit(s) for s in raw]

    async def _exact_search(
        self, index: str, query_vector: list[float], top_k: int, filters: list[dict[str, Any]]
    ) -> list[VectorHit]:
        emit_metric(_METRIC_NAMESPACE, "ChunkFilterFallback", 1, "Count")

        def timed() -> list[dict]:
            # Timed in the executor thread, so a search whose caller timed out and
            # moved on is still measured, without the wait for a free thread.
            started = time.perf_counter()
            try:
                return self._aoss.exact_knn_search(
                    index, query_vector, top_k=top_k, filters=filters, source=_SOURCE_FIELDS
                )
            finally:
                latency_ms = (time.perf_counter() - started) * 1000
                emit_metric(_METRIC_NAMESPACE, "ChunkFilterFallbackLatency", latency_ms, "Milliseconds")

        raw = await self._run(timed)
        return [self._to_hit(s) for s in raw]

    async def phrase_search(
        self, phrases: list[str], *, index: str, size: int = 50, source_filter: dict | None = None
    ) -> list[dict[str, Any]]:
        """Keyword (BM25) search for exact phrases over the raw chunk text field.

        GraphRAG chunk indexes store each chunk's raw text in ``value`` (an
        analyzed text field), so a ``match_phrase`` per phrase finds chunks that
        literally contain a name, identifier or quoted phrase — which an embedding
        search over summaries does not guarantee. Each phrase is a named clause, so
        every hit reports which phrases it matched. The query is a top-level
        ``bool`` (the shape the search proxy accepts) and the proxy caps ``size``.
        ``source_filter`` (the committed-run predicate) restricts the hits without
        scoring them.

        Returns:
            One dict per hit: ``chunk_id`` (the toolkit chunk id), ``source_id``,
            ``source_s3_key``, ``text``, ``score`` and ``matched`` (indexes into
            ``phrases``).
        """
        clauses = [
            {"match_phrase": {"value": {"query": phrase, "_name": f"p{i}"}}}
            for i, phrase in enumerate(phrases)
            if phrase and phrase.strip()
        ]
        if not clauses:
            return []
        query: dict[str, Any] = {"should": clauses, "minimum_should_match": 1}
        if source_filter is not None:
            query["filter"] = [source_filter]
        body: dict[str, Any] = {
            "size": size,
            "query": {"bool": query},
            "_source": [
                "value",
                "metadata.chunk.chunkId",
                "metadata.source.sourceId",
                "metadata.source.metadata.source_s3_key",
            ],
        }
        results = await self._run(self._aoss.search_raw, index, body)
        hits: list[dict[str, Any]] = []
        for hit in results.get("hits", {}).get("hits", []):
            source = hit.get("_source") or {}
            metadata = source.get("metadata") if isinstance(source.get("metadata"), dict) else {}
            chunk_meta = metadata.get("chunk") if isinstance(metadata.get("chunk"), dict) else {}
            nested = _nested_source(source)
            nested_meta = nested.get("metadata") if isinstance(nested.get("metadata"), dict) else {}
            matched = []
            for name in hit.get("matched_queries") or []:
                if isinstance(name, str) and name.startswith("p") and name[1:].isdigit():
                    matched.append(int(name[1:]))
            hits.append(
                {
                    "chunk_id": chunk_meta.get("chunkId") or hit.get("_id", ""),
                    "source_id": nested.get("sourceId", "") or "",
                    "source_s3_key": nested_meta.get("source_s3_key", "") or "",
                    "text": source.get("value", "") or "",
                    "score": hit.get("_score") or 0.0,
                    "matched": matched,
                }
            )
        return hits

    async def search_documents_by_keys(
        self, query_text: str, document_keys: list[str], *, index: str, size: int = 100
    ) -> list[VectorHit]:
        """Chunks from EXACTLY the named source documents, ranked by a text condition.

        Unlike :meth:`search` (k-NN over the whole index, after which a caller must
        post-filter to the documents it wants — which never surfaces a candidate
        document outside the global top-k), this restricts the search SERVER-SIDE to
        the documents whose raw ``source_s3_key`` contains one of ``document_keys``
        (e.g. the record ids a structured/SQL step returned) and ranks the matching
        chunks by ``query_text``. Every named document is therefore reachable
        regardless of its global similarity, so a set-aggregation answer can be
        checked against the FULL candidate set rather than the top few.

        The key match is a ``match_phrase`` on the analyzed ``source_s3_key`` field
        (the same identity field the projection reads), so a bare id
        (``20001206X01950``) matches its full key (``.../20001206X01950.md``).
        ``query_text`` is a BM25 ``should`` used only for ranking — a candidate whose
        text does not literally mention the condition is still returned (ranked
        lower) so it can be judged, not silently dropped. Scoped to ``index`` (the
        request namespace's own chunk index), so nothing outside the namespace is
        reachable and every hit is shaped like any other chunk. Returns at most
        ``size`` hits; ``[]`` when no usable keys are supplied.
        """
        phrases = [k.strip() for k in (document_keys or []) if isinstance(k, str) and k.strip()]
        if not phrases:
            return []
        key_field = "metadata.source.metadata.source_s3_key"
        key_clauses = [{"match_phrase": {key_field: phrase}} for phrase in phrases]
        should: list[dict[str, Any]] = []
        if isinstance(query_text, str) and query_text.strip():
            should.append({"match": {"value": {"query": query_text}}})
        body: dict[str, Any] = {
            "size": size,
            "query": {
                "bool": {
                    "filter": [{"bool": {"should": key_clauses, "minimum_should_match": 1}}],
                    "should": should,
                }
            },
            "_source": _SOURCE_FIELDS,
        }
        results = await self._run(self._aoss.search_raw, index, body)
        return self._parse_hits(results)

    # ── hit shaping ──────────────────────────────────────────────────────

    def _to_hit(self, source: dict) -> VectorHit:
        """Shape a shared-client hit dict (``_source`` + ``_score``/``_id``) into a VectorHit."""
        return VectorHit(
            id=source.get("_id", "") or "",
            text=source.get("text", "") or source.get("value", ""),
            score=source.get("_score") or 0.0,
            metadata={
                "source_doc": _source_document_id(source),
                "source_doc_name": _source_document_name(source),
                "chunk_index": source.get("chunk_index"),
                "namespace": source.get("namespace", ""),
                "uri": source.get("uri", source.get("entity_uri", "")),
                "type": source.get("type", source.get("entity_type", "")),
                # Only a real label: ingest writes none for ontology entities, and
                # VectorHit.ontology_label reads a class's name from its text.
                "label": source.get("label", ""),
                "description": source.get("description", ""),
                "entity_type": source.get("entity_type", ""),
                "entity_uri": source.get("entity_uri", ""),
                "data_source_id": source.get("data_source_id", ""),
                # "" for SQL and pre-existing documents (absent == SQL).
                "query_backend": source.get("query_backend", ""),
                # Richer schema context (e.g. column allowed values) for the
                # NL→SQL generation prompt; absent for entities without it.
                "context_text": source.get("context_text", ""),
            },
        )

    def _parse_hits(self, results: dict) -> list[VectorHit]:
        """Parse a raw OpenSearch response into VectorHit objects.

        Hits with no ``_source`` still yield a VectorHit carrying only the id and
        score.
        """
        hits = []
        for hit in results.get("hits", {}).get("hits", []):
            if "_source" not in hit:
                hits.append(VectorHit(id=hit.get("_id", ""), text="", score=hit.get("_score", 0.0) or 0.0))
                continue
            source = {**hit["_source"], "_id": hit.get("_id", ""), "_score": hit.get("_score", 0.0)}
            hits.append(self._to_hit(source))
        return hits

    async def health_check(self) -> dict[str, Any]:
        """Check AOSS connectivity (serve-specific ``healthy``/``unhealthy`` shape)."""
        try:
            result = await self._run(self._aoss.health_check, self._index)
            if result.get("status") == "ok":
                return {"status": "healthy", "via": "lambda_proxy" if self._proxy_lambda_arn else "direct"}
            return {"status": "unhealthy", "error": "connectivity check failed"}
        except Exception as e:  # noqa: BLE001 — health probe must not raise
            logger.warning("health_check_failed", error=str(e))
            return {"status": "unhealthy", "error": "connectivity check failed"}

    async def close(self) -> None:
        """No-op close kept for VectorClient interface compatibility."""
        # The shared client holds a lazily-built opensearch-py client; there's no
        # public close on it, and AOSS connections are short-lived HTTP.
        return None
