# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The write checks' word comparison: inflection-aware through the Tier 1 lexicon, loud but open without it."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from unittest.mock import MagicMock

import pytest
from coa_metrics import term_matching
from coa_serve.tier1 import lexicon

pytestmark = pytest.mark.unit


def failing(*errors: Exception) -> Callable[[str, str], bool]:
    """A lexicon comparison that raises ``errors`` in turn, then the last one again."""
    queue = list(errors)

    def compare(a: str, b: str) -> bool:
        raise queue.pop(0) if len(queue) > 1 else queue[0]

    return compare


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The module's logger replaced outright: structlog caches a module logger on first use, so ``capture_logs`` here
    would bind this one and blind the captures of later test files."""
    replaced = MagicMock()
    monkeypatch.setattr(term_matching, "logger", replaced)
    return replaced


@pytest.fixture
def no_lexicon(monkeypatch: pytest.MonkeyPatch, log: MagicMock) -> Iterator[None]:
    """A lexicon whose model is not installed, as on a bundle without spaCy."""
    monkeypatch.setattr(lexicon, "same_word", failing(OSError("Can't find model 'en_core_web_sm'")))
    term_matching._report_lexicon_unavailable.cache_clear()
    yield
    term_matching._report_lexicon_unavailable.cache_clear()


def _unavailable(log: MagicMock) -> list[tuple[str, str]]:
    """The ``(error, detail)`` of each error the module logged, and nothing else logged at any level."""
    assert not log.warning.called and not log.info.called
    return [
        (c.kwargs["error"], c.kwargs["detail"])
        for c in log.error.call_args_list
        if c.args == ("term_matching_lexicon_unavailable",)
    ]


def test_same_word_with_the_lexicon_folds_inflection() -> None:
    assert term_matching.same_word("orders", "order")
    assert not term_matching.same_word("order", "customer")


def test_same_word_without_a_lexicon_compares_spelling_and_logs_one_error(log: MagicMock, no_lexicon: None) -> None:
    answers = [term_matching.same_word(a, b) for a, b in [("viewer", "viewers"), ("order", "orders")]]
    assert term_matching.same_word("reach", "reach")
    assert answers == [False, False]
    assert _unavailable(log) == [("OSError", "Can't find model 'en_core_web_sm'")]


def test_a_different_failure_of_the_same_class_is_logged_too(
    monkeypatch: pytest.MonkeyPatch, log: MagicMock, no_lexicon: None
) -> None:
    first, second = OSError("Can't find model 'en_core_web_sm'"), OSError("[E050] model is corrupt")
    monkeypatch.setattr(lexicon, "same_word", failing(first, second))
    for _ in range(3):
        term_matching.same_word("viewer", "viewers")
    assert [detail for _, detail in _unavailable(log)] == [str(first), str(second)]
