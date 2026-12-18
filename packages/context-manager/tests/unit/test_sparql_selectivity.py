# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The selectivity check: a query's conditions are counted on the source, and a large main condition asks a rewrite."""

from __future__ import annotations

import pytest
from coa_serve.tier2.sparql.selectivity import Selectivity, conditions
from rdflib import Graph

pytestmark = pytest.mark.unit

_EX = "http://example.org/ontology#"
_D = "http://example.org/data/"
_X = f"PREFIX ex: <{_EX}>\nPREFIX d: <{_D}>\n"


def _bodies(query: str) -> dict[str, bool]:
    return {c.body(): c.main for c in conditions(_X + query)}


class TestConditions:
    def test_a_constant_object_is_a_condition(self) -> None:
        assert _bodies("SELECT ?h WHERE { ?a ex:forTopic d:t1 . ?h ex:has ?a . }") == {
            f"?a <{_EX}forTopic> <{_D}t1> .": True
        }

    def test_a_name_binding_the_object_is_counted_with_it(self) -> None:
        (body,) = _bodies('SELECT ?h WHERE { ?a ex:forGenre ?g . ?g ex:genreLabel "Reality" . ?h ex:has ?a . }')
        assert body == f'?a <{_EX}forGenre> ?g . ?g <{_EX}genreLabel> "Reality" .'

    def test_a_single_values_row_binds_the_object(self) -> None:
        assert list(_bodies("SELECT ?a WHERE { VALUES ?g { d:g1 } ?a ex:forGenre ?g . }")) == [
            f"?a <{_EX}forGenre> <{_D}g1> ."
        ]

    def test_a_literal_on_the_subject_is_a_condition(self) -> None:
        assert list(_bodies('SELECT ?m WHERE { ?m ex:scheme "idfa" . }')) == [f'?m <{_EX}scheme> "idfa" .']

    def test_types_and_unbound_objects_are_not_conditions(self) -> None:
        assert _bodies("SELECT ?h WHERE { ?h a ex:Housemate ; ex:has ?a . ?a ex:score ?s . }") == {}

    def test_conditions_inside_exists_or_optional_are_not_main(self) -> None:
        query = (
            "SELECT ?h WHERE { ?a ex:forGenre d:g1 . ?h ex:has ?a . "
            "FILTER EXISTS { ?h ex:hasT ?t . ?t ex:forTopic d:t1 . } OPTIONAL { ?h ex:hasN ?n . ?n ex:forNet d:n1 . } }"
        )
        assert _bodies(query) == {
            f"?a <{_EX}forGenre> <{_D}g1> .": True,
            f"?t <{_EX}forTopic> <{_D}t1> .": False,
            f"?n <{_EX}forNet> <{_D}n1> .": False,
        }

    def test_an_unparseable_query_has_none(self) -> None:
        assert conditions("SELECT nonsense") == []


def _graph(big: int, small: int) -> Graph:
    g = Graph()
    lines = [f"d:b{i} ex:forTopic d:big ." for i in range(big)] + [
        f"d:s{i} ex:forGenre d:small ." for i in range(small)
    ]
    g.parse(data=f"@prefix ex: <{_EX}> . @prefix d: <{_D}> . " + " ".join(lines), format="turtle")
    return g


def _runner(graph: Graph):
    sent: list[str] = []

    async def run(text: str) -> list[dict]:
        sent.append(text)
        return [{k: str(v) for k, v in r.asdict().items()} for r in graph.query(text)]

    return run, sent


_TWO = (
    "SELECT ?h WHERE { ?t ex:forTopic d:big . ?h ex:hasT ?t . "
    "FILTER EXISTS { ?a ex:forGenre d:small . ?h ex:hasG ?a . } }"
)
_EXISTS = (
    "SELECT ?h WHERE { ?a ex:forGenre d:small . ?h ex:hasG ?a . "
    "FILTER EXISTS { ?h ex:hasT ?t . ?t ex:forTopic d:big . } }"
)


@pytest.fixture
def small_thresholds(monkeypatch):
    monkeypatch.setenv("SERVE_SPARQL_SELECTIVITY_ENABLED", "true")
    monkeypatch.setenv("SERVE_SPARQL_SELECTIVITY_LARGE", "20")
    monkeypatch.setenv("SERVE_SPARQL_SELECTIVITY_RATIO", "3")
    monkeypatch.setenv("SERVE_SPARQL_SELECTIVITY_CAP", "100")


class TestSlowShape:
    async def test_a_large_main_condition_next_to_a_small_one_asks_a_rewrite(self, small_thresholds) -> None:
        run, _ = _runner(_graph(big=60, small=5))
        (shape,) = await Selectivity().slow_shape(_X + _TWO, ("src", "g"), lambda t: (t, 100), run)
        assert dict((text, n) for text, n, _ in shape.sizes) == {
            f"?t <{_EX}forTopic> <{_D}big> .": 60,
            f"?a <{_EX}forGenre> <{_D}small> .": 5,
        }
        hint = shape.hint()
        assert all(text in hint and f"{n:,}" in hint for text, n, _ in shape.sizes)  # each condition and its size
        # the rewrite's safety: entities are counted distinct, and EXISTS is kept for a condition that repeats
        assert "FILTER EXISTS" in hint and "COUNT(DISTINCT)" in hint

    async def test_two_plain_joins_are_left_to_the_planner(self, small_thresholds) -> None:
        plain = "SELECT ?h WHERE { ?t ex:forTopic d:big . ?h ex:hasT ?t . ?a ex:forGenre d:small . ?h ex:hasG ?a . }"
        run, _ = _runner(_graph(big=60, small=5))
        assert await Selectivity().slow_shape(_X + plain, ("src", "g"), lambda t: (t, 100), run) == []

    async def test_a_small_plain_join_next_to_a_smaller_tested_one_is_left_to_the_planner(
        self, small_thresholds
    ) -> None:
        query = (
            "SELECT ?h WHERE { ?t ex:forTopic d:big . ?h ex:hasT ?t . ?a ex:forGenre d:small . ?h ex:hasG ?a . "
            "FILTER EXISTS { ?n ex:forNetwork d:tiny . ?h ex:hasN ?n . } }"
        )
        g = _graph(big=60, small=5)
        g.parse(
            data=f"@prefix ex: <{_EX}> . @prefix d: <{_D}> . d:n1 ex:forNetwork d:tiny . d:n2 ex:forNetwork d:tiny .",
            format="turtle",
        )
        run, _ = _runner(g)
        assert await Selectivity().slow_shape(_X + query, ("src", "g"), lambda t: (t, 100), run) == []

    async def test_a_plain_join_not_much_smaller_does_not_stop_a_rewrite_for_a_tested_small_one(
        self, small_thresholds
    ) -> None:
        query = (
            "SELECT ?h WHERE { ?t ex:forTopic d:big . ?h ex:hasT ?t . ?m ex:forMarket d:mid . ?h ex:hasM ?m . "
            "FILTER EXISTS { ?n ex:forNetwork d:tiny . ?h ex:hasN ?n . } }"
        )
        g = _graph(big=60, small=5)
        extra = [f"d:m{i} ex:forMarket d:mid ." for i in range(25)] + [
            f"d:n{i} ex:forNetwork d:tiny ." for i in range(2)
        ]
        g.parse(data=f"@prefix ex: <{_EX}> . @prefix d: <{_D}> . " + " ".join(extra), format="turtle")
        run, _ = _runner(g)  # 60 is under 3 x 25: the middle join does not let the planner skip the big one
        assert len(await Selectivity().slow_shape(_X + query, ("src", "g"), lambda t: (t, 100), run)) == 1

    async def test_the_large_condition_already_tested_per_entity_is_fine(self, small_thresholds) -> None:
        run, _ = _runner(_graph(big=60, small=5))
        assert await Selectivity().slow_shape(_X + _EXISTS, ("src", "g"), lambda t: (t, 100), run) == []

    async def test_below_the_large_threshold_or_the_ratio_or_with_a_condition_nothing_matches_nothing_is_asked(
        self, small_thresholds
    ) -> None:
        run, _ = _runner(_graph(big=15, small=1))
        assert await Selectivity().slow_shape(_X + _TWO, ("src", "g"), lambda t: (t, 100), run) == []
        run, _ = _runner(_graph(big=60, small=30))
        assert await Selectivity().slow_shape(_X + _TWO, ("src", "g"), lambda t: (t, 100), run) == []
        run, _ = _runner(_graph(big=60, small=0))  # a condition nothing matches
        assert await Selectivity().slow_shape(_X + _TWO, ("src", "g"), lambda t: (t, 100), run) == []

    async def test_counts_are_capped_and_cached(self, small_thresholds) -> None:
        run, sent = _runner(_graph(big=300, small=5))
        selectivity = Selectivity()
        (shape,) = await selectivity.slow_shape(_X + _TWO, ("src", "g"), lambda t: (t, 100), run)
        assert (f"?t <{_EX}forTopic> <{_D}big> .", 100, True) in shape.sizes
        assert "at least" in shape.hint() and "100" in shape.hint()  # the capped marker, with the cap
        await selectivity.slow_shape(_X + _TWO, ("src", "g"), lambda t: (t, 100), run)
        assert len(sent) == 2  # the second question reads both counts from the cache

    async def test_a_refused_or_failing_count_never_breaks_the_query(self, small_thresholds) -> None:
        def refuse(text: str):
            raise ValueError("denied")

        run, _ = _runner(_graph(big=60, small=5))
        assert await Selectivity().slow_shape(_X + _TWO, ("src", "g"), refuse, run) == []

        async def boom(text: str):
            raise TimeoutError

        assert await Selectivity().slow_shape(_X + _TWO, ("src", "g"), lambda t: (t, 100), boom) == []

    async def test_a_single_condition_is_never_counted(self, small_thresholds) -> None:
        run, sent = _runner(_graph(big=60, small=5))
        assert (
            await Selectivity().slow_shape(
                _X + "SELECT ?t WHERE { ?t ex:forTopic d:big . }", ("s",), lambda t: (t, 1), run
            )
            == []
        )
        assert sent == []

    def test_invalid_settings_fall_back(self, monkeypatch) -> None:
        from coa_serve.tier2.sparql import selectivity

        monkeypatch.setenv("SERVE_SPARQL_SELECTIVITY_RATIO", "0.5")
        monkeypatch.setenv("SERVE_SPARQL_SELECTIVITY_LARGE", "lots")
        assert selectivity.ratio() == 3.0 and selectivity.large() == 200_000


class TestReviewCases:
    """A condition that does not restrict every answer is never the one to start from."""

    @pytest.mark.parametrize(
        "small_side",
        [
            "FILTER NOT EXISTS { ?a ex:forGenre d:small . ?h ex:hasG ?a . }",
            "OPTIONAL { ?a ex:forGenre d:small . ?h ex:hasG ?a . }",
            "MINUS { ?a ex:forGenre d:small . ?h ex:hasG ?a . }",
            "FILTER (!EXISTS { ?a ex:forGenre d:small . ?h ex:hasG ?a . })",
        ],
    )
    async def test_negated_optional_or_subtracted_small_conditions_ask_nothing(
        self, small_thresholds, small_side
    ) -> None:
        run, _ = _runner(_graph(big=60, small=2))
        query = _X + f"SELECT ?h WHERE {{ ?t ex:forTopic d:big . ?h ex:hasT ?t . {small_side} }}"
        assert await Selectivity().slow_shape(query, ("s",), lambda t: (t, 100), run) == []

    async def test_union_branches_ask_nothing(self, small_thresholds) -> None:
        run, _ = _runner(_graph(big=60, small=2))
        big, small = "?t ex:forTopic d:big . ?h ex:hasT ?t .", "?a ex:forGenre d:small . ?h ex:hasG ?a ."
        query = _X + f"SELECT ?h WHERE {{ {{ {big} }} UNION {{ {small} }} }}"
        assert await Selectivity().slow_shape(query, ("s",), lambda t: (t, 100), run) == []

    async def test_a_small_condition_in_a_positive_exists_restricts(self, small_thresholds) -> None:
        run, _ = _runner(_graph(big=60, small=2))
        big, small = "?t ex:forTopic d:big . ?h ex:hasT ?t .", "?a ex:forGenre d:small . ?h ex:hasG ?a ."
        query = _X + f"SELECT ?h WHERE {{ {big} FILTER EXISTS {{ {small} }} }}"
        (shape,) = await Selectivity().slow_shape(query, ("s",), lambda t: (t, 100), run)
        hint = shape.hint()
        assert all(text in hint and f"{n:,}" in hint for text, n, _ in shape.sizes)  # each condition and its size

    def test_minus_and_having_keep_the_main_pattern(self) -> None:
        minus = _X + "SELECT ?h WHERE { ?t ex:forTopic d:big . ?h ex:hasT ?t . MINUS { ?h ex:x ?y } }"
        body = "?t ex:forTopic d:big . ?h ex:hasT ?t ."
        having = _X + f"SELECT ?h (COUNT(?t) AS ?n) WHERE {{ {body} }} GROUP BY ?h HAVING (COUNT(?t) > 1)"
        assert [c.main for c in conditions(minus)] == [True]
        assert [c.main for c in conditions(having)] == [True]

    def test_every_literal_of_a_named_entity_is_counted_with_its_condition(self) -> None:
        (c,) = conditions(_X + 'SELECT ?a WHERE { ?a ex:forGenre ?g . ?g ex:label "R" ; ex:kind "K" . }')
        assert '"R"' in c.body() and '"K"' in c.body()

    async def test_a_probe_cut_off_by_the_deadline_finishes_and_is_reused(self, small_thresholds) -> None:
        import asyncio

        graph, sent, gate = _graph(big=60, small=5), [], asyncio.Event()

        async def slow(text: str) -> list[dict]:
            sent.append(text)
            await gate.wait()
            return [{k: str(v) for k, v in r.asdict().items()} for r in graph.query(text)]

        selectivity = Selectivity()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(selectivity.slow_shape(_X + _TWO, ("s",), lambda t: (t, 100), slow), 0.05)
        gate.set()
        await asyncio.sleep(0.05)  # the shielded reads finish and cache their counts
        assert len(await selectivity.slow_shape(_X + _TWO, ("s",), lambda t: (t, 100), slow)) == 1
        assert len(sent) == 2  # each condition read once, across both questions


class TestBindingPolarity:
    """A condition restricts only if every triple it is counted with does."""

    @pytest.mark.parametrize(
        "binding",
        [
            'FILTER NOT EXISTS { ?g ex:genreLabel "Reality" }',
            'OPTIONAL { ?g ex:genreLabel "Reality" }',
            '{ ?g ex:genreLabel "Reality" } UNION { ?g ex:genreLabel "Other" }',
        ],
    )
    def test_a_name_outside_the_required_pattern_does_not_restrict(self, binding) -> None:
        (c,) = [
            c for c in conditions(_X + f"SELECT ?a WHERE {{ ?a ex:forGenre ?g . {binding} }}") if "forGenre" in c.body()
        ]
        assert not c.main and not c.restricts

    def test_values_in_a_union_branch_bind_nothing(self) -> None:
        query = _X + "SELECT ?a WHERE { { VALUES ?g { d:r } } UNION { ?g ex:x ?y } ?a ex:forGenre ?g . }"
        assert not [c for c in conditions(query) if "forGenre" in c.body()]

    def test_a_name_in_the_main_pattern_restricts(self) -> None:
        (c,) = conditions(_X + 'SELECT ?a WHERE { ?a ex:forGenre ?g . ?g ex:genreLabel "Reality" . }')
        assert c.main and c.restricts


async def test_counts_are_off_unless_enabled(monkeypatch) -> None:
    # a count reads up to the cap of index entries on a question: not done unless switched on
    monkeypatch.delenv("SERVE_SPARQL_SELECTIVITY_ENABLED", raising=False)
    run, sent = _runner(_graph(big=60, small=5))
    assert await Selectivity().slow_shape(_X + _TWO, ("src", "g"), lambda t: (t, 100), run) == []
    assert sent == []
