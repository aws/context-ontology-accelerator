# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The checks on the deployed route's security paths each refuse on their own.

SourceBound refuses a query issued for another graph than the catalog's, and anything that is not an issued query;
recheck re-runs the firewall even on an issued query whose seal holds, so a query the firewall would now
refuse is never sent.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coa_metric_graph import remote_engine
from coa_metric_graph.admission import load_sources
from coa_metric_graph.deployed import SourceBound
from coa_metric_graph.models import AdmissionError, Source
from coa_metric_graph.remote_engine import guarded, recheck

AFFINITY = Path(__file__).resolve().parents[1] / "fixtures" / "affinity" / "prototype"
GRAPH = "https://example.test/affinity/graph"
SCHEMA = "https://example.test/affinity/schema/"
SELECT = f"SELECT ?member WHERE {{ GRAPH <{GRAPH}> {{ ?member <{SCHEMA}dma> ?d . }} }}"
OTHER_GRAPH = "https://example.test/affinity/other-graph"
UNTRUSTED = f"SELECT ?member WHERE {{ GRAPH <{OTHER_GRAPH}> {{ ?member <{SCHEMA}dma> ?d . }} }}"


class Recording:
    row_cap = 10

    def __init__(self) -> None:
        self.sent: list[object] = []

    def select(self, query: object, timeout_seconds: float) -> bytes:
        self.sent.append(query)
        return b"{}"


@pytest.fixture
def source() -> Source:
    return load_sources(AFFINITY / "sources.json")["affinity"]


def test_a_query_issued_for_another_graph_of_the_source_is_never_sent(source: Source) -> None:
    other = source.model_copy(update={"graph": OTHER_GRAPH})
    engine = Recording()
    with pytest.raises(AdmissionError) as error:
        SourceBound(engine, source).select(guarded(UNTRUSTED, other), 5.0)
    assert (error.value.payload.stage, error.value.payload.code) == ("guard", "graph_scope")
    assert engine.sent == []


@pytest.mark.parametrize("value", [SELECT, None, object()])
def test_anything_but_an_issued_query_is_never_sent(value: object, source: Source) -> None:
    engine = Recording()
    with pytest.raises(AdmissionError):
        SourceBound(engine, source).select(value, 5.0)  # type: ignore[arg-type]
    assert engine.sent == []


def test_the_bound_engine_sends_a_query_issued_for_its_own_source(source: Source) -> None:
    engine = Recording()
    SourceBound(engine, source).select(guarded(SELECT, source), 5.0)
    assert len(engine.sent) == 1


def test_recheck_runs_the_firewall_on_an_issued_query_whose_seal_holds(
    source: Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patched:
        patched.setattr(remote_engine, "check_final_query", lambda query, source: None)
        issued = guarded(UNTRUSTED, source)  # the seal holds: the text is exactly what was issued
    with pytest.raises(AdmissionError) as error:
        recheck(issued)
    assert (error.value.payload.stage, error.value.payload.code) == ("guard", "graph_scope")
