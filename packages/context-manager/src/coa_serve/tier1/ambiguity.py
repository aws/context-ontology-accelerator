# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Which of Tier 1's declines are ambiguity, typed: a code, the term, and the readings it could have.

Tier 1 declines a question it could read more than one way rather than guess. Those declines already exist, each with
its own reason (``matcher.base`` builds the shared ones, the matchers write the rest). This module adds no decline: it
reads a decline reason and says which kind of ambiguity it is, so the trace, the logs and the caller can tell "the
question means two things" from "Tier 1 cannot express it". A reason that is not ambiguity reads as None.

The codes:

- ``value_in_two_classes``: a value of two classes ("'pets' names a Genre (…) and a Topic (…)").
- ``shared_phrase``: a phrase two definitions answer to ("'comedy housemate count' names 2 metrics (…)"), a segment
  name that is another segment's level word.
- ``two_subjects``: two subjects (entities) read the question and it names neither (recorded by the governed route).
- ``level_over_two_values``: a level word that may or may not cover the next value ("love comedy and reality").
- ``two_level_words``: two level words before one value ("sometimes love comedy").
- ``class_word_or_value``: a word that names a class and is a value of another ("interested in genre").
- ``level_word_target``: a level word or trigger two segments share, before a value both take.
- ``two_segments_take_value``: two segments could take the value and the question names neither.
- ``negation_reach``: a negation over "X and Y" (neither, or not both), or over the next verb.
- ``name_or_two_values``: two words side by side that are a name and its noun, or two values.
- ``number_reading``: a number written so that it could be more than one number ("1,5").
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

_Q = "['\"]"  # Python's repr quotes a string with either quote
_THEN = re.compile(r";\s+(?:then|and)\s+")
# A graph segment whose values were not all read adds its note after the reason: "… (genre has more values …)".
_NOTE = re.compile(r"\s+\((?:[^()]|\([^()]*\))*\)$")  # one level of nested brackets: "(values for g exceed X (500))"
# A shared-term list cut at eight names ends ", and 4 more".
_MORE = re.compile(r"^and \d+ more$")
_SAY_WHICH = "; the question does not say which"


@dataclass(frozen=True)
class Ambiguity:
    """One ambiguous decline: what kind, the term the question says, and the readings it could have."""

    code: str
    term: str = ""
    candidates: tuple[str, ...] = field(default_factory=tuple)

    def as_detail(self) -> dict[str, object]:
        """The trace and response form."""
        return {"code": self.code, "term": self.term, "candidates": list(self.candidates)}


# Each reading of "a Genre (interest_genre)" / "2 metrics (a, b)": a kind and the names in brackets.
_READING = re.compile(r"(?:an?|\d+) (?P<kind>[^()]+?) \((?P<names>[^()]*)\)")
_DEFINITION_KINDS = frozenset({"metric", "metrics", "segment", "segments"})


def _readings(listed: str) -> list[tuple[str, str]]:
    return [(m.group("kind").strip(), m.group("names").strip()) for m in _READING.finditer(listed)]


def _names(listed: str) -> tuple[str, ...]:
    return tuple(
        n.strip()
        for _, names in _readings(listed)
        for n in names.split(",")
        if n.strip() and not _MORE.match(n.strip())
    )


def _value_or_shared(m: re.Match[str]) -> Ambiguity:
    # Several shared terms are joined "…; the question does not say which; 'b' names …": the first is typed.
    term, listed = m.group("term"), m.group("listed").split(_SAY_WHICH)[0]
    readings = _readings(listed)
    if readings and all(kind in _DEFINITION_KINDS for kind, _ in readings):
        return Ambiguity("shared_phrase", term, _names(listed))
    return Ambiguity("value_in_two_classes", term, tuple(f"{kind} ({names})" for kind, names in readings))


_PATTERNS: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], Ambiguity]], ...] = (
    (
        re.compile(
            rf"^{_Q}(?P<term>.+?){_Q} names a class \((?P<named>.+)\) and is a value of (?P<of>.+); "
            r"the question does not say which$"
        ),
        lambda m: Ambiguity(
            "class_word_or_value", m.group("term"), (f"class {m.group('named')}", f"value of {m.group('of')}")
        ),
    ),
    (
        re.compile(rf"^{_Q}(?P<term>.+?){_Q} names (?P<listed>.+); the question does not say which$"),
        _value_or_shared,
    ),
    (
        re.compile(rf"^{_Q}(?P<a>.+?){_Q}: the words naming it are also another segment's level word$"),
        lambda m: Ambiguity("shared_phrase", m.group("a"), (m.group("a"), "another segment's level word")),
    ),
    (
        re.compile(rf"^{_Q}(?P<term>.+?){_Q} names {_Q}(?P<a>.+?){_Q} and is a preset of {_Q}(?P<b>.+?){_Q}$"),
        lambda m: Ambiguity("shared_phrase", m.group("term"), (m.group("a"), m.group("b"))),
    ),
    (
        re.compile(r"^an intensity that may or may not cover the next value$"),
        lambda m: Ambiguity("level_over_two_values"),
    ),
    (
        re.compile(rf"^two level words, {_Q}(?P<a>.+?){_Q} and {_Q}(?P<b>.+?){_Q}, lead one value$"),
        lambda m: Ambiguity("two_level_words", "", (m.group("a"), m.group("b"))),
    ),
    (
        re.compile(rf"^(?:preset )?{_Q}?(?P<said>.+?){_Q}? could modify {_Q}(?P<a>.+?){_Q} or {_Q}(?P<b>.+?){_Q}$"),
        lambda m: Ambiguity("level_word_target", m.group("said"), (m.group("a"), m.group("b"))),
    ),
    (
        re.compile(rf"^{_Q}(?P<a>.+?){_Q}: the preset {_Q}(?P<term>.+?){_Q} also names another segment$"),
        lambda m: Ambiguity("shared_phrase", m.group("term"), (m.group("a"), "another segment")),
    ),
    (
        re.compile(
            rf"^{_Q}(?P<a>.+?){_Q}: the preset {_Q}(?P<term>.+?){_Q} modifies another condition of the question$"
        ),
        lambda m: Ambiguity("level_word_target", m.group("term"), (m.group("a"), "another condition")),
    ),
    (
        re.compile(rf"^{_Q}(?P<term>.+?){_Q} are written side by side: a name and its noun, or two values\?$"),
        lambda m: Ambiguity("name_or_two_values", m.group("term"), ("a name and its noun", "two values")),
    ),
    (
        re.compile(rf"^(?:{_Q}[^'\"]+{_Q}: )?{_Q}(?P<term>[^'\"]+){_Q} could be more than one number$"),
        lambda m: Ambiguity("number_reading", m.group("term")),
    ),
    (
        re.compile(r"^a negation whose reach over the next verb is unclear$"),
        lambda m: Ambiguity("negation_reach", "", ("covers the next verb", "does not")),
    ),
    (
        re.compile(rf"^{_Q}(?P<a>.+?){_Q} or {_Q}(?P<b>.+?){_Q} could take the value; the question names neither$"),
        lambda m: Ambiguity("two_segments_take_value", "", (m.group("a"), m.group("b"))),
    ),
    (
        re.compile(
            rf"^(?:{_Q}.+?{_Q} is excluded, but )?(?:a )?negation over {_Q}(?P<term>.+?){_Q} is ambiguous "
            r"\(neither, or not both\?\)$"
        ),
        lambda m: Ambiguity("negation_reach", m.group("term"), ("neither", "not both")),
    ),
)


def ambiguity_of(reason: str) -> Ambiguity | None:
    """The ambiguity a decline reason states, or None when the reason is not ambiguity.

    A cascade reason ("rule-based reason; then the model's reason") is read clause by clause; the first clause that
    states an ambiguity wins, so the rule-based reading's own words decide.
    """
    for clause in _THEN.split(reason or ""):
        text = clause.strip()
        for form in (text, _NOTE.sub("", text)):  # with and without a value note at the end
            for pattern, build in _PATTERNS:
                if (m := pattern.match(form)) is not None:
                    return build(m)
    return None


def two_subjects(entities: list[str]) -> Ambiguity:
    """Two or more subjects read the question and it names none of them."""
    return Ambiguity("two_subjects", "", tuple(entities))


__all__ = ["Ambiguity", "ambiguity_of", "two_subjects"]
