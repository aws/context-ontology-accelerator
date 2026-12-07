# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The committed-run view as the GraphRAG toolkit applies it (``lexical/run_filter.py``)."""

from __future__ import annotations

import types
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common.run_visibility import RunVisibility, build_run_visibility
from coa_serve.lexical import run_filter
from coa_serve.lexical.run_filter import filter_config_for, filtered_topic_seed_ids, visible_statement_ids
from graphrag_toolkit.lexical_graph.metadata import FilterConfig
from graphrag_toolkit.lexical_graph.retrieval.retrievers.traversal_based_base_retriever import (
    TraversalBasedBaseRetriever,
)
from graphrag_toolkit.lexical_graph.storage.vector.opensearch_vector_indexes import OpenSearchIndex
from graphrag_toolkit.lexical_graph.versioning import VersioningConfig, VersioningMode
from llama_index.core.vector_stores.types import FilterOperator, MetadataFilter
from llama_index.vector_stores.opensearch import OpensearchVectorClient

pytestmark = pytest.mark.unit

SRC_A = "4c3e4ba1-6a0f-4a49-8d52-abd6b42e2b22"
SRC_B = "0d0e8f3a-1b2c-4d5e-8f90-a1b2c3d4e5f6"
SRC_C = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
RUN_A1 = "11111111-1111-4111-8111-111111111111"
RUN_A2 = "22222222-2222-4222-8222-222222222222"
RUN_C1 = "33333333-3333-4333-8333-333333333333"


def _doc(source_id: str, *, committed: str | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "SK": f"SRC#{source_id}",
        "sourceId": source_id,
        "sourceType": "DOCUMENTS",
        "status": "COMPLETED",
    }
    if committed:
        item["committedRunId"] = committed
    return item


# Two committed sources and one legacy source. A committed source shows its
# committed run only, a legacy source its untagged rows only.
VIEW = build_run_visibility([_doc(SRC_A, committed=RUN_A1), _doc(SRC_C, committed=RUN_C1), _doc(SRC_B)])

ROWS: list[tuple[str, dict[str, Any], bool]] = [
    ("committed run", {"doc_source_id": SRC_A, "coa_run_id": RUN_A1}, True),
    ("committed run of a second committed source", {"doc_source_id": SRC_C, "coa_run_id": RUN_C1}, True),
    ("another run of a committed source", {"doc_source_id": SRC_A, "coa_run_id": RUN_A2}, False),
    ("untagged row of a committed source", {"doc_source_id": SRC_A}, False),
    ("untagged row of a legacy source", {"doc_source_id": SRC_B}, True),
    ("first, uncommitted run of a legacy source", {"doc_source_id": SRC_B, "coa_run_id": RUN_A2}, False),
    ("row of an unknown source", {"doc_source_id": "ffffffff-ffff-4fff-8fff-ffffffffffff"}, False),
]


# ── FilterConfig ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(("label", "metadata", "visible"), ROWS, ids=[r[0] for r in ROWS])
def test_filter_config_for_toolkit_post_filter_selects_the_allowed_rows(
    label: str, metadata: dict[str, Any], visible: bool
) -> None:
    # The toolkit also checks each graph result's source metadata in Python
    # (FilterByMetadata), with the real toolkit code here.
    assert filter_config_for(VIEW).filter_source_metadata_dictionary(metadata) is visible


def _clauses(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def _lookup(doc: dict[str, Any], path: str) -> Any:
    node: Any = doc
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _evaluate(clause: dict[str, Any], doc: dict[str, Any]) -> bool:
    """Evaluate the clauses llama-index renders, as OpenSearch does.

    ``should`` needs ``minimum_should_match`` matches: 1 without ``must`` or
    ``filter``, 0 with them. ``term`` must target ``.keyword``; on the analysed
    text field it does not match a UUID. ``exists`` is true for any value.
    """
    if "bool" in clause:
        body = clause["bool"]
        required = _clauses(body.get("must", [])) + _clauses(body.get("filter", []))
        ok = all(_evaluate(c, doc) for c in required)
        ok = ok and not any(_evaluate(c, doc) for c in _clauses(body.get("must_not", [])))
        should = _clauses(body.get("should", []))
        needed = int(body.get("minimum_should_match", 0 if required else 1)) if should else 0
        return ok and sum(_evaluate(c, doc) for c in should) >= needed
    if "terms" in clause or "term" in clause:
        ((path, value),) = (clause.get("terms") or clause.get("term")).items()
        assert path.endswith(".keyword"), f"{path} is not a keyword field"
        return _lookup(doc, path.removesuffix(".keyword")) in _clauses(value)
    if "exists" in clause:
        return _lookup(doc, clause["exists"]["field"]) not in (None, [])
    raise AssertionError(f"unexpected clause {clause}")


def _toolkit_opensearch_clause(config: Any) -> dict[str, Any]:
    """The vector-seed filter as the toolkit's OpenSearch index and llama-index render it."""
    index = SimpleNamespace()
    index._update_filters_recursive = types.MethodType(OpenSearchIndex._update_filters_recursive, index)
    filters = OpenSearchIndex._get_metadata_filters(index, config)
    (clause,) = OpensearchVectorClient._parse_filters(OpensearchVectorClient.__new__(OpensearchVectorClient), filters)
    return clause


@pytest.mark.parametrize(("label", "metadata", "visible"), ROWS, ids=[r[0] for r in ROWS])
def test_filter_config_for_toolkit_opensearch_rendering_selects_the_allowed_rows(
    label: str, metadata: dict[str, Any], visible: bool
) -> None:
    doc = {"metadata": {"source": {"metadata": metadata}}}

    assert _evaluate(_toolkit_opensearch_clause(filter_config_for(VIEW)), doc) is visible


def test_filter_config_for_rendering_leaves_the_config_unchanged() -> None:
    # The toolkit rewrites keys on a copy; the post-filter still needs the bare keys.
    config = filter_config_for(VIEW)

    _toolkit_opensearch_clause(config)

    assert config.source_filters.filters[0].key == "coa_run_id"
    assert config.filter_source_metadata_dictionary({"doc_source_id": SRC_A, "coa_run_id": RUN_A1})


def test_filter_config_for_default_versioning_keeps_the_config() -> None:
    # The traversal engines pass the config through the toolkit's versioning step;
    # with versioning off it must stay the object that carries the view.
    config = filter_config_for(VIEW)

    assert VersioningConfig().apply(config) is config


@pytest.mark.parametrize(
    "view", [RunVisibility.unavailable("read failed"), build_run_visibility([])], ids=["unavailable", "none"]
)
def test_filter_config_for_view_without_predicate_raises(view: RunVisibility) -> None:
    with pytest.raises(ValueError, match="skip retrieval"):
        filter_config_for(view)


# ── TopicBeamSearch seeds ────────────────────────────────────────────────


class _TopicIndex:
    def __init__(self) -> None:
        self.embed_model = MagicMock()
        self.calls: list[dict[str, Any]] = []
        node = SimpleNamespace(metadata={"topic": {"topicId": "topic-1"}}, embedding=[0.1, 0.2])
        self.client = SimpleNamespace(query=self._query)
        self._result = SimpleNamespace(nodes=[node, None, SimpleNamespace(metadata={}, embedding=None)])

    def _query(self, mode: Any, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self._result

    def _get_metadata_filters(self, filter_config: Any) -> Any:
        return ("filters-for", filter_config)


def test_filtered_topic_seed_ids_seed_query_carries_the_filter() -> None:
    index = _TopicIndex()
    config = filter_config_for(VIEW)
    retriever = SimpleNamespace(
        _topic_cache={"stale": 1},
        vector_store=SimpleNamespace(get_index=lambda name: index if name == "topic" else None),
        filter_config=config,
        top_k=50,
    )
    embedded = SimpleNamespace(query_str="q", embedding=[0.3, 0.4])

    with patch.object(run_filter, "to_embedded_query", return_value=embedded):
        ids = filtered_topic_seed_ids(retriever, SimpleNamespace(query_str="q"))

    assert ids == ["topic-1"]
    assert index.calls[0]["filters"] == ("filters-for", config)
    assert index.calls[0]["k"] == 50
    assert list(retriever._topic_cache) == ["topic-1"]


class _UnfilterableTopicIndex(_TopicIndex):
    """A topic index of a vector backend that cannot render a metadata filter."""

    _get_metadata_filters = None


def _seed_retriever(index: Any, filter_config: Any) -> Any:
    return SimpleNamespace(
        _topic_cache={},
        vector_store=SimpleNamespace(get_index=lambda name: index),
        filter_config=filter_config,
        top_k=50,
    )


def test_filtered_topic_seed_ids_index_without_filter_support_raises() -> None:
    index = _UnfilterableTopicIndex()
    embedded = SimpleNamespace(query_str="q", embedding=[0.3, 0.4])

    with (
        patch.object(run_filter, "to_embedded_query", return_value=embedded),
        pytest.raises(RuntimeError, match="committed-run filter"),
    ):
        filtered_topic_seed_ids(_seed_retriever(index, filter_config_for(VIEW)), SimpleNamespace(query_str="q"))

    assert index.calls == [], "the unfiltered seed query ran"


def test_filtered_topic_seed_ids_index_without_filter_support_and_no_filter_seeds_unfiltered() -> None:
    index = _UnfilterableTopicIndex()
    embedded = SimpleNamespace(query_str="q", embedding=[0.3, 0.4])

    with patch.object(run_filter, "to_embedded_query", return_value=embedded):
        ids = filtered_topic_seed_ids(_seed_retriever(index, FilterConfig()), SimpleNamespace(query_str="q"))

    assert ids == ["topic-1"]
    assert index.calls[0]["filters"] is None


# ── Final statements query ───────────────────────────────────────────────


class _GraphStore:
    """Records queries; returns the statement IDs listed in ``visible``."""

    def __init__(self, visible: list[str], *, fail: bool = False) -> None:
        self.visible = visible
        self.fail = fail
        self.queries: list[tuple[str, dict[str, Any]]] = []

    def node_id(self, id_name: str) -> str:
        return f"id({id_name.split('.')[0]})"

    def execute_query(self, cypher: str, parameters: dict[str, Any]) -> list[dict[str, Any]]:
        self.queries.append((cypher, parameters))
        if self.fail:
            raise RuntimeError("neptune unavailable")
        return [{"statementId": sid} for sid in self.visible if sid in parameters["statementIds"]]


def test_visible_statement_ids_query_carries_the_predicate_on_the_source() -> None:
    store = _GraphStore(visible=["s3", "s1"])

    kept = visible_statement_ids(store, ["s1", "s2", "s3"], VIEW)

    assert kept == ["s1", "s3"]
    ((cypher, parameters),) = store.queries
    assert "WHERE id(l) IN $statementIds AND (s.coa_run_id IN $committed_run_ids" in cypher
    assert "(s.doc_source_id IN $committed_legacy_source_ids AND s.coa_run_id IS NULL)" in cypher
    assert "-[:`__EXTRACTED_FROM__`]->(s)" in cypher
    assert parameters == {
        "statementIds": ["s1", "s2", "s3"],
        "committed_run_ids": sorted([RUN_A1, RUN_C1]),
        "committed_legacy_source_ids": [SRC_B],
    }


@pytest.fixture
def toolkit_final_query() -> Any:
    """The toolkit's final statements query replaced by a recorder, restored afterwards."""
    saved = TraversalBasedBaseRetriever.__dict__["get_statements_by_topic_and_source"]
    calls: list[list[str]] = []

    def recorder(self: Any, statement_ids: Any) -> list[str]:
        calls.append(list(statement_ids))
        return ["results"]

    TraversalBasedBaseRetriever.get_statements_by_topic_and_source = recorder
    run_filter._statement_filter_installed = False
    run_filter.patch_statement_source_filter()
    yield SimpleNamespace(cls=TraversalBasedBaseRetriever, calls=calls, recorder=recorder)
    TraversalBasedBaseRetriever.get_statements_by_topic_and_source = saved
    run_filter._statement_filter_installed = False


def _retriever(store: _GraphStore, filter_config: Any) -> Any:
    return SimpleNamespace(graph_store=store, filter_config=filter_config)


def test_patch_statement_source_filter_final_query_gets_only_visible_statements(toolkit_final_query: Any) -> None:
    store = _GraphStore(visible=["s1", "s3"])

    out = toolkit_final_query.cls.get_statements_by_topic_and_source(
        _retriever(store, filter_config_for(VIEW)), ["s1", "s2", "s3"]
    )

    assert out == ["results"]
    assert toolkit_final_query.calls == [["s1", "s3"]]


@pytest.fixture
def metrics(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    emitted: list[tuple[Any, ...]] = []
    monkeypatch.setattr(run_filter, "emit_metric", lambda *args: emitted.append(args))
    return emitted


def _no_filter() -> list[Any]:
    return [None, FilterConfig()]


@pytest.mark.parametrize("config", _no_filter(), ids=["none", "empty"])
def test_patch_statement_source_filter_no_filter_passes_every_statement_quietly(
    toolkit_final_query: Any, metrics: list[tuple[Any, ...]], config: Any
) -> None:
    store = _GraphStore(visible=[])

    toolkit_final_query.cls.get_statements_by_topic_and_source(_retriever(store, config), ["s1", "s2"])

    assert toolkit_final_query.calls == [["s1", "s2"]]
    assert store.queries == [] and metrics == []


def _other_filters() -> list[Any]:
    return [
        # Read-side versioning wraps the committed-run filter in an AND.
        VersioningConfig(VersioningMode.CURRENT).apply(filter_config_for(VIEW)),
        # The same predicates, not built by filter_config_for.
        FilterConfig(filter_config_for(VIEW).source_filters),
        FilterConfig(MetadataFilter(key="year", operator=FilterOperator.EQ, value="2024")),
    ]


@pytest.mark.parametrize("config", _other_filters(), ids=["versioned", "rebuilt", "foreign-key"])
def test_patch_statement_source_filter_other_filter_passes_every_statement_and_is_counted(
    toolkit_final_query: Any, metrics: list[tuple[Any, ...]], config: Any
) -> None:
    store = _GraphStore(visible=[])

    toolkit_final_query.cls.get_statements_by_topic_and_source(_retriever(store, config), ["s1", "s2"])

    assert toolkit_final_query.calls == [["s1", "s2"]]
    assert store.queries == []
    assert metrics == [("COA/Serve", "StatementSourceFilterUnrecognised", 1, "Count")]


def test_patch_statement_source_filter_no_statements_issues_no_query(toolkit_final_query: Any) -> None:
    store = _GraphStore(visible=["s1"])

    toolkit_final_query.cls.get_statements_by_topic_and_source(_retriever(store, filter_config_for(VIEW)), [])

    assert toolkit_final_query.calls == [[]]
    assert store.queries == []


def test_patch_statement_source_filter_failed_query_passes_every_statement(
    toolkit_final_query: Any, metrics: list[tuple[Any, ...]]
) -> None:
    store = _GraphStore(visible=["s1"], fail=True)

    toolkit_final_query.cls.get_statements_by_topic_and_source(_retriever(store, filter_config_for(VIEW)), ["s1", "s2"])

    assert toolkit_final_query.calls == [["s1", "s2"]]
    assert metrics == [("COA/Serve", "StatementSourceFilterFailed", 1, "Count")]


def test_patch_statement_source_filter_unreadable_filter_passes_every_statement(toolkit_final_query: Any) -> None:
    class _Unreadable:
        @property
        def source_filters(self) -> Any:
            raise TypeError("not a FilterConfig")

    store = _GraphStore(visible=["s1"])

    toolkit_final_query.cls.get_statements_by_topic_and_source(_retriever(store, _Unreadable()), ["s1", "s2"])

    assert toolkit_final_query.calls == [["s1", "s2"]]
    assert store.queries == []


def test_patch_statement_source_filter_twice_wraps_once(toolkit_final_query: Any) -> None:
    patched = toolkit_final_query.cls.get_statements_by_topic_and_source
    run_filter._statement_filter_installed = False

    run_filter.patch_statement_source_filter()

    assert toolkit_final_query.cls.get_statements_by_topic_and_source.__wrapped__ is toolkit_final_query.recorder
    assert patched.__wrapped__ is toolkit_final_query.recorder
