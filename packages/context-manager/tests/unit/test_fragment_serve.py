# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the serve-side fragment path (registry assembly + resolve → SQL)."""

from __future__ import annotations

from dataclasses import replace

import pytest
import sqlglot
from coa_serve.tier1 import composer, fragment_serve, lexicon, matcher
from coa_serve.tier1.composer import sql as sql_mode
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher import spacy as spacy_mode
from coa_serve.tier1.metric_types import (
    ComposeOk,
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
from coa_serve.tier1.values import MappingValueResolver

pytestmark = pytest.mark.unit

_DEFS = [
    MetricDefinition(
        metric_id="m1",
        name="listens_to",
        namespace="sales",
        data_source_id="ds-1",
        source_table="members",
        fragment=FragmentMetric(
            name="listens_to",
            joins=(Join("plays", "p", (JoinOn("p.mid", "m.id"),), Relationship.ONE_TO_MANY),),
            filters=(Filter("p.genre", Op.EQ, param="genre"),),
            parameters={"genre": MetricParameter("genre", ParamType.ENTITY, entity_class="genre")},
        ),
        member_space=MemberSpace(
            source_table="members",
            member_key="m.id",
            dimensions={"country": "m.country", "plan": "m.plan"},
            subject=("members",),
        ),
    )
]
_VALUES = MappingValueResolver({"jazz": "genre", "us": "country"})
_US_JAZZ = "how many members in the us listen to jazz"


async def _declines(*args, **kwargs) -> bool:
    return isinstance(await fragment_serve.resolve_or_decline(*args, **kwargs), fragment_serve.FragmentDecline)


@pytest.mark.parametrize(
    "data_source_id,source_table,member_key",
    [("ds-2", "members", "m.id"), ("ds-1", "other_members", "m.id"), ("ds-1", "members", "m.other_id")],
    ids=["different-source", "different-member-table", "different-member-key"],
)
def test_group_definitions_separates_member_execution_spaces(
    data_source_id: str, source_table: str, member_key: str
) -> None:
    first = _DEFS[0]
    second = replace(
        first,
        metric_id="m2",
        name="second_metric",
        data_source_id=data_source_id,
        source_table=source_table,
        member_space=replace(first.member_space, source_table=source_table, member_key=member_key),
    )
    groups = fragment_serve.group_definitions([first, second])
    assert groups == [[first], [second]]
    assert all(len({definition.data_source_id for definition in group}) == 1 for group in groups)


@pytest.mark.parametrize("question", ["", "which members listen to jazz"])
def test_group_definitions_skips_missing_fragment_or_member_space(question: str) -> None:
    complete = _DEFS[0]
    legacy = replace(complete, metric_id="legacy", fragment=None)
    incomplete = replace(complete, metric_id="incomplete", member_space=None)
    assert fragment_serve.group_definitions([legacy, complete, incomplete], question) == [[complete]]


async def test_resolve_composes_sql_for_a_fragment_question() -> None:
    r = await fragment_serve.resolve_or_decline(_US_JAZZ, _DEFS, _VALUES)
    assert isinstance(r, fragment_serve.FragmentResolution)
    assert r.data_source_id == "ds-1"
    assert ".country = 'us'" in r.sql and ".genre = 'jazz'" in r.sql  # aliases are uniquified
    assert len(sqlglot.parse(r.sql, read="trino")) == 1


@pytest.mark.parametrize(
    "question,definitions",
    [
        pytest.param("anything", [], id="no-fragment-metrics"),
        pytest.param("members in the us or uk", _DEFS, id="disjunction-is-a-tier2-handoff"),
    ],
)
async def test_resolve_declines_without_error(question, definitions) -> None:
    assert await _declines(question, definitions, _VALUES)


def test_build_registry_none_without_fragments() -> None:
    legacy = MetricDefinition(metric_id="x", name="legacy", namespace="sales", sql_template="SELECT 1")
    assert spacy_mode.build_registry([legacy], _VALUES) is None


def test_default_modes_are_spacy_and_sql() -> None:
    assert isinstance(matcher.get_matcher(), spacy_mode.SpacyMatcher)
    assert isinstance(composer.get_composer(), sql_mode.SqlComposer)


@pytest.mark.parametrize("get", [matcher.get_matcher, composer.get_composer])
def test_unknown_mode_fails_loudly(get) -> None:
    with pytest.raises(ValueError, match="unknown"):
        get("nope")


async def test_resolve_runs_the_injected_modes() -> None:
    seen: dict[str, object] = {}
    call = await spacy_mode.SpacyMatcher().match(_US_JAZZ, _DEFS, _VALUES, "en")
    assert isinstance(call, ResolvedCall)

    class StubMatcher:
        async def match(self, question, definitions, values, language):
            seen["matcher"] = (question, language)
            return call

    class StubComposer:
        def compose(self, c):
            seen["composer"] = c
            return ComposeOk("SELECT 'stub'")

    r = await fragment_serve.resolve_or_decline(
        "q?", _DEFS, _VALUES, "en", matcher=StubMatcher(), composer=StubComposer()
    )
    assert isinstance(r, fragment_serve.FragmentResolution) and r.sql == "SELECT 'stub'"
    assert seen == {"matcher": ("q?", "en"), "composer": call}


async def test_a_matcher_decline_never_reaches_the_composer() -> None:
    class Declining:
        async def match(self, *_):
            return MatchDecline("not shaped")

    class NoComposer:
        def compose(self, c):
            raise AssertionError("composer must not run")

    assert await _declines("q", _DEFS, _VALUES, matcher=Declining(), composer=NoComposer())


def test_llm_mode_needs_a_client() -> None:
    with pytest.raises(ValueError, match="LLM client"):
        matcher.get_matcher("llm")


async def test_resolve_declines_for_a_language_without_a_lexicon() -> None:
    assert await _declines(_US_JAZZ, _DEFS, _VALUES, language="xx")
    assert isinstance(
        await fragment_serve.resolve_or_decline(_US_JAZZ, _DEFS, _VALUES, language="en"),
        fragment_serve.FragmentResolution,
    )


async def test_resolve_reads_in_the_requested_language_and_restores_the_default() -> None:
    await fragment_serve.resolve_or_decline(_US_JAZZ, _DEFS, _VALUES, language="en")
    assert lexicon.active().language == lexicon.DEFAULT_LANGUAGE
