# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tier 1: query-time filters on graph members reads, and filter-only members reads.

A members read with filters on the member's own declared fields lists the members that satisfy every segment and
every filter, with zero segments when at least one such filter is given; zero segments and zero filters keep their
refusal. As on SQL a member without the field never satisfies a filter, and a stored value of the wrong form refuses
invalid_measure_value. A filter on a fact field refuses unsupported_feature; more members than maxMembers refuse
row_limit. The read is one statement grouped by ?member with the identity and filter validity cells, checked by the
guard against the compiler's own rendering. Fixture: buyers = C1, C2, C3; jazz = C1, C2; soccer = C1; regions C1
West, C2 East, C3 West.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from measure_support import ID, interest
from tier1_support import typed_paths

from coa_metric_graph import measure_members
from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.models import AdmissionError

BUYERS = {"segment": "buyers"}
JAZZ = interest()
SOCCER = interest(ID + "soccer")
STRING = "<http://www.w3.org/2001/XMLSchema#string>"


def where(field: str, op: str, value: object) -> dict[str, object]:
    return {"field": field, "op": op, "value": value}


def paths(tmp_path: Path) -> tuple[Path, Path, Path]:
    return typed_paths(tmp_path)  # memberClass ex:Customer; C1, C2, C3 typed


def request(segments: list[dict[str, object]], *filters: dict[str, object], **extra: object) -> dict[str, object]:
    return {"segments": segments, "read": "members", "maxMembers": 10, "filters": list(filters), **extra}


def outcome(result: dict[str, object]) -> object:
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"])
    return [item["value"].rsplit("/", 1)[1] for item in result["members"]]  # type: ignore[union-attr]


def members(tmp_path: Path, segments: list[dict[str, object]], *filters: dict[str, object], **extra: object) -> object:
    return outcome(execute_measure(*paths(tmp_path), request(segments, *filters, **extra)))


@pytest.mark.parametrize(
    ("segments", "filters", "extra", "expected"),
    [
        ([BUYERS], [where("region", "EQ", "West")], {}, ["C1", "C3"]),
        ([BUYERS], [where("region", "NE", "West")], {}, ["C2"]),
        ([JAZZ], [where("region", "EQ", "West")], {}, ["C1"]),
        ([SOCCER, JAZZ], [where("region", "EQ", "East")], {"segmentLogic": "OR"}, ["C2"]),
        ([BUYERS, {**SOCCER, "polarity": "exclude"}], [where("region", "EQ", "West")], {}, ["C3"]),
        ([], [where("region", "EQ", "West")], {}, ["C1", "C3"]),
        ([], [where("region", "LT", "M")], {}, ["C2"]),
        ([], [where("region", "EQ", "North")], {}, []),
    ],
)  # fmt: skip
def test_a_members_read_takes_member_filters(
    tmp_path: Path, segments: list[dict[str, object]], filters: list[dict[str, object]], extra: dict[str, object],
    expected: object,
) -> None:  # fmt: skip
    assert members(tmp_path, segments, *filters, **extra) == expected


def test_zero_segments_and_zero_filters_keep_their_refusal(tmp_path: Path) -> None:
    assert members(tmp_path, []) == ("refused", "request_shape", "unsupported_composition")


def test_a_member_without_the_field_never_satisfies_a_filter(tmp_path: Path) -> None:
    files = paths(tmp_path)
    trig = Path(json.loads(files[1].read_text())["sources"]["fm"]["dataset_path"])
    trig.write_text(trig.read_text().replace('id:C3 ex:region "West" ;', "id:C3"))
    assert outcome(execute_measure(*files, request([], where("region", "NE", "East")))) == ["C1"]


def test_a_stored_value_of_the_wrong_form_refuses(tmp_path: Path) -> None:
    files = paths(tmp_path)
    trig = Path(json.loads(files[1].read_text())["sources"]["fm"]["dataset_path"])
    trig.write_text(trig.read_text().replace('id:C3 ex:region "West" ;', 'id:C3 ex:region "7"^^xsd:integer ;'))
    for segments in ([BUYERS], []):
        result = execute_measure(*files, request(segments, where("region", "NE", "West")))
        assert outcome(result) == ("refused", "execution", "invalid_measure_value")


def test_a_fact_filter_stays_refused(tmp_path: Path) -> None:
    assert members(tmp_path, [BUYERS], where("amount", "GT", 40)) == (
        "refused",
        "query_semantics",
        "unsupported_feature",
    )
    assert members(tmp_path, [], where("amount", "GT", 40)) == ("refused", "request_shape", "unsupported_composition")


def test_more_members_than_the_bound_are_refused_row_limit(tmp_path: Path) -> None:
    complete = execute_measure(*paths(tmp_path), request([], where("region", "EQ", "West")))
    first = execute_measure(*paths(tmp_path), {**request([], where("region", "EQ", "West")), "maxMembers": 1})
    assert len(complete["members"]) > 1  # type: ignore[arg-type]
    assert (first["status"], first["code"]) == ("refused", "row_limit") and "members" not in first


TAMPERS = {
    "dropped_filter": lambda q: re.sub(r" \|\| \(\?q0 != .*? \}\)\)", ")", q),  # notEquals with its NOT EXISTS
    "dropped_not_exists": lambda q: re.sub(r" && NOT EXISTS \{[^}]*\}", "", q),  # any matching value excludes
    "flipped_operator": lambda q: q.replace("(?q0 != ", "(?q0 = "),
    "other_value": lambda q: q.replace(f'(?q0 != "West"^^{STRING}', f'(?q0 != "East"^^{STRING}'),
    "dropped_validity_cell": lambda q: re.sub(r" \(SUM\(IF\(\(isLITERAL\(\?q0\).*? AS \?badFilters\)", "", q),
    "dropped_identity_cell": lambda q: q.replace(" (SUM(IF(isIRI(?member), 0, 1)) AS ?invalid)", ""),
    "dropped_segment": lambda q: re.sub(r"\n    FILTER EXISTS \{[^}]*\}", "", q),
    "other_predicate": lambda q: q.replace("schema/region>", "schema/sku>", 1),
    "other_group": lambda q: q.replace("GROUP BY ?member", "GROUP BY ?q0"),
}


@pytest.mark.parametrize("segments", [[BUYERS], []])
@pytest.mark.parametrize("name", sorted(TAMPERS))
def test_the_guard_binds_the_filtered_members_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, segments: list[dict[str, object]]
) -> None:
    if name == "dropped_segment" and not segments:
        pytest.skip("a filter-only read has no segment to drop")
    render = measure_members.render_filtered_members
    seen: list[str] = []

    def tampered(*args: object, **kwargs: object) -> str:
        query = render(*args, **kwargs)  # type: ignore[arg-type]
        changed = TAMPERS[name](query)
        assert changed != query, name
        seen.append(changed)
        return changed

    monkeypatch.setattr(measure_members, "render_filtered_members", tampered)
    result = execute_measure(*paths(tmp_path), request(segments, where("region", "NE", "West")))
    assert seen and result["status"] == "refused" and result["stage"] == "guard", (name, result)


def test_the_guard_refuses_a_query_for_another_spec(tmp_path: Path) -> None:
    files = paths(tmp_path)
    compiled, _ = measure_members.compile_members(
        *files[:2], request([BUYERS], where("region", "NE", "West")), files[2]
    )
    with pytest.raises(AdmissionError):
        measure_members.guard_filtered_members(
            compiled.query.replace("!=", "="),
            compiled.spec,  # type: ignore[attr-defined]
            compiled.source,
            limit=11,
        )
