# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Matching rules found on a segmentation benchmark (affinity metrics + segments).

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
from coa_serve.tier1.value_index import build_resolver, value_surfaces

pytestmark = pytest.mark.unit

_PRESETS = {"a lot of": "0.8", "heavy": "0.8", "constantly": "0.8", "any": "0.0"}


def _affinity(name: str, cls: str) -> FragmentMetric:
    return FragmentMetric(
        name=name,
        joins=(Join(f"{name}_scores", "x", (JoinOn("x.housemate_id", "h.id"),), Relationship.ONE_TO_MANY),),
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
    space = MemberSpace(source_table="housemates", member_key="h.id", subject=("housemates", "tv housemates"))
    reg = MetricRegistry(space, build_resolver(_VALUES))
    reg.add(_affinity("app", "streaming_app"), triggers=("use",), vocabulary=("Streaming app users.",))
    reg.add(_affinity("network", "tv_network"), triggers=("watch",), vocabulary=("TV network viewers.",))
    reg.add(_affinity("genre", "show_genre"), triggers=("watch", "into"), vocabulary=("TV genre (shows, programs).",))
    reg.add(_affinity("topic", "online_topic_content"), triggers=("browse",), vocabulary=("Online topic content.",))
    reg.add(_affinity("brand", "advertised_brand"), triggers=("seen", "exposed to"), vocabulary=("Brand ads.",))
    reg.add(FragmentMetric("with_kids", filters=(Filter("h.nChildren", Op.GTE, value=1),)), triggers=("families",))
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
        ("public broadcasting service (pbs)", "tv_network", "public broadcasting service"),  # without the parenthetical
        (
            "northern international broadcasting network",
            "tv_network",
            "northern international broadcasting",
        ),  # the class word dropped
        ("paramount+", "streaming_app", "paramount plus"),  # symbol spelled out
        ("mystery", "show_genre", "mystery"),
    ],
)
def test_value_surfaces_derive_the_written_forms(literal: str, cls: str, surface: str) -> None:
    assert surface in value_surfaces(literal, cls)


def test_a_part_of_a_coordinated_name_is_not_a_name_of_it() -> None:
    assert build_resolver(_VALUES).resolve(["suspense"]) is None
    assert build_resolver(_VALUES).resolve(["thriller", "and", "suspense"]).value == "Thriller & Suspense"


def test_own_name_outranks_a_derived_form_of_another_value() -> None:
    # "northern international broadcasting network" derives "northern international broadcasting" (its class word
    # dropped); the genre named so keeps it.
    resolver = build_resolver(
        {
            "tv_network": {"Northern International Broadcasting Network"},
            "show_genre": {"Northern International Broadcasting"},
        }
    )
    assert (
        resolver.resolve(["northern", "international", "broadcasting"]).value == "Northern International Broadcasting"
    )
    network = resolver.resolve(["northern", "international", "broadcasting", "network"])
    assert network.value == "Northern International Broadcasting Network"


def test_cross_class_name_is_settled_by_the_trigger() -> None:
    assert _got("housemates that are into history") == [("genre", {"value": "History"}, Polarity.INCLUDE)]
    # Both "watch" metrics accept a History value: nothing settles it, so it declines.
    _declines("housemates that watch history")
    resolver = build_resolver(_VALUES)
    assert resolver.resolve(["history"]) is None  # ambiguous on its own
    assert resolver.resolve_as(["history"], "tv_network").value == "History"


# --- the value slot after a trigger ---------------------------------------------------------


def test_value_of_the_expected_class_beats_another_metrics_phrase() -> None:
    # "family" also starts the segment phrase "families"; after "watch" it is the genre value.
    assert _got("housemates that watch family shows") == [("genre", {"value": "Family"}, Polarity.INCLUDE)]


def test_segment_phrase_still_binds_outside_a_value_slot() -> None:
    got = _got("families that watch Thriller")
    assert [(n, p) for n, p, _ in got] == [("with_kids", {}), ("genre", {"value": "Thriller"})]


def test_value_head_noun_blocks_a_re_route_to_another_metric() -> None:
    # "science" is a topic; "science SHOWS" names a genre, so re-routing it to the topic is a near-miss.
    assert "shows" in _declines("housemates that enjoy watching science shows but never watch family shows")


def test_re_route_by_class_still_applies_without_a_contradicting_head() -> None:
    assert _got("housemates that watch science content") == [("topic", {"value": "Science"}, Polarity.INCLUDE)]


def test_a_declared_trigger_before_a_value_of_another_class_is_not_re_routed_by_class() -> None:
    # "use" is the streaming-app trigger; "Science" is a topic, which does not declare "use": another relation, so the
    # question declines (saying whose trigger it is) unless it names the topic class itself ("science content").
    reason = _declines("housemates that use Science")
    assert "app" in reason and "streaming_app" in reason and "online_topic_content" in reason
    assert _got("housemates that use science content") == [("topic", {"value": "Science"}, Polarity.INCLUDE)]


def test_descriptive_word_before_the_value_is_skipped() -> None:
    # The metric's own description says "online"; whichever POS the tagger gives it in context.
    got = _got("housemates that watch Thriller, browse online shopping content, and use Netflix")
    assert ("topic", {"value": "Shopping"}, Polarity.INCLUDE) in got


def test_trailing_vocabulary_noun_restates_the_condition() -> None:
    assert _got("housemates that have seen Jeep ads") == [("brand", {"value": "Jeep"}, Polarity.INCLUDE)]


# --- where intensity sits -------------------------------------------------------------------


def test_preset_after_the_value_sets_the_threshold() -> None:
    assert _got("housemates that use Netflix constantly")[0][1] == {"value": "Netflix", "threshold": "0.8"}


def test_preset_between_trigger_and_value_sets_the_threshold() -> None:
    assert _got("housemates that use a lot of Netflix")[0][1] == {"value": "Netflix", "threshold": "0.8"}


def test_unknown_adverb_before_the_trigger_declines() -> None:
    assert "default" in _declines("housemates that are heavily exposed to Jeep")


# --- denial ---------------------------------------------------------------------------------


@pytest.mark.parametrize("question", ["housemates that don't really use Netflix", "housemates not into Family at all"])
def test_denial_emphasis_leaves_the_exclusion_total(question: str) -> None:
    (name, params, polarity), *_ = _got(question)
    assert polarity is Polarity.EXCLUDE
    assert "threshold" not in params  # no cutoff: denied at every level


def test_degree_word_under_a_denial_still_declines() -> None:
    # "don't use Netflix MUCH" narrows the denial; excluding every Netflix user would be wrong.
    _declines("housemates that don't use Netflix much")


def test_emphasis_word_outside_a_denial_is_not_special() -> None:
    assert "default" in _declines("housemates that really use Netflix")


# --- phrases are normalized like sentences --------------------------------------------------


def test_trigger_with_a_symbol_matches_the_stripped_sentence_word() -> None:
    assert _got("housemates earning $200k or more") == [("high_income", {}, Polarity.INCLUDE)]
