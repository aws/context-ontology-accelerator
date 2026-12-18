# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The affinity demo graph types every node, as a source registered through the graph-source flow would.

Housemates stay aff:Housemate; the 342 affinity records are aff:Affinity; each of the 14 targets carries the class the
governed catalog names for its segment's value parameter (aff:App, aff:Brand, aff:Genre, aff:Network) and also
aff:Target, their common superclass, because nothing infers it. Typing only adds triples: the graph is the base
graph, rebuilt here from data.json alone, plus rdf:type triples. So every governed segment, for every target, and every
demo call answers exactly as on the base graph: each is run on both through the same engine.
"""

from __future__ import annotations

import json
import shutil
import sys
from collections import Counter
from pathlib import Path

import pytest
from rdflib import RDF, XSD, Dataset, Graph, Literal, URIRef

from coa_metric_graph import measure_runtime

AFFINITY = Path(__file__).resolve().parents[2] / "demo" / "affinity"
sys.path.insert(0, str(AFFINITY))
import build  # noqa: E402  (the demo's own generator: its KINDS, condition() and CALLS)

PROTOTYPE = AFFINITY / "prototype"
EXPECTED = json.loads((AFFINITY / "EXPECTED.json").read_text())["calls"]
SCHEMA = build.SCHEMA
HOUSEMATE, AFFINITY_CLASS, TARGET_CLASS = (URIRef(SCHEMA + name) for name in ("Housemate", "Affinity", "Target"))
TARGET, SCORE = URIRef(SCHEMA + "target"), URIRef(SCHEMA + "score")


def _graph() -> Graph:
    dataset = Dataset()
    dataset.parse(PROTOTYPE / "graph.trig", format="trig")
    return dataset.graph(URIRef(build.GRAPH))


def _base() -> Graph:
    """The graph before every node was typed, rebuilt from data.json alone, not from build.trig.

    Its shape is the one discovered on coa-dev (realont/REAL_DATA_SHAPE.md, d08): each housemate typed Housemate with
    its dma; each scored affinity a node linked from its housemate, with one target and one decimal score.
    """
    base = Graph()
    for hh, item in json.loads((AFFINITY / "data.json").read_text()).items():
        housemate = URIRef(f"{build.ID}hh/{hh}")
        base.add((housemate, RDF.type, HOUSEMATE))
        base.add((housemate, URIRef(SCHEMA + "dma"), Literal(item["dma"])))
        for kind, scores in item["scores"].items():
            for target, score in scores.items():
                node = URIRef(f"{build.ID}aff/{hh}/{kind}/{target}")
                base.add((housemate, URIRef(SCHEMA + f"{kind}Affinity"), node))
                base.add((node, TARGET, URIRef(f"{build.ID}{kind}/{target}")))
                base.add((node, SCORE, Literal(score, datatype=XSD.decimal)))
    return base


def _catalog_classes() -> dict[str, str]:
    """Segment name -> the entityClass of its entity parameter, from the governed catalog."""
    catalog = json.loads((AFFINITY / "demo_catalog.json").read_text())
    classes = {}
    for entry in catalog["documents"]:
        document = entry.get("document", {})
        for parameter in document.get("parameters") or []:
            if parameter.get("type") == "entity":
                classes[document["name"]] = parameter["entityClass"]
    return classes


def test_every_node_is_typed_with_the_counts_found_on_coa_dev():
    graph = _graph()
    types = Counter(str(cls) for cls in graph.objects(None, RDF.type))
    assert types == {
        SCHEMA + "Housemate": 40,
        SCHEMA + "Affinity": 342,
        SCHEMA + "App": 4,
        SCHEMA + "Brand": 3,
        SCHEMA + "Genre": 4,
        SCHEMA + "Network": 3,
        SCHEMA + "Target": 14,
    }
    targets = set(graph.objects(None, TARGET))
    assert all(
        len(list(graph.objects(node, RDF.type))) == (2 if node in targets else 1)
        for node in set(graph.subjects(RDF.type, None))
    )
    assert len(graph) == 1106 + 342 + 14 + 14


def test_every_affinity_record_is_an_affinity_and_every_target_is_typed():
    graph = _graph()
    records = set(graph.subjects(SCORE, None)) | set(graph.subjects(TARGET, None))
    assert len(records) == 342 and all((record, RDF.type, AFFINITY_CLASS) in graph for record in records)
    targets = set(graph.objects(None, TARGET))
    assert len(targets) == 14 and all((target, RDF.type, TARGET_CLASS) in graph for target in targets)


def test_each_target_has_the_class_the_governed_catalog_names_for_its_segment():
    graph, classes = _graph(), _catalog_classes()
    for kind, (predicate, _, targets) in build.KINDS.items():
        for target in targets:
            node = URIRef(f"{build.ID}{kind}/{target}")
            assert set(graph.objects(node, RDF.type)) == {URIRef(classes[predicate]), TARGET_CLASS}
    assert classes["appAffinityAtLeast"] == classes["appAffinity"]


def test_the_graph_is_the_base_from_data_json_plus_type_triples_only():
    graph, base = set(_graph()), set(_base())
    assert len(base) == 1106 and not base - graph
    added = graph - base
    assert len(added) == 342 + 14 + 14 and all(predicate == RDF.type for _, predicate, _ in added)


def _outcome(result: dict) -> dict:
    """A result's outcome as EXPECTED.json writes it (run_demo.outcome)."""
    if result["status"] != "ok":
        return {key: result[key] for key in ("status", "stage", "code")}
    if "members" in result:
        return {"status": "ok", "members": [item["value"] for item in result["members"]]}
    return {"status": "ok", **({"groups": result["groups"]} if "groups" in result else {"value": result["value"]})}


def _calls() -> dict[str, dict]:
    """Every demo call, plus each governed segment alone for each of its targets, as a count and as members."""
    calls = {name: dict(call) for name, call in build.CALLS.items()}
    segments = {kind: [(None, kind)] for kind in build.KINDS}
    segments["app"].append(("appAffinityAtLeast", "app"))
    for kind, (_, _, targets) in build.KINDS.items():
        for name, _ in segments[kind]:
            for target in targets:
                condition = build.condition(kind, target, "0.5", name)
                label = f"{condition['segment']}:{target}"
                calls[f"{label}:count"] = {"segments": [condition], "metrics": ["member_count"]}
                calls[f"{label}:members"] = {"segments": [condition], "read": "members", "maxMembers": 40}
    return calls


@pytest.fixture(scope="module")
def base_prototype(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path]:
    directory = tmp_path_factory.mktemp("base") / "prototype"
    shutil.copytree(PROTOTYPE, directory)
    dataset = Dataset()
    named = dataset.graph(URIRef(build.GRAPH))
    for triple in _base():
        named.add(triple)
    (directory / "graph.trig").write_text(dataset.serialize(format="trig"))
    return tuple(directory / name for name in ("segments.yaml", "sources.json", "measures.json"))  # type: ignore[return-value]


@pytest.mark.parametrize("name", sorted(_calls()))
def test_every_governed_segment_and_call_answers_identically_on_the_typed_and_the_base_graph(name, base_prototype):
    request = _calls()[name]
    typed = measure_runtime.execute_measure(
        *(PROTOTYPE / file for file in ("segments.yaml", "sources.json", "measures.json")), request
    )
    assert typed == measure_runtime.execute_measure(*base_prototype, request)
    if name in EXPECTED:
        assert _outcome(typed) == EXPECTED[name]["expected"]
