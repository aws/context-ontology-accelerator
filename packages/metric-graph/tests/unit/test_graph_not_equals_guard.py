# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tampered values, list or object operators, and the member-class limit.

The guard checks the FILTER inside notEquals' NOT EXISTS exactly (its values, operator and variable),
on count, members and sum reads, with and without a segment; RDFLib's translated algebra drops that FILTER, so a
tampered inner value, operator or variable must still refuse. A list or object operator is a shape refusal, never
a crash. And every read is limited to the member class (count, members, sum and grouped): a Supplier's order
is not in the customers' sum. A grouped read with notEquals is answered (its totals carry the same NOT EXISTS, renamed),
and excludes a member with any matching value. Fixture (tier1_support): customers C1 West, C2 East, C3 West; C11 a
customer with regions West and East; S1 a Supplier (region West) who placed O15 10.00.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import SCHEMA
from tier1_support import CUSTOMER, typed_paths

from coa_metric_graph import measure_members
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure, execute_measure
from coa_metric_graph.models import AdmissionError

C11 = f'id:C11 a <{CUSTOMER}> ; ex:region "West" , "East" ; ex:placed id:O11 . id:O11 ex:amount "7.00"^^xsd:decimal .'
S1 = f'id:S1 a <{SCHEMA}Supplier> ; ex:region "West" ; ex:placed id:O15 . id:O15 ex:amount "10.00"^^xsd:decimal .'
STRING = "<http://www.w3.org/2001/XMLSchema#string>"
NOT_WEST = {"dimension": "region", "operator": "notEquals", "values": ["West"]}
INNER = {  # the inner tampers: only the FILTER inside the NOT EXISTS changes
    "inner_value": lambda q: q.replace(f'?q0n = "West"^^{STRING}', f'?q0n = "Mars"^^{STRING}'),
    "inner_operator": lambda q: q.replace(f'?q0n = "West"^^{STRING}', f'?q0n != "West"^^{STRING}'),
    "inner_false": lambda q: q.replace(f'FILTER (?q0n = "West"^^{STRING})', "FILTER (false)"),
    "inner_variable": lambda q: q.replace(f'FILTER (?q0n = "West"^^{STRING})', f'FILTER (?q0 = "West"^^{STRING})'),
}
SEGMENTS = {"segment": [{"segment": "buyers"}], "filter_only": []}


@pytest.mark.parametrize("segments", sorted(SEGMENTS))
@pytest.mark.parametrize("read", ["count", "sum"])
@pytest.mark.parametrize("name", sorted(INNER))
def test_the_guard_checks_the_not_exists_filter(tmp_path: Path, name: str, read: str, segments: str) -> None:
    if read == "sum" and segments == "filter_only":
        pytest.skip("a sum takes its members from the facts")
    metric = "member_count" if read == "count" else "sum_amount"
    request = {"segments": SEGMENTS[segments], "metrics": [metric], "filters": [NOT_WEST]}
    compiled = compile_measure(*typed_paths(tmp_path, extra=C11), request)
    tampered = INNER[name](compiled.query)  # type: ignore[union-attr]
    assert tampered != compiled.query, name  # type: ignore[union-attr]
    with pytest.raises(AdmissionError):
        guard_measure_query(tampered, compiled.spec, compiled.source)  # type: ignore[union-attr]


@pytest.mark.parametrize("segments", sorted(SEGMENTS))
@pytest.mark.parametrize("name", sorted(INNER))
def test_the_members_guard_checks_the_not_exists_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, segments: str
) -> None:
    render = measure_members.render_filtered_members
    seen: list[str] = []

    def tampered(*args: object, **kwargs: object) -> str:
        query = render(*args, **kwargs)  # type: ignore[arg-type]
        changed = INNER[name](query)
        assert changed != query, name
        seen.append(changed)
        return changed

    monkeypatch.setattr(measure_members, "render_filtered_members", tampered)
    request = {"segments": SEGMENTS[segments], "read": "members", "maxMembers": 10, "filters": [NOT_WEST]}
    result = execute_measure(*typed_paths(tmp_path, extra=C11), request)
    assert seen and (result["status"], result.get("stage")) == ("refused", "guard"), (name, result)


@pytest.mark.parametrize("operator", [["equals"], {"op": "equals"}])
@pytest.mark.parametrize("dimension", ["region", "nosuch"])
@pytest.mark.parametrize("read", [{"metrics": ["sum_amount"]}, {"metrics": ["member_count"]},
                                  {"read": "members", "maxMembers": 10}])  # fmt: skip
def test_a_list_or_object_operator_is_a_shape_refusal(
    tmp_path: Path, operator: object, dimension: str, read: dict[str, object]
) -> None:
    bad = {"dimension": dimension, "operator": operator, "values": ["West"]}
    result = execute_measure(*typed_paths(tmp_path), {"segments": [{"segment": "buyers"}], **read, "filters": [bad]})
    assert (result["status"], result.get("stage"), result.get("code")) == ("refused", "request_shape", "invalid_shape")


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        ({"metrics": ["sum_amount"]}, "200.00"),  # C1 150 + C2 30 + C3 20; never S1's 10.00
        ({"metrics": ["sum_amount"], "filters": [{"dimension": "region", "operator": "equals", "values": ["West"]}]},
         "170.00"),
        ({"metrics": ["member_count"]}, 3),
        ({"read": "members", "maxMembers": 10}, ["C1", "C2", "C3"]),
    ],
)  # fmt: skip
def test_every_read_is_limited_to_the_member_class(
    tmp_path: Path, request_: dict[str, object], expected: object
) -> None:
    result = execute_measure(*typed_paths(tmp_path, extra=S1), {"segments": [{"segment": "buyers"}], **request_})
    got = [m["value"].rsplit("/", 1)[1] for m in result["members"]] if "members" in result else result.get("value")
    assert got == expected, result


def test_a_grouped_sum_is_limited_too(tmp_path: Path) -> None:
    request = {"segments": [{"segment": "buyers"}], "metrics": ["sum_amount"], "groupBy": [{"field": "region"}]}
    result = execute_measure(*typed_paths(tmp_path, extra=S1), request)
    assert result["groups"] == [{"key": "East", "value": "30.00"}, {"key": "West", "value": "170.00"}], result


def test_a_grouped_sum_with_not_equals_is_answered(tmp_path: Path) -> None:
    request = {"segments": [{"segment": "buyers"}], "metrics": ["sum_amount"], "groupBy": [{"field": "region"}],
               "filters": [NOT_WEST]}  # fmt: skip
    result = execute_measure(*typed_paths(tmp_path, extra=C11), request)
    assert (result["status"], result.get("groups")) == ("ok", [{"key": "East", "value": "30.00"}]), result


HAS_REGION = f"<{SCHEMA}region>"
A_NEGATION = f'?member {HAS_REGION} ?a_q0n . FILTER (?a_q0n = "West"^^{STRING})'
TOTALS = {  # tampers on the grouped read's totals only (?allFacts as t_, ?anyFacts as a_)
    "t_inner_value": lambda q: q.replace(f'?t_q0n = "West"^^{STRING}', f'?t_q0n = "Mars"^^{STRING}'),
    "a_inner_operator": lambda q: q.replace(f'?a_q0n = "West"^^{STRING}', f'?a_q0n != "West"^^{STRING}'),
    "t_outer_value": lambda q: q.replace(f'?t_q0 != "West"^^{STRING}', f'?t_q0 != "Mars"^^{STRING}'),
    "a_negation_dropped": lambda q: q.replace(f" && NOT EXISTS {{ {A_NEGATION} }}", ""),
    "t_negation_on_the_fact": lambda q: q.replace(f"NOT EXISTS {{ ?member {HAS_REGION} ?t_q0n",
                                                  f"NOT EXISTS {{ ?t_f {HAS_REGION} ?t_q0n"),
}  # fmt: skip


@pytest.mark.parametrize("name", sorted(TOTALS))
def test_the_grouped_totals_negation_is_checked(tmp_path: Path, name: str) -> None:
    request = {"segments": [{"segment": "buyers"}], "metrics": ["sum_amount"], "groupBy": [{"field": "region"}],
               "filters": [NOT_WEST]}  # fmt: skip
    compiled = compile_measure(*typed_paths(tmp_path, extra=C11), request)
    tampered = TOTALS[name](compiled.query)  # type: ignore[union-attr]
    assert tampered != compiled.query, name  # type: ignore[union-attr]
    with pytest.raises(AdmissionError):
        guard_measure_query(tampered, compiled.spec, compiled.source)  # type: ignore[union-attr]
