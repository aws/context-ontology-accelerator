# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""EvaluateMetrics' graph route answers only within the caller's table and column grant, as serve's Tier 2 does.

For a graph source the grant names the source by its id: a ``tableAllowlist`` that does not name it, or a
``columnDenylist`` entry for it, refuses the call before the graph is read, as the SQL firewall refuses a table
or column the grant denies. A caller with no such restriction gets the graph answer as before, and a restriction
the route cannot read fails closed.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics.api import evaluate_metrics
from coa_serve.deadline import Deadline

pytestmark = pytest.mark.unit

NS = "N1"
FILES = (Path("segments.yaml"), Path("sources.json"), Path("measures.json"))
REQUEST = {
    "entity": "member",
    "metrics": ["member_count"],
    "filters": [{"field": "members.region", "op": "eq", "value": "west"}],
}
ANSWER = {"status": "ok", "value": 3, "answerExecutions": 1}
REFUSED = {"status": "refused", "code": "guard_denied", "answerExecutions": 0}


def _catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source(NS, Source(data_source_id="S1", language="sql", dialect="POSTGRESQL"))
    catalog.register_source(NS, Source(data_source_id="G1", language="sparql", dialect="1.1"))
    catalog.create_dataset(
        NS,
        {
            "name": "members",
            "source": {"dataSourceId": "G1", "graphClass": "https://example.test/Member"},
            "primaryKey": ["member"],
            "fields": [
                {"name": "member", "datatype": "iri"},
                {
                    "name": "region",
                    "datatype": "string",
                    "expr": {"predicate": "https://example.test/region"},
                    "dimension": True,
                    "filterable": True,
                },
            ],
        },
    )
    identity = {"kind": "RDF_IRI", "class": "https://example.test/Member", "memberVariable": "member"}
    catalog.create_entity(NS, {"name": "member", "identity": identity, "dimensions": ["members.region"]})
    return catalog


def _answer(profile: dict[str, Any] | None, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], list[Any]]:
    graph_reads: list[Any] = []

    def demo_answer(*args: Any) -> dict[str, Any]:
        graph_reads.append(args)
        return dict(ANSWER)

    monkeypatch.setattr(evaluate_metrics, "_demo_answer", demo_answer)
    answer = asyncio.run(
        evaluate_metrics._answer(
            NS, dict(REQUEST), Deadline.from_budget(10.0), ([], {}), None, _catalog(), FILES, False, profile
        )
    )
    return answer, graph_reads


@pytest.mark.parametrize(
    "profile",
    [None, {}, {"tableAllowlist": ["g1"]}, {"tableAllowlist": ["S1", "G1"]}, {"columnDenylist": {"S1": ["amount"]}},
     {"columnDenylist": {"G1": []}}],
    ids=["no-grant", "no-restriction", "allowlist-names-it", "allowlist-names-it-among-others", "denylist-elsewhere",
         "empty-denylist-entry"],
)  # fmt: skip
def test_a_caller_the_grant_does_not_restrict_on_the_graph_source_gets_the_graph_answer(
    profile: dict[str, Any] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer, graph_reads = _answer(profile, monkeypatch)
    assert answer == ANSWER
    assert len(graph_reads) == 1


@pytest.mark.parametrize(
    "profile",
    [
        {"tableAllowlist": ["S1"]},
        {"tableAllowlist": []},
        {"columnDenylist": {"g1": ["https://example.test/name"]}},
        {"tableAllowlist": ["G1"], "columnDenylist": {"G1": ["https://example.test/name"]}},
        {"tableAllowlist": "G1"},
        {"columnDenylist": ["G1"]},
        {"columnDenylist": {"G1": "https://example.test/name"}},
    ],
    ids=[
        "allowlist-names-another-source",
        "empty-allowlist",
        "denylist-names-it",
        "allowed-but-denylisted",
        "allowlist-not-a-list",
        "denylist-not-a-map",
        "denylist-entry-not-a-list",
    ],
)
def test_a_caller_the_grant_restricts_on_the_graph_source_is_refused_before_the_graph_is_read(
    profile: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    answer, graph_reads = _answer(profile, monkeypatch)
    assert answer == REFUSED
    assert graph_reads == []
