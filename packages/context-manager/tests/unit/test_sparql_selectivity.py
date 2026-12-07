# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The selectivity check: a query's conditions are counted on the source, and a large main condition asks a rewrite."""

from __future__ import annotations

import asyncio

import pytest
from coa_serve.tier2.sparql import selectivity
from coa_serve.tier2.sparql.selectivity import Selectivity, conditions
from rdflib import Graph

from .sparql_fakes import EX, D, graph_rows

pytestmark = pytest.mark.unit

_X = f"PREFIX ex: <{EX}>\nPREFIX d: <{D}>\n"
_BIG = f"?t <{EX}aboutTopic> <{D}big> ."
_SMALL = f"?a <{EX}aboutGenre> <{D}small> ."
_BIG_SIDE, _SMALL_SIDE = "?t ex:aboutTopic d:big . ?h ex:hasT ?t .", "?a ex:aboutGenre d:small . ?h ex:hasG ?a ."
_TWO = f"SELECT ?h WHERE {{ {_BIG_SIDE} {_SMALL_SIDE} }}"
_EXISTS = f"SELECT ?h WHERE {{ {_SMALL_SIDE} FILTER EXISTS {{ ?h ex:hasT ?t . ?t ex:aboutTopic d:big . }} }}"


def _bodies(query: str) -> dict[str, bool]:
    return {c.body(): c.main for c in conditions(_X + query)}


def _graph(big: int, small: int) -> Graph:
    lines = [f"d:b{i} ex:aboutTopic d:big ." for i in range(big)] + [
        f"d:s{i} ex:aboutGenre d:small ." for i in range(small)
    ]
    return Graph().parse(data=f"@prefix ex: <{EX}> . @prefix d: <{D}> . " + " ".join(lines), format="turtle")


def _runner(graph: Graph):
    sent: list[str] = []

    async def run(text: str) -> list[dict]:
        sent.append(text)
        return graph_rows(graph, text)

    return run, sent


def _bounded(text: str) -> tuple[str, int]:
    return text, 100


def _shows_every_size(shape) -> bool:
    hint = shape.hint()
    return all(text in hint and f"{n:,}" in hint for text, n, _ in shape.sizes)


@pytest.fixture
def small_thresholds(monkeypatch):
    for name, value in (("ENABLED", "true"), ("LARGE", "20"), ("RATIO", "3"), ("CAP", "100")):
        monkeypatch.setenv(f"SERVE_SPARQL_SELECTIVITY_{name}", value)


_CONDITIONS = {
    "constant_object": (
        "SELECT ?h WHERE { ?a ex:aboutTopic d:t1 . ?h ex:has ?a . }",
        {f"?a <{EX}aboutTopic> <{D}t1> .": True},
    ),
    "name_binding_the_object_is_counted_with_it": (
        'SELECT ?h WHERE { ?a ex:aboutGenre ?g . ?g ex:genreLabel "Reality" . ?h ex:has ?a . }',
        {f'?a <{EX}aboutGenre> ?g . ?g <{EX}genreLabel> "Reality" .': True},
    ),
    "single_values_row_binds_the_object": (
        "SELECT ?a WHERE { VALUES ?g { d:g1 } ?a ex:aboutGenre ?g . }",
        {f"?a <{EX}aboutGenre> <{D}g1> .": True},
    ),
    "literal_on_the_subject": ('SELECT ?m WHERE { ?m ex:scheme "idfa" . }', {f'?m <{EX}scheme> "idfa" .': True}),
    "types_and_unbound_objects": ("SELECT ?h WHERE { ?h a ex:Household ; ex:has ?a . ?a ex:score ?s . }", {}),
    "exists_or_optional_are_not_main": (
        "SELECT ?h WHERE { ?a ex:aboutGenre d:g1 . ?h ex:has ?a . FILTER EXISTS { ?h ex:hasT ?t . "
        "?t ex:aboutTopic d:t1 . } OPTIONAL { ?h ex:hasN ?n . ?n ex:forNet d:n1 . } }",
        {
            f"?a <{EX}aboutGenre> <{D}g1> .": True,
            f"?t <{EX}aboutTopic> <{D}t1> .": False,
            f"?n <{EX}forNet> <{D}n1> .": False,
        },
    ),
}


@pytest.mark.parametrize(("query", "expected"), _CONDITIONS.values(), ids=_CONDITIONS)
def test_conditions(query: str, expected: dict[str, bool]) -> None:
    assert _bodies(query) == expected


def test_an_unparseable_query_has_no_conditions() -> None:
    assert conditions("SELECT nonsense") == []


class TestSlowShape:
    async def test_a_large_main_condition_next_to_a_small_one_asks_a_rewrite(self, small_thresholds) -> None:
        run, _ = _runner(_graph(big=60, small=5))
        (shape,) = await Selectivity().slow_shape(_X + _TWO, ("src", "g"), _bounded, run)
        assert {text: n for text, n, _ in shape.sizes} == {_BIG: 60, _SMALL: 5}
        assert _shows_every_size(shape)
        # the rewrite's safety: conditions move into EXISTS, and entities are then counted distinct
        assert "FILTER EXISTS" in shape.hint() and "COUNT(DISTINCT)" in shape.hint()

    @pytest.mark.parametrize(
        ("query", "big", "small"),
        [
            pytest.param(_EXISTS, 60, 5, id="large_condition_already_tested_per_entity"),
            pytest.param(_TWO, 15, 1, id="below_the_large_threshold"),
            pytest.param(_TWO, 60, 30, id="below_the_ratio"),
            pytest.param(_TWO, 60, 0, id="a_condition_nothing_matches"),
        ],
    )
    async def test_nothing_is_asked(self, small_thresholds, query: str, big: int, small: int) -> None:
        run, _ = _runner(_graph(big=big, small=small))
        assert await Selectivity().slow_shape(_X + query, ("src", "g"), _bounded, run) == []

    async def test_counts_are_capped_and_cached(self, small_thresholds) -> None:
        run, sent = _runner(_graph(big=300, small=5))
        check = Selectivity()
        (shape,) = await check.slow_shape(_X + _TWO, ("src", "g"), _bounded, run)
        assert (_BIG, 100, True) in shape.sizes
        assert "at least" in shape.hint() and "100" in shape.hint()
        await check.slow_shape(_X + _TWO, ("src", "g"), _bounded, run)
        assert len(sent) == 2  # the second question reads both counts from the cache

    async def test_a_refused_or_failing_count_never_breaks_the_query(self, small_thresholds) -> None:
        def refuse(text: str):
            raise ValueError("denied")

        async def boom(text: str):
            raise TimeoutError

        run, _ = _runner(_graph(big=60, small=5))
        assert await Selectivity().slow_shape(_X + _TWO, ("src", "g"), refuse, run) == []
        assert await Selectivity().slow_shape(_X + _TWO, ("src", "g"), _bounded, boom) == []

    async def test_a_single_condition_is_never_counted(self, small_thresholds) -> None:
        run, sent = _runner(_graph(big=60, small=5))
        query = _X + "SELECT ?t WHERE { ?t ex:aboutTopic d:big . }"
        assert await Selectivity().slow_shape(query, ("s",), lambda t: (t, 1), run) == []
        assert sent == []

    def test_invalid_settings_fall_back(self, monkeypatch) -> None:
        monkeypatch.setenv("SERVE_SPARQL_SELECTIVITY_RATIO", "0.5")
        monkeypatch.setenv("SERVE_SPARQL_SELECTIVITY_LARGE", "lots")
        assert selectivity.ratio() == 3.0 and selectivity.large() == 200_000


class TestReviewCases:
    """A condition that does not restrict every answer is never the one to start from."""

    @pytest.mark.parametrize(
        "where",
        [
            pytest.param(f"{_BIG_SIDE} FILTER NOT EXISTS {{ {_SMALL_SIDE} }}", id="not_exists"),
            pytest.param(f"{_BIG_SIDE} OPTIONAL {{ {_SMALL_SIDE} }}", id="optional"),
            pytest.param(f"{_BIG_SIDE} MINUS {{ {_SMALL_SIDE} }}", id="minus"),
            pytest.param(f"{_BIG_SIDE} FILTER (!EXISTS {{ {_SMALL_SIDE} }})", id="negated_exists"),
            pytest.param(f"{{ {_BIG_SIDE} }} UNION {{ {_SMALL_SIDE} }}", id="union_branches"),
        ],
    )
    async def test_a_small_condition_that_does_not_restrict_asks_nothing(self, small_thresholds, where) -> None:
        run, _ = _runner(_graph(big=60, small=2))
        assert await Selectivity().slow_shape(_X + f"SELECT ?h WHERE {{ {where} }}", ("s",), _bounded, run) == []

    async def test_a_small_condition_in_a_positive_exists_restricts(self, small_thresholds) -> None:
        run, _ = _runner(_graph(big=60, small=2))
        query = _X + f"SELECT ?h WHERE {{ {_BIG_SIDE} FILTER EXISTS {{ {_SMALL_SIDE} }} }}"
        (shape,) = await Selectivity().slow_shape(query, ("s",), _bounded, run)
        assert _shows_every_size(shape)

    @pytest.mark.parametrize(
        "query",
        [
            pytest.param(f"SELECT ?h WHERE {{ {_BIG_SIDE} MINUS {{ ?h ex:x ?y }} }}", id="minus"),
            pytest.param(
                f"SELECT ?h (COUNT(?t) AS ?n) WHERE {{ {_BIG_SIDE} }} GROUP BY ?h HAVING (COUNT(?t) > 1)", id="having"
            ),
        ],
    )
    def test_minus_and_having_keep_the_main_pattern(self, query: str) -> None:
        assert [c.main for c in conditions(_X + query)] == [True]

    def test_every_literal_of_a_named_entity_is_counted_with_its_condition(self) -> None:
        (c,) = conditions(_X + 'SELECT ?a WHERE { ?a ex:aboutGenre ?g . ?g ex:label "R" ; ex:kind "K" . }')
        assert '"R"' in c.body() and '"K"' in c.body()

    async def test_a_probe_cut_off_by_the_deadline_finishes_and_is_reused(self, small_thresholds) -> None:
        graph, sent, gate = _graph(big=60, small=5), [], asyncio.Event()

        async def slow(text: str) -> list[dict]:
            sent.append(text)
            await gate.wait()
            return graph_rows(graph, text)

        check = Selectivity()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(check.slow_shape(_X + _TWO, ("s",), _bounded, slow), 0.05)
        gate.set()
        await asyncio.sleep(0.05)  # the shielded reads finish and cache their counts
        assert len(await check.slow_shape(_X + _TWO, ("s",), _bounded, slow)) == 1
        assert len(sent) == 2  # each condition read once, across both questions


class TestBindingPolarity:
    """A condition restricts only if every triple it is counted with does."""

    @pytest.mark.parametrize(
        "binding",
        [
            pytest.param('FILTER NOT EXISTS { ?g ex:genreLabel "Reality" }', id="not_exists"),
            pytest.param('OPTIONAL { ?g ex:genreLabel "Reality" }', id="optional"),
            pytest.param('{ ?g ex:genreLabel "Reality" } UNION { ?g ex:genreLabel "Other" }', id="union"),
        ],
    )
    def test_a_name_outside_the_required_pattern_does_not_restrict(self, binding) -> None:
        query = _X + f"SELECT ?a WHERE {{ ?a ex:aboutGenre ?g . {binding} }}"
        (c,) = [c for c in conditions(query) if "aboutGenre" in c.body()]
        assert not c.main and not c.restricts

    def test_values_in_a_union_branch_bind_nothing(self) -> None:
        query = _X + "SELECT ?a WHERE { { VALUES ?g { d:r } } UNION { ?g ex:x ?y } ?a ex:aboutGenre ?g . }"
        assert not [c for c in conditions(query) if "aboutGenre" in c.body()]

    def test_a_name_in_the_main_pattern_restricts(self) -> None:
        (c,) = conditions(_X + 'SELECT ?a WHERE { ?a ex:aboutGenre ?g . ?g ex:genreLabel "Reality" . }')
        assert c.main and c.restricts


async def test_counts_are_off_unless_enabled(monkeypatch) -> None:
    # a count reads up to the cap of index entries on a question: not done unless switched on
    monkeypatch.delenv("SERVE_SPARQL_SELECTIVITY_ENABLED", raising=False)
    run, sent = _runner(_graph(big=60, small=5))
    assert await Selectivity().slow_shape(_X + _TWO, ("src", "g"), _bounded, run) == []
    assert sent == []
