# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the serve-side fragment path (registry assembly + resolve → SQL)."""

from __future__ import annotations

import pytest
import sqlglot
from coa_serve.tier1 import composer, fragment_serve, matcher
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

_SPACE = MemberSpace(
    source_table="members",
    member_key="m.id",
    dimensions={"country": "m.country", "plan": "m.plan"},
    subject=("members",),
)


def _defs() -> list[MetricDefinition]:
    listens = FragmentMetric(
        name="listens_to",
        joins=(Join("plays", "p", (JoinOn("p.mid", "m.id"),), Relationship.ONE_TO_MANY),),
        filters=(Filter("p.genre", Op.EQ, param="genre"),),
        parameters={"genre": MetricParameter("genre", ParamType.ENTITY, entity_class="genre")},
    )
    return [
        MetricDefinition(
            metric_id="m1",
            name="listens_to",
            namespace="sales",
            data_source_id="ds-1",
            source_table="members",
            fragment=listens,
            member_space=_SPACE,
        )
    ]


def _resolver() -> MappingValueResolver:
    return MappingValueResolver({"jazz": "genre", "us": "country"})


async def test_resolve_composes_sql_for_a_fragment_question() -> None:
    r = await fragment_serve.resolve("how many members in the us listen to jazz", _defs(), _resolver())
    assert r is not None
    assert r.data_source_id == "ds-1"
    assert ".country = 'us'" in r.sql and ".genre = 'jazz'" in r.sql  # aliases are uniquified
    assert len(sqlglot.parse(r.sql, read="trino")) == 1


async def test_resolve_declines_when_no_fragment_metrics() -> None:
    assert await fragment_serve.resolve("anything", [], _resolver()) is None


async def test_resolve_declines_on_unshapeable_sentence() -> None:
    # Disjunction is a Tier-2 hand-off; the fragment path returns None (not an error).
    assert await fragment_serve.resolve("members in the us or uk", _defs(), _resolver()) is None


def test_build_registry_none_without_fragments() -> None:
    legacy = MetricDefinition(metric_id="x", name="legacy", namespace="sales", sql_template="SELECT 1")
    assert spacy_mode.build_registry([legacy], _resolver()) is None


# --- modes ----------------------------------------------------------------------------------


def test_default_modes_are_spacy_and_sql() -> None:
    assert isinstance(matcher.get_matcher(), spacy_mode.SpacyMatcher)
    assert isinstance(composer.get_composer(), sql_mode.SqlComposer)


@pytest.mark.parametrize("get", [matcher.get_matcher, composer.get_composer])
def test_unknown_mode_fails_loudly(get) -> None:
    # A misconfigured mode is a deploy error, not a decline that silently disables Tier 1.
    with pytest.raises(ValueError, match="unknown"):
        get("nope")


async def test_resolve_runs_the_injected_modes() -> None:
    # The two seams are independent: a matcher mode's ResolvedCall feeds any composer mode.
    seen: dict[str, object] = {}
    call = await spacy_mode.SpacyMatcher().match(
        "how many members in the us listen to jazz", _defs(), _resolver(), "en"
    )
    assert isinstance(call, ResolvedCall)

    class StubMatcher:
        async def match(self, question, definitions, values, language):
            seen["matcher"] = (question, language)
            return call

    class StubComposer:
        def compose(self, c):
            seen["composer"] = c
            return ComposeOk("SELECT 'stub'")

    r = await fragment_serve.resolve("q?", _defs(), _resolver(), "en", matcher=StubMatcher(), composer=StubComposer())
    assert r is not None and r.sql == "SELECT 'stub'"
    assert seen == {"matcher": ("q?", "en"), "composer": call}


async def test_a_matcher_decline_never_reaches_the_composer() -> None:
    class Declining:
        async def match(self, *_):
            return MatchDecline("not shaped")

    class NoComposer:
        def compose(self, c):
            raise AssertionError("composer must not run")

    assert await fragment_serve.resolve("q", _defs(), _resolver(), matcher=Declining(), composer=NoComposer()) is None


def test_llm_mode_needs_a_client() -> None:
    with pytest.raises(ValueError, match="LLM client"):
        matcher.get_matcher("llm")


async def test_resolve_declines_for_a_language_without_a_lexicon() -> None:
    # A Japanese namespace must not be read with the English lexicon: decline to Tier 2.
    question = "how many members in the us listen to jazz"
    assert await fragment_serve.resolve(question, _defs(), _resolver(), language="xx") is None
    assert await fragment_serve.resolve(question, _defs(), _resolver(), language="en") is not None


async def test_resolve_reads_in_the_requested_language_and_restores_the_default() -> None:
    from coa_serve.tier1 import lexicon

    await fragment_serve.resolve("how many members in the us listen to jazz", _defs(), _resolver(), language="en")
    assert lexicon.active().language == lexicon.DEFAULT_LANGUAGE


async def test_resolve_or_decline_reports_the_capped_classes_on_an_answer_and_a_decline() -> None:
    resolver = MappingValueResolver({"jazz": "genre", "us": "country"}, capped=frozenset({"genre"}))
    answer = await fragment_serve.resolve_or_decline("how many members listen to jazz", _defs(), resolver)
    assert isinstance(answer, fragment_serve.FragmentResolution) and answer.capped == ("genre",)
    declined = await fragment_serve.resolve_or_decline("members in the us or uk", _defs(), resolver)
    assert isinstance(declined, fragment_serve.FragmentDecline) and declined.capped == ("genre",)


async def test_capped_classes_stay_out_of_the_diagnostic_representation() -> None:
    answer = fragment_serve.FragmentResolution("SELECT 1", "ds", (), capped=("genre",))
    assert "genre" not in repr(answer)
    assert "genre" not in repr(fragment_serve.FragmentDecline("no", "ds", capped=("genre",)))


async def test_spoken_examples_resolve_to_an_ordered_member_read_that_carries_the_page() -> None:
    answer = await fragment_serve.resolve_or_decline(
        "give me 3 examples of members who listen to jazz", _defs(), _resolver()
    )
    assert isinstance(answer, fragment_serve.FragmentResolution)
    assert answer.examples is not None and answer.examples.quantity == "3"
    assert answer.sql.endswith("\nORDER BY 1")


async def test_spoken_examples_with_no_positive_quantity_are_a_final_decline() -> None:
    declined = await fragment_serve.resolve_or_decline(
        "give me 0 examples of members who listen to jazz", _defs(), _resolver()
    )
    assert isinstance(declined, fragment_serve.FragmentDecline) and declined.final
