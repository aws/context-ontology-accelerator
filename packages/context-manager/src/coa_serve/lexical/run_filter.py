# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The committed-run view as the GraphRAG toolkit applies it.

The toolkit is imported at module level: the only importers are
``baseline_retriever``, which loads the toolkit itself first, and the
``build_engine`` callables of ``strategies.py``, which import this module lazily.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np
import structlog
from coa_common.constants import RUN_TAG_RUN_ID, RUN_TAG_SOURCE_ID
from coa_common.metrics import emit_metric
from coa_common.run_visibility import RunVisibility, cypher_predicate
from graphrag_toolkit.lexical_graph.metadata import FilterConfig
from graphrag_toolkit.lexical_graph.retrieval.retrievers.traversal_based_base_retriever import (
    TraversalBasedBaseRetriever,
)
from graphrag_toolkit.lexical_graph.storage.vector import to_embedded_query
from llama_index.core.vector_stores.types import (
    FilterCondition,
    FilterOperator,
    MetadataFilter,
    MetadataFilters,
    VectorStoreQueryMode,
)
from pydantic import PrivateAttr

logger = structlog.get_logger(__name__)

_METRIC_NAMESPACE = "COA/Serve"

_statement_filter_installed = False


class _CommittedRunFilter(FilterConfig):
    """The ``FilterConfig`` that :func:`filter_config_for` returns; it keeps the view it renders."""

    _view: RunVisibility = PrivateAttr()


def filter_config_for(view: RunVisibility) -> Any:
    """The view as a toolkit ``FilterConfig``: one predicate per visible source, OR-ed.

    ``coa_run_id = run`` for a source with a committed run, else
    ``doc_source_id = source AND coa_run_id IS_EMPTY``. ``IN`` cannot be used:
    the toolkit also checks each result's source metadata in Python
    (``FilterByMetadata``), and that check rejects list values. That check
    counts an empty-string run tag as empty while OpenSearch's ``exists`` does
    not; no writer stores one (the KG task tags with the run's UUID).

    Raises ``ValueError`` for a view without a predicate; skip retrieval
    instead. An OR of no predicates renders on OpenSearch as
    ``{"bool": {"should": []}}``, which matches every row.
    """
    # shortcut: one OpenSearch clause per committed source and two per legacy one;
    # a namespace near the default bool clause limit (1024) would need another shape.
    if not view.committed_run_ids and not view.legacy_source_ids:
        raise ValueError(f"a {view.status.value} view has no predicate; skip retrieval instead")
    predicates: list[MetadataFilter | MetadataFilters] = [
        MetadataFilter(key=RUN_TAG_RUN_ID, operator=FilterOperator.EQ, value=run_id)
        for run_id in sorted(view.committed_run_ids)
    ]
    predicates.extend(
        MetadataFilters(
            filters=[
                MetadataFilter(key=RUN_TAG_SOURCE_ID, operator=FilterOperator.EQ, value=source_id),
                MetadataFilter(key=RUN_TAG_RUN_ID, operator=FilterOperator.IS_EMPTY, value=None),
            ],
            condition=FilterCondition.AND,
        )
        for source_id in sorted(view.legacy_source_ids)
    )
    config = _CommittedRunFilter(MetadataFilters(filters=predicates, condition=FilterCondition.OR))
    config._view = view
    return config


def filtered_topic_seed_ids(retriever: Any, query_bundle: Any) -> list[str]:
    """The toolkit's ``TopicBeamSearch.get_start_node_ids``, with the filter passed.

    The toolkit (3.18.7, 3.19.1) seeds the beam with ``filters=None``, so topics
    of runs that are not committed would take the seed slots.
    """
    retriever._topic_cache.clear()
    topic_index = retriever.vector_store.get_index("topic")
    filter_config = retriever.filter_config
    to_filters = getattr(topic_index, "_get_metadata_filters", None)
    if to_filters is None and getattr(filter_config, "source_filters", None) is not None:
        # Seeding unfiltered would give the seed slots to runs that are not committed.
        raise RuntimeError(f"{type(topic_index).__name__} cannot apply the committed-run filter to the topic seeds")
    query_bundle = to_embedded_query(query_bundle, topic_index.embed_model)
    retriever._query_embedding = np.array(query_bundle.embedding)
    results = topic_index.client.query(
        VectorStoreQueryMode.DEFAULT,
        query_str=query_bundle.query_str,
        query_embedding=query_bundle.embedding,
        k=retriever.top_k,
        filters=to_filters(filter_config) if to_filters is not None else None,
    )
    topic_ids: list[str] = []
    for node in results.nodes:
        if node and node.metadata:
            topic_id = node.metadata.get("topic", {}).get("topicId")
            if topic_id:
                topic_ids.append(topic_id)
                if node.embedding:
                    retriever._topic_cache[topic_id] = np.array(node.embedding)
    return topic_ids


def visible_statement_ids(graph_store: Any, statement_ids: Sequence[str], view: RunVisibility) -> list[str]:
    """The ``statement_ids`` whose chunk's source the view selects, in their given order."""
    predicate, parameters = cypher_predicate(view, variable="s", parameter_prefix="committed")
    statement_id = graph_store.node_id("l.statementId")
    cypher = f"""
    // statements of the runs a reader may return
    MATCH (l:`__Statement__`)-[:`__MENTIONED_IN__`]->(c)-[:`__EXTRACTED_FROM__`]->(s)
    WHERE {statement_id} IN $statementIds AND {predicate}
    RETURN DISTINCT {statement_id} AS statementId"""
    rows = graph_store.execute_query(cypher, {"statementIds": list(statement_ids), **parameters})
    visible = {row["statementId"] for row in rows}
    return [sid for sid in statement_ids if sid in visible]


def patch_statement_source_filter() -> None:
    """Make every traversal strategy pick its sources among the visible ones.

    The toolkit's final query (``TraversalBasedBaseRetriever.get_statements_by_topic_and_source``)
    groups the statements the graph search reached by source and keeps the
    ``query_limit`` best sources; ``FilterByMetadata`` drops the invisible ones only
    after that. Every run's copy of a file is reached through the same entities and
    facts, so the copies took the committed run's slots. The wrapper drops their
    statements first. A filter not built by :func:`filter_config_for`, or a failed
    query, leaves the list as it was: ``FilterByMetadata`` still removes those rows, so
    nothing is returned that the view hides. A non-empty filter of another kind is
    logged and counted (``StatementSourceFilterUnrecognised``): read-side versioning,
    for one, wraps the committed-run filter in an ``AND``, and the copies would take
    the slots again. Idempotent; applied lazily, like ``graphrag_patches``.
    """
    global _statement_filter_installed
    if _statement_filter_installed:
        return
    original = getattr(TraversalBasedBaseRetriever, "get_statements_by_topic_and_source", None)
    if original is None:
        logger.warning("statement_source_filter_skipped", reason="get_statements_by_topic_and_source missing")
        return
    original = getattr(original, "__wrapped__", original)

    def get_statements_by_topic_and_source(self: Any, statement_ids: Any) -> Any:
        if not statement_ids:
            return original(self, statement_ids)
        try:
            filter_config = getattr(self, "filter_config", None)
            if isinstance(filter_config, _CommittedRunFilter):
                kept = visible_statement_ids(self.graph_store, statement_ids, filter_config._view)
            else:
                kept = statement_ids
                if getattr(filter_config, "source_filters", None) is not None:
                    logger.warning("statement_source_filter_unrecognised", filter_type=type(filter_config).__name__)
                    emit_metric(_METRIC_NAMESPACE, "StatementSourceFilterUnrecognised", 1, "Count")
        except Exception:  # noqa: BLE001 — degrade to the toolkit's own post-filter, which still hides the rows
            logger.warning("statement_source_filter_failed", exc_info=True, statements=len(statement_ids))
            emit_metric(_METRIC_NAMESPACE, "StatementSourceFilterFailed", 1, "Count")
            return original(self, statement_ids)
        return original(self, kept)

    get_statements_by_topic_and_source.__wrapped__ = original  # type: ignore[attr-defined]
    TraversalBasedBaseRetriever.get_statements_by_topic_and_source = get_statements_by_topic_and_source
    _statement_filter_installed = True
    logger.info("statement_source_filter_applied")
