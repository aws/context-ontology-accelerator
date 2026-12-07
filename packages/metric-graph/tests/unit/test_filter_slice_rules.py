# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The rules for the graph's filter slices (filter).

- The member universe is every typed instance of the entity: a measure catalog may declare memberClass, and a filtered
  member count or members read then selects only ?member rdf:type <memberClass>, whether or not the member has segment
  edges. A node that carries the field but is not an instance never counts.
- A filterable field may declare allowedValues; a value outside them refuses not_in_enum, and the type is checked
  first (a number on a string field stays invalid_type).
- notEquals never matches a missing value, and no string is coerced to a number (covered by test_tier1_* too).
Fixture: customers C1 West, C2 East, C3 West, typed ex:Customer here; X9 has region West but is not a customer.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from measure_support import ID, SCHEMA, write_fixture
from test_measure_filter_operators import SKU_FUNCTIONAL, catalog

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
CUSTOMER = SCHEMA + "Customer"
COUNT = {"metrics": ["member_count"]}
MEMBERS = {"read": "members", "maxMembers": 10}


def cube(dimension: str, operator: str, *values: object) -> dict[str, object]:
    return {"dimension": dimension, "operator": operator, "values": list(values)}


def paths(tmp_path: Path, *, member_class: bool = True, allowed: bool = False) -> tuple[Path, Path, Path]:
    measures = catalog()
    if member_class:
        measures["memberClass"] = CUSTOMER
    if allowed:
        measures["filterable"]["region"]["allowedValues"] = ["West", "East", "North"]  # type: ignore[index]
    files = write_fixture(tmp_path, measures=measures, policy=SKU_FUNCTIONAL, extra_predicates=(RDF_TYPE,),
                          **({} if member_class else {"member_class": None}))  # fmt: skip
    trig = Path(json.loads(files[1].read_text())["sources"]["fm"]["dataset_path"])
    typed = "".join(f"id:{c} a <{CUSTOMER}> . " for c in ("C1", "C2", "C3"))
    trig.write_text(trig.read_text().replace("\n}\n", f'\n{typed}id:X9 ex:region "West" .\n}}\n'))
    return files


def answer(files: tuple[Path, Path, Path], read: dict[str, object], *filters: object, segments: object = ()) -> object:
    result = execute_measure(*files, {"segments": list(segments), **read, "filters": list(filters)})  # type: ignore[call-overload]
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    if "members" in result:
        return [item["value"].rsplit("/", 1)[1] for item in result["members"]]  # type: ignore[union-attr]
    return result["value"]


@pytest.mark.parametrize(
    ("read", "filters", "expected"),
    [
        (COUNT, [cube("region", "equals", "West")], 2),  # C1, C3; X9 is not a customer
        (COUNT, [cube("region", "notEquals", "East")], 2),
        (MEMBERS, [cube("region", "equals", "West")], ["C1", "C3"]),
        (MEMBERS, [cube("region", "equals", "West", "East")], ["C1", "C2", "C3"]),
    ],
)
def test_the_universe_is_the_typed_instances(
    tmp_path: Path, read: dict[str, object], filters: list[object], expected: object
) -> None:
    assert answer(paths(tmp_path), read, *filters) == expected


def test_a_filter_only_cohort_needs_the_member_class(tmp_path: Path) -> None:
    files = paths(tmp_path, member_class=False)  # the universe is the declared class, never the field bearers
    for read in (COUNT, MEMBERS):
        assert answer(files, read, cube("region", "equals", "West")) == (
            "refused",
            "composition",
            "missing_declaration",
        )
    assert answer(files, COUNT, cube("region", "equals", "West"), segments=[{"segment": "buyers"}]) == (
        "refused", "composition", "missing_declaration")  # a segment does not bound the universe  # fmt: skip


def test_a_segment_keeps_the_member_class(tmp_path: Path) -> None:
    files = paths(tmp_path)
    assert answer(files, COUNT, cube("region", "equals", "West"), segments=[{"segment": "buyers"}]) == 2


NOT_IN_ENUM = ("refused", "query_semantics", "not_in_enum")
READS = {"count": COUNT, "members": MEMBERS, "sum": {"metrics": ["sum_amount"]}}


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ([cube("region", "equals", "Mars")], dict.fromkeys(READS, NOT_IN_ENUM)),
        ([cube("region", "equals", "West", "Mars")], dict.fromkeys(READS, NOT_IN_ENUM)),
        ([cube("region", "notEquals", "Mars")], dict.fromkeys(READS, NOT_IN_ENUM)),
        ([cube("region", "equals", 5)], dict.fromkeys(READS, ("refused", "query_semantics", "invalid_type"))),
        ([cube("region", "equals", "North")], {"count": 0, "members": [], "sum": None}),  # allowed, no member
    ],
)
def test_allowed_values(tmp_path: Path, filters: list[object], expected: dict[str, object]) -> None:
    files = paths(tmp_path, allowed=True)
    got = {name: answer(files, read, *filters, segments=[{"segment": "buyers"}]) for name, read in READS.items()}
    assert got == expected


TAMPERS = {
    "dropped_class": lambda q: re.sub(
        r"\n    \?member <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <[^>]*> \.", "", q
    ),
    "other_class": lambda q: q.replace(f"<{CUSTOMER}>", f"<{SCHEMA}Order>"),
}


@pytest.mark.parametrize("name", sorted(TAMPERS))
def test_the_guard_binds_the_member_class(tmp_path: Path, name: str) -> None:
    compiled = compile_measure(
        *paths(tmp_path), {"segments": [], **COUNT, "filters": [cube("region", "equals", "West")]}
    )
    tampered = TAMPERS[name](compiled.query)  # type: ignore[union-attr]
    assert tampered != compiled.query, name  # type: ignore[union-attr]
    with pytest.raises(AdmissionError):
        guard_measure_query(tampered, compiled.spec, compiled.source)  # type: ignore[union-attr]


def test_a_member_class_is_an_iri(tmp_path: Path) -> None:
    measures = {**catalog(), "memberClass": "not an iri"}
    files = write_fixture(tmp_path, measures=measures, policy=SKU_FUNCTIONAL)
    result = execute_measure(*files, {"segments": [], **COUNT, "filters": [cube("region", "equals", "West")]})
    assert (result["status"], result["code"]) == ("refused", "invalid_iri")


_ = ID
