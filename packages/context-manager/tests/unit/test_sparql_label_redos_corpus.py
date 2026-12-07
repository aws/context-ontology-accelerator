# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A query's REGEX over stored labels finishes within its bound: per match (``MATCH_TIMEOUT_S``) and per decision
over all of a name's labels (``DECISION_TIMEOUT_S``). A decision that runs out of time leaves the query as written.
"""

from __future__ import annotations

import contextlib
import time

import pytest
from coa_serve.tier2.sparql import xpath_regex
from coa_serve.tier2.sparql.name_lookup import NameLookup
from coa_serve.tier2.sparql.stored_labels import MAX_LOOKUPS, LabelUse, decide, label_uses
from coa_serve.tier2.sparql.xpath_regex import compile_regex, search, spelled_name

from .test_sparql_stored_labels import _LABEL, _X, _tbox

pytestmark = pytest.mark.unit

# Patterns that backtrack on a failing match: overlapping alternatives, two open repeats, bounded counts.
_PATTERNS = [
    "(a|a)*b",
    "(a|aa)*b",
    "(.|a)*!",
    "(\\s|\\s)*x",
    "(ab|ab)*c",
    "(a|a){0,100}b",
    ".*a.*b",
    "[a-z]*[a-z]*!",
    "(.|.)(.|.)(.|.)(.|.)(.|.)(.|.)(.|.)(.|.)(.|.)(.|.)(.|.)(.|.)(.|.)(.|.)(.|.)(.|.)[0-9]q",
    "(x+x+)+y",
    "(a*)*b",
    "^(a|a)*$",
]
_TEXTS = ["a" * 40 + "#", "a" * 300, " " * 300, "ab" * 150, "x" * 300]
_NEAR_THE_MATCH_BOUND = "ba" * 90 + "x"  # .*.*b$ fails this in about ten milliseconds: under MATCH_TIMEOUT_S


def _rows(label: str, n: int, *, tier: str | None = None) -> list[dict[str, str]]:
    extra = {} if tier is None else {"tier": tier}
    return [{"s": f"http://example.org/e{i}", "label": label, "lang": "", "p": _LABEL, **extra} for i in range(n)]


def _bounded(seconds: float):
    started = time.perf_counter()

    def within() -> bool:
        took = time.perf_counter() - started
        assert took < seconds, f"took {took:.2f} s, bound {seconds} s"
        return True

    return within


@pytest.mark.parametrize("flags", ["", "i"])
@pytest.mark.parametrize("pattern", _PATTERNS)
def test_every_pattern_is_refused_or_each_match_stops_in_time(pattern, flags) -> None:
    within = _bounded(1.0)
    rx = compile_regex(pattern, flags)
    use = LabelUse(_LABEL, "b", "regex_part", pattern=pattern, flags=flags)
    for text in _TEXTS:
        with contextlib.suppress(TimeoutError):  # a match that runs out of time is the bound working
            assert rx is None or search(rx, text) in (True, False)
            use.accepts(text, "")
    assert within()


@pytest.mark.parametrize("pattern", _PATTERNS)
def test_reading_what_a_pattern_spells_stops_in_time(pattern) -> None:
    within = _bounded(1.0)
    spelled_name(pattern)
    spelled_name(pattern, "i")
    assert within()


def test_one_query_with_every_regex_is_read_in_time() -> None:
    filters = " ".join(f'FILTER(REGEX(?l, "{p.replace(chr(92), chr(92) * 2)}"))' for p in _PATTERNS)
    within = _bounded(2.0)
    uses = label_uses(_X + f"SELECT ?n WHERE {{ ?n ex:networkLabel ?l . {filters} }}", {_LABEL})
    assert len(uses) <= MAX_LOOKUPS
    assert within()


def test_many_labels_that_each_stop_short_of_the_match_bound_still_end_the_decision_in_time() -> None:
    use = LabelUse(_LABEL, "b", "regex_part", pattern=".*.*b$")
    within = _bounded(1.0)
    verdict = decide(use, _rows(_NEAR_THE_MATCH_BOUND, 200), _rows(_NEAR_THE_MATCH_BOUND, 200, tier="2"))
    assert within()
    assert verdict == ("unknown", (), "regex_timeout")


def test_a_decision_bound_spent_stops_the_next_match_at_once() -> None:
    rx = compile_regex("abc")
    assert rx is not None
    with xpath_regex.time_budget(0.0), pytest.raises(TimeoutError):
        search(rx, "abc")
    assert search(rx, "abc") is True  # the bound is the decision's only


def test_an_inner_bound_never_extends_the_outer_one() -> None:
    rx = compile_regex("abc")
    assert rx is not None
    with xpath_regex.time_budget(0.0), xpath_regex.time_budget(60.0), pytest.raises(TimeoutError):
        search(rx, "abc")


def test_an_ordinary_decision_is_unchanged_by_the_bound() -> None:
    use = LabelUse(_LABEL, "ABC", "regex_part", pattern="ABC")
    assert decide(use, (), _rows("ABC Family", 3, tier="2"))[0] == "fine"


async def test_five_slow_regex_names_in_one_query_end_the_label_check_in_time() -> None:
    patterns = [".*.*b$", ".*.*bab$", ".*.*abab$", ".*.*babab$", ".*.*ababab$"]
    filters = " ".join(f'FILTER(REGEX(?l, "{p}"))' for p in patterns)
    query = _X + f"SELECT ?n WHERE {{ ?n a ex:Network ; ex:networkLabel ?l . {filters} }}"

    async def run(_text: str):
        return _rows(_NEAR_THE_MATCH_BOUND, 200)

    assert [u.how for u in label_uses(query, {_LABEL})] == ["regex_part"] * MAX_LOOKUPS
    within = _bounded(3.0)
    await NameLookup().mislabeled(query, _tbox(), frozenset(), ("s", "g"), lambda t: (t, 10_000), run)
    assert within()
