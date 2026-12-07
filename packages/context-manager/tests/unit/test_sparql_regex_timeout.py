# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A query's REGEX runs on stored labels on the linear-time ``regex`` engine, each match time-bounded.

Overlapping alternatives (``(a|a)*b``) slip past the structural guard; a match that runs out of time
(``.*a.*b`` on a very long label) leaves the query as written, as an unreadable pattern does.
"""

from __future__ import annotations

import time

import pytest
from coa_serve.tier2.sparql.stored_labels import LabelUse, decide
from coa_serve.tier2.sparql.xpath_regex import compile_regex, search

from .test_sparql_stored_labels import _LABEL

pytestmark = pytest.mark.unit

_BACKTRACKING = [
    ("(a|a)*b", "a" * 30),
    ("(.|a)*!", "a" * 30),
    ("(\\s|\\s)*x", " " * 30),
    ("(x+x+)+y", "x" * 30),
    ("(a|aa)*c", "a" * 30),
]
_LONG = "a" * 20_000  # .*a.*b fails it in time quadratic in its length, seconds on either engine


def _rows(label: str) -> list[dict[str, str]]:
    return [{"s": f"http://example.org/e{i}", "label": label, "lang": "", "p": _LABEL} for i in range(3)]


@pytest.mark.parametrize(("pattern", "text"), _BACKTRACKING)
def test_overlapping_alternatives_fail_quickly(pattern, text) -> None:
    # microseconds on the bounded engine, or refused before it runs ((x+x+)+y)
    started = time.perf_counter()
    rx = compile_regex(pattern)
    assert rx is None or search(rx, text) is False
    assert LabelUse(_LABEL, "x", "regex_part", pattern=pattern).accepts(text, "") is False
    assert time.perf_counter() - started < 1


def test_a_match_that_runs_out_of_time_stops() -> None:
    rx = compile_regex(".*a.*b")
    assert rx is not None
    started = time.perf_counter()
    with pytest.raises(TimeoutError):
        search(rx, _LONG)
    assert time.perf_counter() - started < 1


def test_a_label_the_regex_cannot_be_read_on_leaves_the_query_as_written() -> None:
    use = LabelUse(_LABEL, "b", "regex_part", pattern=".*a.*b")
    started = time.perf_counter()
    assert decide(use, _rows(_LONG)) == ("unknown", (), "regex_timeout")
    assert time.perf_counter() - started < 1


@pytest.mark.parametrize(
    ("pattern", "text", "found"),
    [("AB.*C", "xABzzC", True), ("^ABC$", "ABC", True), ("^ABC$", "ABC\n", False), ("colou?r", "colr", False)],
)
def test_an_ordinary_pattern_is_read_as_before(pattern, text, found) -> None:
    rx = compile_regex(pattern)
    assert rx is not None
    assert search(rx, text) is found


def test_an_ordinary_regex_still_decides_on_the_stored_labels() -> None:
    use = LabelUse(_LABEL, "ABC", "regex_part", pattern="ABC")
    assert decide(use, (), [{**_rows("ABC Family")[0], "tier": "2"}])[0] == "fine"  # a whole-word label


def test_extended_flag_preserves_character_class_whitespace() -> None:
    rx = compile_regex("^ ACME [ .] $", "x")
    assert rx is not None and search(rx, "ACME.") and search(rx, "ACME ")
    assert not search(rx, " ACME.") and not search(rx, "ACME")
