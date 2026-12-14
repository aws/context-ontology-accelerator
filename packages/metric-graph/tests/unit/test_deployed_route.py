# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The deployed graph route's entry point answers the 8-step affinity flow through the Neptune executor.

The fake HTTP layer answers each POST with RDFLib over the affinity graph, serialized as SPARQL 1.1 JSON results, so
the executor, its decoding and the answers run end to end without a cluster. The expected answers come from
demo/affinity/deployed_flow_expected.py, which computes them from data.json with the standard library only.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from local_graph_fix import local_graph_fix  # noqa: F401 - the fixture
from rdflib import Dataset

from coa_metric_graph import measure_members, measure_operation, measure_runtime, runtime
from coa_metric_graph.admission import load_sources
from coa_metric_graph.deployed import compile_graph, evaluate_graph
from coa_metric_graph.neptune_executor import HttpResponse, NeptuneConfigError, NeptuneExecutor, without_query_hints
from coa_metric_graph.query_firewall import check_final_query

AFFINITY = Path(__file__).resolve().parents[2] / "demo" / "affinity"
METRICS, SOURCES, MEASURES = (
    AFFINITY / "prototype" / name for name in ("segments.yaml", "sources.json", "measures.json")
)
FILES = (METRICS, SOURCES, MEASURES)
ENDPOINT = "https://coa-g9-acceptance.cluster-example.us-west-2.neptune.amazonaws.com:8182"
EXPECTED = json.loads((AFFINITY / "DEPLOYED_FLOW_EXPECTED.json").read_text())


def flat(text: str) -> str:
    """The text with its layout collapsed: the executor splices its hints in and the test strips them again."""
    return " ".join(text.split())


class RdflibHttp:
    """A SPARQL endpoint over the affinity graph that records each query it answers."""

    def __init__(self) -> None:
        self.dataset = Dataset()
        self.dataset.parse(AFFINITY / "prototype" / "graph.trig", format="trig")
        self.queries: list[str] = []

    def __call__(self, url: str, body: bytes, headers: Mapping[str, str], timeout_seconds: float) -> HttpResponse:
        assert url == f"{ENDPOINT}/sparql" and headers["Authorization"] == "signed" and timeout_seconds > 0
        query = parse_qs(body.decode("ascii"), strict_parsing=True)["query"][0]
        assert "queryTimeout" in query  # Neptune is told the deadline too
        query = without_query_hints(query)  # the checked text, as Neptune evaluates it
        self.queries.append(query)
        answer = self.dataset.query(query).serialize(format="json")
        assert isinstance(answer, bytes)
        return HttpResponse(200, answer)


def signer(url: str, body: bytes, headers: Mapping[str, str]) -> dict[str, str]:
    return {**headers, "Authorization": "signed"}


def outcome(result: dict[str, object]) -> dict[str, object]:
    if result["status"] != "ok":
        return {key: result[key] for key in ("status", "stage", "code")}
    if "members" in result:
        return {"status": "ok", "members": [item["value"] for item in result["members"]]}  # type: ignore[attr-defined]
    return {"status": "ok", **({"groups": result["groups"]} if "groups" in result else {"value": result["value"]})}


@pytest.fixture
def local_operations_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(dataset_path: str, query: str) -> object:
        raise AssertionError("the deployed route ran a local RDFLib operation")

    for module in (measure_runtime, runtime):
        monkeypatch.setattr(module, "real_query_operation", never)
    for module in (measure_runtime, measure_operation):
        monkeypatch.setattr(module, "real_measure_operation", never)
    monkeypatch.setattr(measure_members, "deadline_rows", never)


def test_the_expected_answers_are_regenerated_byte_identical(tmp_path: Path) -> None:
    out = tmp_path / "expected.json"
    generator = AFFINITY / "deployed_flow_expected.py"
    subprocess.run([sys.executable, "-I", str(generator), str(AFFINITY / "data.json"), str(out)], check=True)
    assert out.read_bytes() == (AFFINITY / "DEPLOYED_FLOW_EXPECTED.json").read_bytes()


@pytest.mark.parametrize("name", sorted(EXPECTED["calls"]))
@pytest.mark.usefixtures("local_operations_fail", "local_graph_fix")  # the stand-in Neptune is RDFLib
def test_each_flow_step_answers_through_the_executor(name: str) -> None:
    call = EXPECTED["calls"][name]
    http = RdflibHttp()
    run = NeptuneExecutor(endpoint=ENDPOINT, region="us-west-2", http=http, signer=signer)
    result = evaluate_graph(*FILES, call["request"], executor=run, budget_seconds=25.0)
    assert outcome(result) == call["expected"]
    source = load_sources(FILES[1])["affinity"]
    if call["expected"]["status"] == "ok":  # step 8: the shown SPARQL is the text sent, and the firewall accepted it
        # The text sent, less the hints the executor owns, is the shown text (layout aside: the hints are spliced in).
        assert [flat(q) for q in http.queries] == [flat(result["query"])]
        check_final_query(http.queries[0], source)
        assert flat(compile_graph(*FILES, call["request"], executor=run)["query"]) == flat(http.queries[0])  # dry run
    else:
        assert http.queries == [] and "query" not in result


@pytest.mark.usefixtures("local_graph_fix")
def test_the_flow_matches_the_local_rdflib_answers() -> None:
    """The same anchored query and answer on both; the local route itself sends no anchor (test_segment_anchor)."""
    for name, call in EXPECTED["calls"].items():
        run = NeptuneExecutor(endpoint=ENDPOINT, region="us-west-2", http=RdflibHttp(), signer=signer)
        remote = evaluate_graph(*FILES, call["request"], executor=run)
        local = measure_runtime.execute_measure(*FILES, call["request"], anchor=True)
        assert remote == local, name


def test_without_an_executor_the_entry_point_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COA_GRAPH_NEPTUNE_ENDPOINT", raising=False)
    with pytest.raises(NeptuneConfigError):
        evaluate_graph(*FILES, EXPECTED["calls"]["1_single"]["request"])


def test_the_neptune_load_files_hold_exactly_the_affinity_graph(tmp_path: Path) -> None:
    generator = AFFINITY / "neptune_load.py"
    subprocess.run([sys.executable, "-I", str(generator), str(AFFINITY / "graph.nt"), str(tmp_path)], check=True)
    for name in ("affinity.nq", "affinity-insert.rq"):
        assert (tmp_path / name).read_bytes() == (AFFINITY / "neptune" / name).read_bytes(), name
    trig = Dataset()
    trig.parse(AFFINITY / "prototype" / "graph.trig", format="trig")
    quads = Dataset()
    quads.parse(AFFINITY / "neptune" / "affinity.nq", format="nquads")
    assert set(quads.quads()) == set(trig.quads()) and len(set(trig.quads())) == 1476
    loaded = Dataset()
    loaded.update((AFFINITY / "neptune" / "affinity-insert.rq").read_text())
    assert set(loaded.quads()) == set(trig.quads())


def test_a_compiled_read_for_another_source_is_never_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    real = measure_runtime.compile_measure  # the route binds the executor to the catalog's own source

    def other_source(*args: object, **kwargs: object) -> object:
        compiled = real(*args, **kwargs)  # type: ignore[arg-type]
        graph = "urn:secret"
        source = compiled.source.model_copy(update={"graph": graph})
        query = compiled.query.replace("https://example.test/affinity/graph", graph)
        return compiled.model_copy(update={"source": source, "query": query})

    monkeypatch.setattr(measure_runtime, "compile_measure", other_source)
    http = RdflibHttp()
    run = NeptuneExecutor(endpoint=ENDPOINT, region="us-west-2", http=http, signer=signer)
    result = evaluate_graph(*FILES, EXPECTED["calls"]["3_or"]["request"], executor=run)
    assert (result["status"], result["stage"], result["code"]) == ("refused", "guard", "graph_scope")
    assert http.queries == []
