# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Value grounding shared by every matcher mode: which stored value, of which class, a span names."""

from __future__ import annotations

import re
import string
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol, runtime_checkable

from coa_serve.tier1 import lexicon


def identifier_words(name: str) -> list[str]:
    """The words of a schema identifier in any casing (``customerState``, ``customer-state`` → customer, state)."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    return [w for w in re.split(r"[\s_\-.]+", spaced.lower()) if w]


@dataclass(frozen=True)
class ResolvedValue:
    """A recognised value: its label, its A-Box class (None if untracked) and the span length."""

    value: str
    cls: str | None
    n_tokens: int


def as_number(token: str) -> int | Decimal | None:
    """Coerce a token to an exact number, else None (so a range refuses `age > 'twenty'`)."""
    if re.fullmatch(r"\d+", token):
        return int(token)
    if re.fullmatch(r"\d+\.\d+", token):
        return Decimal(token)
    return None


# A number as questions and stored values write it: "$200k", "200,000", "200k+", "30+", "50%".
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


# Punctuation around a number that is not part of its amount ("$" and "%" are).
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


class ValueResolver(Protocol):
    """Exact A-Box span lookup; the A-Box sets the boundary ("classical music" is one value, "jazz today" is "jazz")."""

    def resolve(self, span_tokens: list[str]) -> ResolvedValue | None:
        """Return the longest resolving leading span, or None."""
        ...


@runtime_checkable
class ValueCatalog(Protocol):
    """A resolver that can also list a class's stored values; only modes that show them (LLM) need it."""

    def labels(self, cls: str, limit: int) -> list[str]:
        """Up to ``limit`` stored values of class ``cls``, as stored."""
        ...


@dataclass
class NullValueResolver:
    """Default with no A-Box: nothing resolves, so value questions decline instead of filtering on any word."""

    def resolve(self, span_tokens: list[str]) -> ResolvedValue | None:
        """Resolve nothing."""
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
    """The production A-Box: ``known`` label → class, ``synonyms`` surface → canonical label."""

    known: dict[str, str]
    synonyms: dict[str, str] = field(default_factory=dict)
    max_span: int = 4
    # Folds inflections to one key ("mysteries" → "mystery"), on question spans and stored surfaces alike.
    fold: Callable[[str], str] | None = None
    # Surfaces several classes claim, per class ("history" -> {tv_network: History, show_genre: History}).
    by_class: dict[str, dict[str, str]] = field(default_factory=dict)
    # Classes whose stored values were read only up to a cap: a value of one may simply not be here.
    capped: frozenset[str] = frozenset()
    # Shortened names per class ("prime video"): only for a class-expecting trigger, never ``resolve``/``resolve_as``.
    short_by_class: dict[str, dict[str, object]] = field(default_factory=dict)
    # A missing or truncated class can contain the same label as a visible class.
    incomplete_classes: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        """Size the span limit to the longest stored value."""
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
        """Resolve the longest leading span naming a ``cls`` value, including surfaces other classes claim."""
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
        """Resolve the longest known or synonym leading span; a synonym binds its canonical label."""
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
    """Each word in its base form: the question-side fallback key, tried after the span as written."""
    return " ".join(lexicon.base_form(w) if w.isalpha() else w for w in lexicon.tokens(normalize_label(text)))


def normalize_label(text: str) -> str:
    """Lower-case and fold word separators ("Credit_Card", "credit-card" → "credit card"), on both sides."""
    return _SEPARATORS.sub(" ", text.lower()).strip()
