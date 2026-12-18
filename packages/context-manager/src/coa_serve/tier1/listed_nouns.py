# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The noun phrase a question counts or lists: "how many CUSTOMERS bought jazz", "list the top 5 CUSTOMERS by spend".

Read from spaCy's parse, not a word list: the first noun that is the subject, object or predicate of the question,
or the noun a count phrase ("the number of ORDERS") hands on to, and the nouns coordinated with it. A noun that only
sits inside a prepositional phrase ("in ORDER of signup date", "per CUSTOMER") or modifies another noun is not what
the question counts or lists, so it names nothing.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from coa_serve.tier1 import lexicon

if TYPE_CHECKING:
    from spacy.tokens import Doc, Token

_NOUNS = ("NOUN", "PROPN")
# Grammatical relations of a noun that is itself the counted or listed one; the labels a model uses are found in its
# own scheme (ClearNLP and Universal Dependencies share these).
_CORE_DEPS = frozenset({"ROOT", "nsubj", "nsubjpass", "dobj", "obj", "attr", "dative", "iobj"})


@dataclass(frozen=True)
class ListedNouns:
    """The question's words (lower case, punctuation left out) and the positions of its counted or listed nouns."""

    words: tuple[str, ...]
    heads: tuple[int, ...]
    # Other nouns of a head's own phrase: a compound beside it ("ORDERS customers placed", which the parser reads as
    # one phrase headed by "customers") or the noun after its "of" ("the orders OF customers").
    others: tuple[int, ...] = ()

    def phrase_ends_at_head(
        self, parts: tuple[str, ...], *, others: bool = False, inside: frozenset[tuple[int, int]] = frozenset()
    ) -> bool:
        """Whether ``parts`` are a listed noun phrase: its head last (up to inflection), the rest right before it.

        With ``others``, whether they end at one of the other nouns of the head's phrase instead. Words standing
        strictly inside one of the ``inside`` spans (``(start, end)`` of ``words``, longer than ``parts``) are part of
        that longer phrase, not this one, and are left out.
        """
        for head in self.others if others else self.heads:
            start = head - len(parts) + 1
            if any(a <= start and head < b and b - a > len(parts) for a, b in inside):
                continue
            if start >= 0 and all(
                lexicon.same_word(w, p) for w, p in zip(self.words[start : head + 1], parts, strict=True)
            ):
                return True
        return False


def read_by_model(question: str, subjects: Sequence[str], language: str) -> ListedNouns:
    """The listed nouns as the model matcher read them: each of its ``subjects`` found in ``question`` by its words.

    No tagging is involved: a subject the model copied from the question is located by its words (up to inflection),
    and its last word is the head. A model that keeps a determiner or a number ("the customers", "top 5 customers")
    still names the noun: the words that remain after dropping leading ones are looked for next. A subject the question
    does not hold is dropped, so a model that paraphrases names nothing instead of something else. Every place the
    question holds it is a head ("customer segments ... customers"): which of them a defined phrase takes is decided
    where the heads are read.
    """
    from coa_serve.tier1.matcher.shared_terms import words_of

    with lexicon.using(language):
        words = words_of(question.casefold())
        heads: list[int] = []
        for subject in subjects:
            parts = words_of(subject.casefold())
            for lead in range(len(parts)):  # the whole phrase first, then without its leading words
                run = parts[lead:]
                found = [
                    start + len(run) - 1
                    for start in range(len(words) - len(run) + 1)
                    if all(lexicon.same_word(w, p) for w, p in zip(words[start : start + len(run)], run, strict=True))
                ]
                if found:
                    heads += found
                    break
    return ListedNouns(words, tuple(dict.fromkeys(heads)))


@functools.lru_cache(maxsize=512)
def listed_nouns(question: str, language: str) -> ListedNouns:
    """The counted or listed noun phrase(s) of ``question``, read in ``language``; none when no noun is one."""
    with lexicon.using(language):
        doc = lexicon.nlp(language)(question)
        lex = lexicon.active()
        scaffolding = lex.count_words | lex.container_nouns
    kept = [t for t in doc if not (t.is_punct or t.is_space or t.dep_ == "case")]
    position = {t.i: n for n, t in enumerate(kept)}
    for t in kept:
        if t.pos_ not in _NOUNS or not _is_counted(t, scaffolding):
            continue
        # "the customer COUNT", "order TOTAL": a count word that heads the phrase hands the listed noun to its modifier.
        seeds = [t] if t.lower_ not in scaffolding else [c for c in t.children if c.dep_ == "compound"]
        seeds = [h for h in seeds if h.pos_ in _NOUNS and h.i in position]
        if not seeds:
            continue
        heads = [*seeds, *(c for h in seeds for c in h.conjuncts if c.pos_ in _NOUNS and c.i in position)]
        heads += [j for h in list(heads) for j in _joined(doc, h, lex.noun_joiners) if j.i in position]
        around = [o for h in heads for o in _phrase_nouns(h, scaffolding) if o.i in position and o not in heads]
        found = [position[h.i] for h in heads]
        found += [n for n in _leading_candidates(kept, found) if n not in found]
        return ListedNouns(tuple(k.lower_ for k in kept), tuple(found), tuple(position[o.i] for o in around))
    return ListedNouns(tuple(k.lower_ for k in kept), tuple(_leading_candidates(kept, [])))


_SKIPPED = ("DET", "PRON", "ADJ", "NUM", "ADV", "PUNCT", "SPACE", "ADP", "CCONJ", "SCONJ", "PART")
_CANDIDATES = ("NOUN", "PROPN", "VERB", "AUX")


def _after(kept: list[Token], start: int) -> int | None:
    """The position of the first noun-like word after ``start``, skipping determiners, pronouns, adjectives, numbers."""
    for n, t in enumerate(kept[start + 1 :], start=start + 1):
        if t.pos_ in _SKIPPED or t.lower_ in {"be", "is", "are", "was", "were", "do", "does", "did"}:
            continue
        return n if t.pos_ in _CANDIDATES else None
    return None


def _leading_candidates(kept: list[Token], heads: list[int]) -> list[int]:
    """The positions of words a parser may have mis-read as the listed noun's neighbour at the start of a question.

    A tagger reads a leading imperative ("List", "Show", "Display") as a noun and its plural object ("tenants",
    which is also a verb) as the verb, or reads the noun after "Which" ("Tell me WHICH tenants ...") as an
    auxiliary, and the question then has no counted noun, or only its first word. The first noun-like word after the
    opening word, and the one after a "which" / "what" before any noun (skipping a determiner, a pronoun, an
    adjective or a number: "me", "the", "all", "top 5"), are the ones such a question lists. They are only
    candidates: each names an entity only where it equals one of that entity's own nouns, so a wrong guess names
    nothing.
    """
    if len(kept) < 2:
        return []
    out: list[int] = []
    first = kept[0]
    imperative = not heads or (
        first.pos_ in _NOUNS  # read as a noun or a name: "List", "Fetch", "Return"
        and (
            0 not in heads
            or first.pos_ == "PROPN"
            or (heads == [0] and any(c.dep_ in {"dobj", "obj"} for c in first.children))
        )
    )
    if imperative and (n := _after(kept, 0)) is not None:  # not "Customers who love ...": its first word is the noun
        out.append(n)
    # a wh-word before any noun ("Which tenants ...", "Tell me which tenants ..."), not "How many"
    asking = next(
        (
            n
            for n, t in enumerate(kept[:4])
            if t.tag_ in {"WDT", "WP", "WP$"} and not any(p.pos_ in _NOUNS for p in kept[1:n])
        ),
        None,
    )
    if asking is not None and (n := _after(kept, asking)) is not None:
        out.append(n)
    return out


def _joined(doc: Doc, noun: Token, joiners: frozenset[str]) -> list[Token]:
    """The nouns joined to ``noun`` by a symbol ("customers/orders"): the parser leaves one as a modifier."""
    out = []
    for step in (-1, 1):
        j, other = noun.i + step, noun.i + 2 * step
        if 0 <= other < len(doc) and doc[j].lower_ in joiners and doc[other].pos_ in _NOUNS:
            out.append(doc[other])
    return out


def _phrase_nouns(head: Token, scaffolding: frozenset[str]) -> list[Token]:
    """The nouns in ``head``'s own phrase: compounds before it, and the noun after its ``of``.

    A compound's own compounds are in the phrase too: the parser may nest them ("members love mystery" in title case
    reads "Members" as a compound of "Love", and "Love" as one of "Mystery"). A compound is a noun of the phrase
    whatever part of speech the tagger gave it: in upper case it may tag one a verb ("PATRONS LOVE COMEDY"). So is
    a noun the parser hangs on the head as a modifier, with the nouns coordinated with it.
    """
    out: list[Token] = []
    stack = [head]
    while stack:
        compounds = [c for c in stack.pop().children if c.dep_ == "compound"]
        out += compounds
        stack += compounds
    for child in head.children:
        if child.dep_ in {"nmod", "amod"} and child.pos_ in _NOUNS and child.lower_ not in scaffolding:
            # "How Many MEMBERS And Subscribers Love Mystery": the parser hangs the counted nouns on the value.
            out += [child, *child.conjuncts]
        if child.lower_ in scaffolding:  # "orders OF customers": the count phrase's preposition
            out += [o for o in child.children if o.dep_ == "pobj" and o.pos_ in _NOUNS]
        elif (
            child.dep_ in {"nmod", "obl"}
            and child.pos_ in _NOUNS
            and any(c.dep_ == "case" and c.lower_ in scaffolding for c in child.children)
        ):
            out.append(child)
    return out


def _is_counted(token: Token, scaffolding: frozenset[str]) -> bool:
    """Whether ``token`` is what the question counts or lists, not a noun inside a modifier or a preposition."""
    if token.dep_ in _CORE_DEPS:
        return True
    # "the number of ORDERS": the count phrase's own preposition hands the counted noun on. A parser may hang the
    # preposition on the noun (``pobj``) or give the noun a ``case`` child (Universal Dependencies).
    if token.dep_ == "pobj":
        return token.head.lower_ in scaffolding and token.head.head.lower_ in scaffolding
    if token.dep_ in {"nmod", "obl"}:
        return token.head.lower_ in scaffolding and any(
            c.dep_ == "case" and c.lower_ in scaffolding for c in token.children
        )
    return False
