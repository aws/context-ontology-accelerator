# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tier 1: query-time filters on graph member counts, and filter-only member counts.

A member count with filters on the member's own declared fields counts the members that satisfy every segment and
every filter; with zero segments and at least one such filter it counts the members that satisfy the filters (the
cohort is defined by the filters alone). As on SQL, a member without the field never satisfies a filter (NULL), and a
stored value of the wrong form refuses invalid_measure_value instead of being dropped or matched. A filter on a fact
field, a grouped member count with filters, and a time range on a member count stay refused (unsupported_feature);
zero segments and zero filters keep their refusal. The read is the one-statement measure shape, checked by the guard
against the compiler's own rendering. Fixture: buyers = C1, C2, C3; jazz = C1, C2; soccer = C1; regions C1 West,
C2 East, C3 West.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from measure_support import ID, interest
from tier1_support import typed_paths

from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

BUYERS = {"segment": "buyers"}
JAZZ = interest()
SOCCER = interest(ID + "soccer")
UNSERVED = ("refused", "query_semantics", "unsupported_feature")


def where(field: str, op: str, value: object) -> dict[str, object]:
    return {"field": field, "op": op, "value": value}


def paths(tmp_path: Path) -> tuple[Path, Path, Path]:
    return typed_paths(tmp_path)  # memberClass ex:Customer; C1, C2, C3 typed


def count(tmp_path: Path, segments: list[dict[str, object]], *filters: dict[str, object], **extra: object) -> object:
    request = {"segments": segments, "metrics": ["member_count"], "filters": list(filters), **extra}
    result = execute_measure(*paths(tmp_path), request)
    return result["value"] if result["status"] == "ok" else (result["status"], result["stage"], result["code"])


@pytest.mark.parametrize(
    ("segments", "filters", "extra", "expected"),
    [
        ([BUYERS], [where("region", "EQ", "West")], {}, 2),  # C1, C3
        ([BUYERS], [where("region", "NE", "West")], {}, 1),  # C2
        ([JAZZ], [where("region", "EQ", "West")], {}, 1),  # C1
        ([JAZZ, SOCCER], [where("region", "EQ", "West")], {}, 1),  # C1
        ([SOCCER, JAZZ], [where("region", "EQ", "East")], {"segmentLogic": "OR"}, 1),  # C2 (jazz)
        ([BUYERS, {**SOCCER, "polarity": "exclude"}], [where("region", "EQ", "West")], {}, 1),  # C3
        ([BUYERS], [where("region", "GT", "M")], {}, 2),  # "West" > "M" > "East"
        ([BUYERS], [where("region", "EQ", "North")], {}, 0),
    ],
)  # fmt: skip
def test_a_member_count_takes_member_filters(
    tmp_path: Path, segments: list[dict[str, object]], filters: list[dict[str, object]], extra: dict[str, object],
    expected: object,
) -> None:  # fmt: skip
    assert count(tmp_path, segments, *filters, **extra) == expected


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ([where("region", "EQ", "West")], 2),  # C1, C3
        ([where("region", "NE", "West")], 1),  # C2
        ([where("region", "LT", "M")], 1),  # C2
        ([where("region", "EQ", "West"), where("region", "NE", "East")], 2),
    ],
)
def test_a_filter_only_member_count(tmp_path: Path, filters: list[dict[str, object]], expected: object) -> None:
    assert count(tmp_path, [], *filters) == expected


def test_zero_segments_and_zero_filters_keep_their_refusal(tmp_path: Path) -> None:
    assert count(tmp_path, []) == ("refused", "request_shape", "unsupported_composition")


def test_a_member_without_the_field_never_satisfies_a_filter(tmp_path: Path) -> None:
    files = paths(tmp_path)
    trig = Path(json.loads(files[1].read_text())["sources"]["fm"]["dataset_path"])
    trig.write_text(trig.read_text().replace('id:C3 ex:region "West" ;', "id:C3"))  # C3 has no region
    request = {"segments": [], "metrics": ["member_count"], "filters": [where("region", "NE", "East")]}
    assert execute_measure(*files, request)["value"] == 1  # C1 only, as SQL's NULL <> 'East'


def test_a_stored_value_of_the_wrong_form_refuses(tmp_path: Path) -> None:
    files = paths(tmp_path)
    trig = Path(json.loads(files[1].read_text())["sources"]["fm"]["dataset_path"])
    trig.write_text(trig.read_text().replace('id:C3 ex:region "West" ;', 'id:C3 ex:region "7"^^xsd:integer ;'))
    for segments in ([BUYERS], []):
        request = {"segments": segments, "metrics": ["member_count"], "filters": [where("region", "NE", "West")]}
        result = execute_measure(*files, request)
        assert (result["status"], result["stage"], result["code"]) == ("refused", "execution", "invalid_measure_value")


@pytest.mark.parametrize(
    ("segments", "filters", "extra"),
    [
        ([BUYERS], [where("amount", "GT", 40)], {}),  # a fact field
        ([BUYERS], [where("region", "EQ", "West")], {"groupBy": [{"field": "region"}]}),
    ],
)
def test_other_filtered_member_counts_stay_refused(
    tmp_path: Path, segments: list[dict[str, object]], filters: list[dict[str, object]], extra: dict[str, object]
) -> None:
    assert count(tmp_path, segments, *filters, **extra) == UNSERVED


def filtered(tmp_path: Path, segments: list[dict[str, object]]) -> object:
    request = {"segments": segments, "metrics": ["member_count"], "filters": [where("region", "NE", "West")]}
    return compile_measure(*paths(tmp_path), request)


STRING = "<http://www.w3.org/2001/XMLSchema#string>"
TAMPERS = {
    "count_without_distinct": lambda q: q.replace("COUNT(DISTINCT ?member)", "COUNT(?member)"),
    "dropped_filter": lambda q: re.sub(r" \|\| \(\?q0 != .*? \}\)\)", ")", q),  # notEquals with its NOT EXISTS
    "dropped_not_exists": lambda q: re.sub(r" && NOT EXISTS \{[^}]*\}", "", q),  # any matching value excludes
    "flipped_operator": lambda q: q.replace("(?q0 != ", "(?q0 = "),
    "other_value": lambda q: q.replace(f'(?q0 != "West"^^{STRING}', f'(?q0 != "East"^^{STRING}'),
    "dropped_validity_cell": lambda q: re.sub(r" \(SUM\(IF\(\(isLITERAL\(\?q0\).*? AS \?badFilters\)", "", q),
    "dropped_segment": lambda q: re.sub(r"\n    FILTER EXISTS \{[^}]*\}", "", q),
    "no_limit": lambda q: q.replace("LIMIT 1", ""),
    "other_predicate": lambda q: q.replace("schema/region>", "schema/sku>", 1),
}


@pytest.mark.parametrize("segments", [[BUYERS], []])
@pytest.mark.parametrize("name", sorted(TAMPERS))
def test_the_guard_binds_the_filtered_member_count(
    tmp_path: Path, name: str, segments: list[dict[str, object]]
) -> None:
    compiled = filtered(tmp_path, segments)
    tampered = TAMPERS[name](compiled.query)  # type: ignore[union-attr]
    if name == "dropped_segment" and not segments:
        pytest.skip("a filter-only count has no segment to drop")
    assert tampered != compiled.query, name  # type: ignore[union-attr]
    with pytest.raises(AdmissionError):
        guard_measure_query(tampered, compiled.spec, compiled.source)  # type: ignore[union-attr]


def test_only_fact_filters_with_zero_segments_have_no_member_space(tmp_path: Path) -> None:
    assert count(tmp_path, [], where("amount", "GT", 40)) == ("refused", "request_shape", "unsupported_composition")
