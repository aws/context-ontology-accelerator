# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A term two definitions of one entity say: the question that uses it is declined, naming them.

A segment and a governed metric answer to their name, their synonyms and (a segment) their triggers. When two
definitions answer to the same phrase, the question's words alone do not say which one it means, and choosing one
(the first registered, the one a model prefers, or neither and a word of the phrase read as a value) answers a
question nobody asked. The catalog view records such a phrase
(``MemberSpace.shared_terms``); every matcher mode asks :func:`shared_term_decline` before it reads the question.

The phrase is ambiguous only where the question leaves it so. It is not when a longer phrase some definition answers
to holds it ("mystery fans club" holds "mystery fans"), nor when a phrase exactly one of the definitions answers to
stands against it in the same mention ("strict mystery fans"). A phrase elsewhere in the question is another mention
and settles nothing.
"""

from __future__ import annotations

import string
import unicodedata
from collections.abc import Iterable, Sequence

from coa_serve.tier1 import lexicon
from coa_serve.tier1.matcher.base import MatchDecline, shared_term_reason
from coa_serve.tier1.metric_types import MemberSpace, TermHolder
from coa_serve.tier1.values import identifier_words

Words = tuple[str, ...]
Span = tuple[int, int]


def definition_terms(name: str, triggers: Iterable[str], synonyms: Iterable[str]) -> tuple[str, ...]:
    """The phrases a definition claims: its name's words, its triggers and its synonyms.

    A synonym a segment lists beside its triggers is a claim too, though the matcher reads the triggers: the author
    said it of this definition, so another definition saying it is a collision whether or not either would match it.
    """
    return tuple(dict.fromkeys(t for t in (" ".join(identifier_words(name)), *triggers, *synonyms) if t))


def _strip(word: str) -> str:
    punct = [c in string.punctuation or unicodedata.category(c).startswith("P") for c in word]
    if all(punct):
        return ""
    return word[punct.index(False) : len(word) - punct[::-1].index(False)]


def words_of(text: str) -> Words:
    """``text``'s words as the matcher reads a sentence: one tokenization, punctuation stripped."""
    return tuple(w for t in lexicon.tokens(text) if (w := _strip(t)))


def _same(a: str, b: str) -> bool:
    """Whether two words are one word as the registry reads them (``lexicon.same_word``, up to inflection).

    Deliberately the registry's own equality, not a narrower one: the registry registers a definition's phrase and
    matches the question's words against it with ``same_word``, so a question word it reads as the shared phrase
    ("later loans" for "late loans") would be bound to the definition registered first. This decline must cover
    everything the registry would read as the term, or the pick-by-order it prevents comes back through the gap.
    """
    return lexicon.same_word(a, b)


def _spans(words: Words, phrase: Words) -> list[Span]:
    """Where ``phrase`` stands in ``words``, word for word up to a noun's number."""
    n = len(phrase)
    if not n:
        return []
    return [
        (i, i + n)
        for i in range(len(words) - n + 1)
        if all(_same(w, p) for w, p in zip(words[i : i + n], phrase, strict=True))
    ]


def _holds(words: Words, span: Span, longer: Iterable[Words]) -> bool:
    """Whether some phrase longer than ``span``'s stands in ``words`` around it."""
    size = span[1] - span[0]
    return any(len(p) > size and any(a <= span[0] and span[1] <= b for a, b in _spans(words, p)) for p in set(longer))


def _separates(words: Words, span: Span, term: str, holders: Sequence[TermHolder]) -> bool:
    """Whether the same mention as ``span`` carries a phrase exactly one of ``holders`` answers to.

    Only a phrase that abuts or overlaps the shared term is one mention with it ("strict mystery fans"). A phrase
    elsewhere in the question ("mystery fans and whodunit fans") is another mention: nothing says which of the
    definitions the shared term means, and the matcher would bind it to whichever it reads first.
    """
    said_by: dict[str, int] = {}
    for h in holders:
        for t in set(h.terms) - {term}:
            said_by[t] = said_by.get(t, 0) + 1
    return any(
        count == 1
        and any(
            a <= span[1] and span[0] <= b and not (span[0] <= a and b <= span[1])  # touches the term, is not inside it
            for a, b in _spans(words, words_of(t))
        )
        for t, count in said_by.items()
    )


def _value_separates(words: Words, span: Span, holders: Sequence[TermHolder], values: object) -> bool:
    """Whether a stored value of exactly one holder's class follows the term ("fans of JAZZ"): the value chooses.

    A segment that takes a value of a class shares a phrase with a fixed segment ("fans of"); the value the question
    gives after it says which one it means, as it does among value segments.
    """
    resolve_as = getattr(values, "resolve_as", None)
    classes = {h.value_class for h in holders if h.value_class}
    tail = list(words[span[1] :])
    if resolve_as is None or not classes or not tail:
        return False
    named = {c for c in classes if resolve_as(tail, c) is not None}
    return len(named) == 1 and sum(1 for h in holders if h.value_class in named) == 1


def shared_term_decline(
    question: str, space: MemberSpace, phrases: Iterable[str] = (), values: object = None
) -> MatchDecline | None:
    """The decline for a question that says a term several definitions share and nothing tells them apart, or None.

    ``phrases`` are the phrases the matcher reads definitions by (a longer one holds a shared term, as the registry's
    longest phrase wins). ``values`` (the view's value resolver, when the matcher has one) lets a stored value that
    follows the term tell them apart. Read in the active language (``lexicon.using``).
    """
    if not space.shared_terms:
        return None
    words = words_of(question)
    longer = [words_of(p) for p in (*phrases, *space.shared_terms)]
    reasons: list[str] = []
    for term, holders in sorted(space.shared_terms.items()):
        for span in _spans(words, words_of(term)):
            if (
                _holds(words, span, longer)
                or _separates(words, span, term, holders)
                or _value_separates(words, span, holders, values)
            ):
                continue
            kinds: dict[str, list[str]] = {}
            for h in holders:
                kinds.setdefault(h.kind, []).append(h.name)
            reasons.append(shared_term_reason(term, kinds))
            break
    if not reasons:
        return None
    # A definition's ambiguity is a fact of the catalog, not of the wording: no other mode reads it any better.
    return MatchDecline("; ".join(reasons), final=True)
