# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Whether the question's own characters support a reading: numbers and symbols, in any language.

The model reads the words; these checks only look at characters, so they hold in every script:

- a number written in digits binds only when the words the model quotes for it write it plainly.
  "1.000" and "1,000" (a thousands separator or a decimal comma, depending on the locale) and
  superscripts ("10²") are not plain: Tier 1 declines rather than guess which number was meant.
  A number written as a word ("two people") is read by the model, in whatever language;
- a currency, percent or other unit symbol in the question means an amount Tier 1's catalog
  does not measure, unless the symbol belongs to a catalog phrase the question uses
  ("earning $200k or more").
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import TYPE_CHECKING

from coa_serve.tier1 import lexicon
from coa_serve.tier1.composer.sql.composer import finite_decimal
from coa_serve.tier1.metric_types import MetricParameter, Op, ParamType
from coa_serve.tier1.values import identifier_words

if TYPE_CHECKING:
    from coa_serve.tier1.matcher.llm.catalog import MetricCatalog
    from coa_serve.tier1.values import ValueResolver

_NUMBER = re.compile(r"[-+]?\d+(?:[.,]\d+)*")
_GROUPED = re.compile(r"[-+]?\d{1,3}(?:[.,]\d{3})+")  # 1.000 / 1,000 / 10.000.000: grouped or decimal?
_UNIT_SIGNS = frozenset("%‰‱")


def fold(text: str) -> str:
    """Case- and spacing-insensitive form for containment checks."""
    return " ".join(text.casefold().split())


def numbers_in(text: str) -> list[str]:
    """The numbers ``text`` writes in digits ("over 0.9" -> ["0.9"])."""
    return _NUMBER.findall(text)


def quoted(quote: str | None, question: str) -> bool:
    """Whether ``quote`` is words of the question, as whole tokens.

    "1" is not in "10" and "0.1" is not in "0.15": a quote matches only where its first and last
    characters are not part of a longer number or word.
    """
    if not quote or not quote.strip():
        return False
    pattern = r"(?<![\w.,])" + re.escape(fold(quote)) + r"(?!\w|[.,]\w)"
    return re.search(pattern, fold(question)) is not None


def quoted_preset(preset: str, question: str) -> bool:
    """Whether the question says ``preset``: its own words, except for a linking preposition and a count's form.

    A preset is a phrase the catalog's author wrote ("a lot of", "at least once"). The question must say it, but
    "a lot ABOUT" says what "a lot OF" says (a trailing preposition only links the phrase to its object), and
    "at least ONE" what "at least ONCE" says (a count as an adverb or a number, the lexicon's count equivalents), and
    "a ton of" what "tons of" says (a word of the phrase inflected).
    """
    return bool(phrase_places(preset, question))


def phrase_places(preset: str, question: str) -> list[tuple[int, int]]:
    """Where in ``question_words(question)`` the question says ``preset`` (see ``quoted_preset``), as word spans.

    A span takes the linking preposition after the phrase when the question writes one ("interested IN").
    """
    lex = lexicon.active()
    words = question_words(preset)
    while len(words) > 1 and words[-1] in lex.linking_prepositions:
        words.pop()

    def canonical(ws: list[str]) -> tuple[str, ...]:
        return tuple(lex.count_equivalents.get(w, w) for w in ws)

    core, asked = canonical(words), canonical(question_words(question))
    counted = bool(words) and words[-1] in lex.count_equivalents
    places: list[tuple[int, int]] = []
    if not core:
        return places
    for k in range(len(asked) - len(core) + 1):
        if not all(lexicon.same_word(a, c) for a, c in zip(asked[k : k + len(core)], core, strict=True)):
            continue
        after = asked[k + len(core)] if k + len(core) < len(asked) else ""
        if counted and (any(c.isdigit() for c in after) or after in lex.scale_words):
            continue  # "at least one HUNDRED" is another count
        places.append((k, k + len(core) + (1 if after.casefold() in lex.linking_prepositions else 0)))
    return places


def stated_ops(quote: str) -> frozenset[Op]:
    """The comparisons the words of ``quote`` state ("over 0.9" -> GT, "at least 2" -> GTE, "2" -> EQ).

    Read from the active lexicon's range and comparison words, never from the model. A quote with no
    comparison word states an equality; a range word ("between", "to") states both bounds.
    """
    lex = lexicon.active()
    words = tuple(question_words(quote))
    ops: set[Op] = set()
    for phrase, op in (*lex.range.bounds.items(), *lex.range.postfix.items(), *lex.range.prefix.items()):
        if _has_run(words, phrase):
            ops.add(op)
    ops.update(op for word, op in lex.comparisons.items() if word in words)
    if any(re.fullmatch(r"\d+\+", w) for w in words):
        ops.add(Op.GTE)  # "3+" is "3 or more"
    if not ops and (any(w in lex.range.between or w in lex.range.span for w in words)):
        ops.update({Op.GTE, Op.LTE})
    if not ops:
        ops.add(Op.EQ)
    return frozenset(ops)


def _has_run(words: tuple[str, ...], phrase: tuple[str, ...]) -> bool:
    n = len(phrase)
    return any(words[k : k + n] == phrase for k in range(len(words) - n + 1))


def negation_scope(question: str, anchor: str | None) -> str:
    """How a negation of the question reaches ``anchor`` (the whole question when None).

    "scoped": exactly one negation reaches it within its own clause; "none": no negation does, or only
    "not only X" / "not just X" (which excludes nothing); "double": two negations in the clause ("do not
    never use X"); "ambiguous": a verbal negation reaching it only through "and" or a comma ("don't use X AND
    Y": neither, or not both?). A clause ends at a lexicon clause break ("but", "however", ";") and at a comma
    or conjunction followed by a new predicate or a new negation, read from spaCy's parse.
    """
    folded = fold(question)
    end = len(folded)
    if anchor:
        at = folded.find(fold(anchor))
        if at >= 0:
            end = at
    lex = lexicon.active()
    doc = lexicon.nlp()(folded)
    labels = lexicon.dep_labels("negation")
    words = tuple(t.lower_ for t in doc)
    anchor_at = next((i for i, t in enumerate(doc) if t.idx >= end), len(doc))
    found: dict[int, str] = {}  # token index -> "verbal" (the parser's negation) or "listed"
    for j, t in enumerate(doc[:anchor_at]):
        if t.dep_ in labels or "Neg" in t.morph.get("Polarity") or t.lower_ in lex.negators:
            found[j] = "verbal"
    for phrase in (*lex.negating_words, *((w,) for w in lex.exclusion)):
        n = len(phrase)
        for j in range(anchor_at - n + 1):
            if words[j : j + n] == phrase:
                found.setdefault(j, "listed")
                found.update({k: found.get(k, "inside") for k in range(j + 1, j + n)})
    negations = {j: kind for j, kind in found.items() if kind != "inside" and doc[j].lower_ not in _CONTINUING}

    def opens_clause(j: int) -> bool:
        """A break word, or a comma / conjunction followed (before the anchor) by a new predicate or negation."""
        t = doc[j]
        if t.lower_ in lex.clause_breaks:
            return True
        if t.text == "," or t.pos_ in ("CCONJ", "SCONJ"):
            return any(u.pos_ in ("VERB", "AUX") or k in negations for k, u in enumerate(doc[j + 1 : anchor_at], j + 1))
        return False

    start = max((j + 1 for j in range(anchor_at) if opens_clause(j)), default=0)
    reaching = {j: kind for j, kind in negations.items() if j >= start and not _only_follows(doc, j, lex)}
    if not reaching:
        return "none"
    if len(reaching) > 1:
        return "double"
    ((at_neg, kind),) = reaching.items()
    if kind == "verbal" and any(
        doc[j].text == "," or (doc[j].pos_ == "CCONJ" and doc[j].lower_ not in lex.disjunction | _CONTINUING)
        for j in range(at_neg + 1, anchor_at)
    ):
        return "ambiguous"
    return "scoped"


_CONTINUING = frozenset({"nor"})  # "neither X NOR Y": the second half of one negation, not a second negation


def _only_follows(doc: object, j: int, lex: lexicon.Lexicon) -> bool:
    """Whether the negation at ``j`` is "not only" / "not just": it adds a value, it excludes none."""
    words = tuple(t.lower_ for t in doc)
    following = words[j + 1 : j + 2]
    if following and following[0] in lex.ranking:
        return True
    return any(len(p) > 1 and words[j : j + len(p)] == p for p in lex.unread_wording)


def negated_before(question: str, anchor: str | None) -> bool:
    """Whether exactly one negation of the question scopes ``anchor`` (see ``negation_scope``)."""
    return negation_scope(question, anchor) == "scoped"


def question_tokens(question: str) -> list[tuple[str, str]]:
    """The question's words, each with the token it came from (edge punctuation kept on the token)."""
    pairs = [(t.strip(_EDGE_PUNCTUATION), t) for t in lexicon.tokens(question)]
    return [(word, token) for word, token in pairs if word]


def question_words(question: str) -> list[str]:
    """The question's words in the active language, edge punctuation stripped (empty words dropped)."""
    return [word for word, _ in question_tokens(question)]


def names_dimension(question: str, dimension: str) -> bool:
    """Whether the question names ``dimension`` (each of its words, up to inflection)."""
    words = question_words(question)
    return all(any(lexicon.same_word(w, dw) for w in words) for dw in identifier_words(dimension))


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
    """Whether the question names anything the catalog knows: a stored value, a segment, a number.

    A cheap gate before the model call. A stored value (through the value index, any class), a
    phrase of a value-less metric ("with kids"), or a written number when the member has numeric
    dimensions ("more than 5 people") is enough; generic metric verbs ("watch", "use") are not.
    Tokens are whitespace-separated, so a script written without spaces relies on whole-run values.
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
    tokens = [t.strip(_EDGE_PUNCTUATION) for t in folded.split()]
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


def _words(text: str) -> list[str]:
    return [w.strip(_EDGE_PUNCTUATION) for w in fold(text).split()]


def relevance(question: str, value: str) -> int:
    """How many of ``value``'s words the question uses (one word a prefix of the other: pet / pets).

    Only orders which stored values the model is shown when a class is too large to show whole;
    it never decides a match. Words under three characters are ignored so connectors don't count.
    """
    asked = [w for w in _words(question) if len(w) >= 3]
    return sum(1 for v in _words(value) if len(v) >= 3 and any(a.startswith(v) or v.startswith(a) for a in asked))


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
