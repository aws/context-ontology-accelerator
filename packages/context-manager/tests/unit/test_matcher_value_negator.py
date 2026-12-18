# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A stored value that is itself a negating word ("None") never shields a negation on the deterministic path: the
cascade's first matcher declines "housemates in none where none of the members use Netflix" as the model path
does, rather than reading state = None and Netflix included."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, _resolve_at
from coa_serve.tier1.metric_types import ResolvedCall
from coa_serve.tier1.value_index import build_resolver

from tests.unit.tier1_test_stubs import _defs

pytestmark = pytest.mark.unit

_VALUES = {"streaming_app": {"Netflix", "Hulu"}, "state": {"Georgia", "None"}}


def _match(question: str) -> object:
    return asyncio.run(SpacyMatcher().match(question, _defs(), build_resolver(_VALUES), "en"))


def test_a_value_that_is_a_negating_word_never_shields_a_negation() -> None:
    assert isinstance(_match("housemates in none where none of the members use Netflix"), MatchDecline)


def test_a_question_without_such_a_value_still_answers() -> None:
    assert isinstance(_match("housemates in Georgia that use Netflix"), ResolvedCall)


_COMPOUND_VALUES = {"streaming_app": {"Netflix", "Hulu"}, "state": {"Anti-Aging", "Georgia"}}


def _match_compound(question: str) -> object:
    return asyncio.run(SpacyMatcher().match(question, _defs(), build_resolver(_COMPOUND_VALUES), "en"))


def test_a_hyphen_compound_on_another_value_is_never_read_as_its_first_part() -> None:
    """ "anti-Netflix" is no "Anti-Aging": reading the part before the hyphen would drop the value after it."""
    assert isinstance(_match_compound("anti-Netflix housemates that use Hulu"), MatchDecline)


def test_a_compound_value_and_a_plain_one_still_answer() -> None:
    assert isinstance(_match_compound("Anti-Aging housemates that use Hulu"), ResolvedCall)


def _planned_defs() -> list:
    base = _defs()
    space = replace(base[0].member_space, dimensions={**base[0].member_space.dimensions, "plan": "h.plan"})
    return [replace(d, member_space=space) for d in base]


_PLAN_VALUES = {"streaming_app": {"Netflix", "Hulu"}, "plan": {"Plan 2", "Basic"}, "state": {"Georgia"}}


def test_a_number_inside_a_stored_value_is_never_compared_on_that_values_dimension() -> None:
    """ "more than 2 people on Plan 2": the 2 of "Plan 2" names the plan; plan > 2 would drop the housemate size."""
    question = "housemates with more than 2 people on Plan 2 that use Netflix"
    result = asyncio.run(SpacyMatcher().match(question, _planned_defs(), build_resolver(_PLAN_VALUES), "en"))
    compared = [
        f
        for c in getattr(result, "conditions", ())
        for f in c.metric.filters
        if f.column == "h.plan" and f.op.value != "eq"
    ]
    assert compared == [], result


@pytest.mark.parametrize(
    "question",
    [
        "housemates with exactly 2 people on Plan 2 that use Netflix",
        "housemates with more than 2 people on Plan 2 that use Netflix",
        "housemates with 2-4 people that use Netflix",
        "housemates with between 2 and 4 people that use Netflix",
        "housemates with 2 people that use Netflix",
    ],
)
def test_numeric_qualifiers_never_become_partial_stored_names(question: str) -> None:
    result = asyncio.run(SpacyMatcher().match(question, _planned_defs(), build_resolver(_PLAN_VALUES), "en"))
    assert isinstance(result, MatchDecline), result


def test_an_explicit_full_plan_name_still_binds() -> None:
    result = asyncio.run(
        SpacyMatcher().match(
            "housemates on Plan 2 that use Netflix", _planned_defs(), build_resolver(_PLAN_VALUES), "en"
        )
    )
    assert isinstance(result, ResolvedCall), result
    assert any(f.column.endswith(".plan") and f.value == "Plan 2" for c in result.conditions for f in c.metric.filters)


@pytest.mark.parametrize(
    "question",
    [
        "housemates with exactly 2 people on Plan 2 that use Netflix",
        "housemates with 2-4 people that use Netflix",
        "2-person housemates that use Netflix",
        "2-member housemates that use Netflix",
    ],
)
def test_a_numeric_housemate_qualifier_never_binds_the_number_in_a_plan_name(question: str) -> None:
    """An unsupported housemate size declines rather than becoming plan = 'Plan 2'."""
    result = asyncio.run(SpacyMatcher().match(question, _planned_defs(), build_resolver(_PLAN_VALUES), "en"))
    assert isinstance(result, MatchDecline), result


@pytest.mark.parametrize("token", ["2", "2-person", "2-member", "2-4", "2+"])
@pytest.mark.parametrize("ambiguous", [False, True])
def test_numeric_resolution_rejects_partial_names_on_every_lookup_path(token: str, ambiguous: bool) -> None:
    """Both a direct hit and a member-level ambiguity must obey the numeric identity rule."""
    values = {"plan": {"Plan 2"}}
    if ambiguous:
        values["offer"] = {"Plan 2"}
    registry = MetricRegistry(_planned_defs()[0].member_space, build_resolver(values))
    assert _resolve_at(registry, [token]) is None


@pytest.mark.parametrize(
    ("tokens", "stored"),
    [
        (["2"], "2"),
        (["2.5"], "2.5"),
        (["Plan", "2"], "Plan 2"),
        (["2", "Broke", "Girls"], "2 Broke Girls"),
        (["free-plan"], "free"),
        (["k-pop"], "k-pop"),
    ],
)
def test_numeric_resolution_preserves_literal_numbers_complete_names_and_word_compounds(
    tokens: list[str], stored: str
) -> None:
    registry = MetricRegistry(_planned_defs()[0].member_space, build_resolver({"plan": {stored}}))
    result = _resolve_at(registry, tokens)
    assert result is not None and result.value == stored, result


@pytest.mark.parametrize(("token", "stored"), [("2-4", "2"), ("2.5-4.5", "2.5")])
def test_a_compact_range_never_returns_its_lower_bound_as_an_equality(token: str, stored: str) -> None:
    """A valid literal lower bound cannot bypass the complete range's identity check."""
    registry = MetricRegistry(_planned_defs()[0].member_space, build_resolver({"plan": {stored}}))
    assert _resolve_at(registry, [token]) is None


@pytest.mark.parametrize(
    ("token", "stored"), [("20-30k", "20"), ("2-4k", "2"), ("20k-30k", "20k"), ("2,000-3,000", "2,000")]
)
def test_a_compact_range_with_amount_forms_never_returns_its_lower_bound(token: str, stored: str) -> None:
    """A scale suffix or thousands separator keeps the span a range, not a stored value."""
    registry = MetricRegistry(_planned_defs()[0].member_space, build_resolver({"plan": {stored}}))
    assert _resolve_at(registry, [token]) is None


def test_a_compact_range_with_a_scale_suffix_declines_rather_than_binding_its_lower_bound() -> None:
    values = {**_PLAN_VALUES, "plan": {"20", "30", "40"}}
    question = "housemates with 20-30k people that use Netflix"
    result = asyncio.run(SpacyMatcher().match(question, _planned_defs(), build_resolver(values), "en"))
    assert isinstance(result, MatchDecline), result


@pytest.mark.parametrize(
    ("token", "stored"),
    [("20k", "Plan 20k"), ("2,000", "Plan 2,000"), ("$20", "Plan $20"), ("2%", "Plan 2%"), ("2-", "Plan 2")],
)
def test_an_amount_in_any_written_form_never_binds_a_longer_stored_name(token: str, stored: str) -> None:
    registry = MetricRegistry(_planned_defs()[0].member_space, build_resolver({"plan": {stored}}))
    assert _resolve_at(registry, [token]) is None


@pytest.mark.parametrize(("token", "stored"), [("20k", "20k"), ("$20", "$20"), ("2,000", "2,000")])
def test_an_amount_still_binds_the_value_stored_as_written(token: str, stored: str) -> None:
    registry = MetricRegistry(_planned_defs()[0].member_space, build_resolver({"plan": {stored}}))
    result = _resolve_at(registry, [token])
    assert result is not None and result.value == stored, result


@pytest.mark.parametrize(
    ("question", "plans"),
    [
        ("housemates with 20k people that use Netflix", {"Plan 20k", "Basic"}),
        ("housemates with 2,000 people that use Netflix", {"Plan 2,000", "Basic"}),
        ("housemates with $20 people that use Netflix", {"Plan $20", "Basic"}),
        ("housemates with 2- people that use Netflix", {"Plan 2", "Basic"}),
    ],
)
def test_an_amount_beside_a_unit_never_answers_as_a_longer_plan_name(question: str, plans: set[str]) -> None:
    values = {**_PLAN_VALUES, "plan": plans}
    result = asyncio.run(SpacyMatcher().match(question, _planned_defs(), build_resolver(values), "en"))
    assert isinstance(result, MatchDecline), result


@pytest.mark.parametrize(
    ("token", "stored"), [(["4K"], "Ultra HD (4K)"), (["4k"], "Ultra HD (4K)"), (["10K"], "TV (10K)")]
)
def test_a_stored_values_bracketed_alias_is_never_read_as_an_amount(token: list[str], stored: str) -> None:
    """The bracketed part of a stored name is no surface of its own (the value index drops it): a short name is a
    label on the node in the graph. So "4K" never binds "Ultra HD (4K)" from the stored name alone, and is never read
    as the number 4000 either."""
    registry = MetricRegistry(_planned_defs()[0].member_space, build_resolver({"plan": {stored}}))
    assert _resolve_at(registry, token) is None
