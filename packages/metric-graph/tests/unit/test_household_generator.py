# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synthetic RDF carries the declared class structure and exact score/date datatypes."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from households import DATE, GENRE, GENRE_EDGE, GRAPH, NS, SCORE, TOPIC, TOPIC_EDGE, write_inputs
from rdflib import RDF, XSD, Dataset, Graph, Literal, URIRef


def generated_graph(tmp_path: Path) -> Graph:
    inputs = write_inputs(tmp_path, 4, 2)
    dataset = Dataset()
    dataset.parse(inputs.data, format="trig")
    graph = dataset.graph(URIRef(GRAPH))
    assert len(graph) == inputs.triples
    return graph


def test_every_generated_affinity_has_its_declared_class(tmp_path: Path) -> None:
    graph = generated_graph(tmp_path)
    affinities = set(graph.objects(None, URIRef(GENRE_EDGE))) | set(graph.objects(None, URIRef(TOPIC_EDGE)))
    assert len(affinities) == 12
    assert all((node, RDF.type, URIRef(NS + "Affinity")) in graph for node in affinities)


def test_every_generated_target_has_its_declared_class(tmp_path: Path) -> None:
    graph = generated_graph(tmp_path)
    for predicate, name in ((GENRE, "Genre"), (TOPIC, "Topic")):
        targets = set(graph.objects(None, URIRef(predicate)))
        assert len(targets) == 4
        assert all((node, RDF.type, URIRef(NS + name)) in graph for node in targets)


def test_generated_scores_and_dates_keep_their_rdf_types(tmp_path: Path) -> None:
    graph = generated_graph(tmp_path)
    scores = list(graph.objects(None, URIRef(SCORE)))
    dates = list(graph.objects(None, URIRef(DATE)))
    assert len(scores) == len(dates) == 12
    assert all(
        isinstance(value, Literal) and value.datatype == XSD.decimal and Decimal(0) <= value.toPython() <= Decimal(1)
        for value in scores
    )
    assert all(isinstance(value, Literal) and value.datatype == XSD.date for value in dates)
