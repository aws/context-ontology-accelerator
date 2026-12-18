# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression gate: affinity metrics with a score threshold (cohort benchmark findings).

Two silent failures found on a segmentation benchmark: a value's own punctuation
was stripped ("Paramount+" bound the network "Paramount"), and a qualifier word was skipped
while the threshold silently fell back to its default ("seen ANY Chime ads" -> score > 0.5).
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
from coa_serve.tier1.values import MappingValueResolver

pytestmark = pytest.mark.unit


def _affinity(name: str, table: str, cls: str) -> FragmentMetric:
    return FragmentMetric(
        name=name,
        joins=(Join(table, "x", (JoinOn("x.housemate_id", "h.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("x.name", Op.EQ, param="value"), Filter("x.score", Op.GT, param="threshold")),
        parameters={
            "value": MetricParameter("value", ParamType.ENTITY, entity_class=cls),
            "threshold": MetricParameter("threshold", ParamType.NUMBER, default="0.5", minimum=0, maximum=1),
        },
        presets={"a lot of": {"threshold": "0.8"}, "at least some": {"threshold": "0.0"}},
    )


def _registry() -> MetricRegistry:
    space = MemberSpace(source_table="housemates", member_key="h.id", subject=("housemates", "people"))
    values = {"paramount+": "streaming_app", "paramount": "tv_network", "chime": "advertised_brand"}
    reg = MetricRegistry(space, MappingValueResolver(values, {}))
    reg.add(_affinity("app_affinity", "app_usage", "streaming_app"), triggers=("use", "uses"))
    reg.add(_affinity("network_affinity", "tv_network_viewing", "tv_network"), triggers=("watch", "watches"))
    reg.add(_affinity("brand_affinity", "ad_exposure", "advertised_brand"), triggers=("seen", "getting"))
    return reg


def test_value_keeps_its_own_punctuation() -> None:
    r = match("people who use Paramount+", _registry())
    assert isinstance(r, ResolvedCall), r
    assert [(c.metric.name, c.params["value"]) for c in r.conditions] == [("app_affinity", "paramount+")]


def test_value_without_the_symbol_is_the_other_entity() -> None:
    r = match("people who watch Paramount", _registry())
    assert isinstance(r, ResolvedCall), r
    assert [(c.metric.name, c.params["value"]) for c in r.conditions] == [("network_affinity", "paramount")]


def test_skipped_qualifier_with_defaulted_threshold_declines() -> None:
    r = match("people who have seen any Chime ads", _registry())  # quantifier between trigger and value
    assert isinstance(r, MatchDecline), r
    assert "default" in r.reason


def test_an_aspect_verb_before_the_trigger_declines_finally() -> None:
    # "keep getting" is no preset here: the verb scopes the fact in time, so no default threshold may stand.
    r = match("people who keep getting Chime ads", _registry())
    assert isinstance(r, MatchDecline) and r.final, r


def test_an_unconfirmed_verb_before_the_trigger_declines_finally_and_one_apart_does_not() -> None:
    # Right before the trigger the verb grades that fact itself (as "keep getting"): no other mode may read it. Apart
    # from it, another entity's definition may still say the whole question, so the decline is not final.
    near = match("people who recruited watch Paramount", _registry())
    apart = match("recruited people watch Paramount", _registry())
    assert isinstance(near, MatchDecline) and near.final and "recruited" in near.reason, near
    assert isinstance(apart, MatchDecline) and not apart.final and "recruited" in apart.reason, apart


def test_preset_sets_the_threshold_and_still_answers() -> None:
    r = match("people who have seen a lot of Chime ads", _registry())
    assert isinstance(r, ResolvedCall), r
    assert r.conditions[0].params == {"threshold": "0.8", "value": "chime"}


def test_plain_trigger_without_qualifier_uses_the_default() -> None:
    r = match("people who have seen Chime ads", _registry())
    assert isinstance(r, ResolvedCall), r
    assert r.conditions[0].params == {"value": "chime"}  # threshold left to its declared default (0.5)


def test_spelling_variants_of_a_shared_preset_are_not_rivals() -> None:
    reg = _registry()
    for m in reg.metrics():
        m.presets.update({"keep getting": {"threshold": "0.8"}, "keeps getting": {"threshold": "0.8"}})
    reg2 = MetricRegistry(reg.space, reg.values)
    for name, trig in (("app_affinity", ("use",)), ("network_affinity", ("watch",)), ("brand_affinity", ("seen",))):
        reg2.add(next(m for m in reg.metrics() if m.name == name), triggers=trig)
    r = match("people who keep getting Chime ads", reg2)
    assert isinstance(r, ResolvedCall), r
    assert r.conditions[0].params == {"threshold": "0.8", "value": "chime"}


def test_shared_bare_trigger_is_satisfied_by_whichever_metric_the_value_chose() -> None:
    reg = MetricRegistry(_registry().space, _registry().values)
    reg.add(_affinity("genre_affinity", "show_genre_viewing", "show_genre"), triggers=("watch",))
    reg.add(_affinity("network_affinity", "tv_network_viewing", "tv_network"), triggers=("watch",))
    r = match("people who watch a lot of Paramount", reg)
    assert isinstance(r, ResolvedCall), r
    got = [(c.metric.name, c.params) for c in r.conditions]
    assert got == [("network_affinity", {"threshold": "0.8", "value": "paramount"})]


def test_a_value_cannot_stand_in_for_an_unregistered_group() -> None:
    values = MappingValueResolver({"hockey": "topic", "jazz": "genre"}, {})
    registry = MetricRegistry(_registry().space, values)
    registry.add(_affinity("topic_interest", "topics", "topic"))
    registry.add(_affinity("genre_interest", "genres", "genre"), triggers=("like",))
    result = match("how many hockey dads like jazz?", registry)
    assert isinstance(result, MatchDecline) and result.final, result


@pytest.mark.parametrize("question", ["people who watch Paramount", "people who watched Paramount"])
def test_a_trigger_with_a_preset_keeps_its_numeric_binding(question: str) -> None:
    registry = MetricRegistry(_registry().space, _registry().values)
    network = _affinity("network_affinity", "tv_network_viewing", "tv_network")
    network.presets["watch"] = {"threshold": "0.8"}
    registry.add(network, triggers=("watch",))
    result = match(question, registry)
    assert isinstance(result, ResolvedCall), result
    assert result.conditions[0].params == {"threshold": "0.8", "value": "paramount"}


@pytest.mark.parametrize(
    ("question", "presets", "expected"),
    [
        ("someone who watches Paramount", {"watches": {"threshold": "0.8"}}, "0.8"),
        ("people who watch a lot of Paramount", {"watch": {"threshold": "0.6"}}, "0.8"),
        ("people who watch Paramount a lot", {"watch": {"threshold": "0.6"}}, "0.8"),
    ],
)
def test_exact_trigger_and_explicit_intensity_bindings(question: str, presets: dict, expected: str) -> None:
    registry = MetricRegistry(_registry().space, _registry().values)
    metric = _affinity("network_affinity", "tv_network_viewing", "tv_network")
    metric.presets.update(presets)
    registry.add(metric, triggers=("watch", "watches"))
    result = match(question, registry)
    assert isinstance(result, ResolvedCall), result
    assert result.conditions[0].params == {"threshold": expected, "value": "paramount"}


@pytest.mark.parametrize("thresholds", [("0.8", "0.95"), ("0.95", "0.8")])
def test_normalized_preset_aliases_keep_the_first_binding(thresholds: tuple[str, str]) -> None:
    registry = MetricRegistry(_registry().space, _registry().values)
    metric = _affinity("network_affinity", "tv_network_viewing", "tv_network")
    metric.presets.update({"love": {"threshold": thresholds[0]}, "LOVE": {"threshold": thresholds[1]}})
    registry.add(metric, triggers=("watch",))
    result = match("people who love Paramount", registry)
    assert isinstance(result, ResolvedCall), result
    assert result.conditions[0].params == {"threshold": thresholds[0], "value": "paramount"}
