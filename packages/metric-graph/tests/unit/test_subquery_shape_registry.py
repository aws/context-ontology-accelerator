# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""On graph, every subquery, EXISTS, NOT EXISTS and UNION the compiler emits is one registered shape.

A query's signature counts those constructs by nesting depth in the parse tree. VALUES blocks are inline parameter
data, not subqueries, and are not counted. Each registered shape names its authority. The registry registers two SPARQL
shapes: the grouped/ungrouped subquery pair, and FILTER EXISTS for measure reads. The others come from adopted
requirements and decisions: member coverage, the OR cohort union, the exclusion and check-order
notEquals anti-joins, the OPTIONAL dimension of a grouped side (a NULL group key is a group of its own), and a count
threshold's OPTIONAL helper subquery (zero related facts included). The
members/count reads use none. The guards refuse any other shape: the measure guard's negative cases are the negatives.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest
import test_measure_as_of as as_of
import test_measure_count_threshold as counts
import test_measure_filters as filters
import test_measure_time as times
from measure_support import ID, OPERA, interest, write_fixture
from pyparsing import ParseResults
from rdflib.plugins.sparql.parser import parseQuery
from rdflib.plugins.sparql.parserutils import CompValue

from coa_metric_graph.measure_members import compile_members
from coa_metric_graph.measure_runtime import compile_measure

Signature = Counter[tuple[str, int]]
CONSTRUCTS = {"SubSelect": "subquery", "Builtin_EXISTS": "exists", "Builtin_NOTEXISTS": "not_exists",
              "MinusGraphPattern": "minus", "OptionalGraphPattern": "optional"}  # fmt: skip
PAIR = {("union", 0), ("subquery", 1), ("exists", 2), ("not_exists", 2), ("optional", 2)}  # optional: a NULL group
REGISTRY: dict[str, Callable[[Signature], bool]] = {
    "members/count: no subquery": lambda s: not s,
    "FILTER EXISTS semi-join": lambda s: set(s) == {("exists", 0)},
    "FILTER EXISTS with a FILTER NOT EXISTS anti-join": lambda s: set(s) == {("exists", 0),
                                                                                    ("not_exists", 0)},
    "cohort anti-join": lambda s: set(s) == {("not_exists", 0)},
    "OR cohort union": lambda s: s == Counter({("union", 0): 1}),
    "grouped/ungrouped subquery pair": lambda s: (
        s[("union", 0)] == 1 and s[("subquery", 1)] == 3 and ("exists", 2) in s and set(s) <= PAIR
    ),
    "member coverage": lambda s: s == Counter({("union", 0): 1, ("subquery", 1): 3}),
    "count threshold: OPTIONAL helper subquery": lambda s: s[("optional", 0)] == s[("subquery", 1)] > 0 and set(s) <= {
        ("optional", 0), ("subquery", 1), ("exists", 0), ("not_exists", 0)},
}  # fmt: skip


def signature(query: str) -> Signature:
    found: Signature = Counter()

    def walk(node: object, depth: int) -> None:
        if isinstance(node, CompValue):
            name = CONSTRUCTS.get(node.name)
            if node.name == "GroupOrUnionGraphPattern" and len(node.get("graph") or []) > 1:
                name = "union"
            if name is not None:
                found[(name, depth)] += 1
                depth += 1
            for value in node.values():
                walk(value, depth)
        elif isinstance(node, (list, tuple, ParseResults)):
            for item in node:
                walk(item, depth)

    walk(parseQuery(query), 0)
    return found


def shapes(query: str) -> list[str]:
    observed = signature(query)
    return [name for name, matches in REGISTRY.items() if matches(observed)]


BUYERS = {"segment": "buyers"}
EXCLUDED = {**BUYERS, "polarity": "exclude"}
SEGMENTS = {"one": [interest()], "or": [interest(), BUYERS], "and3": [interest(), BUYERS, interest(OPERA)],
            "exclude": [interest(), EXCLUDED]}  # fmt: skip
MEASURE_READS = {
    f"{metric}-{name}": {"segments": segments, "metrics": [metric], **({"segmentLogic": "OR"} if name == "or" else {})}
    for metric in ("sum_amount", "avg_amount", "product_count", "order_count", "member_count")
    for name, segments in SEGMENTS.items()
}
MEASURE_READS.update({
    "grouped-sum": {"segments": [interest()], "metrics": ["sum_amount"], "groupBy": [{"field": "region"}]},
    "grouped-sum-exclude": {"segments": SEGMENTS["exclude"], "metrics": ["sum_amount"],
                            "groupBy": [{"field": "region"}]},
    "grouped-member-count": {"segments": [interest()], "metrics": ["member_count"], "groupBy": [{"field": "region"}]},
})  # fmt: skip
MEMBERS_READS = {
    f"members-{name}": {"segments": segments, "read": "members", "maxMembers": 10,
                        **({"segmentLogic": "OR"} if name == "or" else {})}
    for name, segments in SEGMENTS.items()
}  # fmt: skip
WEST = ["West"]
FIXTURE_READS = {
    "time-range": (times.fixture, times.read("sum_london", times.Q2)),
    "time-grouped": (times.fixture, times.read("sum_london", times.Q2, groupBy=[{"field": "orders.order_ts",
                                                                                 "grain": "MONTH"}])),
    "as-of": (as_of.as_of_fixture, as_of.read(times.Q2)),
    "filter-equals": (filters.fixture, filters.read("sum_amount", filters=[
        {"dimension": "region", "operator": "equals", "values": WEST}])),
    "filter-not-equals": (filters.fixture, filters.read("sum_amount", filters=[
        {"dimension": "region", "operator": "notEquals", "values": WEST}])),
    "filter-fact": (filters.fixture, filters.read("sum_amount", filters=[
        {"dimension": "product", "operator": "equals", "values": [ID + "P1"]}])),
    "filter-member-count": (filters.fixture, filters.read("member_count", filters=[
        {"dimension": "region", "operator": "equals", "values": WEST}])),
    "filter-grouped": (filters.fixture, filters.read("sum_amount", group_by="channel", filters=[
        {"dimension": "region", "operator": "notEquals", "values": WEST}])),
    "count-threshold": (counts.paths, {"segments": [interest(), counts.placed("lt", 2)], "metrics": ["sum_amount"]}),
}  # fmt: skip


@pytest.mark.parametrize("name", sorted(MEASURE_READS))
def test_a_measure_read_compiles_to_one_registered_shape(tmp_path: Path, name: str) -> None:
    query = compile_measure(*write_fixture(tmp_path), MEASURE_READS[name]).query
    assert len(shapes(query)) == 1, (name, signature(query))


@pytest.mark.parametrize("name", sorted(MEMBERS_READS))
def test_a_members_read_compiles_to_one_registered_shape(tmp_path: Path, name: str) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    query = compile_members(metrics, sources, MEMBERS_READS[name], catalog)[0].query
    assert len(shapes(query)) == 1, (name, signature(query))


@pytest.mark.parametrize("name", sorted(FIXTURE_READS))
def test_a_time_or_filtered_read_compiles_to_one_registered_shape(tmp_path: Path, name: str) -> None:
    fixture, request = FIXTURE_READS[name]
    query = compile_measure(*fixture(tmp_path), request).query
    assert len(shapes(query)) == 1, (name, signature(query))


def test_every_registered_shape_is_emitted(tmp_path: Path) -> None:
    emitted: set[str] = set()
    for name, request in MEASURE_READS.items():
        (tmp_path / name).mkdir()
        emitted.update(shapes(compile_measure(*write_fixture(tmp_path / name), request).query))
    for name, (fixture, request) in FIXTURE_READS.items():
        (tmp_path / name).mkdir()
        emitted.update(shapes(compile_measure(*fixture(tmp_path / name), request).query))
    for name, request in MEMBERS_READS.items():  # the members/count profile: no measure catalog
        (tmp_path / f"profile-{name}").mkdir()
        metrics, sources, _ = write_fixture(tmp_path / f"profile-{name}")
        emitted.update(shapes(compile_members(metrics, sources, request)[0].query))
    assert emitted == set(REGISTRY)


@pytest.mark.parametrize(
    "construct",
    ["SELECT ?x WHERE { { SELECT ?x WHERE { ?x <urn:p> ?y } } }",
     "SELECT ?x WHERE { ?x <urn:p> ?y OPTIONAL { ?x <urn:q> ?z } }",
     "SELECT ?x WHERE { ?x <urn:p> ?y MINUS { ?x <urn:q> ?z } }",
     "SELECT ?x WHERE { { ?x <urn:p> ?y } UNION { ?x <urn:q> ?y } FILTER EXISTS { ?x <urn:s> ?w } }"],
    ids=["top-subquery", "optional", "minus", "union-with-exists"],
)  # fmt: skip
def test_an_unregistered_shape_maps_to_no_entry(construct: str) -> None:
    assert shapes(construct) == []
