# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On serve's SQL fragment path, the spaCy matcher reads one level of grouping, and the composer renders it.

On the live affinity definitions (test_c1_sql_affinity). Only these shapes answer: an OR of conditions followed by an
exclusion clause, and explicit brackets that contain a connective. Every other "or" keeps its flat decline,
byte for byte; a stored label wins over a bracket's structure.
"""

from __future__ import annotations

import pytest
from coa_serve.models import InvokeRequest
from coa_serve.tier1 import fragment_serve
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
)
from coa_serve.tier1.value_index import build_resolver

from .test_c1_sql_affinity import _answer, _rows
from .test_orchestrator_fragment import _fragment_orch
from .tier1_test_stubs import StubLLM, _jazz_call, _with_fallback

pytestmark = pytest.mark.unit

Q2 = "How many households have YouTube above 0.8 or sports above 0.5 but not news above 0.5?"


async def _count(question: str) -> list[tuple[object, ...]]:
    out = await _answer(question)
    assert isinstance(out, fragment_serve.FragmentResolution), out
    return _rows(out.sql)


async def _declined(question: str) -> str:
    out = await _answer(question)
    assert isinstance(out, fragment_serve.FragmentDecline), out
    return out.reason


@pytest.mark.parametrize(
    "question",
    [
        Q2,
        "How many households have YouTube above 0.8 or sports above 0.5 except news above 0.5?",
        "How many households have (YouTube above 0.8 or sports above 0.5) and not news above 0.5?",
    ],
)
async def test_c1_q2_is_fifteen_households(question: str) -> None:
    """(YouTube > 0.8 OR sports > 0.5) AND NOT news > 0.5, computed from data.json."""
    assert await _count(question) == [(15,)]


async def test_q2_by_dma() -> None:
    rows = await _count(
        "By DMA, how many households have YouTube above 0.8 or sports above 0.5 but not news above 0.5?"
    )
    assert rows == [("Hill Country", 4), ("Lakeside", 5), ("Metro East", 3), ("Metro West", 3)]


async def test_q2_uses_every_metric_it_names() -> None:
    """The grant check sees the group's metrics too (fragment_serve.touched)."""
    out = await _answer(Q2)
    assert isinstance(out, fragment_serve.FragmentResolution)
    assert {d.name for d in out.touched} == {"appAffinity", "genreAffinity"}


async def test_a_bracketed_and_group_under_or() -> None:
    """(YouTube > 0.8 AND NOT YouTube TV > 0.8) OR sports > 0.5 = 18."""
    question = "How many households have (YouTube above 0.8 and not YouTube TV above 0.8) or sports above 0.5?"
    assert await _count(question) == [(18,)]


@pytest.mark.parametrize(
    "question",
    [
        "How many households have YouTube above 0.8 or sports above 0.5?",  # flat OR: Tier 2, as today
        "How many households have a SportsNet network affinity above 0.7 or a sports genre affinity above 0.9?",
    ],
)
async def test_an_or_outside_the_new_shapes_declines_as_today(question: str) -> None:
    assert await _declined(question) == "unsupported term 'or'"


@pytest.mark.parametrize(
    "question,reason",
    [
        (
            "How many households have YouTube above 0.8 and comedy above 0.5 or sports above 0.5"
            " but not news above 0.5?",
            "ambiguous_combination",
        ),
        (
            "How many households have YouTube above 0.8 or sports above 0.5 but not news above 0.5 or drama above 0.5?",
            "excluded_group_not_served: an exclusion clause with its own connective is not served",
        ),
        (
            "How many households have YouTube above 0.8 or sports above 0.5 except news above 0.5 and drama above 0.5?",
            "excluded_group_not_served: an exclusion clause with its own connective is not served",
        ),
        (
            "How many households have not news above 0.5, but YouTube above 0.8 or sports above 0.5?",
            "exclusion_without_base: an exclusion needs a condition before it",
        ),
        (
            "How many households have not (YouTube above 0.8 or sports above 0.5) and comedy above 0.5?",
            "excluded_group_not_served",
        ),
        (
            "How many households have (YouTube above 0.8 or sports above 0.5 and comedy above 0.5)"
            " but not news above 0.5?",
            "bracket_not_a_group: brackets must enclose two or more conditions joined by one connective",
        ),
    ],
)
async def test_a_grouping_the_rules_do_not_serve_declines_by_name(question: str, reason: str) -> None:
    assert (await _declined(question)).startswith(reason)


@pytest.mark.parametrize(
    "question",
    [
        "How many households have YouTube above 0.8 and comedy above 0.5 or sports above 0.5 but not news above 0.5?",
        "How many households have not news above 0.5, but YouTube above 0.8 or sports above 0.5?",
    ],
)
async def test_a_named_grouping_decline_is_final(question: str) -> None:
    """Tier 1 cannot express it, whoever reads it: the LLM never retries a structural decline (MatchDecline.final)."""
    out = await _answer(question)
    assert isinstance(out, fragment_serve.FragmentDecline) and out.final, out


async def test_two_excluded_conditions_each_with_its_own_negation() -> None:
    """The served exclusion: "but not C and not D" is two excluded top-level conditions."""
    question = (
        "How many households have YouTube above 0.8 or sports above 0.5 but not news above 0.5 and not drama above 0.5?"
    )
    out = await _answer(question)
    assert isinstance(out, fragment_serve.FragmentResolution), out
    assert out.sql.count("NOT EXISTS") == 2


# A stored label wins over structure: a value whose name holds brackets and a connective.
_SPACE = MemberSpace(
    source_table="members", member_key="m.id", dimensions={"country": "m.country"}, subject=("members",)
)
_LIKES = FragmentMetric(
    name="likes",
    joins=(Join("hobbies", "h", (JoinOn("h.mid", "m.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("h.hobby", Op.EQ, param="hobby"),),
    parameters={"hobby": MetricParameter("hobby", ParamType.ENTITY, entity_class="hobby")},
)
_LIKES_DEF = MetricDefinition(
    metric_id="likes",
    name="likes",
    namespace="demo",
    data_source_id="ds",
    source_table="members",
    fragment=_LIKES,
    member_space=_SPACE,
)


async def test_a_stored_label_with_brackets_and_a_connective_is_read_as_the_label() -> None:
    resolver = build_resolver({"hobby": {"Arts (and Crafts)", "Chess"}, "country": {"us"}})
    out = await fragment_serve.resolve_or_decline("how many members like Arts (and Crafts)", [_LIKES_DEF], resolver)
    assert isinstance(out, fragment_serve.FragmentResolution), out
    assert "'Arts (and Crafts)'" in out.sql
    assert " OR " not in out.sql


@pytest.mark.parametrize(
    "question",
    [
        "How many households have YouTube above 0.8 or zzqx above 0.5 but not news above 0.5?",
        "How many households have (YouTube above 0.8 or zzqx above 0.5) and not news above 0.5?",
        "How many households have YouTube above 0.8 or sports above 0.5 but not zzqx above 0.5?",
    ],
)
async def test_a_clause_that_declines_makes_the_grouped_decline_final(question: str) -> None:
    """The model may not answer a flat reading of a grouped question, as at base ("unsupported term 'or'")."""
    out = await _answer(question)
    assert isinstance(out, fragment_serve.FragmentDecline) and out.final, out


@pytest.mark.parametrize(
    "question",
    [
        "how many members like Chess or Arts (and Crafts) but not Chess",
        "how many members like Arts (and Crafts) or Chess",
    ],
)
async def test_a_stored_label_with_brackets_wins_inside_a_grouped_question(question: str) -> None:
    """The label's own "(and" is part of the value, never the sentence's structure."""
    resolver = build_resolver({"hobby": {"Arts (and Crafts)", "Chess"}, "country": {"us"}})
    question = question if "but not" in question else question + " but not in the us"
    out = await fragment_serve.resolve_or_decline(question, [_LIKES_DEF], resolver)
    assert isinstance(out, fragment_serve.FragmentResolution), out
    assert "'Arts (and Crafts)'" in out.sql and " OR " in out.sql


async def test_a_split_inside_a_clause_says_where_the_split_goes() -> None:
    """The phrase "… but not news above 0.5 by DMA" names the problem; "By DMA, …" at the front answers."""
    reason = await _declined(
        "How many households have YouTube above 0.8 or sports above 0.5 but not news above 0.5 by DMA?"
    )
    assert reason.startswith("ambiguous_combination: a split by a dimension goes before the question")


@pytest.mark.parametrize(
    "question",
    [
        "how many members adore zzqx or blorp but not glorp",
        "how many members (adore zzqx or adore blorp) and not glorp",
        "how many members adore jazz or rock but not blues",
        "zzqx or blorp but not glorp",
    ],
)
async def test_a_grouped_shape_never_reaches_the_llm_even_with_no_term_recognised(question: str) -> None:
    """The LLM matcher cannot express groups, and its coverage check reads conditions, not connectives."""
    stub = StubLLM(_jazz_call())
    orch = _with_fallback(_fragment_orch(), stub)
    await orch.resolve(InvokeRequest(query=question, namespace="demo"))
    assert stub.calls == []
    orch._query_executor.execute.assert_not_called()


async def test_a_flat_or_with_an_unknown_word_never_reaches_the_llm() -> None:
    """An earlier unknown verb cannot let a fallback drop one side of an unsupported OR."""
    stub = StubLLM(_jazz_call())
    orch = _with_fallback(_fragment_orch(), stub)
    await orch.resolve(InvokeRequest(query="how many members adore jazz or rock", namespace="demo"))
    assert stub.calls == []
    orch._query_executor.execute.assert_not_called()
