# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One level of grouping in the call (``segmentGroups``), its rules and the empty-list rule.

A layer serves groups only once its compiler does (``serves_groups``, off by default).
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from coa_common import request_conformance as rc
from coa_common.request_validation import shape_refusal, validate_request

pytestmark = pytest.mark.unit

A = {"segment": "credit_at_least", "params": {"floor": 5}}
B = {"segment": "credit_at_least", "params": {"floor": 7}}
NOT_C = {"segment": "credit_at_least", "params": {"floor": 9}, "polarity": "exclude"}
CALL: dict[str, Any] = {"entity": "customer", "metrics": ["revenue"]}
Q2 = {**CALL, "segments": [NOT_C], "segmentGroups": [{"logic": "OR", "segments": [A, B]}]}  # (A or B) and not C


def _refusal(call: object, *, serves: bool = True, exclusion: bool = True) -> tuple[str, str] | None:
    refused = validate_request(call, rc.CATALOG, allow_exclusion=exclusion, serves_groups=serves)
    return None if refused is None else (refused.code, refused.detail)


@pytest.mark.parametrize("groups", [[], [{"logic": "OR", "segments": [A, B]}], "x"], ids=["empty", "one", "not-a-list"])
def test_a_layer_that_does_not_serve_groups_refuses_the_member_whenever_it_is_present(groups: object) -> None:
    call = {**CALL, "segments": [A], "segmentGroups": groups}
    assert _refusal(call, serves=False) == ("unsupported_feature", "not served: ['segmentGroups']")
    shape = shape_refusal(call, max_segments=8)
    assert shape is not None and (shape.code, shape.detail) == ("unsupported_feature", "not served: ['segmentGroups']")


def test_groups_are_off_by_default_unless_the_catalog_serves_them() -> None:
    assert validate_request(Q2, rc.CATALOG) is not None
    assert validate_request(Q2, type("Served", (), {**vars(rc.CATALOG), "serves_segment_groups": True})()) is None


def test_the_contract_s_examples_are_served() -> None:
    assert _refusal(Q2) is None  # (A or B) and not C
    either = {
        **CALL,
        "segmentLogic": "OR",
        "segments": [B],
        "segmentGroups": [{"logic": "AND", "segments": [A, NOT_C]}],
    }
    assert _refusal(either) is None  # (A and not C) or B
    two = {**CALL, "segmentGroups": [{"logic": "OR", "segments": [A, B]}, {"logic": "OR", "segments": [A, B]}]}
    assert _refusal(two) is None  # (A or B) and (A or B): two groups are two top-level items
    count = {
        "entity": "customer",
        "read": "count",
        "segments": [NOT_C],
        "segmentGroups": [{"logic": "OR", "segments": [A, B]}],
    }
    assert _refusal(count) is None


def test_an_empty_list_is_the_flat_request() -> None:
    assert _refusal({**CALL, "segments": [A], "segmentGroups": []}) == (
        "unsupported_composition",
        "an empty segmentGroups is a flat request",
    )


NESTING = ("unsupported_composition", "nesting deeper than one level")


@pytest.mark.parametrize(
    "group",
    [
        {"logic": "OR", "segments": [A, B], "segmentGroups": []},
        {"logic": "OR", "segments": [A, {**B, "segments": [A]}]},
        {"logic": "OR", "segments": [A, {**B, "logic": "AND"}]},
        {"logic": "OR", "segments": [A, {"logic": "AND", "segments": [A, B]}]},
    ],
    ids=["group-in-group", "segments-in-a-segment", "logic-in-a-segment", "a-group-as-a-segment"],
)
def test_nesting_deeper_than_one_level_is_refused_by_name(group: dict[str, Any]) -> None:
    assert _refusal({**CALL, "segments": [A], "segmentGroups": [group]}) == NESTING


def test_a_top_level_segment_keeps_today_s_refusal() -> None:
    """A flat call is unchanged: an unknown member of a top-level segment stays undeclared_field, even beside groups."""
    flat = {**CALL, "segments": [{**A, "logic": "AND"}]}
    assert _refusal(flat) == _refusal(flat, serves=False) == ("undeclared_field", "segments does not take ['logic']")


@pytest.mark.parametrize(
    ("group", "detail"),
    [
        ({"logic": "OR", "segments": [A, B], "x": 1}, "segmentGroups does not take ['x']"),
        ({"logic": "OR", "segments": [A, {**B, "x": 1}]}, "segmentGroups[].segments does not take ['x']"),
    ],
    ids=["group-member", "group-segment-member"],
)
def test_an_unknown_key_in_a_group_is_undeclared(group: dict[str, Any], detail: str) -> None:
    assert _refusal({**CALL, "segments": [A], "segmentGroups": [group]}) == ("undeclared_field", detail)


@pytest.mark.parametrize(
    ("groups", "code"),
    [
        ("x", "invalid_shape"),
        (["x"], "invalid_shape"),
        ([{"segments": [A, B]}], "invalid_shape"),
        ([{"logic": "OR"}], "invalid_shape"),
        ([{"logic": "OR", "segments": A}], "invalid_shape"),
        ([{"logic": "or", "segments": [A, B]}], "not_in_enum"),
        ([{"logic": 5, "segments": [A, B]}], "invalid_type"),
        ([{"logic": "OR", "segments": [A, {**B, "polarity": "maybe"}]}], "not_in_enum"),
        ([{"logic": "OR", "segments": [A, {"segment": 5}]}], "invalid_shape"),
    ],
    ids=[
        "not-a-list",
        "entry-not-an-object",
        "no-logic",
        "no-segments",
        "segments-not-a-list",
        "logic-lowercase",
        "logic-number",
        "polarity-maybe",
        "segment-not-a-name",
    ],
)
def test_the_group_s_types(groups: object, code: str) -> None:
    refused = _refusal({**CALL, "segments": [A], "segmentGroups": groups})
    assert refused is not None and refused[0] == code, refused


def test_a_group_needs_at_least_two_segments() -> None:
    call = {**CALL, "segments": [A], "segmentGroups": [{"logic": "OR", "segments": [B]}]}
    assert _refusal(call) == ("unsupported_composition", "a group needs at least two segments")


def test_a_group_with_the_call_s_own_logic_is_the_flat_request() -> None:
    same = ("unsupported_composition", "a group with the call's own logic is a flat request")
    assert _refusal({**CALL, "segments": [A], "segmentGroups": [{"logic": "AND", "segments": [A, B]}]}) == same
    call = {**CALL, "segmentLogic": "OR", "segments": [A], "segmentGroups": [{"logic": "OR", "segments": [A, B]}]}
    assert _refusal(call) == same


def test_a_lone_group_is_the_flat_request() -> None:
    call = {**CALL, "segmentGroups": [{"logic": "OR", "segments": [A, B]}]}
    assert _refusal(call) == ("unsupported_composition", "a single group is a flat request")


def test_the_cap_counts_every_segment_across_groups() -> None:
    call = {**CALL, "segments": [A] * 7, "segmentGroups": [{"logic": "OR", "segments": [A, B]}]}
    assert _refusal(call) == ("unsupported_composition", "9 conditions; at most 8")
    assert _refusal({**call, "segments": [A] * 6}) is None


NEEDS_AND = ("unsupported_feature", "an excluded segment needs an AND group")
NEEDS_POSITIVE = ("unsupported_feature", "exclusion needs at least one positive segment")


def test_exclusion_follows_today_s_rule_at_each_level() -> None:
    group = {"logic": "OR", "segments": [A, B]}
    assert (
        _refusal({**CALL, "segmentLogic": "OR", "segments": [NOT_C], "segmentGroups": [{**group, "logic": "AND"}]})
        == NEEDS_AND
    )
    assert _refusal({**CALL, "segments": [A], "segmentGroups": [{"logic": "OR", "segments": [A, NOT_C]}]}) == NEEDS_AND
    all_out = {
        **CALL,
        "segmentLogic": "OR",
        "segments": [A],
        "segmentGroups": [{"logic": "AND", "segments": [NOT_C, NOT_C]}],
    }
    assert _refusal(all_out) == NEEDS_POSITIVE
    assert _refusal({**CALL, "segments": [NOT_C, NOT_C], "segmentGroups": [group]}) is None  # the group is positive


def test_an_exclusion_in_a_group_is_reserved_while_exclusion_is_off() -> None:
    """The catalog's own allow_exclusion wins over the argument, as for a flat call."""
    call = {**CALL, "segmentLogic": "OR", "segments": [B], "segmentGroups": [{"logic": "AND", "segments": [A, NOT_C]}]}
    off = dataclasses.replace(rc.CATALOG, allow_exclusion=False)
    refused = validate_request(call, off, serves_groups=True)
    assert refused is not None and (refused.code, refused.detail) == ("unsupported_feature", "not served: ['polarity']")
    shape = shape_refusal(call, max_segments=8, allow_exclusion=False, serves_groups=True)
    assert shape is not None and (shape.code, shape.detail) == ("unsupported_feature", "not served: ['polarity']")


@pytest.mark.parametrize(
    ("segment", "code"),
    [
        ({"segment": "zz"}, "unknown_metric"),
        ({"segment": "revenue"}, "wrong_kind"),
        ({"segment": "credit_at_least"}, "unbound_parameter"),
        ({"segment": "credit_at_least", "params": {"floor": "high"}}, "invalid_type"),
    ],
)
def test_the_segment_steps_run_over_the_group_s_segments(segment: dict[str, Any], code: str) -> None:
    refused = _refusal({**CALL, "segments": [A], "segmentGroups": [{"logic": "OR", "segments": [A, segment]}]})
    assert refused is not None and refused[0] == code, refused


@pytest.mark.parametrize(
    ("group", "refusal"),
    [
        ({"logic": "or", "segments": [A, B]}, ("not_in_enum", "segmentGroups[].logic is not_in_enum")),
        ({"logic": None, "segments": [A, B]}, ("invalid_type", "segmentGroups[].logic is invalid_type")),
        (
            {"logic": "OR", "segments": [A, {**B, "polarity": "maybe"}]},
            ("not_in_enum", "segmentGroups[].segments[].polarity is not_in_enum"),
        ),
    ],
    ids=["lowercase-logic", "null-logic", "group-segment-polarity"],
)
def test_names_the_group_member_it_refuses(group: dict[str, Any], refusal: tuple[str, str]) -> None:
    """The member is the group's own; a null logic is a type refusal, not the flat request a default AND would give."""
    assert _refusal({**CALL, "segments": [A], "segmentGroups": [group]}) == refusal


@pytest.mark.parametrize("serves", [False, True], ids=["layer-off", "layer-serves"])
def test_the_matrix_states_each_group_case_per_layer_flag(serves: bool) -> None:
    """A group case's outcome is the layer's: refused where it does not serve groups, else the rule's."""
    cases = [case for case in rc.all_cases(serves_groups=serves) if "segmentGroups" in case[1]]
    assert {case_id for case_id, _, _ in cases} == {"groups-or", "groups-empty", "groups-nested"}
    for case_id, call, code in cases:
        refused = validate_request(call, rc.CATALOG, serves_groups=serves)
        assert (refused.code if refused else "ok") == code, case_id
    assert serves or {code for _, _, code in cases} == {"unsupported_feature"}
    assert rc.all_cases() == rc.all_cases(serves_groups=False)
