# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A term two definitions of one entity say: recorded by the view, declined by every matcher, with the reason.

The matrix (``test_tier1_resolution_matrix``, category ``shared-term``) runs whole questions through the governed
route; these tests pin the pieces: what the view records, when a question is separated from the shared term, and that
the model grounder declines the same way.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1 import lexicon
from coa_serve.tier1.matcher.base import MatchDecline, shared_term_reason
from coa_serve.tier1.matcher.llm import IntentGrounder, MetricCatalog, ProposedIntent
from coa_serve.tier1.matcher.shared_terms import definition_terms, shared_term_decline
from coa_serve.tier1.matcher_catalog import MatcherView, _shared_terms
from coa_serve.tier1.metric_types import MemberSpace, TermHolder

from .tier1_matrix_fixtures import VARIANTS, views

pytestmark = pytest.mark.unit


def _member(variant: str, *, reverse: bool = False) -> MatcherView:
    return next(v for v in views(variant=variant, reverse=reverse) if v.entity == "member")


def _space(view: MatcherView) -> MemberSpace:
    space = view.definitions[0].member_space
    assert space is not None
    return space


def _phrases(view: MatcherView) -> list[str]:
    return [t for d in view.definitions for t in definition_terms(d.name, d.triggers, d.synonyms)]


def _decline(question: str, view: MatcherView) -> MatchDecline | None:
    with lexicon.using("en"):
        return shared_term_decline(question, _space(view), _phrases(view))


def test_a_catalog_without_a_shared_term_records_none() -> None:
    assert _space(_member("")).shared_terms == {}


@pytest.mark.parametrize("variant", [v for v in VARIANTS if v])
def test_the_recorded_terms_do_not_depend_on_the_registration_order(variant: str) -> None:
    forward, reverse = _space(_member(variant)).shared_terms, _space(_member(variant, reverse=True)).shared_terms
    assert forward == reverse
    for holders in forward.values():
        assert [(h.kind, h.name) for h in holders] == sorted((h.kind, h.name) for h in holders)


def test_every_definition_that_says_a_term_is_recorded_with_its_kind() -> None:
    terms = _space(_member("segment-and-metric-one-synonym")).shared_terms
    assert {(h.kind, h.name) for h in terms["mystery fans"]} == {
        ("segment", "looseFans"),
        ("metric", "mystery_fan_total"),
    }


def test_a_definition_the_catalog_lists_twice_is_one_candidate() -> None:
    assert "mystery reader count" not in _space(_member("one-metric-listed-twice")).shared_terms
    assert "mystery fans" not in _space(_member("one-segment-listed-twice")).shared_terms


def test_a_definition_the_caller_cannot_read_is_no_candidate() -> None:
    assert "mystery fans" not in _space(_member("two-segments-one-hidden")).shared_terms
    assert "mystery reader count" not in _space(_member("three-metrics-two-hidden")).shared_terms


def _holder(kind: str, name: str, value_class: str = "", *terms: str) -> TermHolder:
    return TermHolder(kind, name, terms or ("said",), value_class)


def test_a_phrase_only_value_segments_say_is_left_to_the_value_they_take() -> None:
    assert _shared_terms([_holder("segment", "a", "genre"), _holder("segment", "b", "topic")]) == {}
    assert _shared_terms([_holder("segment", "a", "genre"), _holder("segment", "b", "genre")]) == {}


@pytest.mark.parametrize(
    "holders",
    [
        [_holder("segment", "a"), _holder("segment", "b")],
        [_holder("segment", "a", "genre"), _holder("segment", "b")],
        [_holder("segment", "a", "genre"), _holder("metric", "m")],
        [_holder("metric", "m"), _holder("metric", "n")],
    ],
    ids=["two-fixed", "value-and-fixed", "value-and-metric", "two-metrics"],
)
def test_any_other_pair_of_definitions_saying_a_phrase_is_recorded(holders: list[TermHolder]) -> None:
    assert list(_shared_terms(holders)) == ["said"]


def test_a_definition_claims_its_name_triggers_and_synonyms() -> None:
    assert definition_terms("nightOwls", ["stay up"], ["night owls", "owls"]) == (
        "night owls",
        "stay up",
        "owls",
    )


@pytest.mark.parametrize(
    ("question", "says"),
    [
        ("how many mystery fans", True),
        ("How many members are MYSTERY FANS?", True),
        ("how many mystery fan", True),  # inflection
        ("mystery, fans", True),  # punctuation between its words is still the term
        ("how many fans of mystery", False),  # the words, not the phrase
        ("how many mystery lovers", False),
    ],
)
def test_the_term_is_found_as_a_whole_phrase_up_to_inflection(question: str, says: bool) -> None:
    declined = _decline(question, _member("two-segments-one-synonym"))
    assert (declined is not None) is says
    if says:
        assert declined is not None and declined.final
        assert declined.reason == (
            "'mystery fans' names 2 segments (looseFans, tightFans); the question does not say which"
        )


def test_a_phrase_one_of_them_says_in_the_same_mention_tells_them_apart() -> None:
    view = _member("shared-term-and-an-own-modifier")
    assert _decline("how many strict mystery fans", view) is None
    assert _decline("how many mystery fans", view) is not None


def test_a_phrase_one_of_them_says_elsewhere_in_the_question_tells_nothing() -> None:
    # "mystery fans and whodunit fans": nothing binds the shared term to the definition that says "whodunit fans".
    view = _member("shared-term-and-an-own-synonym")
    for question in ("how many mystery fans and whodunit fans", "how many whodunit fans or mystery fans"):
        declined = _decline(question, view)
        assert declined is not None and "'mystery fans' names 2 segments (looseFans, tightFans)" in declined.reason
    assert _decline("how many whodunit fans", view) is None


def test_a_longer_phrase_that_holds_the_term_is_that_definition() -> None:
    view = _member("shared-term-inside-a-longer-name")
    assert _decline("how many mystery fans club", view) is None
    assert _decline("how many mystery fans", view) is not None


def test_a_term_found_twice_is_named_once() -> None:
    declined = _decline("mystery fans and mystery fans", _member("two-segments-one-synonym"))
    assert declined is not None and declined.reason.count("'mystery fans' names") == 1


def test_the_reason_names_the_term_each_kind_and_every_candidate() -> None:
    assert (
        shared_term_reason("comedy count", {"metric": ["b", "a", "c"]})
        == "'comedy count' names 3 metrics (a, b, c); the question does not say which"
    )
    assert shared_term_reason("fans", {"segment": ["s"], "metric": ["m"]}) == (
        "'fans' names a metric (m) and a segment (s); the question does not say which"
    )
    many = shared_term_reason("fans", {"segment": [f"s{i:02d}" for i in range(12)]})
    assert "s00" in many and "s07" in many and "s08" not in many and "and 4 more" in many


# --- the model grounder: a reading that picks one of them -----------------------------------------------------------


def _grounded(variant: str, question: str, condition: dict[str, object]) -> object:
    view = _member(variant)
    catalog = MetricCatalog.from_definitions(view.definitions)
    assert catalog is not None
    with lexicon.using("en"):
        return IntentGrounder(catalog, view.values, question).ground(
            ProposedIntent.model_validate({"conditions": [condition], "read": "count"})
        )


@pytest.mark.parametrize(
    ("variant", "question", "picked", "candidates"),
    [
        ("three-metrics-one-synonym", "what is the mystery reader count", "core_reader_count", 3),
        ("two-segments-one-synonym", "how many members are mystery fans", "looseFans", 2),
        ("segment-and-metric-one-synonym", "how many mystery fans", "looseFans", 2),
    ],
)
def test_the_grounder_declines_a_reading_that_picks_one_of_the_definitions_saying_the_term(
    variant: str, question: str, picked: str, candidates: int
) -> None:
    grounded = _grounded(variant, question, {"metric": picked, "params": {}})
    assert isinstance(grounded, MatchDecline)
    assert "the question does not say which" in grounded.reason and picked in grounded.reason
    assert f"names {candidates} " in grounded.reason or "names a metric" in grounded.reason


def test_the_grounder_declines_a_reading_that_takes_the_term_for_a_value() -> None:
    grounded = _grounded(
        "three-metrics-one-synonym",
        "what is the mystery reader count",
        {"metric": "genreInterest", "params": {"genre": "Mystery"}},
    )
    assert isinstance(grounded, MatchDecline) and "names 3 metrics" in grounded.reason


async def test_a_shared_term_declined_by_the_deterministic_mode_is_not_retried_by_the_model() -> None:
    from coa_serve.tier1.matcher.cascade import CascadeMatcher
    from coa_serve.tier1.matcher.llm import LLMMatcher
    from coa_serve.tier1.matcher.spacy import SpacyMatcher

    class Extractor:
        calls = 0

        async def extract(self, *args: object) -> object:
            Extractor.calls += 1
            raise AssertionError("the model must not be asked")

    view = _member("two-segments-one-synonym")
    cascade = CascadeMatcher(SpacyMatcher(), LLMMatcher(Extractor()))  # type: ignore[arg-type]
    declined = await cascade.match("how many members are mystery fans", view.definitions, view.values, "en")
    assert isinstance(declined, MatchDecline) and declined.final and "looseFans" in declined.reason
    assert Extractor.calls == 0
    alone = await LLMMatcher(Extractor()).match(
        "how many members are mystery fans", view.definitions, view.values, "en"
    )  # type: ignore[arg-type]
    assert isinstance(alone, MatchDecline) and alone.reason == declined.reason and Extractor.calls == 0
