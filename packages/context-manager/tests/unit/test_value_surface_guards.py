# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A name a value derives is never an ordinary word of the question.

A stored label may carry a parenthetical ("Metro Plus (IT)", "Electronic Dance Music (EDM)"). The parenthesis is an
alternate name of the value only when it abbreviates the value's own words; a region or country code is no
name, and "it", "us" or "uk" in a question must never bind a value. The same holds on the model path: a value a
model proposes for such a word is refused because no span of the question names it.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.llm import IntentGrounder, MetricCatalog, ProposedIntent
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, match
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
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.value_index import build_resolver, value_surfaces
from coa_serve.tier1.values import MappingValueResolver

pytestmark = pytest.mark.unit

_CHANNELS = {
    "Metro Plus (IT)",
    "Harbor Nine (UK)",
    "Orbit Channel (US)",
    "Electronic Dance Music (EDM)",
    "Public Broadcasting Service (PBS)",
}
_GENRES = {"Travel", "Reality"}
_VALUES = {"channel": _CHANNELS, "genre": _GENRES}


def _surfaces(written: str, cls: str = "channel") -> list[str]:
    return value_surfaces(written.lower(), cls)


@pytest.mark.parametrize(
    ("written", "bound", "never"),
    [
        ("Metro Plus (IT)", "metro plus", "it"),  # a country code is no name
        ("Harbor Nine (UK)", "harbor nine", "uk"),
        ("Orbit Channel (US)", "orbit channel", "us"),
        ("Orbit Channel (DE)", "orbit channel", "de"),
        ("Anna Smith (AS)", "anna smith", "as"),
        ("Electronic Dance Music (EDM)", "electronic dance music", "edm"),  # a short form is a label on the node
        ("Public Broadcasting Service (PBS)", "public broadcasting service", "pbs"),
        ("Public Broadcasting Service", "public broadcasting service", "pbs"),  # nor are the initials
        ("Quartz Lantern Hub", "quartz lantern hub", "qlh"),
        ("Rock & Roll", "rock and roll", "roll"),  # nor a category the name coordinates
        ("Panera Bread", "panera bread", "panera"),  # nor a single word of a name
    ],
)
def test_no_short_form_is_derived_from_a_name(written: str, bound: str, never: str) -> None:
    surfaces = _surfaces(written)
    assert bound in surfaces
    assert never not in surfaces


@pytest.mark.parametrize("word", ["it", "us", "uk", "de", "edm", "pbs"])
def test_the_value_index_binds_no_short_form_of_a_name(word: str) -> None:
    assert build_resolver(_VALUES).resolve([word]) is None


@pytest.mark.parametrize(
    ("span", "stored"),
    [
        (["metro", "plus"], "Metro Plus (IT)"),  # the name without its parenthetical
        (["metro", "plus", "(it)"], "Metro Plus (IT)"),
        (["public", "broadcasting", "service"], "Public Broadcasting Service (PBS)"),
        (["electronic", "dance", "music", "(edm)"], "Electronic Dance Music (EDM)"),
    ],
)
def test_the_value_index_still_binds_the_name_a_question_writes(span: list[str], stored: str) -> None:
    hit = build_resolver(_VALUES).resolve(span)
    assert hit is not None
    assert str(hit.value).lower() == stored.lower()


def test_a_name_made_of_closed_class_words_is_still_its_own_value() -> None:
    # A value stored as exactly "It" is named by it; only a name derived or authored for another value is refused.
    assert build_resolver({"title": {"It"}}).resolve(["it"]) is not None


# --- the deterministic matcher ----------------------------------------------------------------


def _affinity(name: str, cls: str) -> FragmentMetric:
    return FragmentMetric(
        name=name,
        joins=(Join(f"{name}_scores", "x", (JoinOn("x.member_id", "h.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("x.name", Op.EQ, param="value"), Filter("x.score", Op.GT, param="threshold")),
        parameters={
            "value": MetricParameter("value", ParamType.ENTITY, entity_class=cls),
            "threshold": MetricParameter(
                "threshold", ParamType.NUMBER, default="0.5", minimum=0, maximum=1, omit_when_negated=True
            ),
        },
    )


def _registry() -> MetricRegistry:
    space = MemberSpace(source_table="members", member_key="h.id", subject=("members",))
    reg = MetricRegistry(space, build_resolver(_VALUES))
    reg.add(_affinity("channel", "channel"), triggers=("love", "watch"), vocabulary=("Channel viewers.",))
    reg.add(_affinity("genre", "genre"), triggers=("like", "into"), vocabulary=("Genre fans.",))
    return reg


def _bound(question: str) -> set[str]:
    """Every stored value the question's call binds; empty when it declines."""
    r = match(question, _registry())
    if isinstance(r, MatchDecline):
        return set()
    assert isinstance(r, ResolvedCall)
    return {str(v) for c in r.conditions for v in c.params.values() if isinstance(v, str)}


@pytest.mark.parametrize(
    "question",
    [
        "how many members love it and like travel?",
        "how many members love us and like travel?",
        "how many members watch in the UK?",
        "how many members love it?",
    ],
)
def test_an_ordinary_word_of_the_question_binds_no_channel(question: str) -> None:
    assert not _bound(question) & _CHANNELS


@pytest.mark.parametrize(
    ("question", "stored"),
    [
        ("how many members love Metro Plus?", "Metro Plus (IT)"),
        ("how many members love Public Broadcasting Service?", "Public Broadcasting Service (PBS)"),
    ],
)
def test_the_name_the_question_writes_still_binds_its_channel(question: str, stored: str) -> None:
    assert stored.lower() in {v.lower() for v in _bound(question)}


@pytest.mark.parametrize("question", ["how many members love EDM?", "how many members love PBS?"])
def test_a_short_form_no_node_carries_binds_nothing(question: str) -> None:
    assert not _bound(question) & _CHANNELS


# --- the model path ---------------------------------------------------------------------------

_SPACE = MemberSpace(source_table="members", member_key="h.id")


def _ground(question: str, value: str) -> object:
    catalog = MetricCatalog.from_definitions(
        [
            MetricDefinition(
                metric_id="m1", name="channel", fragment=_affinity("channel", "channel"), member_space=_SPACE
            )
        ]
    )
    assert catalog is not None
    intent = ProposedIntent.model_validate(
        {"decline": None, "member_filters": [], "conditions": [{"metric": "channel", "params": {"value": value}}]}
    )
    return IntentGrounder(catalog, build_resolver(_VALUES), question).ground(intent)


@pytest.mark.parametrize("word", ["it", "us", "UK"])
def test_a_value_proposed_for_an_ordinary_word_is_refused(word: str) -> None:
    for stored in ("Metro Plus (IT)", "Orbit Channel (US)", "Harbor Nine (UK)"):
        r = _ground(f"how many members love {word} and like travel?", stored)
        assert isinstance(r, MatchDecline), (word, stored)


def test_a_value_proposed_for_a_short_form_no_node_carries_is_refused() -> None:
    r = _ground("how many members love EDM?", "Electronic Dance Music (EDM)")
    assert isinstance(r, MatchDecline)


def test_a_value_proposed_for_the_name_the_question_writes_binds() -> None:
    r = _ground("how many members love Electronic Dance Music?", "Electronic Dance Music (EDM)")
    assert isinstance(r, ResolvedCall)


# --- a surface covers most of the name (TIER1_VALUE_NAME_SHARE) ---------------------------------

_SHOWTIME = {"channel": {"Showtime One Network", "Orbit Channel (US)"}}


@pytest.mark.parametrize("span", [["showtime", "one"], ["one", "network"], ["showtime"], ["one"], ["network"]])
def test_a_part_of_a_name_covering_less_than_the_share_names_nothing(span: list[str]) -> None:
    assert build_resolver(_SHOWTIME).resolve(span) is None
    short = build_resolver(_SHOWTIME).resolve_short_as(span, "channel")
    assert short is None


def test_the_whole_name_and_the_name_without_its_parenthetical_name_the_value() -> None:
    resolver = build_resolver(_SHOWTIME)
    assert resolver.resolve(["showtime", "one", "network"]).value == "Showtime One Network"
    assert resolver.resolve(["orbit", "channel"]).value == "Orbit Channel (US)"  # 12 of 14 letters


def test_a_higher_share_leaves_the_name_without_its_parenthetical_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIER1_VALUE_NAME_SHARE", "0.95")
    resolver = build_resolver(_SHOWTIME)
    assert resolver.resolve(["orbit", "channel"]) is None
    assert resolver.resolve(["orbit", "channel", "(us)"]).value == "Orbit Channel (US)"


def test_a_lower_share_reads_a_shorter_form_of_a_long_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIER1_VALUE_NAME_SHARE", "0.6")
    resolver = build_resolver({"channel": {"Harbor Night Network"}})
    assert resolver.resolve_short_as(["harbor", "night"], "channel") is not None
    assert resolver.resolve(["harbor", "night"]) is None  # only where a trigger expects the class


def test_a_name_under_four_letters_is_read_only_whole() -> None:
    resolver = build_resolver({"channel": {"Go (X)"}})
    assert resolver.resolve(["go"]) is None
    assert resolver.resolve(["go", "(x)"]).value == "Go (X)"


# --- a word of grammar is no value on its own -----------------------------------------------------


def _numeral_registry() -> MetricRegistry:
    space = MemberSpace(source_table="members", member_key="h.id", subject=("members",))
    reg = MetricRegistry(space, build_resolver({"channel": {"One", "Showtime One Network"}, "genre": _GENRES}))
    reg.add(_affinity("channel", "channel"), triggers=("love", "watch"), vocabulary=("Channel viewers.",))
    reg.add(_affinity("genre", "genre"), triggers=("like", "into"), vocabulary=("Genre fans.",))
    return reg


def test_a_value_named_one_never_binds_the_numeral() -> None:
    r = match("how many members love one?", _numeral_registry())
    assert isinstance(r, MatchDecline)


def test_a_value_whose_whole_name_has_the_numeral_in_it_binds() -> None:
    r = match("how many members love Showtime One Network?", _numeral_registry())
    assert isinstance(r, ResolvedCall)
    assert [c.params["value"] for c in r.conditions] == ["Showtime One Network"]


def test_the_model_path_never_binds_the_numeral_either() -> None:
    values = build_resolver({"channel": {"One", "Showtime One Network"}})

    def ground(question: str, value: str) -> object:
        catalog = MetricCatalog.from_definitions(
            [
                MetricDefinition(
                    metric_id="m1", name="channel", fragment=_affinity("channel", "channel"), member_space=_SPACE
                )
            ]
        )
        assert catalog is not None
        intent = ProposedIntent.model_validate(
            {"decline": None, "member_filters": [], "conditions": [{"metric": "channel", "params": {"value": value}}]}
        )
        return IntentGrounder(catalog, values, question).ground(intent)

    assert isinstance(ground("how many members love one?", "One"), MatchDecline)
    assert isinstance(ground("how many members love Showtime One Network?", "Showtime One Network"), ResolvedCall)


# --- a short form is a name of its own only where the graph carries it ---------------------------


def test_a_short_form_authored_as_a_label_binds_and_without_one_it_does_not() -> None:
    space = MemberSpace(source_table="members", member_key="h.id", subject=("members",))

    def registry(values: object) -> MetricRegistry:
        reg = MetricRegistry(space, values)  # type: ignore[arg-type]
        reg.add(_affinity("channel", "channel"), triggers=("love", "watch"), vocabulary=("Channel viewers.",))
        return reg

    with_label = MappingValueResolver({"electronic dance music": "channel", "edm": "channel"})
    r = match("how many members love EDM?", registry(with_label))
    assert isinstance(r, ResolvedCall)
    assert [c.params["value"] for c in r.conditions] == ["edm"]
    without = build_resolver({"channel": {"Electronic Dance Music"}})
    assert isinstance(match("how many members love EDM?", registry(without)), MatchDecline)
    # ... and a label that is a word of grammar still binds nothing, however the graph spells it.
    grammar = MappingValueResolver({"metro plus": "channel", "it": "channel"})
    assert isinstance(match("how many members love it?", registry(grammar)), MatchDecline)


def test_the_model_path_refuses_a_label_that_is_a_word_of_grammar_in_the_question() -> None:
    # The graph labels the node "it" (or "us"); the question's "it" is a pronoun, so no span names the value.
    values = MappingValueResolver({"metro plus": "channel"}, {"it": "metro plus"})
    catalog = MetricCatalog.from_definitions(
        [
            MetricDefinition(
                metric_id="m1", name="channel", fragment=_affinity("channel", "channel"), member_space=_SPACE
            )
        ]
    )
    assert catalog is not None
    intent = ProposedIntent.model_validate(
        {
            "decline": None,
            "member_filters": [],
            "conditions": [{"metric": "channel", "params": {"value": "metro plus"}}],
        }
    )
    assert isinstance(IntentGrounder(catalog, values, "how many members love it?").ground(intent), MatchDecline)
    assert isinstance(IntentGrounder(catalog, values, "how many members love Metro Plus?").ground(intent), ResolvedCall)
