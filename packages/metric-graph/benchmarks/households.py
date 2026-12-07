# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Deterministic synthetic household affinities, with no customer data or ontology."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import yaml

NS = "https://example.test/"
GRAPH = NS + "graph/households"
XSD = "http://www.w3.org/2001/XMLSchema#"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
HOUSEHOLD = NS + "Household"
GENRE_EDGE, TOPIC_EDGE, INDIVIDUAL_EDGE, GENRE, TOPIC, SCORE, DATE = (
    NS + name for name in
    ("hasGenreInterest", "hasTopicInterest", "hasResident", "aboutGenre", "aboutTopic", "interestLevel", "observedOn")
)  # fmt: skip


@dataclass(frozen=True)
class Inputs:
    """Paths to generated data and the three admitted query inputs."""

    data: Path
    segments: Path
    sources: Path
    measures: Path
    triples: int


def triple(subject: str, predicate: str, value: str) -> str:
    """A generated triple in the sole synthetic named graph."""
    return f"<{subject}> <{predicate}> {value} .\n"


def affinity(owner: str, node: str, edge: str, target: str, target_edge: str, score: int) -> str:
    """An affinity with an exact hundredth score and a typed snapshot date."""
    return "".join(
        (
            triple(owner, edge, f"<{node}>"),
            triple(node, RDF_TYPE, f"<{NS}Affinity>"),
            triple(node, target_edge, f"<{target}>"),
            triple(node, SCORE, f'"{score // 100}.{score % 100:02}"^^<{XSD}decimal>'),
            triple(node, DATE, f'"2026-01-{score % 28 + 1:02}"^^<{XSD}date>'),
        )
    )


def household_rows(households: int, density: int) -> Iterator[str]:
    """Emit one block per household; a topic affinity sits one hop further away."""
    if households < 1 or density < 1:
        raise ValueError("households and density must be positive")
    for index in range(households):
        member, individual = NS + f"household/{index}", NS + f"individual/{index}"
        lines = [
            triple(member, RDF_TYPE, f"<{HOUSEHOLD}>"),
            triple(member, INDIVIDUAL_EDGE, f"<{individual}>"),
            triple(individual, RDF_TYPE, f"<{NS}Individual>"),
            affinity(
                individual,
                NS + f"topic-affinity/{index}",
                TOPIC_EDGE,
                NS + f"topic/{index % 4}",
                TOPIC,
                index * 17 % 101,
            ),
        ]
        lines.extend(
            affinity(
                member,
                NS + f"genre-affinity/{index}/{ordinal}",
                GENRE_EDGE,
                NS + f"genre/{(index + ordinal) % 4}",
                GENRE,
                (index * 13 + ordinal * 7) % 101,
            )
            for ordinal in range(density)
        )
        yield "".join(lines)


def segment(name: str, edge: str, target: str, indirect: bool = False) -> dict[str, object]:
    """A governed affinity definition with an entity and decimal threshold."""
    start = f"?member <{INDIVIDUAL_EDGE}> ?individual . " if indirect else ""
    owner = "?individual" if indirect else "?member"
    return {
        "name": name,
        "queryBackend": "SPARQL",
        "dataSourceId": "households",
        "memberKey": "?member",
        "body": start + f"{owner} <{edge}> ?affinity . ?affinity <{target}> ?target . "
        f"?affinity <{SCORE}> ?score . FILTER (?score >= ?threshold)",
        "parameters": {
            "target": {"type": "entity", "binding": {"kind": "iri"}},
            "threshold": {
                "type": "number",
                "default": 0.8,
                "minimum": 0,
                "maximum": 1,
                "binding": {"kind": "literal", "datatype": XSD + "decimal"},
            },
        },
    }


def write_inputs(directory: Path, households: int, density: int) -> Inputs:
    """Write only synthetic data and source declarations inside the selected directory."""
    directory.mkdir(parents=True, exist_ok=True)
    data = directory / "households.trig"
    with data.open("w") as stream:
        stream.write(f"<{GRAPH}> {{\n")
        for target in ("genre", "topic"):
            for index in range(4):
                stream.write(triple(NS + f"{target}/{index}", RDF_TYPE, f"<{NS}{target.title()}>"))
        stream.writelines(household_rows(households, density))
        stream.write("}\n")
    predicates = [GENRE_EDGE, TOPIC_EDGE, INDIVIDUAL_EDGE, GENRE, TOPIC, SCORE, DATE]
    payload = {
        "profile": "coa.parameterized-metrics",
        "profileVersion": "0.1.0",
        "source": {"id": "households", "graph": GRAPH, "allowedPredicates": predicates},
        "metrics": [segment("genreAffinity", GENRE_EDGE, GENRE), segment("topicAffinity", TOPIC_EDGE, TOPIC, True)],
    }
    metadata = (
        f"SELECT DISTINCT ?member WHERE {{ GRAPH <{GRAPH}> {{ ?member ?predicate ?object . "
        f"FILTER (?predicate IN (<{GENRE_EDGE}>, <{INDIVIDUAL_EDGE}>)) }} }}"
    )
    segments, sources, measures = (directory / name for name in ("segments.yaml", "sources.json", "measures.json"))
    segments.write_text(
        yaml.safe_dump(
            {
                "version": "0.2.0.dev0",
                "name": "synthetic_households",
                "datasets": [{"name": "households", "source": metadata}],
                "custom_extensions": [{"vendor_name": "COA", "data": json.dumps(payload)}],
            },
            sort_keys=False,
        )
    )
    sources.write_text(
        json.dumps(
            {
                "sources": {
                    "households": {
                        "dataset_path": str(data),
                        "graph": GRAPH,
                        "allowed_predicates": [*predicates, RDF_TYPE],
                        "max_rows": 1000,
                        "timeout_seconds": 300,
                        "predicate_policy": {
                            GENRE_EDGE: {"inverseFunctional": True},
                            SCORE: {"functional": True, "datatypes": [XSD + "decimal"]},
                            DATE: {"functional": True, "datatypes": [XSD + "date"]},
                            GENRE: {"functional": True, "iriValued": True},
                        },
                    }
                }
            }
        )
    )
    measures.write_text(
        json.dumps(
            {
                "memberClass": HOUSEHOLD,
                "measures": {"score_sum": {"aggregate": "SUM", "fact": GENRE_EDGE, "value": SCORE, "valueScale": 2}},
                "dimensions": {},
            }
        )
    )
    return Inputs(data, segments, sources, measures, households * (8 + 5 * density) + 8)


def cases() -> dict[str, dict[str, object]]:
    """The two segment depths and a fact-grain measure over the genre cohort."""
    genre = {"segment": "genreAffinity", "params": {"target": NS + "genre/0", "threshold": 0.8}}
    topic = {"segment": "topicAffinity", "params": {"target": NS + "topic/0", "threshold": 0.8}}
    return {
        "genre_count": {"segments": [genre], "metrics": ["member_count"]},
        "topic_count": {"segments": [topic], "metrics": ["member_count"]},
        "genre_score_sum": {"segments": [genre], "metrics": ["score_sum"]},
    }
