# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Character-level checks that a question supports a reading (numbers, symbols), so they hold in any script.

A digit number binds only if written plainly ("1.000", "1,000", "10²" decline); a unit or currency symbol
outside every catalog phrase the question uses ("earning $200k or more") is an unmeasured amount.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import TYPE_CHECKING

from coa_serve.tier1.composer.sql.composer import finite_decimal
from coa_serve.tier1.metric_types import MetricParameter, ParamType
from coa_serve.tier1.values import amount as amount

if TYPE_CHECKING:
    from coa_serve.tier1.matcher.llm.catalog import MetricCatalog
    from coa_serve.tier1.values import ValueResolver

_NUMBER = re.compile(r"[-+]?\d+(?:[.,]\d+)*")
_GROUPED = re.compile(r"[-+]?\d{1,3}(?:[.,]\d{3})+")  # 1.000 / 1,000 / 10.000.000: grouped or decimal?
_UNIT_SIGNS = frozenset("%‰‱")


def fold(text: str) -> str:
    """Case- and spacing-insensitive form for containment checks."""
    return " ".join(text.casefold().split())


def quoted(quote: str | None, question: str) -> bool:
    """Whether ``quote`` is words of the question."""
    return bool(quote and quote.strip()) and fold(quote or "") in fold(question)


def unreadable_number(quote: str, value: object) -> str | None:
    """Why ``value`` is not plainly written in ``quote``, or None when it is."""
    try:
        target = float(str(value))
    except ValueError:
        return f"{value!r} is not a number"
    tokens = _NUMBER.findall(quote)
    for token in tokens:
        if _GROUPED.fullmatch(token) or "," in token:
            return f"{token!r} could be more than one number"
    if any(c for c in quote if unicodedata.category(c) == "No"):  # superscripts, fractions: 10², ½
        return f"{quote!r} writes a number Tier 1 cannot read"
    if not tokens:
        return None  # written as a word ("exactly two"): the model's reading, in any language
    for token in tokens:
        try:
            if float(token) == target:
                return None
        except ValueError:
            continue
    return f"{value!r} is not written in {quote!r}"


def unread_symbol(question: str, phrases: Iterable[str]) -> str | None:
    """A unit or currency symbol of the question outside every catalog phrase it uses, or None."""
    rest = fold(question)
    for phrase in sorted({fold(p) for p in phrases if p}, key=len, reverse=True):
        rest = rest.replace(phrase, " ")
    for c in rest:
        if c in _UNIT_SIGNS or unicodedata.category(c) in ("Sc", "No"):
            return c
    return None


_EDGE_PUNCTUATION = ",.?!;:()[]{}\"'«»„“”"


def names_catalog_term(question: str, catalog: MetricCatalog, values: ValueResolver) -> bool:
    """Cheap pre-model gate: whether the question names a stored value, a value-less phrase or a number.

    Generic metric verbs ("watch") don't count; tokens split on whitespace, so unspaced scripts need whole runs.
    """
    folded = fold(question)
    segments = (
        p
        for m in catalog.metrics.values()
        if not any(pr.type is ParamType.ENTITY for pr in m.fragment.parameters.values())
        for p in m.synonyms
    )
    if any(fold(p) in folded for p in segments if p):
        return True
    if catalog.space.numeric and _NUMBER.search(question):
        return True
    tokens = words(question)
    # A name two classes share ("history": a genre and a network) is still a catalog term.
    classes = {
        p.entity_class for m in catalog.metrics.values() for p in m.fragment.parameters.values() if p.entity_class
    }
    classes |= set(catalog.space.dimensions) - set(catalog.space.numeric)
    resolve_as = getattr(values, "resolve_as", None)
    for i in range(len(tokens)):
        if not tokens[i]:
            continue
        if values.resolve(tokens[i:]) is not None:
            return True
        if resolve_as is not None and any(resolve_as(tokens[i:], c) is not None for c in classes):
            return True
    return False


def words(text: str) -> list[str]:
    """``text``'s words as the value scan reads them: folded, edge punctuation stripped."""
    return [w.strip(_EDGE_PUNCTUATION) for w in fold(text).split()]


def void_bound(param: MetricParameter) -> str | None:
    """A NUMBER parameter's stored minimum, maximum or default that is no plain finite number, named, else None.

    The lenient import admits "1_000", "abc" or true there as setting nothing, so nothing may compare against it.
    """
    for which in ("minimum", "maximum", "default"):
        bound = getattr(param, which)
        if bound is not None and finite_decimal(bound) is None:
            return f"its stored {which} {bound!r} is not a plain finite number"
    return None


def relevance(question: str, value: str) -> int:
    """Count of ``value``'s 3+-char words the question uses (pet/pets prefix); orders shown values, never matches."""
    asked = [w for w in words(question) if len(w) >= 3]
    return sum(1 for v in words(value) if len(v) >= 3 and any(a.startswith(v) or v.startswith(a) for a in asked))
