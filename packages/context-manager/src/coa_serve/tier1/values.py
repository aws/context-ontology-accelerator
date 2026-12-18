# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Value grounding shared by every matcher mode: the A-Box lookup a question's words resolve against.

A matcher (spaCy, LLM, …) proposes spans; a :class:`ValueResolver` says which stored value,
of which class, a span names — and binds it exactly as stored. ``value_index`` builds the
production resolver from the namespace's data; tests use the in-memory ones here.
"""

from __future__ import annotations

import re
import string
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol, runtime_checkable

from coa_serve.tier1 import lexicon


def identifier_words(name: str) -> list[str]:
    """The words of a schema identifier, whatever its casing convention.

    ``customer_state``, ``customerState``, ``CustomerState`` and ``customer-state`` all give
    ``["customer", "state"]`` — so schema-derived vocabulary doesn't assume snake_case.
    """
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    return [w for w in re.split(r"[\s_\-.]+", spaced.lower()) if w]


@dataclass(frozen=True)
class ResolvedValue:
    """A value the resolver recognised: its label, its A-Box class, and the span length.

    ``cls`` is the entity's class ("genre", "country", …) or None when the resolver
    doesn't track classes. The matcher binds by class — to a member dimension or to a
    metric parameter of that class.
    """

    value: str
    cls: str | None
    n_tokens: int


class ValueResolver(Protocol):
    """Resolves a candidate value span to a known entity (exact A-Box lookup).

    Given the content tokens at a position, return the longest leading span that
    resolves to a real entity (as a :class:`ResolvedValue`), or ``None``. Resolving the
    *span boundary* is the A-Box's job — this is what lets "classical music" be one
    value while "jazz last quarter" resolves only "jazz". In production this is backed
    by the graph; the PoC uses an in-memory stand-in.
    """

    def resolve(self, span_tokens: list[str]) -> ResolvedValue | None:
        """Return the longest resolving leading span, or None."""
        ...


@runtime_checkable
class ValueCatalog(Protocol):
    """A resolver that can also list the stored values of a class.

    Separate from :class:`ValueResolver` so a mode that only resolves spans never depends on
    listing; a mode that shows the stored names (the LLM matcher, like Cortex Analyst's
    sample values) checks for it.
    """

    def labels(self, cls: str, limit: int) -> list[str]:
        """Up to ``limit`` stored values of class ``cls``, as stored."""
        ...


@dataclass
class NullValueResolver:
    """Default: no A-Box wired, so nothing resolves — a value must come from a real lookup.

    The safe default. Resolving an arbitrary token as a value (the old behaviour) turned
    every unknown word into a filter and let filler through, violating the resolver
    contract. With no resolver, value-bearing questions decline until an A-Box is supplied.
    """

    def resolve(self, span_tokens: list[str]) -> ResolvedValue | None:
        """Resolve nothing: a bare registry with no A-Box has no values to offer."""
        return None


@dataclass
class SetValueResolver:
    """In-memory A-Box stand-in (no classes): the longest leading span that is known."""

    known: set[str]
    max_span: int = 4

    def __post_init__(self) -> None:
        """Size the span limit to the longest known value."""
        self.max_span = max(self.max_span, *(len(k.split()) for k in self.known), 1)

    def phrases(self) -> frozenset[str]:
        """Every value surface, for matching values before the sentence is parsed."""
        return frozenset(self.known)

    def resolve(self, span_tokens: list[str]) -> ResolvedValue | None:
        """Resolve the longest known leading span, with no class."""
        for n in range(min(self.max_span, len(span_tokens)), 0, -1):
            candidate = " ".join(span_tokens[:n])
            if candidate in self.known:
                return ResolvedValue(candidate, None, n)
        return None


@dataclass
class MappingValueResolver:
    """In-memory A-Box stand-in that also returns each value's class.

    ``known`` maps a canonical label to its class ("germany" -> "country",
    "jazz" -> "genre"). ``synonyms`` maps an alternate surface form to its canonical
    label ("french" -> "france", "canadian" -> "canada"), so a demonym or variant
    resolves to the same entity and emits the canonical value — this is the graph's
    altLabel lookup, modelled for the PoC. The real resolver is the graph exact-lookup.
    """

    known: dict[str, str]
    synonyms: dict[str, str] = field(default_factory=dict)
    max_span: int = 4
    # Folds a surface to a key shared by its inflections ("mysteries" and "mystery"). Applied
    # to the question span here and to stored surfaces when the resolver is built.
    fold: Callable[[str], str] | None = None
    # Surfaces several classes claim, per class ("history" -> {tv_network: History, show_genre: History}).
    by_class: dict[str, dict[str, str]] = field(default_factory=dict)
    # Shortened names ("prime video" for "Amazon Prime Video"), per class: read only by a caller
    # that already expects the class (a trigger), never by ``resolve`` or ``resolve_as``.
    short_by_class: dict[str, dict[str, object]] = field(default_factory=dict)
    # Classes whose stored values were read only up to a cap: a value of one may simply not be here.
    capped: frozenset[str] = frozenset()
    # A missing or truncated class can contain the same label as a visible class.
    incomplete_classes: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        """Size the span limit to the longest stored value ("kitchen dining laundry garden furniture")."""
        self.max_span = max(self.max_span, *(len(s.split()) for s in self.phrases()), 1)

    def phrases(self) -> frozenset[str]:
        """Every value surface (separator-folded), for matching values before parsing."""
        return frozenset(normalize_label(str(k)) for k in (*self.known, *self.synonyms))

    def labels(self, cls: str, limit: int) -> list[str]:
        """Up to ``limit`` stored values of class ``cls``, including those other classes also name."""
        own = [v for v, c in self.known.items() if c == cls]
        shared = [by[cls] for by in self.by_class.values() if cls in by]
        return sorted({str(v) for v in (*own, *shared)})[:limit]

    def resolve_short_as(self, span_tokens: list[str], cls: str) -> ResolvedValue | None:
        """Resolve the longest leading span that is a shortened name of exactly one value of ``cls``."""
        for n in range(min(self.max_span, len(span_tokens)), 1, -1):
            raw = normalize_label(" ".join(span_tokens[:n]))
            for candidate in dict.fromkeys((raw, *((self.fold(raw),) if self.fold is not None else ()))):
                value = self.short_by_class.get(candidate, {}).get(cls)
                if value is not None:
                    return ResolvedValue(value, cls, n)
        return None

    def resolve_as(self, span_tokens: list[str], cls: str) -> ResolvedValue | None:
        """Resolve the longest leading span naming a value of class ``cls``.

        Includes a surface other classes also claim: out of context it is ambiguous (``resolve``
        drops it), but the caller's expected class disambiguates it.
        """
        for n in range(min(self.max_span, len(span_tokens)), 0, -1):
            raw = " ".join(span_tokens[:n])
            forms = (raw, normalize_label(raw), *((self.fold(raw),) if self.fold is not None else ()))
            for candidate in dict.fromkeys(forms):
                value = self.by_class.get(candidate, {}).get(cls)
                if value is not None:
                    return ResolvedValue(value, cls, n)
        hit = self._observed(span_tokens)
        return hit if hit is not None and hit.cls == cls else None

    def resolve(self, span_tokens: list[str]) -> ResolvedValue | None:
        """Bind a bare label only when its class can be distinguished from all competing classes."""
        hit = self._observed(span_tokens)
        if hit is None or self.incomplete_classes.difference((hit.cls,)):
            return None
        return hit

    def _observed(self, span_tokens: list[str]) -> ResolvedValue | None:
        """Resolve the longest known (or synonym) leading span, returning its class.

        A synonym resolves to its canonical label, so the bound value is always the
        canonical form (``country = 'france'`` for both "france" and "french").
        """
        for n in range(min(self.max_span, len(span_tokens)), 0, -1):
            raw = " ".join(span_tokens[:n])
            forms = (raw, normalize_label(raw), *((self.fold(raw),) if self.fold is not None else ()))
            for candidate in dict.fromkeys(forms):
                if candidate in self.known:
                    return ResolvedValue(candidate, self.known[candidate], n)
                canon = self.synonyms.get(candidate)
                if canon is not None and canon in self.known:
                    return ResolvedValue(canon, self.known[canon], n)
        return None


_SEPARATORS = re.compile(r"[\s_\-]+")


def fold_base_forms(text: str) -> str:
    """``text`` with each word in its base form: the question-side key for a value's inflections.

    A fallback only — the span as written is always tried first. Stored names fold just their
    common nouns (``value_index.value_surfaces``), so folding an acronym in the question ("pbs")
    meets nothing rather than a wrong value.
    """
    return " ".join(lexicon.base_form(w) if w.isalpha() else w for w in lexicon.tokens(normalize_label(text)))


def normalize_label(text: str) -> str:
    """Lower-case and fold word separators ("Credit_Card", "credit-card" → "credit card").

    Stored values often join words with ``_`` or ``-`` where a question uses a space; both
    sides are folded the same way so the spelling of the separator never decides a match.
    """
    return _SEPARATORS.sub(" ", text.lower()).strip()


def as_number(token: str) -> int | Decimal | None:
    """Coerce a token to an exact number, else None (so a range refuses `age > 'twenty'`)."""
    if re.fullmatch(r"\d+", token):
        return int(token)
    if re.fullmatch(r"\d+\.\d+", token):
        return Decimal(token)
    return None


_AMOUNT_RE = re.compile(r"\$?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)([km])?\+?%?", re.IGNORECASE)


_SCALE = {"": 1, "k": 1_000, "m": 1_000_000}


def amount(value: object) -> float | None:
    """``value`` as a number in any normal form ("200k", "200,000", "$200k", "200k+" are 200000), else None.

    A number joined to letters ("FS1", "1st") is part of that word, never a number of its own.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    match = _AMOUNT_RE.fullmatch(str(value).strip()) if isinstance(value, str) else None
    if match is None:
        return None
    return float(match.group(1).replace(",", "")) * _SCALE[(match.group(2) or "").lower()]


_NUMBER_EDGES = "".join(c for c in string.punctuation if c not in "$%")


def _compact_range(token: str) -> bool:
    """Whether ``token`` is two amounts joined by a hyphen ("2-4", "20-30k", "2,000-3,000")."""
    low, dash, high = token.partition("-")
    return bool(dash) and amount(low) is not None and amount(high) is not None


def numeric_value_binding(tokens: list[str], value: ResolvedValue | None) -> ResolvedValue | None:
    """Keep a consumed numeric token from naming a different stored value.

    A bare ``2`` (or "20k", "$20", "2-") may bind the value ``2``, never ``Plan 2``; a full ``Plan 2`` still binds.
    """
    if value is None or value.n_tokens != 1 or not tokens:
        return value
    token = tokens[0]
    if re.fullmatch(r"\d+(?:\.\d+)?\+", token) or _compact_range(token):
        return None
    number = token.strip(_NUMBER_EDGES)  # "2-", "(20k)": the amount the word writes
    stored = str(value.value).strip().lower()
    if amount(number) is not None and stored not in {token.lower(), number.lower()} and not _alias(stored, number):
        return None
    return value


def _alias(stored: str, word: str) -> bool:
    """Whether ``word`` is the alias ``stored`` declares in brackets: "4k" of "ultra hd (4k)" is a complete name."""
    return word.lower() in (a.strip() for a in re.findall(r"\(([^)]*)\)", stored))
