# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Build the synthetic affinity demo.

40 households with app, brand, genre and network affinity scores in
[0, 1] and a DMA; the four parameterized segments (strict >); prototype inputs, the governed-model catalog, and
EXPECTED.json computed in plain Python from data.json (no SPARQL). Deterministic: seed 20261020.

Usage: python build.py [output dir]   (default: next to this file)
"""

from __future__ import annotations

import json
import random
import sys
from decimal import Decimal
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
BASE = "https://example.test/affinity/"
GRAPH = BASE + "graph"
SCHEMA, ID = BASE + "schema/", BASE + "id/"
XSD = "http://www.w3.org/2001/XMLSchema#"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
KINDS = {  # kind -> (predicate, parameter, targets)
    "app": ("appAffinity", "app", ["youtube", "youtube_tv", "streamflix", "shortclips"]),
    "brand": ("brandAffinity", "brand", ["chatgpt_ad", "runfast_shoes", "citycars"]),
    "genre": ("genreAffinity", "genre", ["sports", "news", "drama", "comedy"]),
    "network": ("networkAffinity", "network", ["sportsnet", "newsone", "dramahouse"]),
}
DMAS = ["Metro East", "Metro West", "Lakeside", "Hill Country"]
MAX_SEGMENTS = 8


def households() -> dict[str, dict]:
    """Each household: a DMA and, per kind, scores for a random subset of targets (two decimals; some exactly 0.80)."""
    rng = random.Random(20261020)
    out = {}
    for number in range(1, 41):
        scores: dict[str, dict[str, str]] = {}
        for kind, (_, _, targets) in KINDS.items():
            chosen = [target for target in targets if rng.random() < 0.6]
            scores[kind] = {target: f"{rng.choice([rng.randint(0, 100), 80]) / 100:.2f}" for target in chosen}
        out[f"H{number:02d}"] = {"dma": rng.choice(DMAS), "scores": scores}
    # A streaming-heavy cohort for the three-condition call; H05 (ad score 0.00) and H06 (YouTube exactly 0.80) sit on
    # the strict > boundary and do not qualify.
    cohort = {
        "H01": ("0.95", "0.90", "0.35"),
        "H02": ("0.88", "0.86", "0.10"),
        "H03": ("0.91", "0.82", "0.62"),
        "H04": ("0.84", "0.97", "0.05"),
        "H05": ("0.93", "0.88", "0.00"),
        "H06": ("0.80", "0.92", "0.40"),
    }
    for hh, (youtube, youtube_tv, ad) in cohort.items():
        out[hh]["scores"]["app"].update({"youtube": youtube, "youtube_tv": youtube_tv})
        out[hh]["scores"]["brand"]["chatgpt_ad"] = ad
    return out


def segment_name(kind: str) -> str:
    """The segment name for an affinity kind."""
    return f"{kind}Affinity"


# Each segment: (kind, declared comparison). The affinity template is strict >; appAffinityAtLeast shows >=.
SEGMENTS = {**{segment_name(kind): (kind, ">") for kind in KINDS}, "appAffinityAtLeast": ("app", ">=")}


def body(name: str) -> str:
    """A segment's SPARQL body with its declared comparison."""
    kind, op = SEGMENTS[name]
    predicate, parameter, _ = KINDS[kind]
    return (
        f"?member <{SCHEMA}{predicate}> ?a .\n?a <{SCHEMA}target> ?{parameter} .\n"
        f"?a <{SCHEMA}score> ?score .\nFILTER (?score {op} ?minScore)"
    )


def trig(data: dict[str, dict]) -> str:
    """The synthetic graph as TriG: every node typed, as a registered graph source would be.

    Households are Household, affinity records Affinity, and each target both the entityClass its segment's value
    parameter names in the governed catalog (App, Brand, Genre, Network) and Target, their common superclass and the
    range of target: nothing infers the superclass, so it is asserted.
    """
    lines = [f"<{GRAPH}> {{"]
    for kind, (_, _, targets) in KINDS.items():
        classes = f"<{SCHEMA}{kind.capitalize()}> , <{SCHEMA}Target>"
        lines.extend(f"  <{ID}{kind}/{target}> <{RDF_TYPE}> {classes} ." for target in targets)
    for hh, item in data.items():
        lines.append(f'  <{ID}hh/{hh}> <{RDF_TYPE}> <{SCHEMA}Household> ; <{SCHEMA}dma> "{item["dma"]}" .')
        for kind, scores in item["scores"].items():
            predicate = KINDS[kind][0]
            for target, score in scores.items():
                node = f"<{ID}aff/{hh}/{kind}/{target}>"
                lines.append(f"  <{ID}hh/{hh}> <{SCHEMA}{predicate}> {node} .")
                lines.append(f"  {node} <{RDF_TYPE}> <{SCHEMA}Affinity> .")
                lines.append(
                    f'  {node} <{SCHEMA}target> <{ID}{kind}/{target}> ; <{SCHEMA}score> "{score}"^^<{XSD}decimal> .'
                )
    return "\n".join(lines + ["}"]) + "\n"


def ntriples(text: str) -> str:
    """The graph's triples as N-Triples (for the local API), sorted, so every rebuild writes the same bytes."""
    from rdflib import Dataset, URIRef

    dataset = Dataset()
    dataset.parse(data=text, format="trig")
    lines = dataset.graph(URIRef(GRAPH)).serialize(format="nt").splitlines()
    return "".join(f"{line}\n" for line in sorted(line for line in lines if line.strip()))


def condition(kind: str, target: str, min_score: str, name: str | None = None) -> dict:
    """One segment condition of a call."""
    return {
        "segment": name or segment_name(kind),
        "params": {KINDS[kind][1]: f"{ID}{kind}/{target}", "minScore": float(min_score)},
    }


CALLS = {
    "1_single": {"segments": [condition("app", "youtube", "0.8")], "read": "members", "maxMembers": 40},
    "2_three_and": {
        "segments": [
            condition("app", "youtube", "0.8"),
            condition("brand", "chatgpt_ad", "0.0"),
            condition("app", "youtube_tv", "0.8"),
        ],
        "segmentLogic": "AND",
        "read": "members",
        "maxMembers": 40,
    },
    "3_two_or": {
        "segments": [condition("network", "sportsnet", "0.7"), condition("genre", "sports", "0.9")],
        "segmentLogic": "OR",
        "metrics": ["member_count"],
    },
    "4_by_dma": {
        "segments": [condition("app", "youtube", "0.5"), condition("genre", "sports", "0.5")],
        "segmentLogic": "AND",
        "metrics": ["member_count"],
        "groupBy": [{"field": "households.dma"}],
    },
    "5_nine_refused": {"segments": [condition("app", "youtube", "0.1")] * 9, "metrics": ["member_count"]},
    "6_strict_count": {
        "segments": [condition("app", "youtube", "0.8"), condition("network", "sportsnet", "0.8")],
        "segmentLogic": "OR",
        "metrics": ["member_count"],
    },
    "7_at_least_count": {
        "segments": [
            condition("app", "youtube", "0.8", "appAffinityAtLeast"),
            condition("network", "sportsnet", "0.8"),
        ],
        "segmentLogic": "OR",
        "metrics": ["member_count"],
    },  # >=: households at exactly 0.80 join
}


def qualifies(item: dict, cond: dict) -> bool:
    """Whether a household meets one condition (absence is no edge, never a stored 0)."""
    kind, op = SEGMENTS[cond["segment"]]
    target = cond["params"][KINDS[kind][1]].rsplit("/", 1)[1]
    score, minimum = item["scores"][kind].get(target), Decimal(str(cond["params"]["minScore"]))
    if score is None:  # absence: no score edge, never a stored 0
        return False
    return Decimal(score) > minimum if op == ">" else Decimal(score) >= minimum


def expected(data: dict[str, dict], call: dict) -> dict:
    """One segment condition of a call."""
    if len(call["segments"]) > MAX_SEGMENTS:
        return {"status": "refused", "stage": "request_shape", "code": "unsupported_composition"}
    test = all if call.get("segmentLogic", "AND") == "AND" else any
    chosen = sorted(hh for hh, item in data.items() if test(qualifies(item, c) for c in call["segments"]))
    if call.get("read") == "members":
        return {"status": "ok", "members": [f"{ID}hh/{hh}" for hh in chosen]}
    if "groupBy" in call:
        dmas = sorted({data[hh]["dma"] for hh in chosen})
        return {
            "status": "ok",
            "groups": [{"key": d, "value": sum(data[hh]["dma"] == d for hh in chosen)} for d in dmas],
        }
    return {"status": "ok", "value": len(chosen)}


def metric(name: str) -> dict:
    """The graph's triples as N-Triples (for the local API)."""
    parameter = KINDS[SEGMENTS[name][0]][1]
    return {
        "queryBackend": "SPARQL",
        "dataSourceId": "affinity",
        "memberKey": "?member",
        "name": name,
        "body": body(name),
        "parameters": {
            parameter: {"type": "entity", "binding": {"kind": "iri"}},
            "minScore": {
                "type": "number",
                "default": 0.5,
                "minimum": 0,
                "maximum": 1,
                "binding": {"kind": "literal", "datatype": XSD + "decimal"},
            },
        },
    }


def prototype_inputs(directory: Path) -> None:
    """The synthetic graph as TriG."""
    predicates = sorted(
        {SCHEMA + p for p in ("dma", "target", "score")} | {SCHEMA + v[0] for v in KINDS.values()} | {RDF_TYPE}
    )  # rdf:type: the member class
    anchors = ", ".join(f"<{SCHEMA}{KINDS[kind][0]}>" for kind in KINDS)  # every segment's member anchor
    members = (
        f"SELECT DISTINCT ?member WHERE {{ GRAPH <{GRAPH}> {{ ?member ?predicate ?object . "
        f"FILTER (?predicate IN ({anchors})) }} }}"
    )
    extension = {
        "profile": "coa.parameterized-metrics",
        "profileVersion": "0.1.0",
        "source": {"id": "affinity", "graph": GRAPH, "allowedPredicates": predicates},
        "metrics": [metric(name) for name in SEGMENTS],
    }
    catalog = {
        "version": "0.2.0.dev0",
        "name": "affinity_demo",
        "datasets": [{"name": "households", "source": members}],
        "custom_extensions": [{"vendor_name": "COA", "data": json.dumps(extension)}],
    }
    directory.mkdir(exist_ok=True)
    (directory / "segments.yaml").write_text(yaml.safe_dump(catalog, sort_keys=False, width=120))
    policy = {
        SCHEMA + "dma": {"functional": True, "datatypes": [XSD + "string"]},
        SCHEMA + "target": {"functional": True, "iriValued": True},
        SCHEMA + "score": {"functional": True, "datatypes": [XSD + "decimal"]},
        **{SCHEMA + v[0]: {"inverseFunctional": True} for v in KINDS.values()},
    }
    sources = {
        "sources": {
            "affinity": {
                "dataset_path": "graph.trig",
                "graph": GRAPH,
                "significant_digits": 15,
                "allowed_predicates": predicates,
                "max_rows": 100,
                "timeout_seconds": 30,
                "predicate_policy": policy,
                "max_groups": 100,
            }
        }
    }
    (directory / "sources.json").write_text(json.dumps(sources, indent=1) + "\n")
    measures = {
        "measures": {},
        "dimensions": {"households.dma": {"predicate": SCHEMA + "dma"}},
        "maxSegments": MAX_SEGMENTS,
        "memberClass": SCHEMA + "Household",  # every count and members read selects households only
    }
    (directory / "measures.json").write_text(json.dumps(measures, indent=1) + "\n")


def governed_catalog() -> dict:
    """A segment's SPARQL body with its declared comparison."""
    documents = [
        {
            "kind": "dataset",
            "key": "households",
            "document": {
                "name": "households",
                "source": {"dataSourceId": "affinity_graph", "graphClass": SCHEMA + "Household"},
                "primaryKey": ["household"],
                "fields": [
                    {"name": "household", "datatype": "iri"},
                    {"name": "dma", "datatype": "string", "expr": {"predicate": SCHEMA + "dma"}, "dimension": True},
                ],
            },
        },
        {
            "kind": "entity",
            "key": "household",
            "document": {
                "name": "household",
                "identity": {"kind": "RDF_IRI", "class": SCHEMA + "Household", "memberVariable": "member"},
                "dimensions": ["households.dma"],
            },
        },
    ]
    for name, (kind, op) in SEGMENTS.items():
        parameter = KINDS[kind][1]
        documents.append(
            {
                "kind": "segment",
                "key": name,
                "document": {
                    "name": name,
                    "scope": {"entityId": "household"},
                    "parameters": [
                        {"name": parameter, "type": "entity", "entityClass": SCHEMA + kind.capitalize()},
                        {
                            "name": "minScore",
                            "type": "number",
                            "minimum": "0",
                            "maximum": "1",
                            "default": "0.5",
                            "operator": op,
                            **({"operatorOverride": True} if op != ">" else {}),  # >= differs from the strict template
                        },
                    ],
                    "absence": "no_row_or_edge",  # no score edge is no member, never a stored 0
                    "body": {
                        "sparql": {
                            "languageVersion": "1.1",
                            "memberVariable": "member",
                            "text": body(name).replace("\n", " "),
                        }
                    },
                },
            }
        )
    return {
        "_comment": "Affinity demo: libs/common governed-model documents in legacy.import_namespace form; "
        "register the source affinity_graph (RDF_SPARQL, SPARQL 1.1) first. Graph: graph.nt (graph IRI "
        f"{GRAPH}). Synthetic data, illustrative names only; scores compare strictly (>), appAffinityAtLeast with >=.",
        "source": {"sourceId": "affinity_graph", "sourceSubType": "RDF_SPARQL", "graph": GRAPH, "dataFile": "graph.nt"},
        "documents": documents,
        "loss": [],
    }


def main(out: Path = HERE) -> None:
    """The segment name for an affinity kind."""
    data = households()
    (out / "data.json").write_text(json.dumps(data, indent=1) + "\n")
    text = trig(data)
    prototype_inputs(out / "prototype")
    (out / "prototype" / "graph.trig").write_text(text)
    (out / "graph.nt").write_text(ntriples(text))
    (out / "demo_catalog.json").write_text(json.dumps(governed_catalog(), indent=1) + "\n")
    calls = {name: {"request": call, "expected": expected(data, call)} for name, call in CALLS.items()}
    (out / "EXPECTED.json").write_text(json.dumps({"graph": GRAPH, "calls": calls}, indent=1) + "\n")
    for name, item in calls.items():
        print(name, json.dumps(item["expected"])[:160])


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else HERE)
