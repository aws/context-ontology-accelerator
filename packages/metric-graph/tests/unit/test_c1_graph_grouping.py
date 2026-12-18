# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Grouped and negated segment conditions on the graph engine.

- Q1 "By DMA, how many housemates have YouStream above 0.5 and comedy above 0.5 but not news above 0.5?"
  = Hill Country 1, Lakeside 2, Metro East 2, Metro West 1: NOT with a split by a dimension, today refused as
  "OR or NOT on grouped member counts is not served" (measure_runtime.py).
- Q2 "How many housemates have YouStream above 0.8 or sports above 0.5 but not news above 0.5?" = 15:
  '(A or B) and not C', one level of grouping, today refused by the flat-group rule (request_validation.py).

Every expected value is also computed here straight from the demo's data.json (an oracle independent of the engine)
and must equal the coa-dev value.

The grouped request shape is the one in the grouping contract note (v1): one optional ``segmentGroups`` member,
``[{logic: AND|OR, segments: [...]}]``, one level, typed
group refusals. Only ``grouped()`` builds it, and ``Q2_WIRE`` is the note's section 2 JSON as the graph engine takes
it (a graph call names no entity: the validator's copy adds the catalog's, request_admission.shared_call).
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path

import pytest

from coa_metric_graph import measure_catalog, measure_runtime
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_runtime import compile_measure
from coa_metric_graph.models import AdmissionError

pytestmark = pytest.mark.unit

AFFINITY = Path(__file__).resolve().parents[2] / "demo" / "affinity"
PROTOTYPE = AFFINITY / "prototype"
DATA = json.loads((AFFINITY / "data.json").read_text())
ID = "https://example.test/affinity/id/"
SCHEMA = "https://example.test/affinity/schema/"
HALF = '"0.5"^^<http://www.w3.org/2001/XMLSchema#decimal>'
BY_DMA = [{"field": "housemates.dma"}]


def segment(kind: str, target: str, min_score: float, *, exclude: bool = False) -> dict[str, object]:
    condition: dict[str, object] = {
        "segment": f"{kind}Affinity",
        "params": {kind: f"{ID}{kind}/{target}", "minScore": min_score},
    }
    return {**condition, "polarity": "exclude"} if exclude else condition


YOUSTREAM_05, COMEDY_05 = segment("app", "youstream", 0.5), segment("genre", "comedy", 0.5)
YOUSTREAM_08, SPORTS_05 = segment("app", "youstream", 0.8), segment("genre", "sports", 0.5)
NOT_NEWS_05 = segment("genre", "news", 0.5, exclude=True)


def grouped(
    group: list[dict[str, object]], *rest: dict[str, object], group_logic: str = "OR", logic: str = "AND"
) -> dict[str, object]:
    """'(group[0] <group_logic> group[1] ...) <logic> rest...': the note's segmentGroups shape (section 2)."""
    return {"segmentLogic": logic, "segments": list(rest), "segmentGroups": [{"logic": group_logic, "segments": group}]}


# The contract note's section 2 JSON for C1 Q2, without the entity a graph call does not name.
Q2_WIRE = {
    "metrics": ["member_count"],
    "segmentLogic": "AND",
    "segments": [
        {
            "segment": "genreAffinity",
            "polarity": "exclude",
            "params": {"genre": "https://example.test/affinity/id/genre/news", "minScore": 0.5},
        }
    ],
    "segmentGroups": [
        {
            "logic": "OR",
            "segments": [
                {
                    "segment": "appAffinity",
                    "params": {"app": "https://example.test/affinity/id/app/youstream", "minScore": 0.8},
                },
                {
                    "segment": "genreAffinity",
                    "params": {"genre": "https://example.test/affinity/id/genre/sports", "minScore": 0.5},
                },
            ],
        }
    ],
}


def run(request: dict[str, object]) -> dict:
    files = (PROTOTYPE / name for name in ("segments.yaml", "sources.json", "measures.json"))
    return measure_runtime.execute_measure(*files, request)


def _above(housemate: dict, kind: str, target: str, threshold: float) -> bool:
    """A score strictly above the threshold; a housemate with no score for the target is not above it."""
    score = housemate["scores"].get(kind, {}).get(target)
    return score is not None and Decimal(score) > Decimal(str(threshold))


def _oracle_q1() -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in DATA.values():
        both = _above(item, "app", "youstream", 0.5) and _above(item, "genre", "comedy", 0.5)
        if both and not _above(item, "genre", "news", 0.5):
            counts[item["dma"]] = counts.get(item["dma"], 0) + 1
    return counts


def _oracle_q2() -> int:
    return sum(
        1
        for item in DATA.values()
        if (_above(item, "app", "youstream", 0.8) or _above(item, "genre", "sports", 0.5))
        and not _above(item, "genre", "news", 0.5)
    )


def _oracle_a_and_not_b_or_c() -> int:
    """The note's served example '(A and not B) or C': (YouStream > 0.8 and not news > 0.5) or sports > 0.5."""
    return sum(
        1
        for item in DATA.values()
        if (_above(item, "app", "youstream", 0.8) and not _above(item, "genre", "news", 0.5))
        or _above(item, "genre", "sports", 0.5)
    )


def _groups(result: dict) -> dict[str, int]:
    assert result["status"] == "ok", result
    return {group["key"]: group["value"] for group in result["groups"]}


class TestTheOracle:
    """The data says what coa-dev measured, before any engine is asked."""

    def test_q1_by_dma(self):
        assert _oracle_q1() == {"Hill Country": 1, "Lakeside": 2, "Metro East": 2, "Metro West": 1}

    def test_q2(self):
        assert _oracle_q2() == 15


class TestQ1NotWithASplit:
    def test_and_not_by_dma_is_answered(self):
        request = {
            "segments": [YOUSTREAM_05, COMEDY_05, NOT_NEWS_05],
            "segmentLogic": "AND",
            "metrics": ["member_count"],
            "groupBy": BY_DMA,
        }
        assert _groups(run(request)) == _oracle_q1()

    def test_the_same_not_without_the_split_still_answers(self):
        """Today's behaviour, kept: the ungrouped count of Q1's condition is the sum of its groups."""
        request = {
            "segments": [YOUSTREAM_05, COMEDY_05, NOT_NEWS_05],
            "segmentLogic": "AND",
            "metrics": ["member_count"],
        }
        result = run(request)
        assert (result["status"], result.get("value")) == ("ok", sum(_oracle_q1().values()))


class TestQ2OneLevelOfGrouping:
    def test_the_helper_builds_the_notes_q2_call(self):
        assert {**grouped([YOUSTREAM_08, SPORTS_05], NOT_NEWS_05), "metrics": ["member_count"]} == Q2_WIRE

    def test_the_notes_q2_call_is_answered(self):
        result = run(Q2_WIRE)
        assert (result["status"], result.get("value")) == ("ok", _oracle_q2())

    def test_a_and_not_b_or_c_is_answered(self):
        """The note's second served example: B excluded inside an AND group that has A, under a top-level OR."""
        request = grouped([YOUSTREAM_08, NOT_NEWS_05], SPORTS_05, group_logic="AND", logic="OR")
        result = run({**request, "metrics": ["member_count"]})
        assert (result["status"], result.get("value")) == ("ok", _oracle_a_and_not_b_or_c())

    def test_a_or_b_and_not_c_is_answered(self):
        result = run({**grouped([YOUSTREAM_08, SPORTS_05], NOT_NEWS_05), "metrics": ["member_count"]})
        assert (result["status"], result.get("value")) == ("ok", _oracle_q2())

    def test_a_or_b_and_not_c_by_dma(self):
        """Q2 by DMA = Hill Country 4, Lakeside 5, Metro East 3, Metro West 3, as on SQL (reconcile)."""
        result = run(
            {**grouped([YOUSTREAM_08, SPORTS_05], NOT_NEWS_05), "metrics": ["member_count"], "groupBy": BY_DMA}
        )
        assert _groups(result) == {"Hill Country": 4, "Lakeside": 5, "Metro East": 3, "Metro West": 3}
        assert sum(_groups(result).values()) == _oracle_q2()

    def test_the_sql_sides_a_and_not_b_or_c_call_is_the_same_18(self):
        """Cross-check with the SQL route's call: sports > 0.5 OR (YouStream > 0.8 AND NOT YouStream TV > 0.8).

        A = 9, B = 8, C = 14 housemates (strict >), 18 in all, on both workspaces.
        """
        call = grouped(
            [YOUSTREAM_08, segment("app", "youstream_tv", 0.8, exclude=True)], SPORTS_05, group_logic="AND", logic="OR"
        )
        result = run({**call, "metrics": ["member_count"]})
        assert (result["status"], result.get("value")) == ("ok", 18)

    def test_the_grouped_members_read_lists_exactly_the_counted_housemates(self):
        result = run({**grouped([YOUSTREAM_08, SPORTS_05], NOT_NEWS_05), "read": "members", "maxMembers": 40})
        assert result["status"] == "ok" and len(result["members"]) == _oracle_q2()


class TestRefusedByName:
    """The note's typed refusals that a graph read can reach; each is refused before any query runs."""

    def _refused(self, request: dict[str, object]) -> tuple[str, str]:
        result = run({**request, "metrics": ["member_count"]})
        return result["status"], result.get("code")

    def test_a_group_carrying_groups_is_nesting(self):
        request = grouped([YOUSTREAM_08, SPORTS_05], NOT_NEWS_05)
        request["segmentGroups"][0]["segmentGroups"] = [{"logic": "AND", "segments": [YOUSTREAM_05, COMEDY_05]}]
        assert self._refused(request) == ("refused", "unsupported_composition")  # nesting

    def test_a_segment_carrying_segments_is_nesting(self):
        bracket = {**YOUSTREAM_08, "logic": "AND", "segments": [COMEDY_05]}
        assert self._refused(grouped([bracket, SPORTS_05], NOT_NEWS_05)) == (
            "refused",
            "unsupported_composition",
        )  # nesting

    def test_an_exclusion_on_an_or_level_is_refused(self):
        """'not A or (B and C)': an excluded segment needs an AND level."""
        request = grouped([YOUSTREAM_05, COMEDY_05], NOT_NEWS_05, group_logic="AND", logic="OR")
        assert self._refused(request) == ("refused", "unsupported_feature")

    def test_a_group_of_exclusions_alone_is_refused(self):
        """An AND group of only excluded segments has no positive item."""
        request = grouped(
            [NOT_NEWS_05, segment("genre", "comedy", 0.5, exclude=True)], SPORTS_05, group_logic="AND", logic="OR"
        )
        assert self._refused(request) == ("refused", "unsupported_feature")


class TestTheGraphReadKeepsTheExclusionRuleOnItsOwn:
    """measure_catalog.segment_combination refuses an exclusion off an AND level itself, whatever admitted it.

    The shared validator refuses these first, so no request reaches this check; it is called directly here.
    """

    def _combined(self, request: dict[str, object]) -> tuple[int, ...]:
        _, _, _, excluded = measure_catalog.segment_combination(request, 8)
        return excluded

    def test_the_notes_q2_call_has_its_one_exclusion(self):
        assert self._combined(Q2_WIRE) == (0,)

    @pytest.mark.parametrize(
        "request_",
        [
            grouped([SPORTS_05, NOT_NEWS_05], YOUSTREAM_08),  # an excluded segment inside an OR group
            grouped(
                [NOT_NEWS_05, segment("genre", "comedy", 0.5, exclude=True)], SPORTS_05, group_logic="AND", logic="OR"
            ),
        ],
        ids=["excluded-in-an-or-group", "a-group-of-exclusions-alone"],
    )
    def test_an_exclusion_off_an_and_level_is_refused(self, request_):
        with pytest.raises(AdmissionError) as caught:
            self._combined(request_)
        assert caught.value.payload.code == "unsupported_feature"


Q1_BY_DMA = {
    "segments": [YOUSTREAM_05, COMEDY_05, NOT_NEWS_05],
    "segmentLogic": "AND",
    "metrics": ["member_count"],
    "groupBy": BY_DMA,
}


def _compiled(request: dict[str, object]):
    files = (PROTOTYPE / name for name in ("segments.yaml", "sources.json", "measures.json"))
    return compile_measure(*files, request)


def _oracle_or_by_dma() -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in DATA.values():
        if _above(item, "app", "youstream", 0.8) or _above(item, "genre", "sports", 0.5):
            counts[item["dma"]] = counts.get(item["dma"], 0) + 1
    return counts


class TestFlatOrWithASplit:
    def test_a_flat_or_by_dma_is_answered(self):
        """Refused before ("OR or NOT on grouped member counts"); C1 serves OR with a split by the same EXISTS form."""
        request = {
            "segments": [YOUSTREAM_08, SPORTS_05],
            "segmentLogic": "OR",
            "metrics": ["member_count"],
            "groupBy": BY_DMA,
        }
        assert _groups(run(request)) == _oracle_or_by_dma()


def _open(var: str) -> str:
    """The opening of the EXISTS body anchored on ``var``, the segment's first helper (``?c0_v0``, ``?t_c2_v0``)."""
    return r"\{ \?member <[^>]+> \?" + var + r" \."


def _exists(var: str) -> str:
    """One whole EXISTS body: parameters are rendered in place, so a body holds no nested braces."""
    return r"EXISTS " + _open(var) + r"[^{}]*\}"


def _reword(query: str, before: str, var: str, after: str) -> str:
    """Replace the ``before`` keyword ahead of ``var``'s EXISTS body with ``after``."""
    return re.sub(re.escape(before) + " (" + _open(var) + ")", after.replace("\\", r"\\") + r" \1", query)


GUARD_MUTATIONS = {
    "the grouped side drops the exclusion": lambda q: _reword(q, "FILTER NOT EXISTS", "c2_v0", "FILTER EXISTS"),
    "a total drops the exclusion": lambda q: _reword(q, "FILTER NOT EXISTS", "t_c2_v0", "FILTER EXISTS"),
    "a positive segment is negated": lambda q: _reword(q, "FILTER EXISTS", "c0_v0", "FILTER NOT EXISTS"),
    "the excluded segment is removed": lambda q: re.sub(r"FILTER NOT " + _exists("c2_v0") + " ", "", q),
    "a value differs on the grouped side": lambda q: q.replace(
        "<" + ID + "genre/news>", "<" + ID + "genre/sports>", 3
    ).replace("<" + ID + "genre/sports>", "<" + ID + "genre/news>", 2),
    "a segment is correlated on the group": lambda q: q.replace(
        f"?member <{SCHEMA}appAffinity> ?c0_v0 .",
        f"?member <{SCHEMA}appAffinity> ?c0_v0 . ?member <{SCHEMA}dma> ?d .",
    ),
    "an outer filter is added": lambda q: q.replace(
        "?member <https://example.test/affinity/schema/dma> ?d .",
        '?member <https://example.test/affinity/schema/dma> ?d . FILTER (?d != "Lakeside")',
    ),
    "two AND-ed segments become an OR": lambda q: re.sub(
        r"FILTER (" + _exists("c0_v0") + r") FILTER (" + _exists("c1_v0") + ")", r"FILTER (\1 || \2)", q
    ),
    "a segment nests an EXISTS": lambda q: q.replace(
        f"FILTER (isNumeric(?c0_v4) && ?c0_v4 > {HALF}) }}",
        f"FILTER (isNumeric(?c0_v4) && ?c0_v4 > {HALF}) FILTER EXISTS {{ ?member ?p ?o }} }}",
    ),
}  # fmt: skip


class TestTheGuardKeepsTheShape:
    """The EXISTS form of a grouped member count is admitted only as the spec renders it (measure_guard)."""

    def test_the_compiled_q1_passes_its_own_guard(self):
        item = _compiled(Q1_BY_DMA)
        guard_measure_query(item.query, item.spec, item.source)
        assert "FILTER NOT EXISTS" in item.query

    @pytest.mark.parametrize("name", sorted(GUARD_MUTATIONS))
    def test_a_tampered_query_is_refused(self, name):
        item = _compiled(Q1_BY_DMA)
        query = GUARD_MUTATIONS[name](item.query)
        assert query != item.query, "the mutation must change the query"
        with pytest.raises(AdmissionError) as caught:
            guard_measure_query(query, item.spec, item.source)
        assert caught.value.payload.stage == "guard"

    def test_a_flat_and_by_dma_keeps_its_inline_form(self):
        """Flat AND without exclusion renders exactly as before (inline), so its SPARQL is unchanged."""
        item = _compiled(
            {
                "segments": [YOUSTREAM_05, COMEDY_05],
                "segmentLogic": "AND",
                "metrics": ["member_count"],
                "groupBy": BY_DMA,
            }
        )
        assert "EXISTS" not in item.query


TWO_GROUPS = {
    "metrics": ["member_count"],
    "segmentLogic": "AND",
    "segments": [],
    "segmentGroups": [
        {"logic": "OR", "segments": [YOUSTREAM_08, SPORTS_05]},
        {"logic": "OR", "segments": [COMEDY_05, segment("genre", "drama", 0.5)]},
    ],
}


def _body(query: str, index: int) -> str:
    """The k-th segment's EXISTS body text, exactly as compiled."""
    match = re.search(_exists(f"c{index}_v0"), query)
    assert match is not None
    return match.group(0)


def _swap(query: str, left: int, right: int) -> str:
    a, b = _body(query, left), _body(query, right)
    return query.replace(a, "\0").replace(b, a).replace("\0", b)


GROUPED_MUTATIONS = {
    "two groups exchange a member": (TWO_GROUPS, lambda q: _swap(q, 1, 2)),
    "two groups merge into one OR": (TWO_GROUPS, lambda q: q.replace("})\n    FILTER (EXISTS", "} || EXISTS", 1)),
    "a group's OR becomes AND": (
        TWO_GROUPS,
        lambda q: _reword(q, "} || EXISTS", "c1_v0", "} && EXISTS"),
    ),
    "the exclusion moves into the group": (
        Q2_WIRE,
        lambda q: _reword(q.replace("FILTER NOT EXISTS", "FILTER EXISTS"), "|| EXISTS", "c2_v0", "|| NOT EXISTS"),
    ),
    "the exclusion is dropped": (Q2_WIRE, lambda q: q.replace("FILTER NOT EXISTS", "FILTER EXISTS")),
    "a group member is dropped": (Q2_WIRE, lambda q: q.replace(" || " + _body(q, 2), "")),
    "a group member is negated": (
        Q2_WIRE,
        lambda q: _reword(q, "|| EXISTS", "c2_v0", "|| NOT EXISTS"),
    ),
}


class TestTheGuardKeepsTheGrouping:
    """A grouped call's query is admitted only with the spec's grouping: no regrouping, no moved exclusion."""

    @pytest.mark.parametrize("request_", [Q2_WIRE, TWO_GROUPS], ids=["q2", "two-groups"])
    def test_each_grouped_query_passes_its_own_guard(self, request_):
        item = _compiled(request_)
        guard_measure_query(item.query, item.spec, item.source)

    @pytest.mark.parametrize("name", sorted(GROUPED_MUTATIONS))
    def test_a_regrouped_or_tampered_query_is_refused(self, name):
        request_, mutate = GROUPED_MUTATIONS[name]
        item = _compiled(request_)
        query = mutate(item.query)
        assert query != item.query, "the mutation must change the query"
        with pytest.raises(AdmissionError) as caught:
            guard_measure_query(query, item.spec, item.source)
        assert caught.value.payload.stage == "guard"

    def test_two_groups_answer_their_oracle(self):
        expected = sum(
            1
            for item in DATA.values()
            if (_above(item, "app", "youstream", 0.8) or _above(item, "genre", "sports", 0.5))
            and (_above(item, "genre", "comedy", 0.5) or _above(item, "genre", "drama", 0.5))
        )
        result = run(TWO_GROUPS)
        assert (result["status"], result.get("value")) == ("ok", expected)
