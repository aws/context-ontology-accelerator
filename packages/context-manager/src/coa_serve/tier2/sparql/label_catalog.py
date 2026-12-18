# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The names a class holds on a graph source, read once and matched in memory.

After the exact lookup (an index lookup on the source, ``stored_labels.exact_query``), whether or not it found a label
of the tested property equal to the name (an exact label does not hide another entity the name abbreviates), the name
is matched against the class's catalog: every label of the property and its alternatives (SKOS altLabel /
hiddenLabel), read in one bounded SELECT and kept for a while by the caller. So a question costs the source one index
lookup, and the similarity search runs here, over indexes built once:

* tier 0: equal, ignoring case;
* tier 1: the same spelling once case, accents, spaces and punctuation are ignored ("Coca-Cola" for "cocacola",
  "Café Société" for "cafe societe"), or the name as a bracketed abbreviation ("American Broadcasting Company (ABC)");
* tier 2: the name as a whole word ("Hulu" in "Hulu + Live TV");
* tier 3: a label sharing most of the name's spelling (at least half its trigrams past the first letter), the most
  similar first. These are candidates for the model to judge, not matches (see ``stored_labels.MislabeledName``).
  A name under three letters has none: one letter changed there is another abbreviation, not a misspelling (as
  Lucene's AUTO fuzziness allows no edit at that length).

A class with more labels than one query may return (the firewall's result cap) is not catalogued: it is looked up by
the exact name only.
"""

from __future__ import annotations

import re
import unicodedata
from array import array
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

# What a spelling key drops: whitespace and punctuation (ASCII; Latin-1 punctuation and symbols, not the letters and
# digits ª µ º ¹ ² ³ ¼ ½ ¾; × and ÷; General Punctuation; ℠ and ™; CJK and fullwidth punctuation). Anything else is
# kept: an unlisted mark only makes a spelling stricter, never a wrong match.
_SPELLING_DROP = re.compile(
    "[\\t\\n\\r !-/:-@\\[-`{-~\u00a0-\u00a9\u00ab-\u00b1\u00b4\u00b6-\u00b8\u00bb\u00bf\u00d7\u00f7"
    "\u1680\u2000-\u206f\u2120\u2122\u3000-\u303f\ufeff\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uff65]"
)
# The combining diacritics of Latin, Greek and Cyrillic (accents), folded away. Other scripts' marks belong to their
# letters (Japanese voicing, Thai tones, Indic vowel signs) and are kept.
_ACCENTS = re.compile("[\u0300-\u036f\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\ufe20-\ufe2f]")
_WORD_RE = re.compile(r"[^\W_]+")  # a word, in Python's Unicode sense
_MIN_SIMILAR = 3  # letters a name needs before a similar spelling can be a misspelling of it (Lucene AUTO: 0 edits)


def spelling_key(text: str) -> str:
    """A name's spelling, case, accents, spaces and punctuation aside: "Coca-Cola", "coca cola" and "cocacola" agree.

    Compatibility forms are unified (NFKC: "ﬁ" reads "fi", "²" reads "2"), Latin, Greek and Cyrillic accents dropped
    ("é" reads "e", "İ" reads "i"; the marks of other scripts are kept: "が" is not "か"), and case folded ("ß" reads
    "ss").
    """
    unified = unicodedata.normalize("NFKC", _SPELLING_DROP.sub("", text))  # ™ dropped before it reads "TM"
    plain = unicodedata.normalize("NFC", _ACCENTS.sub("", unicodedata.normalize("NFD", unified)))
    return _SPELLING_DROP.sub("", plain.casefold())


def trigrams(key: str) -> set[str]:
    """The spelling's trigrams, padded two spaces before and one after (as pg_trgm pads a word)."""
    padded = f"  {key} "
    return {padded[i : i + 3] for i in range(len(padded) - 2)} if key else set()


def similarity(a: str, b: str) -> float:
    """Trigram similarity of two names' spellings: shared / all distinct trigrams (Jaccard)."""
    ta, tb = trigrams(spelling_key(a)), trigrams(spelling_key(b))
    return len(ta & tb) / len(ta | tb) if ta | tb else 0.0


def label_pattern(props: Iterable[str], class_iri: str = "", inner: str = "") -> str:
    """``?s`` holding label ``?l`` through one of ``props``, bound as ``?p``: one explicit predicate per branch.

    A UNION of named predicates rather than ``VALUES ?p … ?s ?p ?l``: a variable predicate could read any property,
    so the firewall refuses it to a caller whose grant denies one. ``inner`` (a VALUES block) is repeated in every
    branch, so each is an index lookup on its own, however the engine orders the join.
    """
    typed = f" ?s a <{class_iri}> ." if class_iri else ""
    lead = f"{inner} " if inner else ""
    branches = [f"{{ {lead}?s <{p}> ?l .{typed} BIND(<{p}> AS ?p) }}" for p in dict.fromkeys(props)]
    return " UNION ".join(branches)


def catalog_query(props: Iterable[str], class_iri: str, limit: int) -> str:
    """Every distinct label of ``props`` on the class's instances (any instance when no class is known), bounded."""
    return (
        f"SELECT DISTINCT ?s (STR(?l) AS ?label) (LANG(?l) AS ?lang) ?p WHERE {{ {label_pattern(props, class_iri)} "
        f"FILTER(isIRI(?s) && isLiteral(?l)) }} LIMIT {limit}"
    )


def label_catalog_query(prop: str, class_iri: str, limit: int) -> str:
    """Every distinct label of ``prop`` on the class's instances, for a source without IRIs (Ontop)."""
    typed = f" ?s a <{class_iri}> ." if class_iri else ""
    return f"SELECT DISTINCT ?l WHERE {{ ?s <{prop}> ?l .{typed} }} LIMIT {limit}"


@dataclass(frozen=True)
class _Entry:
    iri: str
    label: str
    lang: str
    via: str
    grams: int  # how many trigrams the label's spelling has (the similarity needs only the count)


@dataclass
class LabelCatalog:
    """The labels read for one (source, properties, class), indexed for the four tiers."""

    complete: bool  # False when the class holds more labels than were read (or could not be read): not matched
    _entries: list[_Entry] = field(default_factory=list)
    _index: dict[str, Any] = field(default_factory=lambda: defaultdict(list))  # "kind:term" -> entry numbers

    @classmethod
    def from_rows(cls, rows: Iterable[Mapping[str, Any]], limit: int) -> LabelCatalog:
        """The catalog of a :func:`catalog_query` answer; incomplete when it filled ``limit``."""
        rows = list(rows)
        catalog = cls(complete=len(rows) < limit)
        if catalog.complete:
            for row in rows:
                catalog._add(str(row.get("s") or ""), str(row.get("label") or ""), str(row.get("lang") or ""),
                             str(row.get("p") or ""))  # fmt: skip
            catalog._index = {term: array("I", ids) for term, ids in catalog._index.items()}  # 4 bytes an entry
        return catalog

    def __len__(self) -> int:
        """The number of labels read."""
        return len(self._entries)

    def labels(self, via: str) -> list[str]:
        """The distinct labels read through the property ``via``, sorted (alternative and hidden names left out)."""
        return sorted({e.label for e in self._entries if e.via == via and e.label})

    def _add(self, iri: str, label: str, lang: str, via: str) -> None:
        i = len(self._entries)
        key = spelling_key(label)
        grams = trigrams(key)
        self._entries.append(_Entry(iri, label, lang, via, len(grams)))
        terms = {f"lower:{label.lower()}", f"key:{key}" if key else ""}
        abbreviation = _abbreviation(label)
        if abbreviation:
            terms.add(f"abbr:{abbreviation.lower()}")
        terms.update(f"word:{w}" for w in _WORD_RE.findall(label.lower()))
        terms.update(f"gram:{g}" for g in grams)
        for term in terms - {""}:
            self._index[term].append(i)

    def matches(self, name: str, limit: int) -> list[dict[str, str]]:
        """The labels ``name`` may stand for, best tier first, at most ``limit``: rows as the exact lookup gives."""
        if not self.complete:
            return []
        name = name.strip()
        lower, key = name.lower(), spelling_key(name)
        tiers: dict[int, int] = {}

        def note(indexes: Iterable[int], tier: int) -> None:
            for i in indexes:
                tiers[i] = min(tier, tiers.get(i, tier))

        note(self._index.get(f"lower:{lower}", ()), 0)
        note(self._index.get(f"key:{key}", ()) if key else (), 1)
        note(self._index.get(f"abbr:{lower}", ()), 1)
        note(self._whole_word(lower), 2)
        ranked = self._similar(key) if len(key) >= _MIN_SIMILAR else {}
        note(ranked, 3)
        best = sorted(tiers, key=lambda i: (tiers[i], -ranked.get(i, 1.0), self._entries[i].label))[:limit]
        return [self._row(i, tiers[i]) for i in best]

    def _whole_word(self, lower: str) -> Iterable[int]:
        words = _WORD_RE.findall(lower)
        if not words:
            return ()
        candidates = set.intersection(*(set(self._index.get(f"word:{w}", ())) for w in words))
        pattern = re.compile(rf"(?<![^\W_]){re.escape(lower)}(?![^\W_])")
        return (i for i in candidates if pattern.search(self._entries[i].label.lower()))

    def _similar(self, key: str) -> dict[int, float]:
        """Labels sharing at least half the name's trigrams past the first letter, with their similarity."""
        name_grams = trigrams(key)
        spelling = [g for g in name_grams if not g.startswith("  ")]  # "  c" only says the first letter agrees
        shared: dict[int, int] = defaultdict(int)
        for gram in name_grams:
            for i in self._index.get(f"gram:{gram}", ()):
                shared[i] += 1
        most = (len(spelling) + 1) // 2
        lead = next((g for g in name_grams if g.startswith("  ")), "")
        leading = set(self._index.get(f"gram:{lead}", ())) if lead else set()
        return {
            i: n / (len(name_grams) + self._entries[i].grams - n)  # Jaccard from the shared count
            for i, n in shared.items()
            if n - (i in leading) >= most
        }

    def _row(self, i: int, tier: int) -> dict[str, str]:
        e = self._entries[i]
        return {"s": e.iri, "label": e.label, "lang": e.lang, "p": e.via, "tier": str(tier)}


def _abbreviation(label: str) -> str | None:
    """Return a trailing parenthesized abbreviation without regex backtracking on long whitespace runs."""
    tail = label.rstrip()
    start = tail.rfind("(", 0, len(tail) - 1)
    if not tail.endswith(")") or start < 0 or ")" in tail[start + 1 : -1]:
        return None
    return tail[start + 1 : -1].strip() or None
