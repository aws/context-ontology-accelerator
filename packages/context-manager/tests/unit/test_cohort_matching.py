# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Matching rules found on an audience-segmentation benchmark (affinity metrics + segments).

Each test pins one general rule — how a value is written, where intensity sits, which words
restate a metric — on a small registry modelled on that schema, never a benchmark sentence.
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
    Polarity,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.value_index import _coordinated_parts, build_resolver, value_surfaces

pytestmark = pytest.mark.unit

_PRESETS = {"a lot of": "0.8", "heavy": "0.8", "constantly": "0.8", "any": "0.0"}


def _affinity(name: str, cls: str) -> FragmentMetric:
    return FragmentMetric(
        name=name,
        joins=(Join(f"{name}_scores", "x", (JoinOn("x.household_id", "h.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("x.name", Op.EQ, param="value"), Filter("x.score", Op.GT, param="threshold")),
        parameters={
            "value": MetricParameter("value", ParamType.ENTITY, entity_class=cls),
            "threshold": MetricParameter(
                "threshold", ParamType.NUMBER, default="0.5", minimum=0, maximum=1, omit_when_negated=True
            ),
        },
        presets={p: {"threshold": t} for p, t in _PRESETS.items()},
    )


_VALUES = {
    "streaming_app": {"Netflix", "Amazon Prime Video"},
    "tv_network": {"CBS Network", "Public Broadcasting Service (PBS)", "History"},
    "show_genre": {"Thriller & Suspense", "Thriller", "Family", "History", "Science & Technology"},
    "online_topic_content": {"Science", "Shopping"},
    "advertised_brand": {"Jeep"},
}


def _registry() -> MetricRegistry:
    space = MemberSpace(source_table="households", member_key="h.id", subject=("households", "tv households"))
    reg = MetricRegistry(space, build_resolver(_VALUES))
    reg.add(_affinity("app", "streaming_app"), triggers=("use",), vocabulary=("Streaming app users.",))
    reg.add(_affinity("network", "tv_network"), triggers=("watch",), vocabulary=("TV network viewers.",))
    reg.add(_affinity("genre", "show_genre"), triggers=("watch", "into"), vocabulary=("TV genre (shows, programs).",))
    reg.add(_affinity("topic", "online_topic_content"), triggers=("browse",), vocabulary=("Online topic content.",))
    reg.add(_affinity("brand", "advertised_brand"), triggers=("seen", "exposed to"), vocabulary=("Brand ads.",))
    reg.add(FragmentMetric("with_kids", filters=(Filter("h.childCount", Op.GTE, value=1),)), triggers=("families",))
    rich = FragmentMetric("high_income", filters=(Filter("h.nIncome200kPlus", Op.GTE, value=1),))
    reg.add(rich, triggers=("earning $200k or more",))
    return reg


def _got(question: str) -> list[tuple[str, dict, Polarity]]:
    r = match(question, _registry())
    assert isinstance(r, ResolvedCall), r
    return [(c.metric.name, c.params, c.polarity) for c in r.conditions]


def _declines(question: str) -> str:
    r = match(question, _registry())
    assert isinstance(r, MatchDecline), r
    return r.reason


# --- how a stored value is written in a question --------------------------------------------


@pytest.mark.parametrize(
    "literal,cls,surface",
    [
        ("public broadcasting service (pbs)", "tv_network", "pbs"),  # parenthetical alternate name
        ("cbs network", "tv_network", "cbs"),  # trailing word restating the class
        ("paramount+", "streaming_app", "paramount plus"),  # symbol spelled out
        ("mystery", "show_genre", "mystery"),
    ],
)
def test_value_surfaces_derive_the_written_forms(literal: str, cls: str, surface: str) -> None:
    assert surface in value_surfaces(literal, cls)


@pytest.mark.parametrize(
    "name,parts",
    [
        ("thriller & suspense", ("thriller", "suspense")),
        ("action, adventure and fantasy", ("action", "adventure", "fantasy")),
        ("personal celebrations & life events", ("personal celebrations", "life events")),
        ("home & garden television", ()),  # coordination inside a modifier: one proper name
        ("netflix", ()),
    ],
)
def test_coordinated_categories_come_from_the_parse_of_the_name(name: str, parts: tuple[str, ...]) -> None:
    assert _coordinated_parts(name, "en") == parts


def test_a_coordinated_category_resolves_from_either_part() -> None:
    assert build_resolver(_VALUES).resolve(["suspense"]).value == "Thriller & Suspense"


def test_own_name_outranks_a_derived_form_of_another_value() -> None:
    # "family network" derives "family" (its class word dropped); the genre named Family keeps it.
    resolver = build_resolver({"tv_network": {"Family Network"}, "show_genre": {"Family"}})
    assert resolver.resolve(["family"]).value == "Family"
    assert resolver.resolve(["family", "network"]).value == "Family Network"


def test_cross_class_name_is_settled_by_the_trigger() -> None:
    assert _got("households that are into history") == [("genre", {"value": "History"}, Polarity.INCLUDE)]
    # Both "watch" metrics accept a History value: nothing settles it, so it declines.
    _declines("households that watch history")
    resolver = build_resolver(_VALUES)
    assert resolver.resolve(["history"]) is None  # ambiguous on its own
    assert resolver.resolve_as(["history"], "tv_network").value == "History"


_INC = Polarity.INCLUDE


@pytest.mark.parametrize(
    "question,expected",
    [
        # "family" also starts the segment phrase "families"; after "watch" it is the genre value.
        ("households that watch family shows", [("genre", {"value": "Family"}, _INC)]),
        # the segment phrase still binds outside a value slot
        ("families that watch Thriller", [("with_kids", {}, _INC), ("genre", {"value": "Thriller"}, _INC)]),
        # re-route by class applies when no head noun contradicts it
        ("households that watch science content", [("topic", {"value": "Science"}, _INC)]),
        # "online" is skipped: the metric's own description says it, whatever POS the tagger gives it
        (
            "households that watch Thriller, browse online shopping content, and use Netflix",
            [
                ("genre", {"value": "Thriller"}, _INC),
                ("topic", {"value": "Shopping"}, _INC),
                ("app", {"value": "Netflix"}, _INC),
            ],
        ),
        # a trailing vocabulary noun restates the condition
        ("households that have seen Jeep ads", [("brand", {"value": "Jeep"}, _INC)]),
        # a preset after the value, or between trigger and value, sets the threshold
        ("households that use Netflix constantly", [("app", {"value": "Netflix", "threshold": "0.8"}, _INC)]),
        ("households that use a lot of Netflix", [("app", {"value": "Netflix", "threshold": "0.8"}, _INC)]),
        # a trigger with a symbol matches the stripped sentence word
        ("households earning $200k or more", [("high_income", {}, _INC)]),
    ],
)
def test_resolves_to(question: str, expected: list) -> None:
    assert _got(question) == expected


@pytest.mark.parametrize(
    "question,reason_part",
    [
        # "science" is a topic; "science SHOWS" names a genre, so re-routing it to the topic is a near-miss.
        # an unlisted verb before the trigger declines first ("shows", the near-miss).
        ("households that enjoy watching science shows but never watch family shows", "enjoy"),
        ("households that are heavily exposed to Jeep", "default"),  # unknown adverb before the trigger
        # "don't use Netflix MUCH" narrows the denial; excluding every Netflix user would be wrong.
        ("households that don't use Netflix much", ""),
        ("households that really use Netflix", "default"),  # emphasis outside a denial is not special
    ],
)
def test_declines(question: str, reason_part: str) -> None:
    assert reason_part in _declines(question)


@pytest.mark.parametrize("question", ["households that don't really use Netflix", "households not into Family at all"])
def test_denial_emphasis_leaves_the_exclusion_total(question: str) -> None:
    (name, params, polarity), *_ = _got(question)
    assert polarity is Polarity.EXCLUDE
    assert "threshold" not in params  # no cutoff: denied at every level
