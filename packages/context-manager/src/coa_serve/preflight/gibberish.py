# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Deterministic, script-aware check for questions that are not readable text.

The check is deliberately conservative: a false reject turns a real question away
with no answer, so it only fires on input that no language would read as words.

* A question of three tokens or fewer is never rejected.
* A question that mentions a known namespace term (a metric name, synonym or
  concept label) is never rejected.
* A question with no letters at all in any script (only digits, punctuation or
  symbols) is rejected once it has more than three tokens.
* Token-shape checks (vowels, consonant runs, repeated characters) apply only
  when the namespace language is English, and only to Latin-script tokens.
  Other languages have their own orthographies (Czech and Welsh words without
  the English vowels, for example), so a non-English namespace, or one with no
  language set, is never judged by token shape.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

_MAX_TOKENS_NEVER_REJECTED = 3

# Share of Latin-script tokens that must look like words. Below this the question
# reads as keyboard mash ("xq zzv plmk qwrt vbnm").
_MIN_WORDLIKE_SHARE = 0.3

_VOWELS = frozenset("aeiouyàáâãäåæèéêëìíîïòóôõöøùúûüýÿœ")
_MAX_CONSONANT_RUN = 5
_MAX_REPEATED_CHAR_RUN = 4
# Short all-caps tokens are usually acronyms (SQL, KPI, MRR) and count as words.
_MAX_ACRONYM_LENGTH = 5

_TOKEN_RE = re.compile(r"\S+")


def _is_latin(char: str) -> bool:
    return unicodedata.name(char, "").startswith("LATIN")


def _letters(text: str) -> str:
    """The letters in ``text``, in any script. The one definition of "letter" in this module."""
    return "".join(c for c in text if c.isalpha())


def _latin_token_looks_like_word(token: str) -> bool:
    """Whether a Latin-script token has the shape of a word, acronym or number-like code."""
    letters = _letters(token)
    if not letters:
        # Pure numbers, dates and codes such as "2024" or "10-Q" read as text.
        return True
    if any(c.isdigit() for c in token):
        # Mixed codes such as "Q3", "FY24" or "v2" are meaningful.
        return True
    if letters.isupper() and len(letters) <= _MAX_ACRONYM_LENGTH:
        return True
    lower = letters.lower()
    if not any(c in _VOWELS for c in lower):
        return False
    if re.search(rf"(.)\1{{{_MAX_REPEATED_CHAR_RUN},}}", lower):
        return False
    consonant_run = 0
    for c in lower:
        consonant_run = 0 if c in _VOWELS else consonant_run + 1
        if consonant_run > _MAX_CONSONANT_RUN:
            return False
    return True


def _normalize_term(text: str) -> str:
    """Casefold and treat underscores as spaces, so ``net_revenue`` matches "net revenue"."""
    return " ".join(text.replace("_", " ").casefold().split())


def _mentions_known_term(text: str, known_terms: Iterable[str]) -> bool:
    normalized_text = _normalize_term(text)
    return any((term := _normalize_term(t)) and term in normalized_text for t in known_terms)


def _is_english(language: str | None) -> bool:
    """Whether a namespace-language tag is English (``en`` or ``en-*``), case-insensitively."""
    return bool(language) and language.strip().casefold().replace("_", "-").split("-")[0] == "en"


def looks_like_gibberish(text: str, known_terms: Iterable[str] = (), language: str | None = None) -> bool:
    """Return whether ``text`` is keyboard mash rather than a readable question.

    The token-shape check runs only for an English namespace; for any other
    language, or when the language is not set, only the no-letters-at-all rule
    applies. The caller passes the namespace's language, not a request locale.

    Args:
        text: The question, already stripped of surrounding whitespace.
        known_terms: Namespace terms (metric names, synonyms, concept labels). A
            question mentioning any of them is never treated as gibberish.
        language: The namespace language tag (for example ``en`` or ``en-US``).
    """
    tokens = _TOKEN_RE.findall(text)
    if len(tokens) <= _MAX_TOKENS_NEVER_REJECTED:
        return False
    if _mentions_known_term(text, known_terms):
        return False
    if not _letters(text):
        return True
    if not _is_english(language):
        # Only the no-letters rule applies outside an English namespace.
        return False

    latin_tokens: list[str] = []
    for token in tokens:
        letters = _letters(token)
        if any(not _is_latin(c) for c in letters):
            # Any non-Latin letter: this question is not judged by token shape.
            return False
        if letters:
            latin_tokens.append(token)
    if len(latin_tokens) <= _MAX_TOKENS_NEVER_REJECTED:
        return False
    wordlike = sum(1 for token in latin_tokens if _latin_token_looks_like_word(token))
    return wordlike / len(latin_tokens) < _MIN_WORDLIKE_SHARE
