# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The English words graph Tier 1 reads: comparisons, connectors, intents, group-by and filler.

Our own small lexicon, separate from the fragment matcher's. A phrase is a tuple of tokens as ``tokenize`` yields
them; a word in none of these tables (and not in the catalog or the labels) makes the binder decline.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

COMPARISONS: Mapping[tuple[str, ...], str] = {
    ("above",): ">",
    ("over",): ">",
    ("more", "than"): ">",
    ("greater", "than"): ">",
    ("higher", "than"): ">",
    ("at", "least"): ">=",
    ("below",): "<",
    ("under",): "<",
    ("less", "than"): "<",
    ("lower", "than"): "<",
    ("at", "most"): "<=",
}

AND, OR, EXCLUDE, COMMA = "and", "or", "exclude", "comma"
CONNECTORS: Mapping[tuple[str, ...], str] = {
    ("and",): AND,
    (",",): COMMA,
    ("but",): AND,
    ("or",): OR,
    ("but", "not"): EXCLUDE,
    ("and", "not"): EXCLUDE,
    ("not",): EXCLUDE,
    ("without",): EXCLUDE,
    ("excluding",): EXCLUDE,
    ("except",): EXCLUDE,
}

SINGULAR_MEMBER_PREFIX = re.compile(r"^\s*(?:show|give)\s+me\s+(?:an?|one)\s+", re.IGNORECASE)

COUNT, MEMBERS = "count", "members"
INTENTS: Mapping[tuple[str, ...], str] = {
    ("how", "many"): COUNT,
    ("number", "of"): COUNT,
    ("count",): COUNT,
    ("which",): MEMBERS,
    ("list",): MEMBERS,
}

# The aggregate a saved metric computes. Not the bare "min" / "max": "min" is a schema word (minScore).
AGGREGATES: Mapping[tuple[str, ...], str] = {
    ("average",): "AVG",
    ("mean",): "AVG",
    ("highest",): "MAX",
    ("maximum",): "MAX",
    ("top",): "MAX",
    ("lowest",): "MIN",
    ("minimum",): "MIN",
}

# An aggregate answers only a question that asks for the value itself:
#   [what is] [the] AGGREGATE <value words> MEASURE [scope], or
#   [what is] [the] AGGREGATE MEASURE of [the] <value words> [scope],
# where the scope is "of any household", "across all households", ... or "households have". Anything else declines.
VALUE_OPENERS: tuple[tuple[str, ...], ...] = (("what", "is"), ())
SCOPE_PREFIXES: tuple[tuple[str, ...], ...] = (
    ("of", "any"),
    ("of", "all"),
    ("across", "all"),
    ("across",),
    ("among", "all"),
    ("among",),
    ("over", "all"),
)
SCOPE_SUFFIXES: tuple[tuple[str, ...], ...] = (("have",), ("has",))
SCOPE_WORDS = frozenset(word for words in SCOPE_PREFIXES for word in words if word != "of")
AGGREGATE_SUFFIXES = frozenset({"avg", "max", "min"})  # a metric name's aggregate part (app_affinity_score_avg)

SUBJECT_WORDS = frozenset({"a", "an", "the", "of"})  # what a count's subject holds besides its values and classes

GROUP_BY: Mapping[tuple[str, ...], str] = {("by",): "by", ("per",): "by", ("for", "each"): "by"}

FILLER = SUBJECT_WORDS | {
    "have",
    "has",
    "having",
    "with",
    "for",
    "whose",
    "who",
    "that",
    "is",
    "are",
    "what",
    "fan",
    "fans",
}

_JOINED = re.compile(r"(?<=\w)[-_/](?=\w)")
_TOKEN = re.compile(r"-?(?:\d+(?:\.\d+)?|\.\d+)|[^\W_]+(?:['’][^\W_]+)*|,|[^\w\s.?!'’]")


def tokenize(text: str) -> list[str]:
    """Lower-case tokens: numbers, words, commas, and every other symbol on its own (so it is never skipped)."""
    return _TOKEN.findall(_JOINED.sub(" ", text.lower()))


def longest_phrase[T](
    tokens: Sequence[str], start: int, table: Mapping[tuple[str, ...], T], max_words: int = 3
) -> tuple[int, T | None]:
    """The longest phrase of ``table`` at ``tokens[start]``: its length and value, or ``(0, None)``."""
    for size in range(min(max_words, len(tokens) - start), 0, -1):
        value = table.get(tuple(tokens[start : start + size]))
        if value is not None:
            return size, value
    return 0, None
