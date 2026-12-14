# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed Tier 1 never corrects spelling: a misspelled value, trigger word or metric name declines.

The governed route is deterministic. A word that is not a stored value, one of its authored labels, a preset or
trigger word, or a metric's name or synonym names nothing, however near it is to one that does. The remedy is
authoring the spelling (``skos:altLabel`` / ``valueSynonyms`` on a value, ``synonyms`` / ``triggers`` / ``presets``
on a segment, ``synonyms`` on a metric); the second half of this file shows it works. A legacy (metric-store)
metric's name or synonym is the one exception: the legacy resolver still accepts a near miss (a typo, plural or
abbreviation) below confidence 1.0.

Every question goes through the real governed route over the fictional matrix catalog, under both registration orders,
read by the deterministic matcher, by the model matcher (a stand-in model proposes the CORRECTED reading, and the real
grounder must reject it), and by the cascade of the two.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from coa_serve.tier1.matcher.cascade import CascadeMatcher
from coa_serve.tier1.matcher.llm import LLMMatcher
from coa_serve.tier1.matcher.spacy import SpacyMatcher

from . import tier1_matrix_fixtures as fixtures
from .test_tier1_resolution_matrix import (
    EVERY,
    _c,
    _check,
    _Proposes,
    genre,
    hobby,
    measured,
    members,
    publisher,
    resolve,
    topic,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

READINGS = ("spacy", "model", "cascade")


NORTH = {"dimension": "market", "value": "Northland"}  # a catalog value the question names rightly: the model is asked


@dataclass(frozen=True)
class Misspelt:
    """A question with one misspelt word and the intent a model proposes after silently correcting it."""

    name: str
    question: str
    corrected: dict[str, Any]
    words: tuple[str, ...]  # the question's words the deterministic reason may name as the unrecognised term
    model_says: str  # what the grounder's reason must say when the model proposes the corrected reading


def _intent(*conditions: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return {"conditions": list(conditions), "member_filters": [NORTH], **kw}


MISSPELT = [
    Misspelt(
        "value-one-letter-missing",
        "members in Northland who love Mystry",
        _intent(_c("genreInterest", {"genre": "Mystery"}, preset="love")),
        ("mystry",),
        "not a known",
    ),
    Misspelt(
        "value-letters-swapped",
        "members in Northland who love Mistery",
        _intent(_c("genreInterest", {"genre": "Mystery"}, preset="love")),
        ("mistery",),
        "not a known",
    ),
    Misspelt(
        "second-hop-value-one-letter-missing",
        "members in Northland who like Pottry",
        _intent(_c("hobbyInterest", {"hobby": "Pottery"}, preset="like")),
        ("pottry",),
        "not a known",
    ),
    Misspelt(
        "multi-word-value-one-letter-missing",
        "members in Northland who love Blue Lntern Books",
        _intent(_c("publisherInterest", {"publisher": "Blue Lantern Books"}, preset="love")),
        ("blue", "lntern"),
        "not a known",
    ),
    Misspelt(
        "preset-word-transposed",
        "members in Northland who lvoe Mystery",
        _intent(_c("genreInterest", {"genre": "Mystery"}, preset="love")),
        ("lvoe",),
        "preset",
    ),
    Misspelt(
        "metric-name-letters-swapped",
        "average visist for members in Northland",
        _intent(_c("average_visits")),
        ("average", "visist"),
        "does not name",
    ),
    Misspelt(
        "metric-synonym-one-letter-missing",
        "mean vists for members in Northland",
        _intent(_c("average_visits")),
        ("mean", "vists"),
        "does not name",
    ),
]


def _matcher(reading: str, intent: dict[str, Any]) -> Any:
    if reading == "spacy":
        return SpacyMatcher()
    model = LLMMatcher(_Proposes(intent))
    return model if reading == "model" else CascadeMatcher(SpacyMatcher(), model)


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("reading", READINGS)
@pytest.mark.parametrize("case", MISSPELT, ids=[c.name for c in MISSPELT])
async def test_a_misspelling_declines_and_names_the_unrecognised_term(
    case: Misspelt, reading: str, reverse: bool
) -> None:
    got = await resolve(case.question, reverse=reverse, matcher=_matcher(reading, case.corrected))
    assert got.call is None, f"a misspelling was answered: {got.call}"
    assert got.sent == [], "a declined question sent a call"
    reason = got.reason.lower()
    if reading in ("spacy", "cascade"):
        assert "unrecognised" in reason and any(w in reason for w in case.words), got.reason
    if reading in ("model", "cascade"):
        assert case.model_says in reason, got.reason
        if case.model_says == "not a known":  # a value: the reason names the question's own unrecognised word
            assert any(f"unrecognised word '{w}'" in reason for w in case.words), got.reason


# --- the remedy: the spelling authored on the catalog resolves --------------------------------------------------------


def _with_authored(monkeypatch: pytest.MonkeyPatch, reverse: bool) -> Any:
    """The matrix catalog with the misspellings above authored as variants, the ways a catalog author would."""
    monkeypatch.setattr(fixtures, "GENRE_SYNONYMS", {**fixtures.GENRE_SYNONYMS, "mystry": "Mystery"})
    monkeypatch.setattr(
        fixtures, "PUBLISHER_SHORT", {**fixtures.PUBLISHER_SHORT, "BlueLanternBooks": ("BLB", "Blue Lntern Books")}
    )
    monkeypatch.setitem(fixtures.LEVELS, "lvoe", fixtures.LEVELS["love"])
    metrics = tuple(
        {**m, "aiContext": {"synonyms": [*m.get("aiContext", {}).get("synonyms", []), "mean vists"]}}
        if m["name"] == "average_visits"
        else m
        for m in fixtures.METRICS
    )
    monkeypatch.setattr(fixtures, "METRICS", metrics)
    return fixtures.views(reverse=reverse)


@dataclass(frozen=True)
class Authored:
    """A misspelling the catalog author wrote down as a variant, the intent a model proposes, and the call it gives."""

    name: str
    question: str
    intent: dict[str, Any]
    expect: dict[str, Any]


AUTHORED = [
    Authored(
        "value-synonym",
        "members who love Mystry",
        {"conditions": [_c("genreInterest", {"genre": "Mystry"}, preset="love")]},
        members(genre("Mystery", "love")),
    ),
    Authored(
        "value-label-of-a-multi-word-name",
        "members who love Blue Lntern Books",
        {"conditions": [_c("publisherInterest", {"publisher": "Blue Lntern Books"}, preset="love")]},
        members(publisher("BlueLanternBooks", "love")),
    ),
    Authored(
        "preset-word",
        "members who lvoe Mystery",
        {"conditions": [_c("genreInterest", {"genre": "Mystery"}, preset="lvoe")]},
        members(genre("Mystery", "love")),
    ),
    Authored(
        "metric-synonym",
        "what is the mean vists",
        {"conditions": [_c("average_visits")]},
        measured("average_visits", EVERY),
    ),
]


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("reading", READINGS)
@pytest.mark.parametrize("case", AUTHORED, ids=[c.name for c in AUTHORED])
async def test_a_spelling_the_catalog_lists_resolves(
    case: Authored, reading: str, reverse: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    matrix = _with_authored(monkeypatch, reverse)
    got = await resolve(case.question, matrix=matrix, matcher=_matcher(reading, case.intent))
    _check(case, got)


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
async def test_a_misspelt_trigger_word_declines_in_the_deterministic_matcher(reverse: bool) -> None:
    # The model reading does not need a trigger word (the value alone names the segment), so only the deterministic
    # matcher reads one; it never reads "follwo" as "follow".
    got = await resolve("members who follwo Gardening", reverse=reverse)
    assert got.call is None and "follwo" in got.reason.lower() and "unrecognised" in got.reason.lower(), got.reason


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
async def test_a_metric_the_question_never_says_is_not_added_by_the_model(reverse: bool) -> None:
    got = await resolve(
        "members in Northland", reverse=reverse, matcher=LLMMatcher(_Proposes(_intent(_c("average_visits"))))
    )
    assert got.call is None and "does not name" in got.reason, got.reason


# --- a word never loses a letter it does not lose as an inflection ----------------------------------------------------

# Words the model's lemmatizer would strip by rule ("press" -> "pres") though they are base forms themselves.
SIBILANT = ("Glass", "Press", "Class", "Bus", "Business", "Lens")
# Words that take "s", "es" or "ies" in the plural, and the one letter too many that is no plural of them.
REGULAR = ("Kids", "Library", "Watch", "Series")


def _with_topics(monkeypatch: pytest.MonkeyPatch, reverse: bool) -> Any:
    monkeypatch.setattr(
        fixtures, "TOPICS", (*fixtures.TOPICS, *SIBILANT, *REGULAR, "Comedy", "Movies", "Sport", "Toy", "Boy")
    )
    return fixtures.views(reverse=reverse)


def _follow(value: str) -> tuple[str, dict[str, Any]]:
    """A question following ``value`` as written, and the intent a model proposes for the stored value ``value``."""
    stored = value.title()
    return f"members who follow {value}", {"conditions": [_c("topicInterest", {"topic": stored})]}


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("reading", READINGS)
@pytest.mark.parametrize("stored", [*SIBILANT, "Chess"])
async def test_a_value_written_exactly_resolves_and_without_its_final_s_declines(
    stored: str, reading: str, reverse: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    matrix = _with_topics(monkeypatch, reverse)
    hobby_value = stored == "Chess"
    verb, kind = ("enjoy", hobby) if hobby_value else ("follow", topic)
    key = "hobby" if hobby_value else "topic"
    seg = "hobbyInterest" if hobby_value else "topicInterest"

    def ask(written: str, proposed: str) -> Any:
        intent = {"conditions": [_c(seg, {key: proposed})]}
        return resolve(f"members who {verb} {written}", matrix=matrix, matcher=_matcher(reading, intent))

    exact = await ask(stored, stored)
    _check(Authored("exact", "", {}, members(kind(stored))), exact)
    dropped = await ask(stored[:-1], stored)  # the model "corrects" it back to the stored value
    assert dropped.call is None and dropped.sent == [], f"{stored[:-1]!r} was read as {stored!r}: {dropped.call}"


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("reading", READINGS)
@pytest.mark.parametrize(
    ("stored", "written"),
    [
        ("Comedy", "comedies"),
        ("Movies", "movie"),
        ("Sport", "sports"),
        ("Glass", "glasses"),
        ("Bus", "buses"),
        ("Class", "classes"),
        ("Business", "businesses"),
    ],
)
async def test_a_regular_plural_or_singular_of_a_value_still_resolves(
    stored: str, written: str, reading: str, reverse: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    matrix = _with_topics(monkeypatch, reverse)
    intent = {"conditions": [_c("topicInterest", {"topic": stored})]}
    got = await resolve(f"members who follow {written}", matrix=matrix, matcher=_matcher(reading, intent))
    _check(Authored("inflection", "", {}, members(topic(stored))), got)


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("reading", READINGS)
@pytest.mark.parametrize(
    ("stored", "written"),
    [
        ("Kids", "kidss"),
        ("Movies", "moviess"),
        ("Glass", "glasss"),
        ("Class", "classs"),
        ("Lens", "lenss"),
        ("Series", "seriess"),
        ("Library", "librarys"),
        ("Watch", "watchs"),
    ],
)
async def test_a_letter_too_many_is_a_misspelling_not_a_plural(
    stored: str, written: str, reading: str, reverse: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    matrix = _with_topics(monkeypatch, reverse)
    intent = {"conditions": [_c("topicInterest", {"topic": stored})]}
    exact = await resolve(f"members who follow {stored}", matrix=matrix, matcher=_matcher(reading, intent))
    _check(Authored("exact", "", {}, members(topic(stored))), exact)
    got = await resolve(f"members who follow {written}", matrix=matrix, matcher=_matcher(reading, intent))
    assert got.call is None and got.sent == [], f"{written!r} was read as {stored!r}: {got.call}"


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("reading", READINGS)
@pytest.mark.parametrize(
    ("stored", "written"),
    [
        ("Kids", "kid"),
        ("Library", "libraries"),
        ("Watch", "watches"),
        ("Toy", "toys"),
        ("Boy", "boys"),
        ("Series", "series"),
        ("Comedy", "comedies"),
    ],
)
async def test_the_regular_plural_of_every_ending_still_resolves(
    stored: str, written: str, reading: str, reverse: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    matrix = _with_topics(monkeypatch, reverse)
    intent = {"conditions": [_c("topicInterest", {"topic": stored})]}
    got = await resolve(f"members who follow {written}", matrix=matrix, matcher=_matcher(reading, intent))
    _check(Authored("plural", "", {}, members(topic(stored))), got)


@pytest.fixture
def fresh_lemma_caches() -> Any:
    from coa_serve.tier1 import lexicon

    caches = (lexicon._rule_data, lexicon._lemmas, lexicon._base_form)
    for cache in caches:
        cache.cache_clear()
    yield
    for cache in caches:
        cache.cache_clear()


def test_a_rule_lemmatizer_without_its_tables_strips_nothing_and_says_so(
    fresh_lemma_caches: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    import structlog
    from coa_serve.tier1 import lexicon

    lemmatizer = SimpleNamespace(mode="rule", lookups=SimpleNamespace(has_table=lambda name: False))
    model = SimpleNamespace(
        pipe_names=["lemmatizer"], get_pipe=lambda name: lemmatizer, meta={"name": "stub"}, make_doc=None
    )
    monkeypatch.setattr(lexicon, "nlp", lambda lang=None: model)
    with structlog.testing.capture_logs() as logs:
        assert lexicon._genuine("glass", "glasses", "en", "NOUN") == "glasses"
        assert lexicon._genuine("child", "children", "en", "NOUN") == "children"
        assert lexicon._genuine("glass", "glasses", "en", "NOUN") == "glasses"
    missing = [e for e in logs if e["event"] == "tier1_lemma_table_missing"]
    assert len(missing) == 1 and missing[0]["log_level"] == "warning" and missing[0]["language"] == "en"


def test_a_lookup_lemmatizer_is_trusted_as_it_lists_only_its_own_forms(
    fresh_lemma_caches: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from coa_serve.tier1 import lexicon

    model = SimpleNamespace(pipe_names=["lemmatizer"], get_pipe=lambda name: SimpleNamespace(mode="lookup"))
    monkeypatch.setattr(lexicon, "nlp", lambda lang=None: model)
    assert lexicon._genuine("bok", "bøker", "nb", "NOUN") == "bok"


def test_a_lemma_the_model_does_not_list_is_no_base_form() -> None:
    from coa_serve.tier1 import lexicon

    for word in ("press", "glass", "chess", "class", "bus", "business", "lens"):
        assert lexicon.base_form(word) == word, word
        assert not lexicon.same_word(word, word[:-1]), word
    assert lexicon.base_form("mysteries") == "mystery" and lexicon.base_form("sports") == "sport"
    assert lexicon.same_word("liked", "like") and lexicon.same_word("likes", "like")


def test_the_matchers_have_no_typo_reading_left() -> None:
    from coa_serve.tier1.matcher.llm import grounder

    assert not hasattr(grounder, "_typo_ratio")
    with pytest.raises(ImportError):
        from coa_serve.tier1.matcher.llm import spelling  # noqa: F401


# --- a shared term and a misspelling in one question ------------------------------------------------------------------


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("reading", READINGS)
@pytest.mark.parametrize(
    "question",
    ["how many mystery fans who love Mistery", "how many members who lvoe Mystery are mystery fans"],
    ids=["misspelt-value", "misspelt-preset"],
)
async def test_a_shared_term_beside_a_misspelling_declines_and_names_one_of_them(
    question: str, reading: str, reverse: bool
) -> None:
    # Two segments say "mystery fans", and a word near a value or preset is no value or preset. Neither is corrected
    # nor picked: the question declines. On the member entity the shared-term check runs before any matcher and is
    # final, so its reason names both candidates whatever the misspelling; the model proposes one of the two segments
    # with the value corrected, and is not asked. Another entity may name the unrecognised word instead.
    proposed = {"conditions": [_c("looseFans"), _c("genreInterest", {"genre": "Mystery"}, preset="love")]}
    matrix = fixtures.views(variant="two-segments-one-synonym", reverse=reverse)
    got = await resolve(question, matrix=matrix, matcher=_matcher(reading, proposed))
    assert got.call is None, f"answered: {got.call}"
    assert got.sent == [], "a declined question sent a call"
    assert "member: 'mystery fans' names 2 segments (looseFans, tightFans); the question does not say which" in (
        got.reason
    ), got.reason
