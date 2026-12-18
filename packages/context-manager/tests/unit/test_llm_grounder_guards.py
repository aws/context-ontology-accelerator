# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The LLM grounder confirms a proposed reading against the question's own words.

A model proposal is a claim about the question. Each check here asks the question whether the
claim is in it: a value must be named by a span of the question, an exclusion needs a negation
that scopes it, a number's comparison must be the one its quote states, a number must be a whole
number written in the question, a preset / dimension / value must be named, and a value the
question names must be used, with nothing added. A reading that fails one declines.

Pulsefit-style fixture: housemates with streaming-app affinity (a fact with a threshold preset)
and a state / group-size member space.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.llm import IntentGrounder, MetricCatalog, ProposedIntent
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricDefinition,
    MetricParameter,
    Op,
    ParamType,
    Polarity,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.value_index import build_resolver

pytestmark = pytest.mark.unit

_SPACE = MemberSpace(
    source_table="housemates",
    member_key="h.id",
    dimensions={"state": "h.state", "housemateSize": "h.housemateSize"},
    numeric=("housemateSize",),
)
_AFFINITY = FragmentMetric(
    name="appAffinity",
    joins=(Join("app_usage", "x", (JoinOn("x.housemate_id", "h.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("x.name", Op.EQ, param="value"), Filter("x.score", Op.GT, param="threshold")),
    parameters={
        "value": MetricParameter("value", ParamType.ENTITY, entity_class="streaming_app"),
        "threshold": MetricParameter(
            "threshold", ParamType.NUMBER, default="0.5", minimum=0, maximum=1, omit_when_negated=True
        ),
    },
    presets={
        "heavy": {"threshold": "0.8"},
        "a lot of": {"threshold": "0.8"},
        "at least once": {"threshold": "0"},
        "tons of": {"threshold": "0.8"},
    },
)
_VALUES = build_resolver({"streaming_app": {"Netflix", "Amazon Prime Video"}, "state": {"Georgia", "Texas"}})


def _ground(question: str, values: object = None, metric: FragmentMetric = _AFFINITY, **kw: object) -> object:
    catalog = MetricCatalog.from_definitions(
        [MetricDefinition(metric_id="m1", name="appAffinity", fragment=metric, member_space=_SPACE)]
    )
    assert catalog is not None
    intent = ProposedIntent.model_validate({"decline": None, "conditions": [], "member_filters": [], **kw})
    return IntentGrounder(catalog, values or _VALUES, question).ground(intent)


def _netflix(**extra: object) -> dict:
    return {"metric": "appAffinity", "params": {"value": "Netflix"}, **extra}


def _threshold(value: float, quote: str, comparator: str) -> dict:
    number = {"value": value, "quote": quote, "comparator": comparator}
    return {"metric": "appAffinity", "params": {"value": "Netflix", "threshold": number}}


def _declined(r: object, reason: str) -> None:
    assert isinstance(r, MatchDecline), f"answered where it should decline ({reason})"
    assert reason in r.reason, r.reason


# --- a value resolves from a span of the question --------------------------------------------


def test_a_stored_value_the_question_does_not_name_declines() -> None:
    # Netflix is in the value index, but the question never says it: the reading invents a value.
    _declined(_ground("housemates who use a streaming app", conditions=[_netflix()]), "not a known")


def test_a_stored_value_named_by_a_question_span_binds() -> None:
    call = _ground("heavy Netflix users", conditions=[{**_netflix(), "preset": "heavy"}])
    assert isinstance(call, ResolvedCall)


# --- exclusion needs a negation that scopes it -----------------------------------------------


def test_an_excluded_condition_without_a_negation_in_the_question_declines() -> None:
    cond = _netflix(polarity="exclude")
    _declined(_ground("housemates who use Netflix", conditions=[cond]), "negation")


def test_an_excluded_condition_with_a_negation_before_its_value_binds() -> None:
    call = _ground("housemates who never use Netflix", conditions=[_netflix(polarity="exclude")])
    assert isinstance(call, ResolvedCall) and call.conditions[0].polarity is Polarity.EXCLUDE


def test_an_excluded_member_filter_without_a_negation_declines() -> None:
    f = {"dimension": "state", "value": "Georgia", "polarity": "exclude"}
    _declined(_ground("housemates in Georgia", member_filters=[f]), "negation")


def test_a_negation_after_the_value_does_not_scope_it() -> None:
    # "in Georgia, not": the negation is not the one that scopes Georgia.
    f = {"dimension": "state", "value": "Georgia", "polarity": "exclude"}
    _declined(_ground("housemates in Georgia, not Texas", member_filters=[f]), "negation")


# --- a number's comparison is the one its quote states ---------------------------------------


def test_a_member_filter_comparator_must_match_the_words_of_its_quote() -> None:
    f = {"dimension": "housemateSize", "op": "lt", "value": 2, "quote": "over 2"}
    _declined(_ground("housemates over 2 people", member_filters=[f]), "compares")


def test_a_member_filter_with_the_quotes_comparator_binds() -> None:
    f = {"dimension": "housemateSize", "op": "gt", "value": 2, "quote": "over 2"}
    assert isinstance(_ground("housemates over 2 people", member_filters=[f]), ResolvedCall)


def test_a_bare_number_quote_is_an_equality() -> None:
    f = {"dimension": "housemateSize", "op": "gt", "value": 2, "quote": "2"}
    _declined(_ground("housemates of 2 people", member_filters=[f]), "compares")


# --- a number matches as a whole token ----------------------------------------------------------


def test_a_quote_inside_a_longer_number_is_not_the_number_quoted() -> None:
    # "1" is a substring of "10": the question quotes ten, not one.
    cond = _threshold(1, "more than 1", "gt")
    _declined(_ground("Netflix users with more than 10", conditions=[cond]), "not in the question")


def test_a_decimal_quote_inside_a_longer_decimal_is_not_the_number_quoted() -> None:
    # "0.1" is a substring of "0.15".
    cond = _threshold(0.1, "over 0.1", "gt")
    _declined(_ground("Netflix users with a score over 0.15", conditions=[cond]), "not in the question")


# --- a preset, a group-by dimension and a value the question names ------------------------------


def test_a_preset_the_question_does_not_say_declines() -> None:
    cond = {**_netflix(), "preset": "heavy"}
    _declined(_ground("Netflix users", conditions=[cond]), "preset")


def test_a_group_by_the_question_does_not_name_declines() -> None:
    _declined(_ground("how many housemates use Netflix", conditions=[_netflix()], group_by="state"), "not named")


def test_a_group_by_the_question_names_binds() -> None:
    call = _ground("how many housemates use Netflix by state", conditions=[_netflix()], group_by="state")
    assert isinstance(call, ResolvedCall) and call.group_by == "state"


def test_any_value_declines_when_the_question_names_a_value_of_the_metric() -> None:
    cond = {"metric": "appAffinity", "any_value": True}
    _declined(_ground("housemates who use Netflix at all", conditions=[cond]), "names")


def test_a_value_the_question_names_but_the_reading_drops_declines() -> None:
    # Georgia is named and no condition or member filter uses it.
    _declined(_ground("housemates in Georgia who use Netflix", conditions=[_netflix()]), "Georgia")


def test_a_reading_that_uses_every_named_value_binds() -> None:
    f = {"dimension": "state", "value": "Georgia"}
    call = _ground("housemates in Georgia who use Netflix", conditions=[_netflix()], member_filters=[f])
    assert isinstance(call, ResolvedCall) and len(call.conditions) == 2


def test_a_member_value_the_question_does_not_name_declines() -> None:
    # Georgia is a stored state, but the question never says it: the filter is invented.
    f = {"dimension": "state", "value": "Georgia"}
    _declined(_ground("housemates who use Netflix", conditions=[_netflix()], member_filters=[f]), "not a known")


# --- a value the question writes as its resolver reads it ------------------------------------------


def test_a_shortened_name_covering_less_than_the_share_does_not_bind() -> None:
    # "Prime Video" is 10 of the 17 letters of "Amazon Prime Video": a short form belongs on the node as a label.
    cond = _netflix()
    cond["params"] = {"value": "Amazon Prime Video"}
    _declined(_ground("housemates who use Prime Video", conditions=[cond]), "not a known")


def test_a_shortened_name_binds_when_the_share_allows_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIER1_VALUE_NAME_SHARE", "0.5")
    cond = _netflix()
    cond["params"] = {"value": "Amazon Prime Video"}
    values = build_resolver({"streaming_app": {"Netflix", "Amazon Prime Video"}})
    call = _ground("housemates who use Prime Video", values=values, conditions=[cond])
    assert isinstance(call, ResolvedCall) and call.conditions[0].params["value"] == "Amazon Prime Video"


def test_a_one_letter_typo_of_a_stored_value_does_not_bind_it() -> None:
    # Tier 1 never corrects spelling: the model proposes the corrected value, the question does not say it.
    _declined(_ground("housemates who use Netflx", conditions=[_netflix()]), "not a known")


def test_a_typo_of_a_different_value_does_not_bind() -> None:
    # "Nexflix" is close to Netflix by letters, but "Hulu users" names no stored value at all.
    _declined(_ground("housemates who use Hulu", conditions=[_netflix()]), "not a known")


def test_a_stored_abbreviation_binds_the_value_it_names() -> None:
    from coa_serve.tier1.values import MappingValueResolver

    values = MappingValueResolver({"netflix": "streaming_app", "georgia": "state"}, {"ga": "georgia"})
    f = {"dimension": "state", "value": "Georgia"}
    assert isinstance(_ground("housemates in GA", values=values, member_filters=[f]), ResolvedCall)


def test_a_plus_after_a_number_states_at_least() -> None:
    f = {"dimension": "housemateSize", "op": "gte", "value": 3, "quote": "3+"}
    assert isinstance(_ground("housemates with 3+ people", member_filters=[f]), ResolvedCall)


def test_the_longest_value_the_grounder_reads_is_an_env_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    cond = {"metric": "appAffinity", "params": {"value": "Amazon Prime Video"}}
    assert isinstance(_ground("housemates who use amazon prime video", conditions=[cond]), ResolvedCall)
    monkeypatch.setenv("TIER1_GROUNDER_MAX_VALUE_WORDS", "1")
    _declined(_ground("housemates who use amazon prime video", conditions=[cond]), "not a known")


# --- a negation scopes a value only within its clause ---------------------------------------------


def test_a_negation_does_not_reach_across_but() -> None:
    f = {"metric": "appAffinity", "polarity": "exclude", "params": {"value": "Amazon Prime Video"}}
    question = "housemates who never use Netflix but use Amazon Prime Video"
    _declined(_ground(question, conditions=[_netflix(), f]), "negation")


def test_a_negation_scopes_its_own_clause_before_but() -> None:
    ex = _netflix(polarity="exclude")
    inc = {"metric": "appAffinity", "params": {"value": "Amazon Prime Video"}}
    question = "housemates who never use Netflix but use Amazon Prime Video"
    assert isinstance(_ground(question, conditions=[ex, inc]), ResolvedCall)


def test_a_negation_does_not_reach_across_a_semicolon() -> None:
    f = {"metric": "appAffinity", "polarity": "exclude", "params": {"value": "Amazon Prime Video"}}
    _declined(_ground("housemates who never use Netflix; use Amazon Prime Video", conditions=[f]), "negation")


def test_an_exclusion_after_not_only_is_refused() -> None:
    _declined(_ground("housemates who use not only Netflix", conditions=[_netflix(polarity="exclude")]), "negation")


def test_a_verbal_negation_over_and_is_ambiguous() -> None:
    both = [
        _netflix(polarity="exclude"),
        {"metric": "appAffinity", "polarity": "exclude", "params": {"value": "Amazon Prime Video"}},
    ]
    _declined(_ground("housemates who don't use Netflix and Amazon Prime Video", conditions=both), "ambiguous")


def test_a_double_negation_is_refused() -> None:
    _declined(_ground("housemates who do not never use Netflix", conditions=[_netflix(polarity="exclude")]), "negation")


def test_neither_nor_still_excludes_both_values() -> None:
    both = [
        _netflix(polarity="exclude"),
        {"metric": "appAffinity", "polarity": "exclude", "params": {"value": "Amazon Prime Video"}},
    ]
    assert isinstance(
        _ground("housemates who use neither Netflix nor Amazon Prime Video", conditions=both), ResolvedCall
    )


# --- a preset is said as the question words it ----------------------------------------------------------------


def _preset(preset: str) -> dict:
    return {**_netflix(), "preset": preset}


def test_a_preset_whose_linking_preposition_the_question_changes_still_binds() -> None:
    # "a lot ABOUT" says what the preset "a lot OF" says: the preposition only links to the object.
    for question in ("housemates who read a lot about Netflix", "housemates who use Netflix a lot"):
        call = _ground(question, conditions=[_preset("a lot of")])
        assert isinstance(call, ResolvedCall), question
        assert call.conditions[0].params["threshold"] == "0.8"


def test_a_preset_core_inside_another_word_is_not_said() -> None:
    _declined(_ground("housemates in the parking lot who use Netflix", conditions=[_preset("a lot of")]), "preset")


def test_a_count_word_and_its_adverb_say_the_same_preset() -> None:
    # "at least ONE ad" and "at least ONCE": one count, written two ways (the lexicon's count equivalents).
    for question in ("housemates who saw Netflix at least one time", "housemates who saw Netflix at least once"):
        assert isinstance(_ground(question, conditions=[_preset("at least once")]), ResolvedCall), question


def test_a_different_count_is_not_the_same_preset() -> None:
    _declined(_ground("housemates who saw Netflix at least twice", conditions=[_preset("at least once")]), "preset")


# --- a value spelled as its stored name is spelled, or its first word as a name ----------------------------------

_PEOPLE = build_resolver(
    {
        "streaming_app": {
            "Netflix",
            "Netflox",
            "Zephyr Streaming Plus",
            "Quasar Streaming Plus",
            "Falcon Play Channel",
            "Falcon Play Sports",
        },
        "state": {"Indiana", "Georgia", "Texas", "Wyoming", "Zephyr"},
    }
)


def _app(value: str) -> dict:
    return {"metric": "appAffinity", "params": {"value": value}}


def _state(value: str) -> dict:
    return {"dimension": "state", "value": value}


@pytest.mark.parametrize(
    "question", ["housemates who use Netflx", "housemates who use Netfilx", "housemates who use Netflixx"]
)
def test_a_typo_of_a_stored_value_binds_nothing_however_near(question: str) -> None:
    _declined(_ground(question, values=_PEOPLE, conditions=[_app("Netflix")]), "not a known")
    values = build_resolver({"streaming_app": {"Netflix", "Amazon Prime Video"}})
    _declined(_ground(question, values=values, conditions=[_app("Netflix")]), "not a known")


@pytest.mark.parametrize(("word", "stored"), [("Indian", "Indiana"), ("Georgian", "Georgia")])
def test_a_word_near_a_stored_value_is_not_read_as_a_spelling_of_it(word: str, stored: str) -> None:
    f = _state(stored)
    _declined(_ground(f"{word} housemates", values=_PEOPLE, member_filters=[f]), "not a known")


def test_a_name_that_extends_a_stored_value_does_not_bind_it() -> None:
    # No stem rule either: "Wyomingites" is not "Wyoming" unless the catalog says so.
    _declined(
        _ground(
            "Wyomingites who use Netflix",
            values=_PEOPLE,
            conditions=[_app("Netflix")],
            member_filters=[_state("Wyoming")],
        ),
        "not a known",
    )


def test_a_spelling_the_catalog_lists_as_a_label_binds_the_value() -> None:
    from coa_serve.tier1.values import MappingValueResolver

    values = MappingValueResolver({"netflix": "streaming_app"}, {"netflx": "netflix", "wyomingites": "wyoming"})
    assert isinstance(_ground("housemates who use Netflx", values=values, conditions=[_app("Netflix")]), ResolvedCall)


def test_a_stem_two_stored_names_share_binds_neither() -> None:
    values = build_resolver({"state": {"Virginia", "West Virginia"}, "streaming_app": {"Netflix"}})
    _declined(
        _ground(
            "Virginians who use Netflix",
            values=values,
            conditions=[_app("Netflix")],
            member_filters=[_state("Virginia")],
        ),
        "not a known",
    )


def test_a_demonym_that_is_a_dictionary_word_does_not_bind_a_state() -> None:
    # "Texans" is a dictionary word (Texan): it could as well be a team, so it is not read as a place.
    _declined(
        _ground(
            "Texans who use Netflix", values=_PEOPLE, conditions=[_app("Netflix")], member_filters=[_state("Texas")]
        ),
        "not a known",
    )


def test_a_capitalized_word_of_exactly_one_stored_name_does_not_bind_it() -> None:
    # A single word of a longer name is no name of it: the short form is a label on the node, not read from the name.
    _declined(
        _ground("housemates who use Quasar", values=_PEOPLE, conditions=[_app("Quasar Streaming Plus")]), "not a known"
    )


def test_a_lowercase_partial_name_does_not_bind() -> None:
    _declined(
        _ground("housemates who use quasar", values=_PEOPLE, conditions=[_app("Quasar Streaming Plus")]), "not a known"
    )


def test_a_partial_name_that_opens_the_question_does_not_bind() -> None:
    # A capital letter at the start of a question says nothing about a name.
    _declined(_ground("Quasar users", values=_PEOPLE, conditions=[_app("Quasar Streaming Plus")]), "not a known")


def test_a_partial_name_two_stored_values_share_does_not_bind() -> None:
    _declined(
        _ground("housemates who use Falcon", values=_PEOPLE, conditions=[_app("Falcon Play Channel")]), "not a known"
    )


def test_a_partial_name_that_is_a_value_of_another_class_does_not_bind() -> None:
    # "Zephyr" is a stored state here: the word names that, not the app.
    _declined(
        _ground("housemates who use Zephyr", values=_PEOPLE, conditions=[_app("Zephyr Streaming Plus")]), "not a known"
    )


# --- a word inside the name of a used value, or the name of its kind, is not another value ----------------------

_INNER = build_resolver({"streaming_app": {"Netflix Plus", "Hulu"}, "state": {"Texas", "Plus", "States"}})


def test_a_value_named_only_inside_the_name_of_a_used_value_is_not_dropped() -> None:
    # "Plus" is a state, but here it is the end of "Netflix Plus": one mention, of the app.
    call = _ground(
        "housemates in Texas who use Netflix Plus",
        values=_INNER,
        conditions=[_app("Netflix Plus")],
        member_filters=[_state("Texas")],
    )
    assert isinstance(call, ResolvedCall)


def test_a_value_named_again_outside_the_used_name_is_still_dropped() -> None:
    values = build_resolver({"streaming_app": {"Netflix Premier", "Hulu"}, "state": {"Texas", "Premier"}})
    _declined(
        _ground("housemates in Premier who use Netflix Premier", values=values, conditions=[_app("Netflix Premier")]),
        "Premier",
    )


def test_the_name_of_a_used_values_kind_next_to_it_is_not_another_value() -> None:
    # "States" is a stored value, but "Texas state" says what kind of thing Texas is.
    call = _ground(
        "housemates in Texas state who use Hulu",
        values=_INNER,
        conditions=[_app("Hulu")],
        member_filters=[_state("Texas")],
    )
    assert isinstance(call, ResolvedCall)


def test_the_name_of_a_kind_away_from_the_value_is_still_a_value_the_reading_drops() -> None:
    _declined(
        _ground(
            "state housemates who use Hulu in Texas",
            values=_INNER,
            conditions=[_app("Hulu")],
            member_filters=[_state("Texas")],
        ),
        "States",
    )


def test_a_capitalized_word_in_a_mixed_case_question_does_not_name_a_longer_value() -> None:
    values = build_resolver({"streaming_app": {"Quasar Streaming Plus", "Hulu"}})
    _declined(
        _ground("housemates who use QUASAR", values=values, conditions=[_app("Quasar Streaming Plus")]), "not a known"
    )


def test_a_question_written_in_capitals_says_nothing_about_names() -> None:
    values = build_resolver({"streaming_app": {"Quasar Streaming Plus", "Hulu"}})
    _declined(
        _ground("HOUSEMATES WHO USE QUASAR", values=values, conditions=[_app("Quasar Streaming Plus")]), "not a known"
    )


def test_a_preset_word_in_another_inflection_says_the_preset() -> None:
    # "a ton of" says what "tons of" says: the same word, one of them inflected.
    assert isinstance(_ground("housemates who use a ton of Netflix", conditions=[_preset("tons of")]), ResolvedCall)


_SHARED = build_resolver({"streaming_app": {"Plus", "Hulu"}, "state": {"Texas", "Plus"}})


def test_a_name_two_classes_share_binds_when_the_question_says_the_kind_beside_it() -> None:
    # "Plus app": the word "app" says which Plus is meant, so the state Plus is no unused mention.
    call = _ground(
        "housemates in Texas who use the Plus app",
        values=_SHARED,
        conditions=[_app("Plus")],
        member_filters=[_state("Texas")],
    )
    assert isinstance(call, ResolvedCall)


def test_a_name_two_classes_share_still_declines_when_the_question_does_not_choose() -> None:
    _declined(
        _ground(
            "housemates in Texas who use Plus",
            values=_SHARED,
            conditions=[_app("Plus")],
            member_filters=[_state("Texas")],
        ),
        "Plus",
    )


# --- two values written side by side are a modifier and its noun, not two conditions ---------------------------------


def test_two_values_written_side_by_side_decline() -> None:
    # "Netflix Hulu users" could be one list with its joiner left out or one name and a modifier: not a guess here.
    values = build_resolver({"streaming_app": {"Netflix", "Hulu"}})
    _declined(
        _ground("housemates who use Netflix Hulu", values=values, conditions=[_app("Netflix"), _app("Hulu")]),
        "side by side",
    )


def test_two_values_joined_by_and_bind_both() -> None:
    values = build_resolver({"streaming_app": {"Netflix", "Hulu"}})
    call = _ground("housemates who use Netflix and Hulu", values=values, conditions=[_app("Netflix"), _app("Hulu")])
    assert isinstance(call, ResolvedCall) and len(call.conditions) == 2


def test_two_values_joined_by_a_comma_bind_both() -> None:
    values = build_resolver({"streaming_app": {"Netflix", "Hulu"}})
    call = _ground("housemates who use Netflix, Hulu", values=values, conditions=[_app("Netflix"), _app("Hulu")])
    assert isinstance(call, ResolvedCall) and len(call.conditions) == 2


def test_values_of_different_classes_side_by_side_are_a_modifier_of_the_members() -> None:
    values = build_resolver({"streaming_app": {"Netflix", "Hulu"}, "state": {"Texas"}})
    call = _ground(
        "Texas Netflix housemates", values=values, conditions=[_app("Netflix")], member_filters=[_state("Texas")]
    )
    assert isinstance(call, ResolvedCall)


# --- an exclusion needs the level it denies ----------------------------------------------------------------------

_PLAIN = replace(
    _AFFINITY,
    parameters={
        **_AFFINITY.parameters,
        "threshold": replace(_AFFINITY.parameters["threshold"], omit_when_negated=False),
    },
)


def test_an_exclusion_that_leaves_the_threshold_at_its_default_declines() -> None:
    # "never use Netflix" says at no level; the call would say "not above 0.5", and the question never said that.
    _declined(
        _ground("housemates who never use Netflix", metric=_PLAIN, conditions=[_netflix(polarity="exclude")]),
        "default",
    )


def test_an_exclusion_at_a_stated_level_binds() -> None:
    cond = {**_netflix(polarity="exclude"), "preset": "heavy"}
    call = _ground("housemates who do not use heavy Netflix", metric=_PLAIN, conditions=[cond])
    assert isinstance(call, ResolvedCall) and call.conditions[0].params["threshold"] == "0.8"


def test_an_exclusion_on_a_threshold_the_author_marked_omit_when_negated_binds() -> None:
    # The catalog's author says a bare denial drops the cutoff: that IS the question's "at no level".
    call = _ground("housemates who never use Netflix", conditions=[_netflix(polarity="exclude")])
    assert isinstance(call, ResolvedCall) and "threshold" not in call.conditions[0].params
