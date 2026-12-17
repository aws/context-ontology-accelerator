# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The spaCy matcher's logical gaps found on the Spider and cohort benchmarks (2026-10-21).

Each test pins one rule: a value several classes share, grouping words, trailing presets,
unconfirmed verbs, tagger misreadings in the value slot, and decline rules for readings
that are a guess. Value surfaces derived from stored names are pinned in the last section.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, match
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.value_index import build_resolver, value_surfaces

pytestmark = pytest.mark.unit

_ORDERS = Join("orders", "o", (JoinOn("o.customer_id", "c.id"),), Relationship.ONE_TO_MANY)
_SPACE = MemberSpace(
    source_table="customers",
    member_key="c.id",
    dimensions={"country": "c.country", "city": "c.city", "ship_country": "o.ship_country"},
    dimension_joins={"ship_country": _ORDERS},
    subject=("customers", "customer"),
)
_BOUGHT = FragmentMetric(
    name="bought_category",
    joins=(_ORDERS,),
    filters=(Filter("o.category", Op.EQ, param="category"),),
    parameters={"category": MetricParameter("category", ParamType.ENTITY, entity_class="category")},
)
_PAID = FragmentMetric(
    name="paid_with",
    joins=(_ORDERS,),
    filters=(Filter("o.payment", Op.EQ, param="payment"),),
    parameters={"payment": MetricParameter("payment", ParamType.ENTITY, entity_class="payment")},
)
_AGENT_CITY = FragmentMetric(
    name="agent_city",
    joins=(Join("agents", "a", (JoinOn("a.customer_id", "c.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("a.city", Op.EQ, param="agent_city"),),
    parameters={"agent_city": MetricParameter("agent_city", ParamType.ENTITY, entity_class="agent_city")},
)


def _registry() -> MetricRegistry:
    values = build_resolver(
        {
            "country": {"Germany", "Canada"},
            "ship_country": {"Germany", "Canada"},
            "city": {"Bellevue"},
            "agent_city": {"Bellevue"},
            "category": {"health_beauty", "toys"},
            "payment": {"credit_card", "boleto"},
        }
    )
    reg = MetricRegistry(_SPACE, values)
    reg.add(_BOUGHT, triggers=("bought", "purchased"))
    reg.add(_PAID, triggers=("paid with", "paid by"))
    reg.add(_AGENT_CITY, triggers=("booked an agent in",))
    return reg


def _filters(call: ResolvedCall) -> list[tuple[str, object]]:
    return [(f.column, f.value) for c in call.conditions for f in c.metric.filters if f.value is not None]


# --- values several classes share ---------------------------------------------------------


def test_a_value_two_dimensions_share_binds_the_members_own_dimension() -> None:
    # Germany is the customer's country and an order's ship country: bare, it is the member's.
    call = match("customers in Germany", _registry())
    assert isinstance(call, ResolvedCall)
    assert _filters(call) == [("c.country", "Germany")]


def test_a_value_a_metric_also_has_binds_the_member_only_in_attribute_position() -> None:
    # Bellevue is a customer city and an agent's city: "in Bellevue" / "Bellevue customers" is the member.
    for q in ("customers in Bellevue", "Bellevue customers"):
        call = match(q, _registry())
        assert isinstance(call, ResolvedCall), (q, call)
        assert _filters(call) == [("c.city", "Bellevue")]


def test_a_shared_value_with_a_predicate_of_another_fact_still_declines() -> None:
    # "shipped to Germany" makes it the order's country, not the customer's.
    assert isinstance(match("customers whose orders shipped to Germany", _registry()), MatchDecline)


def test_a_dimension_name_before_its_own_value_restates_it() -> None:
    # "the CITY of Bellevue": the name restates the attribute the value binds, not a group-by.
    call = match("customers in the city of Bellevue", _registry())
    assert isinstance(call, ResolvedCall)
    assert _filters(call) == [("c.city", "Bellevue")]


def test_a_bare_dimension_name_still_asks_for_by() -> None:
    assert isinstance(match("customers who bought toys city", _registry()), MatchDecline)


# --- the value slot after a trigger -----------------------------------------------------------


def test_a_value_the_tagger_calls_filler_still_binds_its_trigger() -> None:
    # spaCy tags "health_beauty" PRON; the purchase used to vanish when another condition followed.
    call = match("customers who bought health_beauty and paid with credit_card", _registry())
    assert isinstance(call, ResolvedCall)
    assert [c.metric.name for c in call.conditions] == ["bought_category", "paid_with"]


# --- grouping and unconfirmed verbs ---------------------------------------------------------


def test_in_each_groups_like_by() -> None:
    call = match("how many customers bought toys in each country", _registry())
    assert isinstance(call, ResolvedCall) and call.group_by == "country"


def test_a_trailing_each_is_not_a_group_by() -> None:
    call = match("customers in Canada by country, how many each", _registry())
    assert isinstance(call, ResolvedCall) and call.group_by == "country"


def test_each_before_an_undeclared_dimension_declines_rather_than_dropping_the_grouping() -> None:
    assert isinstance(match("how many customers bought toys in each region", _registry()), MatchDecline)


def test_an_unconfirmed_trailing_verb_declines() -> None:
    # "spend" is no metric's predicate: answering a count per country would drop it.
    r = match("How much did each country spend?", _registry())
    assert isinstance(r, MatchDecline) and "spend" in r.reason


@pytest.mark.parametrize(
    "q", ["break down customers who bought toys by country", "customers who bought toys, grouped by country"]
)
def test_presentation_verbs_around_a_group_by_are_scaffolding(q: str) -> None:
    call = match(q, _registry())
    assert isinstance(call, ResolvedCall) and call.group_by == "country", call


# --- presets and readings that are a guess (cohort-style affinity metric) ----------------------

_AFFINITY = FragmentMetric(
    name="networkAffinity",
    joins=(Join("tv", "x", (JoinOn("x.housemate_id", "h.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("x.name", Op.EQ, param="value"), Filter("x.score", Op.GT, param="threshold")),
    parameters={
        "value": MetricParameter("value", ParamType.ENTITY, entity_class="tv_network"),
        "threshold": MetricParameter(
            "threshold", ParamType.NUMBER, default="0.5", minimum=0, maximum=1, omit_when_negated=True
        ),
    },
    presets={"a lot of": {"threshold": "0.8"}, "ever": {"threshold": "0.0"}, "regularly": {"threshold": "0.5"}},
)
_GENRE = FragmentMetric(
    name="genreAffinity",
    joins=(Join("show_genre_viewing", "g", (JoinOn("g.housemate_id", "h.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("g.name", Op.EQ, param="value"),),
    parameters={"value": MetricParameter("value", ParamType.ENTITY, entity_class="show_genre")},
)
_HOUSEMATES = MemberSpace(source_table="housemates", member_key="h.id", subject=("housemates", "people"))


def _tv() -> MetricRegistry:
    reg = MetricRegistry(_HOUSEMATES, build_resolver({"tv_network": {"CNN", "ESPN"}, "show_genre": {"Comedy"}}))
    reg.add(_AFFINITY, triggers=("watch", "tune in to"), vocabulary=("How much a housemate watches a TV network.",))
    reg.add(_GENRE, triggers=("watch",), vocabulary=("How much a housemate watches a TV genre (shows).",))
    return reg


def test_a_preset_after_its_value_matches_without_its_adposition() -> None:
    # "a lot OF cnn" leads the value; after it, "watch cnn A LOT" has nothing for "of" to attach.
    call = match("housemates that watch CNN a lot", _tv())
    assert isinstance(call, ResolvedCall)
    assert call.conditions[0].params == {"value": "CNN", "threshold": "0.8"}


@pytest.mark.parametrize(
    "q",
    [
        "housemates that watch CNN a lot and ESPN",  # does "a lot" cover ESPN?
        "housemates that watch CNN a lot watch ESPN a lot",  # nothing joins the two conditions
        "housemates that didn't watch CNN and watch ESPN a lot",  # the bare "watch" may share "didn't"
        "housemates that hardly ever watch CNN",  # an adverb grading the preset
        "housemates that watch good shows",  # an adjective narrowing the fact
    ],
)
def test_readings_that_are_a_guess_decline(q: str) -> None:
    assert isinstance(match(q, _tv()), MatchDecline), q


def test_a_preset_ending_the_question_after_a_preset_verb_never_raises() -> None:
    # "LOVE cnn HEAVILY": both are presets; the support-noun check after the last one read past the end (IndexError).
    loud = FragmentMetric(
        name=_AFFINITY.name,
        joins=_AFFINITY.joins,
        filters=_AFFINITY.filters,
        parameters=_AFFINITY.parameters,
        presets={"love": {"threshold": "0.8"}, "heavily": {"threshold": "0.8"}},
    )
    reg = MetricRegistry(_HOUSEMATES, build_resolver({"tv_network": {"CNN", "ESPN"}}))
    reg.add(loud, triggers=("watch",), vocabulary=("How much a housemate watches a TV network.",))
    assert isinstance(match("Who are the housemates that love CNN heavily?", reg), ResolvedCall | MatchDecline)


def test_the_preset_before_a_trigger_still_carries() -> None:
    call = match("housemates that have ever tuned in to CNN", _tv())
    assert isinstance(call, ResolvedCall) and call.conditions[0].params["threshold"] == "0.0"


# --- value surfaces ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,absent",
    [
        ("us and them", {"us", "them"}),  # a pronoun conjunct: a title, not two categories
        ("live and let die", {"live", "let", "die"}),
        ("blood on the world's hands", {"both"}),  # initials of every word, never a stop word
    ],
)
def test_a_title_yields_no_ordinary_word_as_a_surface(name: str, absent: set[str]) -> None:
    assert not absent & set(value_surfaces(name, "track"))


def test_no_category_part_or_initials_is_derived_from_a_name() -> None:
    # A short form of a name is a label on the node (skos:altLabel), read from the graph, never derived from the name.
    assert not {"thriller", "suspense"} & set(value_surfaces("thriller & suspense", "genre"))
    assert "nbc" not in value_surfaces("national broadcasting company", "tv_network")
    assert {"thriller and suspense", "thriller & suspense"} <= set(value_surfaces("thriller & suspense", "genre"))


def _tv_with_any() -> MetricRegistry:
    reg = MetricRegistry(_HOUSEMATES, build_resolver({"tv_network": {"CNN"}, "show_genre": {"Biography"}}))
    genre = FragmentMetric(
        name="genreAffinity",
        joins=_GENRE.joins,
        filters=(Filter("g.name", Op.EQ, param="value"), Filter("g.score", Op.GT, param="threshold")),
        parameters={
            "value": MetricParameter("value", ParamType.ENTITY, entity_class="show_genre"),
            "threshold": MetricParameter("threshold", ParamType.NUMBER, default="0.5", minimum=0, maximum=1),
        },
        presets={"any": {"threshold": "0.0"}},
    )
    reg.add(genre, triggers=("watching", "watch"), vocabulary=("How much a housemate watches a TV genre (shows).",))
    return reg


def test_a_support_noun_hands_its_determiner_preset_to_the_predicate() -> None:
    # "shown ANY INTEREST IN watching X" is "watched X" at the "any" level.
    call = match("which housemates have ever shown any interest in watching biographies", _tv_with_any())
    assert isinstance(call, ResolvedCall)
    assert call.conditions[0].params == {"value": "Biography", "threshold": "0.0"}


@pytest.mark.parametrize(
    "q",
    [
        "housemates that have shown interest in watching biographies",  # no determiner: the level is a guess
        "housemates that have shown a strong interest in watching biographies",  # a modifier grades it
    ],
)
def test_a_support_noun_without_a_preset_determiner_declines(q: str) -> None:
    assert isinstance(match(q, _tv_with_any()), MatchDecline), q


# --- code review regressions (2026-10-21) ------------------------------------------------------

_MEMBERS = MemberSpace(
    source_table="members", member_key="m.id", dimensions={"city": "m.city"}, subject=("members", "member", "viewers")
)
_WATCHED = FragmentMetric(
    name="watched_show",
    joins=(Join("views", "v", (JoinOn("v.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("v.show", Op.EQ, param="show"),),
    parameters={"show": MetricParameter("show", ParamType.ENTITY, entity_class="show")},
)
_DOES = FragmentMetric(
    name="does_activity",
    joins=(Join("workouts", "w", (JoinOn("w.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("w.activity", Op.EQ, param="activity"),),
    parameters={"activity": MetricParameter("activity", ParamType.ENTITY, entity_class="activity")},
)


def _members() -> MetricRegistry:
    values = build_resolver(
        {
            "show": {"Housewives of New York City", "The Big Bang Theory"},
            "city": {"Boston"},
            "activity": {"running", "yoga"},
        }
    )
    reg = MetricRegistry(_MEMBERS, values)
    reg.add(_WATCHED, triggers=("watched", "watch"))
    reg.add(_DOES, triggers=("do", "does", "run", "runs"))
    return reg


@pytest.mark.parametrize("q", ["how many members in new york", "members in new york city", "viewers in new york"])
def test_a_piece_of_a_long_name_never_binds_outside_its_trigger(q: str) -> None:
    # "new york" is a run of a show title, not a city: it must not become "watched that show".
    assert isinstance(match(q, _members()), MatchDecline), q


def test_a_shortened_name_covering_less_than_the_share_never_binds() -> None:
    # "big bang" is 7 of the 15 letters of "The Big Bang Theory": a short form is a label on the node.
    assert isinstance(match("members who watched big bang", _members()), MatchDecline)


def test_a_shortened_name_binds_after_a_trigger_expecting_its_class(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIER1_VALUE_NAME_SHARE", "0.4")
    call = match("members who watched big bang", _members())
    assert isinstance(call, ResolvedCall)
    assert call.conditions[0].params == {"show": "The Big Bang Theory"}


@pytest.mark.parametrize("q", ["how many members in a running group", "members who do yoga on break"])
def test_group_and_break_as_nouns_are_not_scaffolding(q: str) -> None:
    # "a running group" is not "members who run"; "on break" qualifies the yoga.
    assert isinstance(match(q, _members()), MatchDecline), q


def test_group_by_verbs_still_introduce_a_group_by() -> None:
    call = match("members who do yoga, grouped by city", _members())
    assert isinstance(call, ResolvedCall) and call.group_by == "city"


_GENRE_GRADED = FragmentMetric(
    name="genre_affinity",
    joins=(Join("genre_scores", "gs", (JoinOn("gs.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("gs.genre", Op.EQ, param="genre"), Filter("gs.score", Op.GT, param="threshold")),
    parameters={
        "genre": MetricParameter("genre", ParamType.ENTITY, entity_class="genre"),
        "threshold": MetricParameter("threshold", ParamType.NUMBER, default="0.5", minimum=0, maximum=1),
    },
    presets={"skeptical of": {"threshold": "0.1"}},
)


def test_a_preset_after_a_conjunction_belongs_to_the_next_condition() -> None:
    # "interested in jazz and skeptical of rock": "skeptical of" must not grade jazz.
    # "interested in" is a plain trigger (no level), so jazz has no threshold the preset could clash with.
    reg = MetricRegistry(_MEMBERS, build_resolver({"genre": {"jazz", "rock"}}))
    reg.add(_GENRE_GRADED, triggers=("interested in",))
    call = match("members interested in jazz and skeptical of rock", reg)
    assert isinstance(call, ResolvedCall), call
    params = {c.params["genre"]: c.params.get("threshold") for c in call.conditions}
    assert params == {"jazz": None, "rock": "0.1"}, params


# --- second review (2026-10-22) ---------------------------------------------------------------


@pytest.mark.parametrize(
    "q",
    [
        "List each customer who bought toys",  # "each" before the subject quantifies the member
        "How many customers in Germany signed up",  # a trailing member verb restates membership
    ],
)
def test_scaffolding_around_the_member_still_resolves(q: str) -> None:
    assert isinstance(match(q, _registry()), ResolvedCall), q


def test_from_introduces_a_shared_value_as_the_members_attribute() -> None:
    call = match("customers from Bellevue", _registry())
    assert isinstance(call, ResolvedCall)
    assert _filters(call) == [("c.city", "Bellevue")]


def test_an_adverb_on_the_verb_does_not_grade_the_preset() -> None:
    # "ALSO regularly watch": "also" heads on the verb; "HARDLY ever" (head: the preset) still declines.
    call = match("housemates that also regularly watch CNN", _tv())
    assert isinstance(call, ResolvedCall) and call.conditions[0].params["threshold"] == "0.5"


def test_a_shortened_name_folds_its_inflection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIER1_VALUE_NAME_SHARE", "0.4")
    call = match("members who watched big bangs", _members())
    assert isinstance(call, ResolvedCall)
    assert call.conditions[0].params == {"show": "The Big Bang Theory"}


def test_every_bound_condition_goes_through_the_binding_invariants() -> None:
    # The set / merge invariants live in ``emit``; a condition appended anywhere else skips them.
    import inspect

    from coa_serve.tier1.matcher.spacy import matcher as module

    assert inspect.getsource(module).count("conditions.append(") == 1


def test_warm_up_takes_the_entity_option_serve_start_up_passes() -> None:
    """Serve's start-up thread calls ``warm_up(entities=...)``; without it the thread ended in a TypeError."""
    import inspect

    from coa_serve.tier1.matcher.spacy.matcher import warm_up

    assert "entities" in inspect.signature(warm_up).parameters
