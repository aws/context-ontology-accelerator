# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph cleanup selections as the pinned graphrag-lexical-graph renders them.

The cleanup tests mock ``get_sources``. A run cleanup is safe only because the
toolkit turns its ``{doc_source_id, coa_run_id}`` dict into an AND over both
keys; an OR, or a dropped key, would delete the committed run's rows.

Named to sort before ``test_graph_cleanup.py``, which stubs ``graphrag_toolkit``
in ``sys.modules`` when it is imported first.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from coa_sources.documents.kg_build.graph_cleanup import _source_filter
from graphrag_toolkit.lexical_graph.lexical_graph_index import LexicalGraphIndex

pytestmark = pytest.mark.unit

_RUN_ID = "4a7c45c7-a837-4d4d-85c9-e2edc4c52f03"


def _rendered_where(source_filter: dict[str, str]) -> str:
    """The WHERE line of the openCypher ``get_sources`` query for ``source_filter``."""
    graph_store = MagicMock()
    graph_store.node_id.side_effect = lambda expr: f"id({expr})"
    graph_store.execute_query.return_value = []
    index = LexicalGraphIndex.__new__(LexicalGraphIndex)
    index.graph_store = graph_store

    index.get_sources(filter=source_filter)

    cypher = graph_store.execute_query.call_args.args[0]
    return next(line.strip() for line in cypher.splitlines() if line.strip().startswith("WHERE"))


def test_run_cleanup_selects_the_source_and_the_run_together(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coa_sources.documents.kg_build.graph_cleanup.DOC_SOURCE_ID", "ds-001")

    assert _rendered_where(_source_filter(_RUN_ID)) == (
        f"WHERE ((source.`doc_source_id` = 'ds-001') AND (source.`coa_run_id` = '{_RUN_ID}'))"
    )


def test_source_deletion_selects_the_whole_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coa_sources.documents.kg_build.graph_cleanup.DOC_SOURCE_ID", "ds-001")

    assert _rendered_where(_source_filter("")) == "WHERE ((source.`doc_source_id` = 'ds-001'))"
