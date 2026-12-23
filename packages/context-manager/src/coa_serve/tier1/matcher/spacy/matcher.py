# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The spaCy matcher: a question shaped into a ``ResolvedCall`` deterministically, with no LLM.

Splits the question into words, tags them with the language's spaCy model, matches the
author's registered metric and preset phrases (longest span first), reads the value after a
metric and the polarity before it, and the representation words ("how many", "by <dimension>")
from the lexicon. Anything it cannot shape deterministically — "or", "top", comparatives — is
declined (the hand-off to Tier 2).

Values ground through a ``ValueResolver`` (``tier1.values``); the result is rendered by any
composer mode (``tier1.composer``).
"""

from __future__ import annotations

import contextlib
import copy
import functools
import re
import string
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from spacy.language import Language
    from spacy.matcher import PhraseMatcher
    from spacy.tokens import Doc, Token


from coa_serve.tier1 import lexicon
from coa_serve.tier1.matcher.base import (
    MatchDecline,
    MatchResult,
    ambiguity_reason,
    class_word_reason,
    needs_earlier_turn,
)
from coa_serve.tier1.matcher.shared_terms import shared_term_decline
from coa_serve.tier1.matcher.spacy.binding import (
    _tok_eq,
    as_number,
    concept_tokens,
    empty_bounds,
    is_subject,
    merge_fact_condition,
    range_column,
    range_condition,
    restates,
    same_dim_conflict,
)
from coa_serve.tier1.metric_types import (
    Condition,
    Filter,
    FragmentMetric,
    MemberSpace,
    Op,
    ParamType,
    Polarity,
    Read,
    ResolvedCall,
)
from coa_serve.tier1.values import (
    NullValueResolver,
    ResolvedValue,
    ValueResolver,
    identifier_words,
    normalize_label,
    numeric_value_binding,
)


# Universal grammar comes from spaCy's model (POS, morphology, lemmas, heads). The few
# closed-class words a model can't classify for us — and the model, its dependency labels and
# the tokenization mode — live in the per-language lexicon (``tier1/lexicon/<lang>/``), never
# in-line here. The language is chosen per call (``match(..., language=)``), not at import.
def _lex() -> lexicon.Lexicon:
    return lexicon.active()


# Open-class filler by POS: determiners, pronouns, auxiliaries, conjunctions,
# subordinators, particles, adverbs, adpositions, interjections.
_FILLER_POS = {"DET", "PRON", "AUX", "CCONJ", "SCONJ", "PART", "ADV", "ADP", "INTJ"}
_JOINED = re.compile(r"[^\W\d_][-\u2010-\u2015\u00ad][^\W\d_]")  # "non-Netflix", "non\u2011Netflix", "k-pop"
_NOMINAL_POS = {"NOUN", "PROPN", "NUM"}


def _nlp() -> Language:
    """The active language's spaCy pipeline (tagger, parser, lemmatizer), loaded once."""
    return lexicon.nlp()


def _name_lemmas(name: str) -> frozenset[str]:
    """Lemmas of a metric name's words ("bought_category" → {"buy", "category", …})."""
    return _name_lemmas_in(name, _lex().language)


@functools.lru_cache(maxsize=1024)
def _name_lemmas_in(name: str, language: str) -> frozenset[str]:
    words = " ".join(identifier_words(name))
    return frozenset({*lexicon.tokens(words, language), *(t.lemma_.lower() for t in lexicon.nlp(language)(words))})


def _names_predicate(metric: FragmentMetric, verb_lemma: str) -> bool:
    """Whether ``verb_lemma`` is a word of the metric's own name — a declared predicate."""
    return bool(verb_lemma) and verb_lemma.lower() in _name_lemmas(metric.name)


def _phrase_tokens(phrase: str) -> tuple[str, ...]:
    """A phrase's words, punctuation-stripped exactly as the sentence's words are.

    Otherwise a phrase written with a symbol ("earning $200k or more") could never meet the
    sentence, whose "$200k" is matched as "200k".
    """
    return tuple(w for t in lexicon.tokens(phrase) if (w := _strip_punct(t)))


def _nouns(texts: tuple[str, ...]) -> frozenset[str]:
    """The content words (and base forms) of free text, by the active model's POS tagger.

    Nouns name what a metric's values are ("shows", "ads"); adjectives and adverbs name how
    the author describes them ("online", "streaming"). None of them is a qualifier.
    """
    language = _lex().language
    return frozenset().union(*(_content_words(text, language) for text in texts))


@functools.lru_cache(maxsize=4096)
def _content_words(text: str, language: str) -> frozenset[str]:
    """``_nouns`` for one text, cached: the registry is rebuilt per request from the same descriptions."""
    words: set[str] = set()
    for t in lexicon.nlp(language)(text):
        if t.pos_ in ("NOUN", "PROPN", "ADJ", "ADV") and t.is_alpha:
            words.update({t.lower_, t.lemma_.lower()})
    return frozenset(words)


def _lead_in_words(metric: FragmentMetric) -> set[str]:
    """Schema words that may name a metric's concept: its tables, filter columns, classes."""
    words = concept_tokens(metric)
    for param in metric.parameters.values():
        if param.value_class:
            words.update(identifier_words(param.value_class))
    return words


def warm_up(language: str = lexicon.DEFAULT_LANGUAGE, *, entities: bool = False) -> None:
    """Load a language's pipeline ahead of the first query (called at serve start-up).

    ``entities`` also loads the pipeline with its entity recogniser, which only the model path's wording check reads.
    """
    lexicon.nlp(language)
    if entities:
        lexicon.nlp_with_entities(language)


@dataclass(frozen=True)
class _WTok:
    """A whitespace token with the universal roles spaCy assigned to it.

    Whitespace tokenization is kept (so "k-pop"/"r&b"/multi-word values stay intact);
    spaCy runs over the raw sentence and its POS/dep tags are mapped back onto each
    whitespace token by character overlap.
    """

    text: str
    pos: str
    is_sup: bool  # superlative/comparative by the model's morphology (Degree=Sup|Cmp), in any language
    is_neg: bool
    is_or: bool
    # The syntactic head of this token's representative spaCy token: its POS and lower text.
    # Lets a number be read by WHAT it modifies — "one" heading a fact noun ("workout") is a
    # count, "18" heading the subject ("members") is an age bound — instead of by word lists.
    head_pos: str = ""
    head_text: str = ""
    lemma: str = ""  # spaCy lemma ("doing" → "do"), for matching triggers across inflections
    neg_on: str = ""  # for a negator inside a relative clause on a noun: that noun ("orders")
    in_value: bool = False  # part of a known A-Box value merged before tagging
    bare_verb: bool = False  # a verb in its bare form (UD VerbForm=Inf): may share an earlier auxiliary
    punct_after: bool = False  # the word as written ended in punctuation ("cnn,"): a clause boundary
    # Any mark between this word and the next one ("x,", "x , y", "x - y", "x: y"): the two are not one phrase.
    sep_after: bool = False


def _is_negation(t: Token) -> bool:
    """Whether spaCy marks the token as negation: a negation dependency or ``Polarity=Neg``.

    Both, because neither alone is reliable: in an elliptical "bought X but NOT Y" the parser
    labels "not" ``conj`` (it has no verb to attach to), while the morphology still says
    Polarity=Neg; "never" carries no Polarity feature and is found by its ``neg`` label.
    Model features first. The dependency labels come from the lexicon because label schemes
    differ per model (ClearNLP ``neg``, TIGER ``ng``; UD has none and relies on
    ``Polarity=Neg``); the lexicon's ``negators`` cover what no model marks ("aldri", ない).
    """
    lex = _lex()
    return (
        t.dep_ in lexicon.dep_labels("negation")
        or "Neg" in t.morph.get("Polarity")
        or t.lower_ in lex.negators
        or t.lemma_.lower() in lex.negators
    )


def _value_matcher(values: object) -> PhraseMatcher | None:
    """A PhraseMatcher over the resolver's multi-token values, built once per resolver."""
    from spacy.matcher import PhraseMatcher  # lazy, like the model itself

    # Cached per language: a PhraseMatcher is bound to one pipeline's vocab and tokenizer.
    cache = getattr(values, "_phrase_matchers", None)
    language = _lex().language
    if cache is not None and language in cache:
        return cache[language] or None
    phrases = getattr(values, "phrases", None)
    nlp = _nlp()
    patterns = [d for d in (nlp.make_doc(ph) for ph in phrases()) if len(d) > 1] if phrases else []
    matcher: PhraseMatcher | bool = False
    if patterns:
        matcher = PhraseMatcher(nlp.vocab, attr="LOWER")
        matcher.add("VALUE", patterns)
    with contextlib.suppress(AttributeError, TypeError):  # a frozen/slotted resolver just isn't cached
        object.__setattr__(values, "_phrase_matchers", {**(cache or {}), language: matcher})
    return matcher or None


def _lexicon_words(lex: lexicon.Lexicon) -> set[str]:
    """Every single-entry lexicon word (the multi-word phrases are matched as token tuples)."""
    rng = lex.range
    sets = (
        lex.exclusion, lex.ranking, lex.unsupported_range, lex.attribute_prepositions, lex.light_verbs,
        lex.presentation_words, lex.group_by, lex.list_joiners, lex.existential_quantifiers, lex.disjunction,
        lex.member_nouns, rng.between, rng.between_and, rng.span, rng.exact,
    )  # fmt: skip
    return {w for words in sets for w in words} | set(lex.comparisons)


def _lexicon_matcher() -> PhraseMatcher | None:
    """A PhraseMatcher over the lexicon words the active model's tokenizer would split.

    Only a ``model``-tokenized language can split a lexicon word (``whitespace`` words are
    whole by construction), so for English this is always None.
    """
    lex = _lex()
    if lex.tokenization != "model":
        return None
    return _lexicon_matcher_for(lex.language)


@functools.cache
def _lexicon_matcher_for(language: str) -> PhraseMatcher | None:
    from spacy.matcher import PhraseMatcher

    nlp = lexicon.nlp(language)
    patterns = [d for d in (nlp.make_doc(w) for w in sorted(_lexicon_words(lexicon.load(language)))) if len(d) > 1]
    if not patterns:
        return None
    matcher = PhraseMatcher(nlp.vocab, attr="LOWER")
    matcher.add("LEXICON", patterns)
    return matcher


def _is_punct(c: str) -> bool:
    """ASCII punctuation or any Unicode punctuation (¿ ¡ 「 」 、 。 « »), in every script."""
    return c in string.punctuation or unicodedata.category(c).startswith("P")


def _strip_punct(word: str) -> str:
    """``word`` without leading/trailing punctuation ("¿cuántos" -> "cuántos", "jazz?" -> "jazz")."""
    start, end = 0, len(word)
    while start < end and _is_punct(word[start]):
        start += 1
    while end > start and _is_punct(word[end - 1]):
        end -= 1
    return word[start:end]


def _word_spans(sentence: str, doc: Doc) -> list[tuple[int, int]]:
    """Character spans of the sentence's words, per the active language's tokenization mode.

    ``whitespace`` keeps a spaced-script word whole ("k-pop", "r&b", "30+") and maps the
    model's finer tokens onto it; ``model`` takes the model's own tokens (after values were
    merged), which is the only way to find words in an unspaced script (ja, zh, th).
    """
    if _lex().tokenization == "whitespace":
        return [(m.start(), m.end()) for m in re.finditer(r"\S+", sentence)]
    return [(t.idx, t.idx + len(t.text)) for t in doc if not (t.is_space or t.is_punct)]


def _resolves_whole(values: object, word: str) -> bool:
    """Whether ``word`` (one token, as written) is itself a known value."""
    resolve = getattr(values, "resolve", None)
    hit = resolve([word]) if resolve is not None else None
    return hit is not None and getattr(hit, "n_tokens", 1) == 1


def _merge_value_words(words: list[tuple[int, int]], value_spans: set[tuple[int, int]]) -> list[tuple[int, int]]:
    """Fold the words of one known value into a single word spanning the whole value.

    A value is resolved as ONE unit. Left as separate words, a value with a symbol in it
    ("alternative & punk", "r&b/soul") loses the symbol to punctuation stripping and its
    pieces resolve on their own — "alternative" as a different genre, "punk" via a synonym —
    silently adding a condition the question never asked for.
    """
    out: list[tuple[int, int]] = []
    for start, end in words:
        # Overlap, not containment: "training." still belongs to the value "strength training".
        value = next(((vs, ve) for vs, ve in value_spans if vs < end and start < ve), None)
        if value is None:
            out.append((start, end))
        elif not out or out[-1] != value:
            out.append(value)
    return out


def _cuts_a_word(sentence: str, start: int, end: int) -> bool:
    """Whether a known value's edge splits a spaced word, leaving a non-punctuation part of it outside.

    "running/strength training" holds the value "strength training" inside the word
    "running/strength": merged as a value, the "running/" would vanish. Only punctuation may stand
    outside a value within its word ("training." belongs to "strength training"). A model-tokenized
    language has no spaced words, so nothing is cut there.
    """
    if _lex().tokenization != "whitespace":
        return False
    for m in re.finditer(r"\S+", sentence):
        if m.start() < end and start < m.end():
            outside = sentence[m.start() : start] + sentence[end : m.end()]
            if any(not _is_punct(c) for c in outside):
                return True
    return False


# A number written with a sign or a unit ("-5", "40%", "-.5"): kept whole, never read as its magnitude.
_SIGNED_OR_UNIT = re.compile(r"[-+\u2212]\.?\d|\d[%\u2030\u2031]")
# A decimal written without its leading zero (".99"), inside any opening or closing marks and currency sign
# ("(.5)", "\".5\"", "$.99"): without this the point is stripped as punctuation and ".99" reads as 99.
_LEADING_DECIMAL = re.compile(
    r"[(\[{\"'\u00ab\u201c\u201e\u2018$\u20ac\u00a3\u00a5]*\.(\d+)[.,;:!?)\]}\"'\u00bb\u201d\u2019]*"
)


def _word_text(raw: str, *, known_as_written: bool, slash: bool) -> str:
    """The text the matcher reads for one whitespace word: ``raw`` less the punctuation that is only noise."""
    text = raw if known_as_written else _strip_punct(raw)
    if not known_as_written and (lead := _LEADING_DECIMAL.fullmatch(raw)) is not None:  # ".99" is 0.99, never 99
        return f"0.{lead.group(1)}"
    if re.fullmatch(r"\d+\+", raw) or _is_unit_sign(raw):  # keep "30+" (a >= range), don't strip the "+"
        return raw
    if _SIGNED_OR_UNIT.search(raw):  # "-5", "40%", "-.5": the sign and the unit are part of the number
        return raw.strip("()[]{}\"'\u00ab\u00bb,;:!?")
    return raw if slash else text


def _analyze(sentence: str, values: object = None) -> list[_WTok]:
    """Whitespace-tokenize, then attach each token's spaCy POS/dep/head by char overlap.

    Known values are matched and merged into single tokens BEFORE tagging and parsing, so
    the parser sees "bed bath table" or "arts and craftmanship" as one noun instead of
    words to attach (and an "and"/"do"/"not" inside a value as part of it). Merged tokens
    get a garbage tag from the tagger (it has never seen such a token), so a token inside
    a value is reported as PROPN — we know it is a value — and never as a negator.
    """
    nlp = _nlp()
    doc = nlp.make_doc(sentence)
    value_spans: set[tuple[int, int]] = set()
    matcher = _value_matcher(values) if values is not None else None
    found = [(doc[a:b], True) for _, a, b in matcher(doc)] if matcher is not None else []
    # A lexicon word the tokenizer splits ("または" -> また|は) is merged back into one token
    # the same way, so every lexicon entry is matched whole, in any script.
    lex_matcher = _lexicon_matcher()
    if lex_matcher is not None:
        found += [(doc[a:b], False) for _, a, b in lex_matcher(doc)]
    if found:
        from spacy.util import filter_spans

        is_value = {(sp.start, sp.end): v for sp, v in found}
        spans = filter_spans([sp for sp, _ in found])
        value_spans = {
            (sp.start_char, sp.end_char)
            for sp in spans
            if is_value[(sp.start, sp.end)] and not _cuts_a_word(sentence, sp.start_char, sp.end_char)
        }
        with doc.retokenize() as retok:
            for sp in spans:
                retok.merge(sp)
    for _, proc in nlp.pipeline:
        doc = proc(doc)
    out: list[_WTok] = []
    ends: list[int] = []  # where each word of ``out`` ends in the sentence
    for start, end in _merge_value_words(_word_spans(sentence, doc), value_spans):
        if out and not sentence[ends[-1] : start].isspace() and sentence[ends[-1] : start]:
            out[-1] = replace(out[-1], sep_after=True)  # "Publisher , Quarry Hill": a mark between
        raw = sentence[start:end].lower()
        # Look the word up as written first: punctuation is only noise when the word is not a
        # value with that punctuation ("paramount+" is an app, "paramount" a network). Strip
        # it only from words the data does not know as written.
        known_as_written = (start, end) in value_spans or (values is not None and _resolves_whole(values, raw))
        # A slash between words ("yoga / running", "running/strength", "and/or") is a disjunction the
        # matcher cannot read; a bare "/" is punctuation, so it must not be stripped away to nothing.
        slash = "/" in raw and not known_as_written
        text = _word_text(raw, known_as_written=known_as_written, slash=slash)
        if not text:
            continue
        sp = [t for t in doc if t.idx < end and t.idx + len(t.text) > start]
        rep = next((t for t in sp if t.pos_ not in ("PUNCT", "SPACE")), None)
        in_value = rep is not None and (rep.idx, rep.idx + len(rep.text)) in value_spans
        pos = "PROPN" if in_value else (rep.pos_ if rep else "")
        # The tagger's guess for a merged value is noise, so a value is never a superlative.
        # Superlative or comparative ("most", "biggest", "more", "older"), from the model's morphology.
        is_sup = not in_value and rep is not None and bool({"Sup", "Cmp"} & set(rep.morph.get("Degree")))
        head_pos = rep.head.pos_ if rep else ""
        head_text = rep.head.lower_ if rep else ""
        is_neg = not in_value and any(_is_negation(t) for t in sp)
        is_or = slash or (not in_value and any(t.lower_ in _lex().disjunction for t in sp))
        lemma = text if in_value else (rep.lemma_.lower() if rep else text)
        # A negation inside a relative clause on a fact noun ("orders that are NOT
        # delivered") describes the fact, not the member — record what it modifies.
        neg_on = ""
        if is_neg and rep is not None:
            neg = next(t for t in sp if _is_negation(t))
            if neg.head.dep_ in lexicon.dep_labels("relative_clause") and neg.head.head.pos_ in ("NOUN", "PROPN"):
                neg_on = neg.head.head.lower_
        bare_verb = rep is not None and rep.pos_ == "VERB" and "Inf" in rep.morph.get("VerbForm")
        # A merged value's span stops before the comma written after it ("quarry hill,"): read that comma too.
        punct_after = (bool(raw) and _is_punct(raw[-1]) and not known_as_written) or (
            (start, end) in value_spans and sentence[end : end + 1] in {",", ";"}
        )
        out.append(
            _WTok(
                text,
                pos,
                is_sup,
                is_neg,
                is_or,
                head_pos,
                head_text,
                lemma,
                neg_on,
                in_value,
                bare_verb,
                punct_after,
                sep_after=punct_after,
            )
        )
        ends.append(end)
    return out


@dataclass
class _Phrase:
    tokens: tuple[str, ...]
    metric: FragmentMetric
    preset: str | None  # parameter bindings for this phrase
    is_trigger: bool  # the author also uses this phrase to introduce a value


@dataclass
class MetricRegistry:
    """The typed interface an author uses to register fragment metrics for matching.

    A registry is scoped to one :class:`MemberSpace` — the member family its metrics
    are defined over. A metric is triggered by its name and by each of its preset
    phrases, read from ``FragmentMetric.presets`` so authoring stays in one typed place.
    """

    space: MemberSpace
    values: ValueResolver = field(default_factory=NullValueResolver)
    _phrases: list[_Phrase] = field(default_factory=list)
    _vocabulary: dict[str, frozenset[str]] = field(default_factory=dict)
    _fixed_values: dict[str, set[tuple[str, ...]]] = field(default_factory=dict)
    _name_words: dict[str, frozenset[str]] = field(default_factory=dict)
    _value_classes: frozenset[str] | None = None

    def add(
        self,
        metric: FragmentMetric,
        *,
        triggers: tuple[str, ...] = (),
        vocabulary: tuple[str, ...] = (),
        fixed_aliases: tuple[str, ...] = (),
        synonyms: tuple[str, ...] = (),
    ) -> MetricRegistry:
        """Register a metric. ``triggers`` are extra trigger phrases beyond its name.

        ``vocabulary`` is the author's own text about the metric (its description, synonyms):
        its nouns name what the metric's values are ("shows", "programming", "ads"), so such a
        noun after a bound value restates the condition instead of being an unknown term.
        ``synonyms`` are the author's names for the metric: with its name, triggers and value
        class, every word of them may name it (``own_words``), whatever the tagger makes of it.
        """
        self._vocabulary[metric.name] = _nouns(vocabulary)
        names = (" ".join(identifier_words(metric.name)), *triggers)
        if metric.parameters and all(p.type is ParamType.NUMBER for p in metric.parameters.values()):
            values = {_phrase_tokens(a) for a in fixed_aliases if a not in triggers}
            # A name may spell out the value and the trigger noun ("reality_fans", "fans of").
            name = tuple(identifier_words(metric.name))
            trigger_words = {w for phrase in triggers for w in _phrase_tokens(phrase)}
            end = len(name)
            while end and name[end - 1] in trigger_words:
                end -= 1
            if end:
                values.add(name[:end])
            self._fixed_values[metric.name] = values
            # An explicit alias can start the meaningful suffix of a prefixed identifier ("mo_reality_fans").
            names += tuple(" ".join(name[i:]) for i in range(len(name)) if name[i:end] in values and i < end)
        classes = (" ".join(identifier_words(p.value_class)) for p in metric.parameters.values() if p.value_class)
        self._name_words[metric.name] = frozenset(
            w for text in (*names, *synonyms, *classes) for w in text.lower().split() if w.isalpha()
        )
        # A phrase may both introduce a value and set parameters for that same metric.
        trigger_tokens = dict.fromkeys(_phrase_tokens(name) for name in names)
        # Stored aliases can normalize to the same tokens. Keep the first registered binding.
        presets: dict[tuple[str, ...], str] = {}
        for name in metric.presets:
            presets.setdefault(_phrase_tokens(name), name)
        for tokens in trigger_tokens:
            self._phrases.append(_Phrase(tokens, metric, presets.get(tokens), is_trigger=True))
        for tokens, preset in presets.items():
            if tokens not in trigger_tokens:
                self._phrases.append(_Phrase(tokens, metric, preset, is_trigger=False))
        # Longest phrase first so "interested in" wins over a bare "interested".
        self._phrases.sort(key=lambda p: len(p.tokens), reverse=True)
        self._value_classes = None
        return self

    def fixed_value_at(self, phrase: _Phrase, texts: list[str], start: int) -> bool:
        """Whether the words from ``start`` spell a value of the fixed segment ``phrase`` belongs to."""
        return any(
            value and tuple(texts[start : start + len(value)]) == value
            for value in self._fixed_values.get(phrase.metric.name, ())
        )

    def shared_fixed_value(
        self,
        candidates: list[_Phrase],
        texts: list[str],
        roles: list[str],
        start: int,
    ) -> tuple[list[_Phrase], int] | MatchDecline:
        """Select a fixed condition by the exact value after a shared phrase, or defer to typed candidates."""
        if len({p.metric.name for p in candidates}) < 2 or not any(
            p.metric.name in self._fixed_values for p in candidates
        ):
            return candidates, start
        hits = [
            (p, len(value))
            for p in candidates
            for value in self._fixed_values.get(p.metric.name, ())
            if value and tuple(texts[start : start + len(value)]) == value
        ]
        typed = [p for p in candidates if _licenses_value(p, texts, roles, start, self)]
        if not hits and typed:
            return typed, start
        if hits:
            longest = max(length for _, length in hits)
            fits = [p for p, length in hits if length == longest]
            # A stored value can also license a parameterised segment sharing this predicate.
            if len({p.metric.name for p in fits}) == 1 and not typed:
                return fits, start + longest
        return MatchDecline("a shared phrase needs one named segment value", final=True)

    def vocabulary(self, metric: FragmentMetric) -> frozenset[str]:
        """Nouns of the author's description/synonyms for ``metric`` (empty when none were given)."""
        return self._vocabulary.get(metric.name, frozenset())

    def own_words(self, metric: FragmentMetric) -> frozenset[str]:
        """``vocabulary`` and every word of the metric's name, triggers, synonyms and value class."""
        return self.vocabulary(metric) | self._name_words.get(metric.name, frozenset())

    def classes_named_by(self, word: str) -> frozenset[str]:
        """The value classes ``word`` names: a word of the class's own name, or a word only its takers' names say.

        "genre" names Genre; so does a word of the name, synonyms or triggers of a segment taking Genre that no
        segment taking another class (or none) says. "interest", which every affinity segment's name says, names none.
        """
        metrics = self.metrics()
        out: set[str] = set()
        for cls in {p.value_class for m in metrics for p in m.parameters.values() if p.value_class}:
            if restates(word, set(identifier_words(cls))):
                out.add(cls)
                continue
            takes = [any(p.value_class == cls for p in m.parameters.values()) for m in metrics]
            says = [restates(word, self._name_words.get(m.name, frozenset())) for m in metrics]
            if any(s and t for s, t in zip(says, takes, strict=True)) and not any(
                s and not t for s, t in zip(says, takes, strict=True)
            ):
                out.add(cls)
        return frozenset(out)

    def metric_for_class(self, cls: str) -> tuple[FragmentMetric, str] | None:
        """A registered metric with a value param (ENTITY or ENUM) of class ``cls``, and that param's name.

        Lets a bare value ("jazz" → class genre) bind to the metric whose param expects
        that class, so no trigger phrase is required.
        """
        hits: dict[str, tuple[FragmentMetric, str]] = {}
        for metric in self.metrics():
            for name, param in metric.parameters.items():
                if param.value_class == cls:
                    hits.setdefault(metric.name, (metric, name))
        # Two metrics taking the same class ("bought <category>" vs "returned <category>")
        # leave the predicate unknown — decline rather than pick by registration order.
        return next(iter(hits.values())) if len(hits) == 1 else None

    def metric_for_fact(self, noun: str) -> FragmentMetric | None:
        """A metric whose fact ``noun`` names (its join table / filter column word).

        Lets a bare fact noun with no value ("workout" for does_activity) bind the metric
        as existence — "never logged a workout" -> NOT does_activity:any.
        """
        hits = {m.name: m for m in self.metrics() if any(_tok_eq(noun, c) for c in concept_tokens(m))}
        return next(iter(hits.values())) if len(hits) == 1 else None

    def matches_at(self, tokens: list[str], i: int, lemmas: list[str] | None = None) -> list[_Phrase]:
        """Every registered phrase of the longest length that starts at token ``i``.

        Several metrics may register the same phrase ("a lot of" as an intensity preset on
        app, network and brand affinity). Which one is meant is decided by the value that
        follows, so the caller gets all of them rather than whichever was registered first.
        """
        first = self.match_at(tokens, i, lemmas)
        if first is None:
            return []
        n = len(first.tokens)
        out = []
        for phrase in self._phrases:
            if len(phrase.tokens) != n:
                continue
            window = tokens[i : i + n]
            lem = lemmas[i : i + n] if lemmas else [""] * n
            if len(window) == n and all(
                _tok_eq(w, p) or (lm and _tok_eq(lm, p)) for w, lm, p in zip(window, lem, phrase.tokens, strict=True)
            ):
                out.append(phrase)
        # An exact spelling can carry a different preset from another inflection of the same metric.
        surface = tuple(tokens[i : i + n])
        exact = {p.metric.name for p in out if p.tokens == surface}
        return [p for p in out if p.tokens == surface or p.metric.name not in exact]

    def match_at(self, tokens: list[str], i: int, lemmas: list[str] | None = None) -> _Phrase | None:
        """Return the longest registered phrase that starts at token ``i``, or None.

        With ``lemmas``, a token also matches through its lemma, so an inflected verb hits
        its trigger ("doing yoga" → trigger "do", "logged" → "log").
        """
        for phrase in self._phrases:
            n = len(phrase.tokens)
            window = tokens[i : i + n]
            if len(window) != n:
                continue
            lem = lemmas[i : i + n] if lemmas else [""] * n
            if all(
                _tok_eq(w, p) or (lm and _tok_eq(lm, p)) for w, lm, p in zip(window, lem, phrase.tokens, strict=True)
            ):
                return phrase
        return None

    def metric_value_classes(self) -> frozenset[str]:
        """Entity classes of the registered metrics' parameters that are not member dimensions."""
        if self._value_classes is None:
            self._value_classes = frozenset(
                c for m in self.metrics() for p in m.parameters.values() if (c := p.entity_class)
            ) - set(self.space.dimensions)
        return self._value_classes

    def phrase_texts(self) -> list[str]:
        """Every registered phrase (names, triggers, presets) as text, once each."""
        return list(dict.fromkeys(" ".join(p.tokens) for p in self._phrases))

    def metrics(self) -> list[FragmentMetric]:
        """Every registered metric, once each, in registration order."""
        return list({p.metric.name: p.metric for p in self._phrases}.values())

    def schema_concepts(self) -> set[str]:
        """Every schema word a concept can be named by: dimensions, entity-classes, join tables.

        Recognises an existential no-op ("any activity"): a concept named with no value is
        not a filter, so it is skipped — not a dropped qualifier, since it never narrowed
        the set. The registry owns this, so callers don't reach into its phrase list.
        """
        tokens: set[str] = set()
        for name in self.space.dimensions:
            tokens.update(identifier_words(name))
        for metric in self.metrics():
            tokens.update(p.value_class for p in metric.parameters.values() if p.value_class)
            tokens.update(j.table for j in metric.joins)
        return tokens


class Role(StrEnum):
    """The query role a token plays — the ADR's "small role table" as an enum.

    Backs ``str`` (so a ``role == Role.FILLER`` style check still reads naturally), but gives
    the roles a single typed home instead of bare string literals scattered through match().
    """

    FILLER = "filler"  # scaffolding: read words, repr nouns, age units, open-class function words
    BY = "by"  # "by"/"per" → group-by
    DECLINE = "decline"  # "or"/superlative/ranking → hand to Tier 2
    EXCLUDE = "exclude"  # negation / "without" → NOT
    RANGE = "range"  # numeric/temporal range preposition
    PREP = "prep"  # attribute introducer ("in"/"on"/"at")
    CONTENT = "content"  # a candidate metric phrase or A-Box value


def _in_value_position(k: int, wtoks: list[_WTok], texts: list[str], registry: MetricRegistry) -> bool:
    """Whether token ``k`` sits where a value is expected (see the promotion in match())."""
    j = k - 1
    while j >= 0 and wtoks[j].pos == "DET":  # "in the us": look past the article
        j -= 1
    if j >= 0 and (wtoks[j].pos == "ADP" or texts[j] in _lex().attribute_prepositions):
        return True
    nxt = texts[k + 1] if k + 1 < len(texts) else ""
    return bool(nxt) and (is_subject(nxt, registry.space) or nxt in registry.space.dimensions)


def _confirmed_by_trigger(verb: _WTok, adjacent: bool, metric: FragmentMetric, registry: MetricRegistry) -> bool:
    """Whether a skipped content ``verb`` before a registered trigger is nothing the question says beyond it.

    A request verb ("TELL me how many") only frames the question; a member verb ("who JOINED") restates membership;
    one right before the trigger (``adjacent``) that is a word of the trigger's own metric is part of its phrase.
    Any other is a predicate no definition declares.
    """
    lex = _lex()
    if _listed(verb, lex.attribute_verbs) or _listed(verb, lex.request_verbs):
        return True
    return adjacent and bool({verb.text, verb.lemma} & registry.own_words(metric))


def _listed(w: _WTok, words: frozenset[str]) -> bool:
    """Whether a lexicon list names ``w``, by its surface form or its lemma.

    The lemma lets a lexicon list each word once in its base form ("exclude", "have") and
    still match every inflection the model recognises ("excluding", "had"), so a language
    with rich morphology needs no per-inflection entries. Nouns match by surface form only:
    a content noun whose lemma happens to be a lexicon word ("shows" the value, lemma "show"
    the presentation verb) must stay content, not be dropped as filler.
    """
    if w.text in words:
        return True
    return w.pos not in _NOMINAL_POS and w.lemma in words


def _unread_wording(wtoks: list[_WTok], registry: MetricRegistry) -> MatchDecline | None:
    """Decline finally a question holding wording that changes its fact in a way no condition expresses.

    "hardly", "rarely", "used to", "outside", "other than", "nobody": the spaCy parser tags them as
    adverbs or adpositions, which the matcher treats as filler, so they would silently be dropped.
    The lexicon lists them (``unread_wording``); a question holding one is not a shape any other
    mode can read either, so the decline is final. A word matches by its text or its lemma
    ("stopped" → "stop"). A word that is part of a registered metric's own trigger or preset is the
    author's vocabulary, never a decline.
    """
    own = [p.tokens for p in registry._phrases]
    lex = _lex()
    # A word that is a catalog value ("the MONTHLY plan", "in Outside") is that value, not wording, but only
    # where a value is expected: "members OUTSIDE the us" would otherwise answer with the word dropped.
    texts = [w.text for w in wtoks]
    negating = {p[0] for p in lex.negating_words if len(p) == 1}
    for w in wtoks:
        if w.text in negating and _resolve_at(registry, [w.text]) is not None:
            # A stored value ("None") that is also a negating word: either reading drops or invents a negation.
            return MatchDecline(f"{w.text!r} is both a stored value and a negating word", final=True)
    is_value = [
        w.in_value or (_resolves_whole(registry.values, w.text) and _in_value_position(k, wtoks, texts, registry))
        for k, w in enumerate(wtoks)
    ]
    for phrase in lex.unread_wording:
        if any(_contains_run(tokens, phrase) for tokens in own):
            continue
        n = len(phrase)
        for k in range(len(wtoks) - n + 1):
            window = wtoks[k : k + n]
            if any(is_value[k : k + n]):
                continue
            if all(w.text == p or w.lemma == p for w, p in zip(window, phrase, strict=True)):
                if _request_frame_at(wtoks, k + n):
                    continue  # "could YOU tell me", "I WANT TO know": a request about the fact, not a change to it
                return MatchDecline(
                    f"{' '.join(phrase)!r} changes the fact in a way no condition expresses", final=True
                )
    for k, w in enumerate(wtoks):
        if is_value[k] or any(w.text in tokens or w.lemma in tokens for tokens in own):
            continue
        if _is_unit_sign(w.text):
            # "over 40 %": a unit sign the number does not carry is a different quantity, not punctuation.
            return MatchDecline(f"{w.text!r} is a unit no condition reads", final=True)
        if (
            w.text in lex.verb_scoping_adverbs
            and k + 1 < len(wtoks)
            and wtoks[k + 1].pos in {"VERB", "AUX"}
            and not _request_frame_at(wtoks, k + 1)
        ):
            return MatchDecline(
                f"{w.text!r} before a verb puts the fact in the past; no condition expresses it", final=True
            )
        if (
            (w.text in lex.aspect_verbs or w.lemma in lex.aspect_verbs)
            and _has_verb_complement(wtoks, k + 1)
            and not _request_frame_at(wtoks, k + 1)
        ):
            return MatchDecline(f"{w.text!r} scopes the fact in time or intent; no condition expresses it", final=True)
    return None


def _ends_bound_phrase(texts: list[str], i: int) -> bool:
    """Whether ``texts[i]`` closes a lexicon comparison phrase ("at LEAST"), where it is no ranking word."""
    return any(
        len(phrase) > 1 and i + 1 >= len(phrase) and tuple(texts[i - len(phrase) + 1 : i + 1]) == phrase
        for phrase in _lex().range.bounds
    )


def _has_threshold(registry: MetricRegistry) -> bool:
    """Whether some registered metric takes a number parameter (a threshold a question may state)."""
    return any(p.type is ParamType.NUMBER for m in registry.metrics() for p in m.parameters.values())


def _grades(w: _WTok) -> bool:
    """Whether the adverb says how much, how often or when ("regularly", "still", "monthly"): never filler."""
    lex = _lex()
    forms = {w.text, w.lemma}
    return bool(forms & lex.grading_adverbs) or any(len(p) == 1 and p[0] in forms for p in lex.time_words)


_UNIT_SIGNS = "%\u2030\u2031"


def _is_unit_sign(text: str) -> bool:
    return bool(text) and all(c in _UNIT_SIGNS for c in text)


def _has_verb_complement(wtoks: list[_WTok], j: int) -> bool:
    """Whether a verb follows at ``j`` directly or after "to" ("keep STREAMING", "continue TO use")."""
    if j < len(wtoks) and wtoks[j].pos == "PART" and j + 1 < len(wtoks):
        j += 1
    return j < len(wtoks) and wtoks[j].pos in {"VERB", "AUX"}


def _request_frame_at(wtoks: list[_WTok], j: int) -> bool:
    """Whether the words from ``j`` open a request ("you tell me", "to know"), not a statement of fact.

    A modal or "want" is followed by the asker ("could YOU tell me", "would you …") or by "to" and a
    request verb ("want TO KNOW"). Both are lexicon words, so the same words read in any other frame
    ("members who want to do yoga") still decline.
    """
    lex = _lex()
    if j >= len(wtoks):
        return False
    if wtoks[j].text in lex.request_subjects:
        return True
    return wtoks[j].text == "to" and j + 1 < len(wtoks) and wtoks[j + 1].text in lex.request_verbs


def _contains_run(tokens: tuple[str, ...], run: tuple[str, ...]) -> bool:
    """Whether ``run`` occurs as consecutive words of ``tokens``."""
    n = len(run)
    return any(tokens[k : k + n] == run for k in range(len(tokens) - n + 1))


def _role(w: _WTok) -> Role:
    """Classify a token's universal role from spaCy's POS/dep (plus small residual sets)."""
    if _listed(w, _lex().count_words) or _listed(w, _lex().presentation_words):
        return Role.FILLER
    if _listed(w, _lex().group_by):
        return Role.BY
    if w.is_or or _listed(w, _lex().ranking) or w.is_sup:
        return Role.DECLINE
    if w.is_neg or _listed(w, _lex().exclusion):
        return Role.EXCLUDE
    if _listed(w, _lex().unsupported_range):
        return Role.RANGE
    if _listed(w, _lex().attribute_prepositions):
        return Role.PREP
    if w.pos == "ADV" and not _listed(w, _lex().verified_function_words):
        # An adverb is filler only when the lexicon verifies it changes no condition ("also", "please");
        # any other ("still", "mostly", "regularly") grades the fact, and a skipped grade is a silent failure.
        return Role.CONTENT
    if w.pos in _FILLER_POS and not _JOINED.search(w.text):  # a joined word is content, whatever its tag
        return Role.FILLER
    return Role.CONTENT


def match(sentence: str, registry: MetricRegistry, language: str | None = None) -> MatchResult:
    """Shape a sentence into a ``ResolvedCall`` deterministically, or decline.

    ``language`` selects the lexicon and spaCy model (default: the active language). Build
    the registry under the same language (``lexicon.using``): its trigger phrases are split
    with that language's tokenization.
    """
    if language is None:
        return _match(sentence, registry)
    with lexicon.using(language):
        return _match(sentence, registry)


class _GrammarGuard:
    """A value resolver that never reads a word the question uses as grammar as a value on its own.

    A pronoun, determiner, auxiliary, preposition, conjunction, particle or numeral (the tags the matcher already
    computes: ``lexicon.CLOSED_CLASS_POS``) is no value by itself: "love it", "love us" and "love one" bind nothing,
    whatever a stored value or label spells. Such a word binds only inside a longer span of the question that the
    resolver reads whole ("Showtime One Network"). Everything else is the wrapped resolver's.
    """

    def __init__(self, inner: object, words: frozenset[str]) -> None:
        self._inner = inner
        self._words = words

    def __getattr__(self, name: str) -> object:
        attr = getattr(self._inner, name)  # an attribute the wrapped resolver lacks is lacking here too
        if name not in {"resolve", "resolve_as", "resolve_short_as"}:
            return attr
        return lambda span, *args: self._unless_grammar(span, attr(span, *args))

    def _unless_grammar(self, span: list[str], hit: ResolvedValue | None) -> ResolvedValue | None:
        if hit is not None and hit.n_tokens == 1 and span and normalize_label(span[0]) in self._words:
            return None
        return hit


def _without_grammar_values(registry: MetricRegistry, wtoks: list[_WTok]) -> MetricRegistry:
    """``registry`` reading no word the question tags as grammar as a value on its own (see ``_GrammarGuard``)."""
    words = frozenset(
        w.text for w in wtoks if w.pos in lexicon.CLOSED_CLASS_POS and not w.in_value and w.text.isalpha()
    )
    if not words:
        return registry
    guarded = copy.copy(registry)
    guarded.values = _GrammarGuard(registry.values, words)  # type: ignore[assignment]
    return guarded


def _value_classes_of(registry: MetricRegistry, word: str) -> frozenset[str]:
    """The classes in which ``word`` alone is a stored value (a one-word hit, never the start of a longer one)."""
    classes = {p.value_class for m in registry.metrics() for p in m.parameters.values() if p.value_class}
    resolve_as = getattr(registry.values, "resolve_as", None)
    out = {h.cls for c in classes if resolve_as and (h := resolve_as([word], c)) and h.n_tokens == 1 and h.cls}
    hit = registry.values.resolve([word])
    if hit is not None and hit.n_tokens == 1 and hit.cls:
        out.add(hit.cls)
    return frozenset(out)


def _class_words_before_values(
    wtoks: list[_WTok], roles: list[Role], registry: MetricRegistry
) -> MatchDecline | MetricRegistry:
    """``registry`` reading no class word beside a value of its class as a value; a decline for one elsewhere.

    A value may be labelled with another class's word (a topic "Genres", a genre "Network"). Right before or after a
    value of the class it names ("love the genre comedy", "the comedy genre", "the network Starlight") the word names
    that class: it only says which segment the value is of, and read as a value it would add a condition the question
    never asked for. Right before or after a word naming the value's own class ("the topic Genres", "the Genres
    topic") it is that value. Anywhere else ("interested in genre", "the genre <a topic>") it is a class word or a
    value, and nothing says which: decline. A mark between the two words ("Genres, comedy", "Genres - comedy") lists
    two values, so it never pairs them. A word of a registered phrase ("genre interest in …") is that phrase.
    """
    texts = [w.text for w in wtoks]
    lemmas = [w.lemma for w in wtoks]
    in_phrase: set[int] = set()
    for k in range(len(texts)):
        if (p := registry.match_at(texts, k, lemmas)) is not None:
            in_phrase.update(range(k, k + len(p.tokens)))
    resolve_as = getattr(registry.values, "resolve_as", None)

    def value_in(span: list[str], classes: frozenset[str]) -> bool:
        return resolve_as is not None and any(resolve_as(span, c) is not None for c in classes)

    words: set[str] = set()
    for k, w in enumerate(wtoks):
        if w.in_value or k in in_phrase or roles[k] != Role.CONTENT or not w.text.isalpha():
            continue
        named = registry.classes_named_by(w.text)
        value_of = _value_classes_of(registry, w.text) if named else frozenset()
        others = named - value_of
        if not value_of or not others:
            continue
        j = k + 1
        while j < len(texts) and (roles[j] == Role.FILLER or j in in_phrase):  # "genre FANS OF comedy"
            j += 1
        p = k - 1
        while p >= 0 and roles[p] == Role.FILLER:
            p -= 1
        # The word and the one beside it are one phrase only with nothing but spaces and filler between them.
        nxt = j < len(texts) and not any(wtoks[x].sep_after for x in range(k, j))
        prv = p >= 0 and not any(wtoks[x].sep_after for x in range(p, k))
        if (nxt and value_in(texts[j:], others)) or (prv and value_in(texts[p : p + 1], others)):
            words.add(w.text)  # "the genre comedy", "the comedy genre": the word names comedy's class
            continue
        if (prv and registry.classes_named_by(texts[p]) & value_of) or (
            nxt and registry.classes_named_by(texts[j]) & value_of
        ):
            continue  # "the topic Genres", "the Genres topic": the value, beside its own class's word
        return MatchDecline(class_word_reason(w.text, sorted(others), sorted(value_of)))
    if not words:
        return registry
    guarded = copy.copy(registry)
    guarded.values = _GrammarGuard(registry.values, frozenset(words))  # type: ignore[assignment]
    return guarded


def _match(sentence: str, registry: MetricRegistry) -> MatchResult:
    """Shape a sentence in the active language (see ``match``).

    Universal grammar (filler, prepositions, conjunctions, negation, superlatives)
    comes from spaCy POS/dependency tags; the customer's metric phrases and values come
    from the registry gazetteer and the A-Box value resolver. Honest about structure:
    an unrecognised content word declines rather than being silently skipped, and
    values/qualifiers are never folded in — a value resolves to the longest known span
    and any leftover declines.
    """
    if (d := shared_term_decline(sentence, registry.space, registry.phrase_texts(), registry.values)) is not None:
        return d  # a term two definitions say: whichever one the rest of the question reads, it is a guess
    wtoks = _analyze(sentence, registry.values)
    registry = _without_grammar_values(registry, wtoks)
    if (d := _unread_wording(wtoks, registry)) is not None:
        return d
    texts = [w.text for w in wtoks]
    roles = [_role(w) for w in wtoks]
    cued = _class_words_before_values(wtoks, roles, registry)
    if isinstance(cued, MatchDecline):
        return cued
    registry = cued
    negated = False
    for k in range(len(wtoks)):
        if roles[k] == Role.CONTENT and wtoks[k].pos == "ADV" and not wtoks[k].in_value:
            # An adverb grades a predicate: one the parser attaches to a verb, or to a copula before the
            # predicate. A sentence-final one on a copula ("are into X ONLINE") and one attached to a
            # non-verb ("as WELL as") grade no fact, unless it is a word that grades however it is attached
            # ("regularly", "mostly", "still", "daily": grading_adverbs.txt, time_words.txt). One right before a
            # registered phrase grades it however it is tagged ("SLIGHTLY like X", "like" tagged ADP): kept. So does
            # a two-word one the parser chains onto the phrase ("KIND of like X": kind -> of -> like).
            head = wtoks[k].head_pos
            lemmas_k = [w.lemma for w in wtoks]
            before_phrase = registry.match_at(texts, k + 1, lemmas_k) is not None or (
                k + 2 < len(wtoks)
                and wtoks[k].head_text == texts[k + 1]
                and wtoks[k + 1].head_text == texts[k + 2]
                and registry.match_at(texts, k + 2, lemmas_k) is not None
            )
            if (
                (head not in ("VERB", "AUX") or (head == "AUX" and k == len(wtoks) - 1))
                and not _grades(wtoks[k])
                and not before_phrase
            ):
                roles[k] = Role.FILLER
        negated = negated or wtoks[k].is_neg
        if negated and roles[k] == Role.CONTENT and wtoks[k].pos == "ADV" and _denial_emphasis_at(texts, k):
            roles[k] = Role.FILLER  # "don't REALLY use Netflix": an emphasis that grades nothing under a denial
    for k in range(len(wtoks) - 1):
        # "just GIVE me …": an adverb opening a request for the answer grades nothing.
        if wtoks[k].pos == "ADV" and wtoks[k + 1].text in _lex().request_verbs:
            roles[k] = Role.FILLER
    lemmas = [w.lemma for w in wtoks]
    concepts = registry.schema_concepts()
    # The A-Box is authoritative over spaCy's POS guess for a known entity: a value
    # the resolver recognises but POS mis-tagged as a function word (plan "plus" tagged
    # CCONJ, country "us" tagged PRON) is content, not filler — otherwise it is silently
    # dropped and the query answers a broader question than was asked.
    #
    # But only where a value is grammatically expected — otherwise articles and quantifiers
    # bind as values ("a premium plan" → grade='A', "all members" → region='All'). So a
    # determiner is never promoted, and another function word only in value position:
    # right after a preposition ("on plus", "in the us"), or right before the member subject
    # or a dimension name ("us members", "plus plan").
    for k, role in enumerate(roles):
        if (
            role == Role.FILLER
            and wtoks[k].pos != "DET"
            # "SHOW tenants that love comedy": a request word opening the question is the request, not a value
            # of the same spelling ("Show" the genre) right before the member subject.
            and not (_listed(wtoks[k], _lex().presentation_words) and all(r == Role.FILLER for r in roles[:k]))
            and _in_value_position(k, wtoks, texts, registry)
            and _resolve_at(registry, [texts[k]]) is not None
        ):
            roles[k] = Role.CONTENT
    # A word that is both a range/group-by word and an attribute preposition ("from", "by")
    # keeps that role before a number or a dimension name ("from 2010 to 2012", "by country");
    # before a known value it introduces an attribute ("customers from germany", "tracks by
    # chico buarque").
    for k, role in enumerate(roles):
        if role not in (Role.RANGE, Role.BY) or not _listed(wtoks[k], _lex().attribute_prepositions):
            continue
        nxt = k + 1
        while nxt < len(texts) and wtoks[nxt].pos == "DET":  # "from THE usa"
            nxt += 1
        if (
            nxt < len(texts)
            and texts[nxt] in registry.space.dimensions
            and _names_value_of(texts, roles, nxt, texts[nxt], registry)
        ):
            nxt = _after_filler(texts, roles, nxt + 1)  # "from the STATE OF acre"
        if (
            nxt < len(texts)
            and as_number(texts[nxt]) is None
            and (
                _resolve_at(registry, texts[nxt : nxt + 1]) is not None
                # "customers FROM Bellevue": after an attribute preposition, a value the member
                # shares with a metric is the member's, as after "in".
                or _member_level_hit(registry, texts[nxt : nxt + 1], attribute_position=True) is not None
            )
        ):
            roles[k] = Role.PREP
    read = _read_mode(texts)
    if (d := _unsupported_marker_order(wtoks, texts, roles)) is not None:
        return d
    if (d := _asks_for_another_entity(wtoks, texts, registry)) is not None:
        return d

    group_by: str | None = None
    conditions: list[Condition] = []
    exclude_next = False
    # Negation scope over coordination ("not X and Y"): which kind of negation is open, and
    # where the last excluded condition ended — see coordination_after_exclusion().
    neg_kind: str | None = None  # "prep" (excluding/except/without/…) or "verbal" (not/never)
    last_excl_end: int | None = None
    n_seen = (0, 0)  # (conditions, merges) when last_end was set
    merges = 0  # conditions folded into the previous one: a bind that doesn't grow the list
    last_end = -1  # index right after the most recently bound condition
    bound_at = 0  # where the last-bound condition's words ended (for a threshold right after it)
    by_trigger: set[int] = set()  # indices into conditions of those a registered trigger bound
    saw_subject = False  # a member-noun subject ("customers") seen — enables all-members
    # Schema words naming what the most recent condition is about; a trailing noun that
    # restates one ("free plan", "toronto studios", "boxing workout") is redundant, not a
    # dropped qualifier. Recomputed each iteration from the last-bound condition.
    last_concept: set[str] = set()
    pending_verb: _WTok | None = None  # a skipped content verb that may govern the next value
    pending_next = ""  # the word after it (a phrasal particle: "work OUT")
    after_prep = False  # the token just before was an attribute preposition
    pending_at = -1  # index of pending_verb
    carried: list[_Phrase] = []  # intensity presets seen before a trigger, for the condition it binds
    # Nouns that named a concept BEFORE its value ("a REVIEW SCORE of 1") — each must be
    # confirmed by the next condition bound after it (index into conditions), else decline.
    lead_ins: list[tuple[str, int]] = []
    lead_in_words: set[str] = set().union(*(_lead_in_words(m) for m in registry.metrics()))
    # verb triggers that bound no value — every metric sharing the verb, with where it stood
    bare_triggers: list[tuple[list[FragmentMetric], int]] = []

    def coordinated_with_exclusion(start: int) -> bool:
        """Whether the value at ``start`` is joined to the last exclusion by a conjunction alone.

        A coordinating conjunction with no new verb, auxiliary or negation in between means
        the negation may cover both values — "excluding the us AND canada", "don't do yoga AND
        running". A new predicate ("…and DO cycling", "…but ARE in the uk") ends its scope.
        Read from POS and the matcher's roles, not words: the model gives "and" and "but" the
        same features, so a contrastive "don't do yoga but running" declines too.
        """
        if last_excl_end is None or start < last_excl_end:
            return False
        gap = range(last_excl_end, start)
        return any(wtoks[k].pos == "CCONJ" for k in gap) and not any(
            (wtoks[k].pos in {"VERB", "AUX"} and not wtoks[k].bare_verb) or roles[k] == Role.EXCLUDE for k in gap
        )

    def heads_bound_value(at: int) -> bool:
        return at == last_end and at > 0 and wtoks[at - 1].head_text == wtoks[at].text

    def emit(cond: Condition, start: int | None = None) -> MatchDecline | None:
        # Every bound condition goes through here, so the set and merge invariants apply to all.
        # ``start`` is given only for a value with no predicate of its own ("... and ESPN"): the
        # coordination checks ask whether an earlier negation or intensity reaches it. A condition
        # bound by its own trigger ("... and WATCH ESPN") starts a new clause, so they don't apply.
        nonlocal exclude_next, pending_verb, merges
        exclude_next, pending_verb = False, None
        if start is not None and cond.polarity is Polarity.INCLUDE and coordinated_with_exclusion(start):
            if neg_kind != "prep":  # "don't do yoga and running": neither, or not both?
                return MatchDecline("negation over 'X and Y' is ambiguous (neither, or not both?)", final=True)
            cond = Condition(cond.metric, params=cond.params, polarity=Polarity.EXCLUDE)  # "excluding X and Y"
        if (
            start is not None
            and conditions
            and _elides_intensity(conditions[-1], cond, wtoks, last_end, start, registry.own_words(cond.metric))
        ):
            # "use Netflix a lot and Hulu": does "a lot" cover Hulu too? Either reading is a guess.
            return MatchDecline("an intensity that may or may not cover the next value", final=True)
        if same_dim_conflict(conditions, cond):
            return MatchDecline("multiple values for one member attribute (a set) is not supported", final=True)
        merged = merge_fact_condition(conditions, cond) if cond.metric.joins else None
        if merged is not None:
            conditions[-1] = merged
            merges += 1
        else:
            conditions.append(cond)
        return None

    i = 0
    while i < len(wtoks):
        prev_prep, after_prep = after_prep, False  # only the token right after a preposition
        if (len(conditions), merges) != n_seen:  # a condition was just bound: track where it ended
            n_seen = (len(conditions), merges)
            last_end = i
            last_excl_end = i if conditions[-1].polarity is Polarity.EXCLUDE else None
            bound_at = i
        if conditions:
            last_concept = concept_tokens(conditions[-1].metric) | registry.vocabulary(conditions[-1].metric)
        tok, role = texts[i], roles[i]
        if (n := _subject_phrase_at(texts, i, registry.space)) or is_subject(tok, registry.space):
            saw_subject = True
            i += max(n, 1)
            continue
        # A threshold right after a condition ("YouTube ABOVE 0.8") sets that condition's cutoff, before any range.
        threshold = _threshold_after(texts, roles, i, conditions, range(bound_at, i), last_concept)
        if isinstance(threshold, MatchDecline):
            return threshold
        if threshold is not None:
            k, conditions[k], i = threshold
            bound_at = i
            continue
        # Numeric ranges ("under 25", "between 18 and 34", "more than 2") are tried
        # before the range/ranking declines, since "under"/"more" otherwise decline.
        range_start = i
        ranged = _try_range(texts, roles, wtoks, i, registry, exclude_next) or _try_comparison(
            texts, roles, i, registry, exclude_next
        )
        if ranged is not None:
            new_conditions, i = ranged
            if (reason := empty_bounds(new_conditions[0].metric.filters)) is not None:
                # "aged 30 to 20": no member can satisfy it, so the answer would be a confident zero.
                return MatchDecline(reason, final=True)
            if texts[range_start] in _lex().comparisons and _follows_fact(
                conditions, pending_verb, new_conditions[0], texts[i : i + 1]
            ):
                return _temporal_after_fact(texts[range_start])
            if (d := emit(new_conditions[0], range_start)) is not None:
                return d
            continue
        if role == Role.DECLINE and (wtoks[i].is_or or registry.match_at(texts, i, lemmas) is None):
            # (A superlative that starts a registered phrase, an author's "fewest visits", is that phrase.)
            # OR and ranking are shapes Tier 1 refuses whoever reads them; a comparative ("more")
            # may still be a range another mode can read.
            final = wtoks[i].is_or or (_listed(wtoks[i], _lex().ranking) and not _ends_bound_phrase(texts, i))
            return MatchDecline(f"unsupported term {tok!r}", final=final)
        if role == Role.RANGE or tok in _lex().comparisons:
            # A range Tier 1 cannot bind is refused whoever reads it, unless a threshold is stated for a metric
            # that has one ("score above 0.7"): the model mode reads that, and its grounder checks the
            # comparison, the number and the words that state them.
            reads_threshold = i + 1 < len(texts) and as_number(texts[i + 1]) is not None and _has_threshold(registry)
            return MatchDecline(f"numeric/temporal range not supported here ({tok!r})", final=not reads_threshold)
        if role == Role.EXCLUDE:
            if wtoks[i].neg_on and any(restates(wtoks[i].neg_on, concept_tokens(m)) for m in registry.metrics()):
                # "customers who have orders that are NOT delivered": the negation describes
                # the order (an order whose status isn't X), not the customer — not an
                # exclusion of customers. No representation for that here → decline. Only a
                # schema fact counts: the parser also hangs "who never bought…" on a nearby
                # value ("customers in alto alegre who never…"), which is not a fact.
                return MatchDecline(f"negation describes {wtoks[i].neg_on!r}, not the member")
            if exclude_next:
                # A second negator before anything was bound ("NOT bought anything that WASN'T
                # by X" = only X): a negated negation, which one NOT EXISTS cannot express.
                return MatchDecline(f"double negation ({tok!r}) is not supported", final=True)
            exclude_next = True
            neg_kind = "prep" if _listed(wtoks[i], _lex().exclusion) else "verbal"
            i += 1
            continue
        if (
            role == Role.BY
            and wtoks[i].pos != "ADP"
            and (
                i + 1 == len(texts)
                or _subject_phrase_at(texts, i + 1, registry.space)
                or is_subject(texts[i + 1], registry.space)
            )
        ):
            # "how many EACH" ends the sentence: a non-adposition group-by word with nothing after it
            # groups nothing. "list EACH customer" quantifies the member, not a dimension. Before any
            # other word it stays a group-by (an unknown dimension declines).
            i += 1
            continue
        if role == Role.BY:
            result = _parse_group_by(texts, i, registry, group_by)
            if isinstance(result, MatchDecline):
                return result
            group_by, i = result
            continue
        if role == Role.PREP:
            i += 1  # attribute introducer ("in"/"on"/"at") — the value after it binds
            after_prep = True
            continue

        candidates = _phrase_candidates(registry, texts, wtoks, lemmas, i)
        if candidates and any(p.is_trigger for p in candidates):
            # "love" as one segment's trigger and another segment's level word: the question names the first, or
            # grades a value of the second; nothing here says which.
            named = {p.metric.name for p in candidates if p.is_trigger}
            graded = sorted(
                {
                    p.metric.name
                    for p in candidates
                    if not p.is_trigger and p.metric.name not in named and _entity_param(p.metric) is not None
                }
            )
            if graded:
                said = " ".join(candidates[0].tokens)
                return MatchDecline(f"{said!r} names {sorted(named)[0]!r} and is a preset of {graded[0]!r}")
        if candidates and not any(p.is_trigger for p in candidates):
            j = i + len(candidates[0].tokens)
            while j < len(texts) and roles[j] == Role.FILLER:
                j += 1
            support = _support_noun(wtoks, texts, roles, lemmas, j, registry) if j == i + 1 else None
            if support is not None:
                # "ANY interest in watching …": the preset before a support noun grades its predicate.
                bare_triggers = [b for b in bare_triggers if b[1] != len(conditions)]  # the support verb
                carried, i = support[1], support[0]
                continue
            after = [p for p in registry.matches_at(texts, j, lemmas) if p.is_trigger]
            if after and {p.metric.name for p in after} & {p.metric.name for p in candidates}:
                # "REGULARLY tune in to …", "have EVER tuned in to …": the intensity comes before
                # the verb; carry it to the condition the verb binds.
                prev = wtoks[i - 1] if i > 0 else None
                if (
                    prev is not None
                    and prev.pos == "ADV"
                    and not prev.in_value
                    and roles[i - 1] == Role.FILLER
                    and prev.head_text in candidates[0].tokens
                ):
                    # "HARDLY ever watch": an adverb whose head is the preset grades it; never skip it.
                    # One headed by the verb ("ALSO regularly watch") qualifies the clause, not the level.
                    return MatchDecline(f"{texts[i - 1]!r} qualifies {' '.join(candidates[0].tokens)!r}")
                carried, i = candidates, j
                continue
            # No name or trigger follows: the preset modifies the value after it ("LOVE reality"), so only a
            # segment that takes a value can be its condition. A segment with no value is a condition only where
            # the question names it; its level word alone ("love") never selects it.
            valued = [p for p in candidates if _entity_param(p.metric) is not None]
            fixed = [p for p in candidates if registry.fixed_value_at(p, texts, j)]
            if not valued and not fixed:
                said = " ".join(candidates[0].tokens)
                return MatchDecline(f"preset {said!r} modifies no condition the question names")
            if not fixed:  # a fixed segment's value after the phrase is chosen among them below (shared_fixed_value)
                candidates = valued
        phrase = candidates[0] if candidates else None
        if phrase is not None and any(w.in_value for w in wtoks[i : i + len(phrase.tokens)]):
            # A trigger word inside a known value is part of the value ("bought PURCHASED aac
            # audio file": the media type, not the verb) — binding the trigger would cut the
            # value down to a different, shorter one.
            phrase = None
        if phrase is not None and len(phrase.tokens) == 1 and wtoks[i].pos == "AUX":
            # A one-word trigger spaCy tagged as an auxiliary is scaffolding, not the
            # metric: "do" in "do we have" is AUX, "do" in "do yoga" is VERB. Don't let
            # the auxiliary fire the metric and then demand a value that isn't there.
            phrase = None
        if phrase is None:
            if role == Role.FILLER:
                after_prep = prev_prep and wtoks[i].pos == "DET"  # "on THE Starlight": the value still follows "on"
                i += 1
                continue
            if wtoks[i].pos == "ADV" and (d := _adverb_before_trigger(registry, wtoks, texts, i, lemmas)) is not None:
                return d
            if restates(tok, last_concept):
                i += 1
                continue
            if tok in registry.space.dimensions:
                if _restates_dimension(conditions, tok, last_end, i) or _names_value_of(texts, roles, i, tok, registry):
                    # "Sao Paulo STATE", "the STATE of CA": the dimension's name next to its own
                    # value restates the condition; it is not a group-by without "by".
                    i += 1
                    continue
                return MatchDecline(f"dimension {tok!r} named without 'by' — say 'by {tok}'")
            # A bare value ("premium", "Germany", "jazz", "Taylor Swift") binds by its
            # resolved class — to a member dimension (attribute filter) or a metric whose
            # entity param is that class.
            bound_start = i
            bound = _bind_standalone(texts, roles, i, registry, exclude_next)
            if bound is not None:
                condition, i = bound
                if (
                    prev_prep
                    and as_number(texts[bound_start]) is not None
                    and _follows_fact(conditions, pending_verb, condition, texts[i : i + 1])
                ):
                    # "did yoga IN 2022": a number after the fact's preposition is when the fact happened.
                    return _temporal_after_fact(texts[bound_start])
                if (
                    prev_prep
                    and not condition.metric.name.startswith("attr:")
                    and any(not c.metric.name.startswith("attr:") for c in conditions)
                ):
                    # "R&B/Soul tracks FROM Amy Winehouse": a preposition hangs a second fact
                    # value off the first — the SAME track must satisfy both. Two independent
                    # conditions could be met by different tracks, so decline.
                    return MatchDecline(f"{texts[bound_start]!r} qualifies the previous fact; not supported")
                if condition.metric.name.startswith("attr:") and pending_verb is not None:
                    if not _verb_states_attribute(pending_verb, pending_next, condition.metric.name, registry.space):
                        # "customers BILLED in Germany": the verb makes the value a fact of
                        # another entity (the invoice), not the member's own country —
                        # filtering the member attribute would answer a different question.
                        return MatchDecline(f"unrecognised predicate {pending_verb.text!r} for {texts[i - 1]!r}")
                elif pending_verb is not None and not _names_predicate(
                    condition.metric, pending_verb.lemma or pending_verb.text
                ):
                    # "members who HATE jazz": the value binds a governed metric by class
                    # alone, but the predicate is a verb no metric declares — answering would
                    # silently turn "hate" into "listens to". Decline. A verb in the metric's
                    # own name ("bought" for bought_category) is the author's predicate.
                    return MatchDecline(f"unrecognised predicate {pending_verb.text!r} for {texts[i - 1]!r}")
                if (d := emit(condition, bound_start)) is not None:
                    return d
                continue
            # Negated bare existence: "never logged a single workout" — an exclusion over a
            # bare fact noun (no value, no trigger) means "has none of that fact".
            if exclude_next:
                neg = _try_fact_existence(wtoks, texts, roles, i, registry)
                if neg is not None:
                    metric, i = neg
                    if (d := emit(Condition(metric, params={}, polarity=Polarity.EXCLUDE))) is not None:
                        return d
                    continue
            # A VERB that isn't a registered metric trigger is scaffolding ("show",
            # "pull", "signed up") — skip it (spaCy POS, no verb list).
            if wtoks[i].pos == "VERB":
                if _listed(wtoks[i], _lex().group_by_verbs) and any(r == Role.BY for r in roles[i + 1 :]):
                    # "BREAK down … by zip code", "GROUPED by country": the group-by's own verb.
                    i += 1
                    continue
                if not _listed(wtoks[i], _lex().light_verbs):
                    pending_verb = wtoks[i]  # remembered: it may be the predicate of the next value
                    pending_at = i
                    pending_next = texts[i + 1] if i + 1 < len(texts) else ""
                i += 1
                continue
            # A trailing noun restating the just-bound concept ("boxing workout",
            # "toronto studios") is redundant — absorb it rather than decline.
            # "any activity" / "every plan": an existential quantifier before a schema
            # concept names it with no value — not a filter, so skip it (no-op), don't
            # decline. It never narrowed the set, so skipping drops no qualifier.
            if i > 0 and texts[i - 1] in _lex().existential_quantifiers and restates(tok, concepts):
                i += 1
                continue
            # A noun naming a schema concept ahead of its value ("gave a review score of 1")
            # is held, then checked against what binds next — the mirror of the trailing
            # restatement above. Not confirmed → declined after the loop, never dropped.
            if wtoks[i].pos in {"NOUN", "PROPN"} and restates(tok, lead_in_words):
                lead_ins.append((tok, len(conditions)))
                after_prep = prev_prep  # "on the NETWORK Starlight": the class word between them, too
                i += 1
                continue
            support = _support_noun(wtoks, texts, roles, lemmas, i, registry)
            if support is not None:
                # "have shown ANY INTEREST IN watching biographies": the noun only carries the
                # predicate after it; its determiner, when a preset of that predicate, grades it.
                k, presets = support
                bare_triggers = [b for b in bare_triggers if b[1] != len(conditions)]  # the support verb
                carried, i = presets, k
                continue
            # Any other unresolved content (a noun like "widgets") is an unknown
            # metric/value → decline, so noun content is never silently dropped.
            return _unrecognised(tok, registry, final=heads_bound_value(i))

        trigger_at = i
        if (
            conditions
            and trigger_at == last_end
            and last_end > 0
            and not wtoks[last_end - 1].punct_after
            and len(conditions) - 1 in by_trigger
            and _entity_param(phrase.metric) is not None
        ):
            # "watch CNN a lot USE Netflix a lot": two conditions side by side, nothing joining them.
            return MatchDecline("two conditions with nothing joining them", final=True)
        if (
            neg_kind == "verbal"
            and not exclude_next
            and wtoks[trigger_at].bare_verb
            and coordinated_with_exclusion(trigger_at)
        ):
            # "didn't watch CNN and WATCH ESPN": a bare verb after a coordinated negation may
            # share its auxiliary — the negation may cover it, or not.
            return MatchDecline("a negation whose reach over the next verb is unclear", final=True)
        if neg_kind == "prep" and not exclude_next and coordinated_with_exclusion(trigger_at):
            # "except those who bought auto AND paid with boleto" excludes the PAIR (not
            # auto OR not boleto) — that needs OR, which a conjunction of conditions can't say.
            return MatchDecline("an exclusion over 'X and Y' needs OR", final=True)
        if pending_verb is not None and heads_bound_value(pending_at):
            # The previous value modifies this unresolved word. A later trigger cannot account for it.
            return MatchDecline(f"unrecognised qualifier {pending_verb.text!r} after a bound value", final=True)
        verb_before = pending_verb is not None and pending_at == trigger_at - 1  # "KEEP getting …"
        i += len(phrase.tokens)
        trigger_end = i
        if pending_verb is not None and not _confirmed_by_trigger(pending_verb, verb_before, phrase.metric, registry):
            # "RECRUITED members love chess", "members recruited love chess": a content verb no metric declares,
            # which the trigger does not take in, is what the question says too; answering would drop it. Right
            # before the trigger it grades that fact itself, so no other mode may read it either (as "KEEP getting").
            return MatchDecline(f"unrecognised predicate {pending_verb.text!r}", final=verb_before)
        pending_verb = None  # a registered trigger is the predicate
        # "been shown ANY Panera ads", "watch A LOT OF CNN": an intensity preset between the
        # trigger and its value belongs to the same condition. Kept per metric, so the value
        # can still choose between metrics that share the trigger.
        trigger_metrics = {p.metric.name for p in candidates}
        # Only a condition that reads a value takes the preset after its trigger: after a named segment with no
        # value ("movie fans INTERESTED IN travel") the preset leads the next value, so it is left for that one.
        takes_value = any(_entity_param(p.metric) is not None for p in candidates)
        lead = [
            p
            for p in (registry.matches_at(texts, i, lemmas) if takes_value else [])
            if p.preset and p.metric.name in trigger_metrics
        ]
        if lead:
            if phrase.preset and not phrase.is_trigger:
                # "SOMETIMES LOVE comedy": two level words lead one value, and nothing says which sets the level.
                said = f"{' '.join(phrase.tokens)!r} and {' '.join(lead[0].tokens)!r}"
                return MatchDecline(f"two level words, {said}, lead one value", final=True)
            i += len(lead[0].tokens)
        elif carried:
            lead = [p for p in carried if p.metric.name in trigger_metrics]
        carried = []
        selected = registry.shared_fixed_value(candidates, texts, roles, i)
        if isinstance(selected, MatchDecline):
            return selected
        fixed_named = selected[1] > i  # a fixed segment's own value follows the phrase: it names the segment
        candidates, i = selected
        phrase = candidates[0]
        value_from = i
        entity = _entity_param(phrase.metric)
        polarity = Polarity.EXCLUDE if exclude_next else Polarity.INCLUDE
        exclude_next = False
        chosen: str | None = None
        # Several segments share the phrase ("interested in" on a genre, a topic and a channel segment), so the
        # value after it chooses. A descriptive word of exactly one of them right before the value ("interested in
        # GENRE harbor") names that one: the word, the value and the phrase are one condition, of its class.
        if (
            entity is not None
            and len({p.metric.name for p in candidates if _entity_param(p.metric)}) > 1
            and (chosen := _named_before_value(texts, roles, i, registry, candidates)) is not None
        ):
            candidates = [p for p in candidates if p.metric.name == chosen]
            phrase, entity = candidates[0], _entity_param(candidates[0].metric)
        if entity is not None:
            expected = tuple(p.metric.parameters[e].value_class for p in candidates if (e := _entity_param(p.metric)))
            descriptive = frozenset().union(*(registry.vocabulary(p.metric) for p in candidates))
            if chosen is not None:
                descriptive |= registry.own_words(phrase.metric)  # the word that named it is not the value
            in_classes: list[tuple[str, str]] = []
            resolved, i = _read_value(texts, roles, i, registry, expected, descriptive, in_classes)
            if resolved is None and _nominal_trigger_then_preposition(wtoks, roles, trigger_end, phrase):
                # "members with genre INTEREST IN mystery": the noun trigger takes its object through a preposition
                # that is part of the noun phrase, not an attribute marker; the value is what follows it.
                resolved, i = _read_value(texts, roles, value_from + 1, registry, expected, descriptive, in_classes)
            if resolved is None and _names_last_value(
                phrase, lead, conditions, polarity, roles, range(bound_at, trigger_at)
            ):
                # "a YouTube APP AFFINITY above 0.8": a trigger after its value names the same condition.
                bound_at = i
                continue
            said = f"preset {phrase.preset!r}" if phrase.preset else repr(" ".join(phrase.tokens))
            if resolved is None and (ambiguous := _ambiguity(candidates, in_classes)) is not None:
                # "interested in harbor", a genre and a topic: either segment takes it and nothing says which. Telling
                # them apart is the question's intent, which Tier 1 does not guess: decline, saying why.
                return MatchDecline(ambiguous)
            if resolved is None:
                # No value followed the trigger. If a trailing noun restates the metric's
                # own fact ("follow a coach at all"), it means ANY — bind existence (join,
                # no value filter). Otherwise the value is genuinely missing → decline.
                existence = _try_fact_existence(
                    wtoks, texts, roles, i, registry, phrase.metric, negated=polarity is Polarity.EXCLUDE
                )
                if existence is not None:
                    metric, i = existence
                    if (d := emit(Condition(metric, params={}, polarity=polarity))) is not None:
                        return d
                    continue
                if len(phrase.tokens) == 1 and wtoks[trigger_at].pos == "VERB":
                    # A bare verb trigger with no value of its own ("never DONE anything in
                    # nyc", "never LOGGED a single workout") is just the clause's verb: step
                    # past it and let the rest bind (negated existence, attributes). It is a
                    # declared predicate, so it is not an unknown verb.
                    i = trigger_at + 1
                    exclude_next = polarity is Polarity.EXCLUDE
                    # ...but only if a LATER condition binds that same fact; checked after
                    # the loop, so "members who follow" never silently becomes all members.
                    sharing = list({p.metric.name: p.metric for p in candidates}.values())
                    bare_triggers.append((sharing, len(conditions)))
                    continue
                takers = sorted({p.metric.name for p in candidates if _entity_param(p.metric)})
                if value_from < len(texts) and set(expected) & set(getattr(registry.values, "capped", ())):
                    return _unrecognised(texts[value_from], registry)  # a capped class may simply not hold it
                return MatchDecline(f"{', '.join(map(repr, takers))} expects a value that resolves to a known entity")
            # The value decides between metrics that share the phrase: keep the one whose entity
            # parameter is the value's class. None or several -> fall through to the class guard.
            fits = [
                p
                for p in candidates
                if (e := _entity_param(p.metric))
                and resolved.cls
                and p.metric.parameters[e].value_class == resolved.cls
            ]
            if len(rivals := sorted({p.metric.name for p in fits})) > 1:
                # A level word or a trigger two segments share, before a value both take ("follow travel"): nothing
                # in the phrase says which segment it is, so binding the first registered would be a guess.
                return MatchDecline(f"{said} could modify {rivals[0]!r} or {rivals[1]!r}")
            # Spellings of one phrase on the same metric ("keep getting" / "keeps getting") are
            # not rivals: the choice is between metrics.
            if len({p.metric.name for p in fits}) > 1:
                return MatchDecline("a shared phrase and value name several segments", final=True)
            if len(candidates) > 1 and fits:
                phrase, entity = fits[0], _entity_param(fits[0].metric)
            param = phrase.metric.parameters[entity]
            # Class guard: if the value's A-Box class contradicts the triggered param's
            # class ("play Bad Bunny" → an artist under a genre trigger), re-route to the
            # metric whose param is that class rather than writing it to the wrong column.
            if param.value_class and resolved.cls and resolved.cls != param.value_class:
                # A preset's bindings belong to THIS metric's params; they can't carry onto a
                # different metric, so re-routing by class would silently drop them. Decline
                # rather than answer a preset phrase ("fanatics about …") without its preset.
                if phrase.preset and phrase.metric.presets.get(phrase.preset):
                    return MatchDecline(f"preset {phrase.preset!r} cannot apply to a {resolved.cls} value")
                hit = registry.metric_for_class(resolved.cls)
                if hit is None:
                    return MatchDecline(f"{resolved.value!r} is a {resolved.cls}, not a {param.value_class}")
                metric, param_name = hit
                head = wtoks[i - 1].head_text
                own_words = set().union(*(registry.vocabulary(p.metric) | concept_tokens(p.metric) for p in candidates))
                if restates(head, own_words) and not restates(
                    head, registry.vocabulary(metric) | concept_tokens(metric)
                ):
                    # "watch SCIENCE and tech SHOWS": the value's head noun names the triggered
                    # metric's kind of value, so the class match is a near-miss name, not a re-route.
                    return MatchDecline(
                        f"{resolved.value!r} is a {resolved.cls}, but {head!r} names a {param.value_class}"
                    )
                if phrase.preset is None and not restates(head, registry.vocabulary(metric) | concept_tokens(metric)):
                    # A segment's own name or declared trigger ("buy from", "study") sits right before a value of
                    # another class and nothing in the question names that class ("science CONTENT"): the question
                    # said that relation, so the value binds only to a segment that declares it. Re-routing by class
                    # would answer another relation ("members who study Chess" as the members who like Chess).
                    takers = sorted({p.metric.name for p in candidates if _entity_param(p.metric)})
                    taking = sorted(
                        {
                            cls
                            for p in candidates
                            if (e := _entity_param(p.metric)) and (cls := p.metric.parameters[e].value_class)
                        }
                    )
                    return MatchDecline(
                        f"{' '.join(phrase.tokens)!r} belongs to {', '.join(takers)} (a value of {', '.join(taking)}); "
                        f"{resolved.value!r} is a {resolved.cls}",
                        final=True,
                    )
                bound = Condition(metric, params={param_name: resolved.value}, polarity=polarity)
                if (d := emit(bound)) is not None:
                    return d
                continue
            # A trigger's own bindings apply unless the question supplies an explicit intensity.
            phrase_bindings = phrase.metric.presets.get(phrase.preset or "", {})
            params = {} if phrase.is_trigger else dict(phrase_bindings)
            if lead:
                own = next((p for p in lead if p.metric.name == phrase.metric.name), None)
                if own is None:
                    return MatchDecline(f"{texts[trigger_end]!r} does not apply to {phrase.metric.name!r}")
                params = {**phrase.metric.presets.get(own.preset or "", {}), **params}
            if params.get(entity, resolved.value) != resolved.value:
                # The preset already binds this parameter to another value: the question says two things.
                return MatchDecline(
                    f"{resolved.value!r} conflicts with preset {phrase.preset!r} ({entity}={params[entity]!r})"
                )
            params[entity] = resolved.value
            value_at = i - resolved.n_tokens
            if (phrase.preset or lead) and any(
                wtoks[k].pos == "CCONJ" or any(p.preset for p in registry.matches_at(texts, k, lemmas))
                for k in range(value_from, value_at)
            ):
                # "love it AND LIKE travel": a conjunction or another level word stands between the level word and
                # the value read for it, so the level is not that value's.
                return MatchDecline(f"{texts[trigger_at]!r} does not grade {resolved.value!r}", final=True)
            vocab = registry.vocabulary(phrase.metric)
            descriptive = vocab | concept_tokens(phrase.metric)

            def skippable(k: int, words: frozenset[str] = descriptive) -> bool:
                # A conjunction ends this condition: a preset after it ("jazz AND skeptical of rock")
                # belongs to the next condition, never to this one.
                if wtoks[k].pos == "CCONJ":
                    return False
                return roles[k] == Role.FILLER or restates(texts[k], words)

            def ends_clause(k: int) -> bool:
                return (
                    k >= len(texts)
                    or wtoks[k].pos in {"CCONJ", "SCONJ", "PUNCT"}
                    or roles[k] == Role.EXCLUDE
                    or registry.match_at(texts, k, lemmas) is not None
                )

            trailing = _trailing_preset(
                registry, phrase.metric, params, texts, lemmas, i, skippable=skippable, ends_clause=ends_clause
            )
            if trailing is not None:
                bindings, i = trailing
                params.update(bindings)
            denied = polarity is Polarity.EXCLUDE
            if denied and (n := _denial_emphasis_at(texts, i)):
                i += n  # "aren't into science AT ALL": strengthens the denial, grades nothing
            dropped = _dropped_qualifier(phrase.metric, params, wtoks, texts, value_from, value_at, verb_before, vocab)
            if (
                dropped is None
                and trigger_at > 0
                and roles[trigger_at - 1] == Role.FILLER
                and wtoks[trigger_at - 1].pos == "ADV"
                and not (denied and _denial_emphasis_at(texts, trigger_at - 1) == 1)
            ):
                # "are HEAVILY exposed to Jeep": an adverb before the trigger modifies it.
                dropped = _dropped_qualifier(
                    phrase.metric, params, wtoks, texts, trigger_at - 1, trigger_at, False, vocab
                )
            if dropped is None and i < len(wtoks) and wtoks[i].pos == "ADV" and not wtoks[i].in_value:
                # An adverb right after the value modifies it ("use STARZ regularly"); if it is
                # not one of the metric's presets it would be skipped as filler — same rule.
                dropped = _dropped_qualifier(phrase.metric, params, wtoks, texts, i, i + 1, False, vocab)
            if dropped is not None:
                return dropped
            by_trigger.add(len(conditions))
            if (
                d := emit(Condition(phrase.metric, params={**phrase_bindings, **params}, polarity=polarity))
            ) is not None:
                return d
            continue
        if phrase.preset and not fixed_named:
            # A segment with no value is named by its name, a synonym or a trigger, never by a level word alone.
            return MatchDecline(f"preset {phrase.preset!r} alone does not name {phrase.metric.name!r}")
        # "LOVE podcast fans": a preset carried to the segment named right after it sets that segment's level.
        own = next((p for p in lead if p.metric.name == phrase.metric.name and p.preset), None)
        params = dict(phrase.metric.presets.get(own.preset, {})) if own is not None and own.preset else {}
        if fixed_named and phrase.preset and not params:  # "LOVE reality": the level word beside the fixed value
            params = dict(phrase.metric.presets.get(phrase.preset, {}))
        if (d := emit(Condition(phrase.metric, params=params, polarity=polarity))) is not None:
            return d

    if exclude_next:
        return MatchDecline("an exclusion ('not' / 'excluding') with nothing to exclude")
    if pending_verb is not None and not _listed(pending_verb, _lex().attribute_verbs):
        # A content verb nothing after it confirmed ("how much did each country SPEND"): its
        # meaning would be dropped, answering a different question — decline. A member verb
        # ("customers in Germany who SIGNED UP") only restates membership, so nothing is lost.
        return MatchDecline(f"unrecognised predicate {pending_verb.text!r}")
    for word, at in lead_ins:
        if at >= len(conditions) or not restates(word, _lead_in_words(conditions[at].metric)):
            return MatchDecline(f"unrecognised term {word!r}")
    for metrics, start in bare_triggers:
        # A verb shared by several metrics ("watch" for genre and network) is satisfied by a
        # later condition on ANY of them — whichever the value chose.
        tables = {j.table for m in metrics for j in m.joins}
        if not any(tables & {j.table for j in c.metric.joins} for c in conditions[start:]):
            return MatchDecline(f"{metrics[0].name!r} has no value and nothing after it binds that fact")
    collapsed = _one_copy_per_number_metric(conditions)
    if isinstance(collapsed, MatchDecline):
        return collapsed
    conditions = collapsed
    if not conditions and not (saw_subject or group_by is not None):
        return MatchDecline("no known metric in the sentence")
    if group_by is not None and read is Read.MEMBERS:
        read = Read.COUNT  # a bare "by <dimension>" means a count per group
    group_join = registry.space.dimension_joins.get(group_by) if group_by else None
    if group_join is not None and any(j.table == group_join.table for c in conditions for j in c.metric.joins):
        # "do yoga by studio_city" would group by every workout's city, not the yoga one's.
        return MatchDecline(f"grouping by {group_by!r} is not tied to the row a condition matched", final=True)
    call = ResolvedCall(space=registry.space, conditions=tuple(conditions), read=read, group_by=group_by)
    return replace(call, elliptical=needs_earlier_turn(call, names_member=saw_subject))


def _licenses_value(phrase: _Phrase, texts: list[str], roles: list[str], i: int, registry: MetricRegistry) -> bool:
    slot = _entity_param(phrase.metric)
    if slot is None:
        return False
    cls = phrase.metric.parameters[slot].value_class
    hit, _ = _read_value(texts, roles, i, registry, (cls,), registry.vocabulary(phrase.metric))
    return hit is not None and (not cls or hit.cls == cls)


def _phrase_candidates(
    registry: MetricRegistry, texts: list[str], wtoks: list[_WTok], lemmas: list[str], i: int
) -> list[_Phrase]:
    """Keep lemma matches that agree with the word's role in this sentence."""
    candidates = registry.matches_at(texts, i, lemmas)
    if (
        candidates
        and texts[i] != candidates[0].tokens[0]
        and wtoks[i].pos in ("NOUN", "PROPN")
        and lexicon.base_form(texts[i]) != lexicon.base_form(candidates[0].tokens[0])
    ):
        # "health SHOWS" is a noun; it reaches the verb trigger "shown" only through the
        # verb lemma. Inflection equivalence for a noun is its noun base form (soccerfans
        # == soccerfan), not a shared verb lemma.
        candidates = []
    if candidates and _listed(wtoks[i], _lex().presentation_words) and texts[i] != candidates[0].tokens[0]:
        # "SHOW me …" is scaffolding; it only reaches the trigger "shown" through its lemma,
        # and the lexicon's explicit role wins over that inexact match.
        candidates = []
    return candidates


def _follows_fact(conditions: list[Condition], pending_verb: _WTok | None, cond: Condition, after: list[str]) -> bool:
    """Whether ``cond`` (a member-level filter) is read right after a fact, with no predicate of its own.

    A member attribute bound straight after a fact condition ("did yoga in 2022") is read as the
    fact's time (its own row's date), which the matcher cannot place. Two things say the value is
    the member's attribute instead: a pending verb ("signed up in 2022"), or the dimension's own
    name right after the value ("before 2023 SIGNUP").
    """
    if not (conditions and conditions[-1].metric.joins and not cond.metric.joins and pending_verb is None):
        return False
    dimension = cond.metric.name.split(":", 1)[-1]
    return not any(restates(word, set(identifier_words(dimension))) for word in after)


def _temporal_after_fact(word: str) -> MatchDecline:
    return MatchDecline(f"{word!r} after a fact is its time, which Tier 1 cannot place", final=True)


def _support_noun(
    wtoks: list[_WTok], texts: list[str], roles: list[str], lemmas: list[str], i: int, registry: MetricRegistry
) -> tuple[int, list[_Phrase]] | None:
    """A noun that only carries the trigger after it: (trigger index, its presets), else None.

    "shown any INTEREST IN watching X": a noun followed by an adposition and a metric trigger,
    modified by nothing but a determiner that is a preset of that trigger's metric. Any other
    modifier ("a STRONG interest") or no preset at all would grade the predicate by a guess, so
    None (the caller declines). Read from POS and the registry, not from a list of nouns.
    """
    # Bounds first: a preset may be the question's last word, so ``i`` may be past the end.
    if i + 2 >= len(texts) or wtoks[i].pos != "NOUN" or wtoks[i + 1].pos != "ADP":
        return None
    k = i + 2
    triggers = [p for p in registry.matches_at(texts, k, lemmas) if p.is_trigger]
    if not triggers or wtoks[k].pos != "VERB":
        return None
    d = i - 1
    if d < 0 or wtoks[d].pos != "DET":
        return None
    names = {p.metric.name for p in triggers}
    presets = [p for p in registry.matches_at(texts, d, lemmas) if p.preset and p.metric.name in names]
    if not presets or len(presets[0].tokens) != 1:
        return None
    return k, presets


def _after_filler(texts: list[str], roles: list[str], k: int) -> int:
    while k < len(texts) and roles[k] == Role.FILLER:
        k += 1
    return k


def _restates_dimension(conditions: list[Condition], dim: str, last_end: int, i: int) -> bool:
    """Whether ``dim`` names the attribute the condition bound just before it ("Sao Paulo STATE")."""
    return bool(conditions) and last_end == i and conditions[-1].metric.name == f"attr:{dim}"


def _names_value_of(texts: list[str], roles: list[str], i: int, dim: str, registry: MetricRegistry) -> bool:
    """Whether a value of dimension ``dim`` follows its name, past filler ("STATE of CA")."""
    k = _after_filler(texts, roles, i + 1)
    end = _content_end(texts, roles, k, registry)
    resolve_as = getattr(registry.values, "resolve_as", None)
    span = texts[k : max(end, k + 1)]
    return k < len(texts) and resolve_as is not None and resolve_as(span, dim) is not None


def _parse_group_by(
    texts: list[str], i: int, registry: MetricRegistry, group_by: str | None
) -> tuple[str, int] | MatchDecline:
    """Handle "by <dimension>"; return (dimension, next_index) or a decline.

    A dimension name may be multiple words ("by signup year" → the ``signup_year``
    dimension) — the longest token run that joins to a declared dimension wins.
    """
    if i + 1 >= len(texts):
        return MatchDecline("'by' with no dimension")
    if group_by is not None:
        return MatchDecline("more than one group-by is not supported", final=True)
    dim, consumed = None, 1
    for k in range(min(3, len(texts) - (i + 1)), 0, -1):
        candidate = "_".join(texts[i + 1 : i + 1 + k])
        if candidate in registry.space.dimensions:
            dim, consumed = candidate, k
            break
    if dim is None:
        return MatchDecline(f"unknown dimension {texts[i + 1]!r}")
    nextt = i + 1 + consumed
    # A conjoined/adjacent second dimension ("by region and segment") is a
    # multi-dimension group-by we don't support — decline, don't silently drop it.
    nxt = texts[nextt] if nextt < len(texts) else None
    if nxt is not None and (
        nxt in _lex().list_joiners or nxt in registry.space.dimensions or is_subject(nxt, registry.space)
    ):
        return MatchDecline("more than one group-by is not supported", final=True)
    return dim, nextt


def _names_last_value(
    phrase: _Phrase, lead: list[_Phrase], conditions: list[Condition], polarity: Polarity, roles: list[str], gap: range
) -> bool:
    """Whether a trigger with no value after it names the value just bound to its own metric."""
    if lead or phrase.preset or not conditions:
        return False
    last = conditions[-1]
    return (
        last.metric.name == phrase.metric.name
        and last.polarity is polarity
        and all(roles[k] == Role.FILLER for k in gap)
    )


def _unrecognised(tok: str, registry: MetricRegistry, final: bool = False) -> MatchDecline:
    """The decline for a word nothing resolves; it may be a value a capped value read left out."""
    if getattr(registry.values, "capped", ()):
        return MatchDecline(f"too many values to recognise {tok!r}: the value index is capped", final=final)
    return MatchDecline(f"unrecognised term {tok!r}", final=final)


def _one_copy_per_number_metric(conditions: list[Condition]) -> list[Condition] | MatchDecline:
    """One condition per number-only metric the question names more than once.

    "big spenders who SPENT over 50" names big_spenders twice: the copy that states a value wins, and
    the default-valued copies go, wherever they sit. Two copies stating different values ("VIP big
    spenders who spent over 50") are two cutoffs for one parameter, which no single condition holds.
    Excluded copies with different cutoffs decline too: "not big spenders and did not spend over 250"
    means not over 100, but keeping the stated copy would answer not over 250.
    """
    kept: list[Condition] = []
    for cond in conditions:
        if {p.type for p in cond.metric.parameters.values()} != {ParamType.NUMBER}:
            kept.append(cond)
            continue
        same = next((n for n, c in enumerate(kept) if c.metric is cond.metric and c.polarity is cond.polarity), None)
        if same is None:
            kept.append(cond)
        elif cond.polarity is Polarity.EXCLUDE and cond.params != kept[same].params:
            return MatchDecline(f"{cond.metric.name!r} is excluded with two different cutoffs", final=True)
        elif cond.params and kept[same].params and cond.params != kept[same].params:
            return MatchDecline(f"{cond.metric.name!r} is given two different values", final=True)
        elif cond.params:
            kept[same] = cond
    return kept


def _threshold_after(
    texts: list[str], roles: list[str], i: int, conditions: list[Condition], gap: range, concept: set[str]
) -> tuple[int, Condition, int] | MatchDecline | None:
    """Where, as what and up to where a threshold at ``i`` binds the last metric condition.

    Only filler or the condition's own words may come between.

    Member-attribute conditions bound after the metric ("big spenders IN DENVER over 500") do not
    take the threshold, so it goes to the metric before them; the attributes keep their place.
    """
    if not conditions or not all(roles[k] == Role.FILLER or restates(texts[k], concept) for k in gap):
        return None
    k = len(conditions) - 1
    while k > 0 and conditions[k].metric.name.startswith("attr:"):
        k -= 1
    bound = _try_threshold(texts, i, conditions[k])
    if bound is None or isinstance(bound, MatchDecline):
        return bound
    cond, j = bound
    number_only = not any(p.type is ParamType.ENUM for p in cond.metric.parameters.values())
    if number_only and _names_a_quantity(texts, roles, j):
        # "big spenders with more than 6 ORDERS": the number counts something the metric's parameter may not.
        return MatchDecline(f"{texts[j]!r} after the number may not be what {cond.metric.name!r} compares")
    return k, cond, j


def _names_a_quantity(texts: list[str], roles: list[str], j: int) -> bool:
    """Whether a content word follows a number-only metric's threshold ("6 ORDERS", "50 DOLLARS").

    The metric declares no unit, so any noun there may count something its parameter does not.
    """
    return j < len(texts) and roles[j] not in (Role.FILLER, Role.PREP)


def _try_threshold(texts: list[str], i: int, cond: Condition) -> tuple[Condition, int] | MatchDecline | None:
    """Bind "<bound> N" at ``i`` to the just-bound condition's one unset NUMBER parameter.

    The bound must be the operator the metric declares ("above" for ``score > :minScore``), else the
    question declines: a threshold is never bent to fit. None when nothing here is a threshold for ``cond``.
    A metric whose value is an ENUM target binds here, and so does one whose only parameter is that NUMBER
    ("customers who spent more than 50"); an ENTITY metric's stated threshold stays with the model mode,
    whose grounder checks the comparison, the number and the words that state them.
    """
    types = {p.type for p in cond.metric.parameters.values()}
    if ParamType.ENUM not in types and types != {ParamType.NUMBER}:
        return None
    op, j = None, i
    for phrase, bound_op in sorted(_lex().range.bounds.items(), key=lambda kv: -len(kv[0])):
        if tuple(texts[i : i + len(phrase)]) == phrase:
            op, j = bound_op, i + len(phrase)
            break
    if op is None or j >= len(texts) or as_number(texts[j]) is None:
        return None
    metric = cond.metric
    numeric = [name for name, p in metric.parameters.items() if p.type is ParamType.NUMBER]
    if len(numeric) != 1 or numeric[0] in cond.params:
        return None
    (name,) = numeric
    declared = {f.op for f in metric.filters if f.param == name}
    if declared != {op}:
        bound = " ".join(texts[i:j])
        return MatchDecline(f"{bound!r} does not match how {metric.name!r} compares {name!r}")
    return Condition(metric, params={**cond.params, name: texts[j]}, polarity=cond.polarity), j + 1


def _try_comparison(
    texts: list[str], roles: list[str], i: int, registry: MetricRegistry, exclude: bool
) -> tuple[list[Condition], int] | None:
    """Bind "before/after/since/until <value>" to the dimension the value belongs to.

    The value must resolve to a member-level dimension class ("2022" -> signup_year); the
    preposition supplies the operator. A value that resolves to nothing, or to a join /
    non-member dimension, returns None so the caller declines (honest, no silent bind).
    """
    op = _lex().comparisons.get(texts[i])
    if op is None:
        return None
    j = i + 1
    while j < len(texts) and roles[j] == Role.FILLER:
        j += 1
    end = _content_end(texts, roles, j, registry)
    if end == j:
        return None
    resolved = _resolve_at(registry, texts[j:end])
    resolved = numeric_value_binding(texts[j:end], resolved)
    if resolved is None or resolved.cls is None:
        return None
    space = registry.space
    column = space.dimensions.get(resolved.cls)
    if column is None or column.split(".", 1)[0] != space.alias:
        return None
    raw = resolved.value
    value: object = int(raw) if isinstance(raw, str) and raw.isdigit() else raw
    if not isinstance(value, int | float) or isinstance(value, bool):
        # "before premium": ordering a category is meaningless — only a number (a year, a
        # count) has a before/after.
        return None
    metric = FragmentMetric(name=f"attr:{resolved.cls}", filters=(Filter(column, op, value=value),))
    cond = Condition(metric, params={}, polarity=Polarity.EXCLUDE if exclude else Polarity.INCLUDE)
    return [cond], j + resolved.n_tokens


# POS of pre-nominal modifiers ("a single", "even one", "any") that sit between a negation
# and the fact noun it scopes — skipped structurally (by tag), not by a word list.
_MODIFIER_POS = {"DET", "NUM", "ADJ"}


def _try_fact_existence(
    wtoks: list[_WTok],
    texts: list[str],
    roles: list[str],
    i: int,
    registry: MetricRegistry,
    hint: FragmentMetric | None = None,
    negated: bool = True,
) -> tuple[FragmentMetric, int] | None:
    """Bind a bare fact noun as existence of that fact (no value filter).

    An adjective before the noun is skipped only under a negation, where it stresses the denial
    ("never logged a SINGLE workout"); in a positive one it narrows the fact ("watch GOOD shows")
    and binding bare existence would drop it.

    "never logged a single workout" (negated, no trigger) and "follows a coach" (a trigger
    with no value) both name the fact without a value. Skip the pre-nominal modifiers ("a
    single") by their POS (not a word list), map the noun to its metric — ``hint`` when a
    trigger already chose it, else by the fact noun — and bind that metric's join as
    existence. Returns (metric, next index) or None.
    """
    j = i
    while j < len(texts) and (roles[j] == Role.FILLER or wtoks[j].pos in _MODIFIER_POS):
        # Skip only a modifier that carries nothing ("a", "single"). One that is a known
        # value ("latin tracks"), a number ("3 tracks"), or a superlative / ranking / range /
        # exclusion word ("the MOST tracks") qualifies the fact — binding bare existence
        # would silently drop it, so leave it to the rules that read it (or decline).
        if roles[j] != Role.FILLER and (
            wtoks[j].pos == "NUM"
            or roles[j] in (Role.DECLINE, Role.EXCLUDE, Role.RANGE)
            or registry.values.resolve([texts[j]]) is not None
            or (wtoks[j].pos == "ADJ" and not negated)
        ):
            return None
        j += 1
    # The negated fact must be a NOUN ("never logged a workout"). A verb that merely
    # spells a fact table ("did not ORDER seafood") is the predicate; the value after it
    # carries the exclusion, so it must not become "has no order at all".
    if j >= len(texts) or wtoks[j].pos not in {"NOUN", "PROPN"}:
        return None
    if hint is not None:
        metric = hint if restates(texts[j], concept_tokens(hint)) else None
    else:
        metric = registry.metric_for_fact(texts[j])
    if metric is None:
        return None
    # "never gave a review score OF 1": a value of this very fact follows the noun, so the
    # noun is a lead-in to that value ("no review scored 1"), not "has no reviews at all".
    k = j + 1
    while k < len(texts) and (roles[k] in (Role.FILLER, Role.PREP) or restates(texts[k], _lead_in_words(metric))):
        k += 1
    param = _entity_param(metric)
    if param is not None and k < len(texts):
        rv = _resolve_at(registry, texts[k : _content_end(texts, roles, k, registry)])
        if rv is not None and rv.cls == metric.parameters[param].value_class:
            return None
    # Co-locate a trailing "in <value>" ("no workouts in mumbai" -> NOT EXISTS a workout
    # whose studio_city is mumbai) so the location qualifier is not dropped. The value must
    # be a dimension on the SAME fact join.
    end, filters = j + 1, ()
    k = end
    while k < len(texts) and roles[k] == Role.PREP:
        k += 1
    if metric.joins and k > end and k < len(texts):
        resolved = _resolve_at(registry, texts[k : _content_end(texts, roles, k, registry)])
        resolved = numeric_value_binding(texts[k:], resolved)
        col = registry.space.dimensions.get(resolved.cls) if resolved and resolved.cls else None
        dj = registry.space.dimension_joins.get(resolved.cls) if resolved and resolved.cls else None
        fact_join = next((j for j in metric.joins if dj and j.table == dj.table), None)
        if col and fact_join is not None:
            alias = fact_join.alias
            filters = (Filter(f"{alias}.{col.split('.', 1)[-1]}", Op.EQ, value=resolved.value),)
            end = k + resolved.n_tokens
    return FragmentMetric(name=f"{metric.name}:any", joins=metric.joins, filters=filters), end


def _inflects(w: _WTok, word: str) -> bool:
    """Whether token ``w`` is ``word`` or a regular inflection of it ("ages", "aged").

    The lemma covers what spaCy tags as a verb; the suffix rule covers the participle it
    tags as an adjective ("aged 20-30" → lemma "aged"). Suffixes come from the lexicon.
    """
    t = w.text
    return w.lemma == word or t == word or lexicon.same_word(t, word)


def _numeric_dimension_at(wtoks: list[_WTok], i: int, space: MemberSpace) -> tuple[str, int] | None:
    """The numeric dimension the tokens at ``i`` name, and how many tokens that took.

    Matched by the dimension's own name words or their inflections ("aged" -> age,
    "lifetime spend" -> lifetime_spend); the longest name wins.
    """
    best: tuple[str, int] | None = None
    for name in space.numeric:
        if name not in space.dimensions:
            continue
        words = identifier_words(name)
        window = wtoks[i : i + len(words)]
        matches = len(window) == len(words) and all(_inflects(w, word) for w, word in zip(window, words, strict=True))
        if matches and (best is None or len(words) > best[1]):
            best = (name, len(words))
    return best


def _try_range(
    texts: list[str], roles: list[str], wtoks: list[_WTok], i: int, registry: MetricRegistry, exclude: bool
) -> tuple[list[Condition], int] | None:
    """Recognise a numeric range at ``i`` and bind it to the dimension its value belongs to.

    Handles "over/above N", "under/below N", "more/less than N", "at least/most N",
    "between N and M", "N to M", "N-M", "N+", and exact "N exactly". The column must be
    stated: either the sentence names a numeric dimension ("age over 40", "aged 30",
    "lifetime spend under 500") or the number is itself a known value of a dimension
    ("between 2021 and 2023" -> signup_year). A bare number is never assumed to mean "the
    only numeric dimension" — "over 40" alone declines. Spelled-out NUM words decline.
    Returns ``([one condition], next_index)`` or None.
    """

    def num(k: int) -> bool:
        return k < len(texts) and as_number(texts[k]) is not None

    # A numeric dimension named right before its range is a lead-in that says which column
    # the range binds to ("premium over 1000", "age over 40", "aged 30" by lemma) — any
    # declared numeric dimension works, matched by its name words, never a fixed word.
    space = registry.space
    named = _numeric_dimension_at(wtoks, i, space)
    named_dim = named[0] if named else None
    lead_in = named is not None and i + named[1] < len(texts)
    if lead_in:
        i += named[1]

    def ranged(bounds: list[tuple[Op, str]], nxt: int) -> tuple[list[Condition], int] | None:
        """Build a single range condition, picking the column from the first bound's value."""
        if named_dim is not None:
            column = space.dimensions[named_dim]
        else:
            column = range_column(bounds[0][1], lambda toks: _resolve_at(registry, toks), space)
        if column is None:
            return None
        nums = [(op, as_number(v)) for op, v in bounds]
        if any(n is None for _, n in nums):  # a spelled-out word ("twenty") — refuse, don't quote
            return None
        return [range_condition(column, nums, exclude)], nxt

    t = texts[i]
    compact = re.fullmatch(r"(\d+)-(\d+)", t)  # "25-34"
    if compact:
        lo, hi = compact.groups()
        return ranged([(Op.GTE, lo), (Op.LTE, hi)], i + 1)
    plus = re.fullmatch(r"(\d+)\+", t)  # "30+"
    if plus:
        return ranged([(Op.GTE, plus.group(1))], i + 1)
    syn = _lex().range
    if t in syn.between and num(i + 1) and i + 3 < len(texts) and texts[i + 2] in syn.between_and and num(i + 3):
        return ranged([(Op.GTE, texts[i + 1]), (Op.LTE, texts[i + 3])], i + 4)
    if num(i) and i + 2 < len(texts) and texts[i + 1] in syn.span and num(i + 2):
        return ranged([(Op.GTE, texts[i]), (Op.LTE, texts[i + 2])], i + 3)
    # Exact numeric equality, gated on an explicit marker ("age 25 exactly" -> age = 25).
    if num(i) and i + 1 < len(texts) and texts[i + 1] in syn.exact:
        return ranged([(Op.EQ, texts[i])], i + 2)
    if t in syn.exact and num(i + 1):
        return ranged([(Op.EQ, texts[i + 1])], i + 2)
    # A named dimension with a lone number (not the start of a range) -> equality
    # ("age 30", "aged 30").
    if lead_in and num(i) and not (i + 1 < len(texts) and (texts[i + 1] in syn.span or num(i + 1))):
        return ranged([(Op.EQ, texts[i])], i + 1)
    # A bound phrase ("over", "at least") then a number; the longest phrase wins.
    op, j = None, i
    for phrase, bound_op in sorted(syn.bounds.items(), key=lambda kv: -len(kv[0])):
        if tuple(texts[i : i + len(phrase)]) == phrase:
            op, j = bound_op, i + len(phrase)
            break
    if op is not None and num(j):
        # Read the number by WHAT it modifies (spaCy head): "at least one workout" -> "one"
        # heads the fact noun = a count, not an age; "at least 18" -> "18" heads the subject.
        head = wtoks[j]
        # (Skipped when the numeric dimension was named: "premium over 1000" is explicit.)
        if named_dim is None and head.head_pos in {"NOUN", "PROPN"} and not is_subject(head.head_text, space):
            return None
        return ranged([(op, texts[j])], j + 1)
    return None


def _verb_states_attribute(verb: _WTok, nxt: str, attr_name: str, space: MemberSpace) -> bool:
    """Whether ``verb`` (+ particle ``nxt``) predicates the member attribute ``attr:<dim>``.

    Either a verb the language uses for member attributes ("live in", "signed up in") or one
    naming the attribute's own fact — the dimension's join table ("work out in nyc" for a
    studio city reached through workouts). Anything else makes the value a fact of another
    entity ("billed in germany" is the invoice's country).
    """
    if _listed(verb, _lex().attribute_verbs):
        return True
    dim = attr_name.split(":", 1)[1]
    words = set(identifier_words(dim))
    join = space.dimension_joins.get(dim)
    if join is not None:
        words.update(identifier_words(join.table))
    stem = verb.lemma or verb.text
    return any(restates(c, words) for c in (stem, verb.text, stem + nxt, verb.text + nxt))


def _subject_phrase_at(texts: list[str], i: int, space: MemberSpace) -> int:
    """Length of a multi-word subject phrase ("tv housemates") starting at ``i``, else 0.

    The longest declared phrase wins; its last word may be inflected ("tv housemate").
    """
    best = 0
    for subject in space.subject:
        words = lexicon.tokens(subject)
        n = len(words)
        fits = n > 1 and n > best and i + n <= len(texts) and texts[i : i + n - 1] == list(words[:-1])
        if fits and lexicon.same_word(texts[i + n - 1], words[-1]):
            best = n
    return best


def _trailing_preset(
    registry: MetricRegistry,
    metric: FragmentMetric,
    params: dict,
    texts: list[str],
    lemmas: list[str],
    i: int,
    skippable: Callable[[int], bool] = lambda _k: False,
    ends_clause: Callable[[int], bool] = lambda _k: False,
) -> tuple[dict, int] | None:
    """A preset of ``metric`` right after its value, when it sets a parameter still unset.

    A preset written to lead its value ("a lot OF cnn", "reads a lot ABOUT pets") ends in an
    adposition that attaches the value; after the value that adposition has nothing to attach
    ("watch cnn A LOT"), so the preset also matches without it — at the end of its clause only.

    Intensity modifies the condition, not the word order: "use YouTube CONSTANTLY" and "tune
    in to HGTV ALL THE TIME" set the threshold exactly as "use YouTube a lot" would before the
    value. Only the bound metric's own presets apply, and only to parameters the question has
    not already set — a preset never overrides a value the question gave. ``skippable`` lets
    filler and the metric's own descriptive words sit in between ("health shows AT LEAST ONCE").
    """

    def preset_starts(k: int) -> bool:
        return any(p.preset for p in registry.matches_at(texts, k, lemmas))

    start = i
    while i < len(texts) and skippable(i) and not preset_starts(i):
        i += 1
    for phrase in registry.matches_at(texts, i, lemmas):
        if phrase.metric.name != metric.name or not phrase.preset:
            continue
        bindings = metric.presets.get(phrase.preset, {})
        if bindings and not (set(bindings) & set(params)):
            return dict(bindings), i + len(phrase.tokens)
    for preset, bindings in metric.presets.items():
        words = _phrase_tokens(preset)
        head = words[:-1]
        if not bindings or set(bindings) & set(params) or len(head) < 1 or not _ends_in_adposition(preset):
            continue
        for at in range(start, i + 1):  # the preset may start on a word the skip passed ("A lot")
            end = at + len(head)
            if tuple(texts[at:end]) == head and ends_clause(end):
                return dict(bindings), end
    return None


@functools.lru_cache(maxsize=4096)
def _ends_in_adposition_in(phrase: str, language: str) -> bool:
    doc = lexicon.nlp(language)(phrase)
    return len(doc) > 1 and doc[-1].pos_ == "ADP"


def _ends_in_adposition(phrase: str) -> bool:
    """Whether a phrase's last word is an adposition, by the model's POS ("a lot OF", "a lot ABOUT")."""
    return _ends_in_adposition_in(phrase, _lex().language)


def _denial_emphasis_at(texts: list[str], k: int) -> int:
    """Length of the language's denial emphasis ("at all", "really") starting at ``k``, else 0.

    Under a negation these strengthen the denial without grading it: "don't really use Netflix"
    denies Netflix at every level, which is what an exclusion without a qualifier composes. A
    degree word ("don't use Netflix MUCH") is not one, and still declines as a dropped qualifier.
    """
    for phrase in _lex().denial_emphasis:
        if tuple(texts[k : k + len(phrase)]) == phrase:
            return len(phrase)
    return 0


def _dropped_qualifier(
    metric: FragmentMetric,
    params: dict,
    wtoks: list[_WTok],
    texts: list[str],
    lo: int,
    hi: int,
    verb_before: bool,
    vocabulary: frozenset[str] = frozenset(),
) -> MatchDecline | None:
    """Decline when a qualifier word was skipped while a numeric parameter falls back to its default.

    "been shown ANY Panera ads", "KEEP getting Chime ads": the word that would set the
    metric's threshold is skipped as filler and the default silently stands in — the answer
    looks right but uses a different threshold. Only when a NUMBER parameter was left unset:
    otherwise nothing could be mis-set, and the existing rules apply.
    """
    defaulted = [p for n, p in metric.parameters.items() if p.type is ParamType.NUMBER and n not in params]
    if not defaulted:
        return None
    # Final: the qualifier grades the fact, and no other mode may answer it at the default threshold.
    if verb_before:
        return MatchDecline(
            f"qualifier before {metric.name!r} would leave {defaulted[0].name!r} at its default", final=True
        )
    for k in range(lo, max(lo, hi)):
        w = wtoks[k]
        if texts[k] in vocabulary or w.lemma in vocabulary:  # the author's own words for the metric
            continue
        if not w.in_value and (w.pos in ("ADV", "ADJ", "NUM") or texts[k] in _lex().existential_quantifiers):
            return MatchDecline(f"qualifier {texts[k]!r} would leave {defaulted[0].name!r} at its default", final=True)
    return None


def _adverb_before_trigger(
    registry: MetricRegistry, wtoks: list[_WTok], texts: list[str], i: int, lemmas: list[str]
) -> MatchDecline | None:
    """Decline finally an adverb that grades a trigger ("HEAVILY use Netflix") and leaves its threshold at default.

    The adverb is a qualifier of the fact, not filler; when the metric's numeric parameter has no preset to
    carry the grade, answering would silently use the default threshold. Same rule as after the value.
    """
    trigger = registry.match_at(texts, i + 1, lemmas)
    if trigger is None or trigger.preset:
        return None
    return _dropped_qualifier(trigger.metric, {}, wtoks, texts, i, i + 1, False, registry.vocabulary(trigger.metric))


def _nominal_trigger_then_preposition(wtoks: list[_WTok], roles: list[Role], trigger_end: int, phrase: _Phrase) -> bool:
    """Whether ``phrase`` ends in a noun that a preposition follows ("genre interest IN"), as its own noun phrase.

    A level word's phrase ("interested in") carries its preposition itself; only a trigger that is a bare noun ("genre
    interest", "love") takes its object through one.
    """
    if phrase.preset or trigger_end >= len(roles) or roles[trigger_end] != Role.PREP:
        return False
    return wtoks[trigger_end - 1].pos in ("NOUN", "PROPN")


def _asks_for_another_entity(wtoks: list[_WTok], texts: list[str], registry: MetricRegistry) -> MatchDecline | None:
    """Decline a question whose requested noun is a fact table, not the member.

    The composer only returns or counts members. "Which ALBUMS does Deep Purple have",
    "how many TRACKS are rock", "list INVOICES …" ask for another entity: answering with
    members would answer a different question. The requested noun is the first content
    word (after question words, determiners and the count phrase); a question that opens
    with a verb ("who bought jazz tracks") asks for members. A registered phrase that starts at
    a skipped word (a governed measure named "average visits") is that phrase, not a noun
    asked for: it is matched whole before its modifier is skipped.
    """
    count_words = _lex().count_words
    for j, w in enumerate(wtoks):
        if w.in_value or registry.values.resolve([texts[j]]) is not None:
            return None
        if registry.match_at(texts, j):  # a registered phrase, modifier words and all ("average visits")
            return None
        if w.pos in ("DET", "ADJ", "PRON", "SCONJ", "ADV", "AUX") or texts[j] in count_words:
            continue
        if _listed(w, _lex().presentation_words):
            continue
        if _subject_phrase_at(texts, j, registry.space):  # "tv housemates" names the member
            return None
        if w.pos not in ("NOUN", "PROPN") or is_subject(texts[j], registry.space) or registry.match_at(texts, j):
            return None
        if any(restates(texts[j], concept_tokens(m)) for m in registry.metrics()):
            return MatchDecline(
                f"asks for {texts[j]!r}, not members — only members can be returned or counted", final=True
            )
        return None
    return None


def _unsupported_marker_order(wtoks: list[_WTok], texts: list[str], roles: list[Role]) -> MatchDecline | None:
    """Decline a question whose scoping markers FOLLOW what they scope (``marker_position: after``).

    Every scoping rule below reads a marker as applying to what comes next ("excluding X",
    "by region", "over 30"). In a postpositional language the marker comes after its scope
    ("X を除く", "地域 別", "30 以上"), so applying those rules would silently scope the wrong
    phrase — an inverted answer. Until scoping is read from the parse instead of word order,
    such a question is handed to Tier 2.
    """
    lex = _lex()
    if lex.marker_position == "before":
        return None
    bound_words = {w for phrase in lex.range.bounds for w in phrase} | set(lex.comparisons)
    for k, role in enumerate(roles):
        if role in (Role.EXCLUDE, Role.BY, Role.RANGE) or wtoks[k].is_neg or texts[k] in bound_words:
            return MatchDecline(f"marker {texts[k]!r} follows what it scopes; not supported for {lex.language!r} yet")
    return None


def _read_mode(tokens: list[str]) -> Read:
    """COUNT when the sentence contains a count phrase ("how many", "number of") anywhere."""
    for phrase in _lex().count_phrases:
        n = len(phrase)
        if any(tuple(tokens[k : k + n]) == phrase for k in range(len(tokens) - n + 1)):
            return Read.COUNT
    return Read.MEMBERS


def _entity_param(metric: FragmentMetric) -> str | None:
    """The name of the metric's value parameter: an ENTITY, or an ENUM named by its value (the slot a value fills)."""
    for name, param in metric.parameters.items():
        if param.type in (ParamType.ENTITY, ParamType.ENUM):
            return name
    return None


def _elides_intensity(
    prev: Condition,
    cond: Condition,
    wtoks: list[_WTok],
    prev_end: int,
    start: int,
    kind_words: frozenset[str] = frozenset(),
) -> bool:
    """Whether ``cond`` is a bare value coordinated after a condition that carries an intensity.

    "use Netflix a lot and Hulu", "love reality, travel and cooking": the intensity was bound to the
    first value (its own parameter beyond the value), the next came with none although its metric
    takes one — the default would be a guess, so would carrying it over, whichever metric it is of.
    Read from the conditions and POS: the gap is a conjunction or a comma, with at most articles and
    words naming the next value's kind (``kind_words``: "love Starlight and THE TOPIC events").
    """
    if not (0 <= prev_end <= start):
        return False
    graded = {n for n, p in prev.metric.parameters.items() if p.type not in (ParamType.ENTITY, ParamType.ENUM)}
    own = {n for n, p in cond.metric.parameters.items() if p.type not in (ParamType.ENTITY, ParamType.ENUM)}
    if not (graded & set(prev.params)) or not own or own & set(cond.params):
        return False
    gap = wtoks[prev_end:start]
    listed = prev_end > 0 and wtoks[prev_end - 1].punct_after  # "love reality, travel": a comma lists the next value
    if not gap:
        return listed
    joins = all(w.pos in {"CCONJ", "DET"} or (not w.in_value and restates(w.text, kind_words)) for w in gap)
    return joins and (listed or any(w.pos == "CCONJ" for w in gap))


def _member_level_hit(
    registry: MetricRegistry, span: list[str], attribute_position: bool = False
) -> ResolvedValue | None:
    """A value several classes share, settled by the member: its one member-level dimension.

    "customers in Germany" — Germany is both the customer's ``country`` and an order's
    ``ship_country``. A bare value with no predicate of its own describes the member, so the
    member's own column is the reading; any other mix of classes stays ambiguous (None).
    """
    resolve_as = getattr(registry.values, "resolve_as", None)
    if resolve_as is None or not span:
        return None
    incomplete = getattr(registry.values, "incomplete_classes", ())
    if set(incomplete).intersection(registry.space.dimensions) or (incomplete and not attribute_position):
        return None
    if not attribute_position and any(resolve_as(span, c) is not None for c in registry.metric_value_classes()):
        # Also a metric's value ("Bellevue": a customer's city and an agent's): only where the
        # sentence puts it as the member's attribute ("customers IN Bellevue") is it that.
        return None
    space = registry.space
    hits = [h for c in space.dimensions if (h := resolve_as(span, c)) is not None]
    member = [h for h in hits if space.dimensions[h.cls].split(".", 1)[0] == space.alias]
    if len(member) != 1 or any(h.n_tokens > member[0].n_tokens for h in hits):
        return None
    return member[0]


def _resolve_at(registry: MetricRegistry, span: list[str]) -> ResolvedValue | None:
    """Resolve a value span, with a hyphen-compound fallback.

    Tries the span as-is first (so a known hyphenated value like "k-pop" resolves
    whole). Only if that fails does it try the part before the first hyphen of the lead
    token ("free-plan" → "free"), consuming the whole hyphenated token, unless the rest is a
    value of its own ("anti-Netflix" would drop Netflix). A value several classes share resolves
    only to its one member-level dimension (``_member_level_hit``). A numeric token never names
    a stored value spelled with more words, nor a compact range its lower bound
    (``numeric_value_binding``).
    """
    resolved = numeric_value_binding(span, registry.values.resolve(span))
    if resolved is not None:
        return resolved
    resolved = numeric_value_binding(span, _member_level_hit(registry, span))
    if resolved is not None:
        return resolved
    if span and "-" in span[0]:
        head, rest = span[0].split("-", 1)
        left = numeric_value_binding([head], registry.values.resolve([head]))
        if left is not None and registry.values.resolve([rest]) is None:
            return numeric_value_binding(span, ResolvedValue(left.value, left.cls, 1))
    return None


def _ambiguity(candidates: list[_Phrase], hits: list[tuple[str, str]]) -> str | None:
    """The decline reason when the value read is a value of two or more candidate segments' classes, else None.

    ``hits`` are (the question's words, class) for each expected class the value is in. The reason names the value,
    each class and the segment that takes it: "'harbor' names a genre (genre_affinity) and a topic (topic_affinity);
    the question does not say which".
    """
    takers: dict[str, list[str]] = {}
    for p in candidates:
        if (e := _entity_param(p.metric)) and (cls := p.metric.parameters[e].value_class):
            takers.setdefault(cls, [])
            if p.metric.name not in takers[cls]:
                takers[cls].append(p.metric.name)
    classes = [cls for cls in dict.fromkeys(c for _, c in hits) if cls in takers]
    if len(classes) < 2:
        return None
    return ambiguity_reason(hits[0][0], {cls: takers[cls] for cls in classes})


def _named_before_value(
    texts: list[str], roles: list[str], i: int, registry: MetricRegistry, candidates: list[_Phrase]
) -> str | None:
    """The one candidate segment a descriptive word between the phrase and its value names, or None.

    "interested in GENRE harbor": "genre" is a word of the genre segment's own description and synonyms and of
    no other candidate's, so it says which segment the shared phrase is. A word several candidates use ("fans")
    names none, and the scan stops at the value (a word that resolves, as ``_read_value`` reads it).
    """
    expected = tuple(
        c for p in candidates if (e := _entity_param(p.metric)) and (c := p.metric.parameters[e].value_class)
    )
    words = {p.metric.name: registry.own_words(p.metric) for p in candidates if _entity_param(p.metric)}
    every = frozenset().union(*words.values())
    named: set[str] = set()
    while i < len(texts) and (roles[i] == Role.FILLER or restates(texts[i], every)):
        if roles[i] == Role.FILLER and expected and _filler_is_expected_value(registry, texts, i, expected):
            break
        if roles[i] != Role.FILLER:
            if registry.values.resolve(texts[i : i + 1]) is not None or _expected_classes_of(
                registry, texts[i : i + 1], expected
            ):
                break
            owners = {name for name, own in words.items() if restates(texts[i], own)}
            if len(owners) == 1:
                named |= owners
        i += 1
    return next(iter(named)) if len(named) == 1 else None


def _expected_classes_of(registry: MetricRegistry, span: list[str], expected: tuple[str, ...]) -> list[str]:
    """The expected classes in which ``span`` starts with a stored value (``resolve_as``), in order, deduplicated."""
    resolve_as = getattr(registry.values, "resolve_as", None)
    if resolve_as is None or not span:
        return []
    return [c for c in dict.fromkeys(expected) if c and resolve_as(span, c) is not None]


def _filler_is_expected_value(registry: MetricRegistry, texts: list[str], i: int, expected: tuple[str, ...]) -> bool:
    """Whether the word at ``i``, tagged filler, is a stored value of an expected class (never a determiner).

    Determiners stay filler however they resolve ("a" never becomes grade 'A'): only the
    tagger's misreading of an unusual token is overruled, never the article system.
    """
    hit = registry.values.resolve(texts[i : i + 1])
    return hit is not None and hit.cls in expected and not _is_determiner(texts[i], _lex().language)


@functools.lru_cache(maxsize=4096)
def _is_determiner(word: str, language: str) -> bool:
    """Whether the active model tags ``word`` on its own as a determiner (cached: one parse per word)."""
    return any(t.pos_ == "DET" for t in lexicon.nlp(language)(word))


def _content_end(texts: list[str], roles: list[str], i: int, registry: MetricRegistry) -> int:
    """Index of the first boundary at or after ``i``.

    A boundary is a non-content role or the start of the next metric phrase.
    """
    end = i
    while end < len(texts):
        if roles[end] != Role.CONTENT:
            break
        if registry.match_at(texts, end) is not None:
            break
        end += 1
    return end


def _read_value(
    texts: list[str],
    roles: list[str],
    i: int,
    registry: MetricRegistry,
    expected: tuple[str, ...] = (),
    descriptive: frozenset[str] = frozenset(),
    in_classes: list[tuple[str, str]] | None = None,
) -> tuple[ResolvedValue | None, int]:
    """Read the (possibly multi-word) value after a metric phrase.

    Skips leading filler, bounds the candidate span at the next boundary, then asks the
    resolver for the longest *resolving* prefix. Returns the ``ResolvedValue`` (with its
    class, so the caller can class-check) or None (→ decline) when nothing resolves. When
    the value is one of several expected classes, so it resolves in none alone, (its words, class)
    pairs are added to ``in_classes``: the caller declines that as ambiguous, not as unknown.
    """
    while i < len(texts) and (roles[i] == Role.FILLER or (descriptive and restates(texts[i], descriptive))):
        # Filler, or the trigger metric's own descriptive word before its value ("browse ONLINE
        # shopping content") — never a value itself (a value resolves first, below).
        if roles[i] != Role.FILLER and (
            registry.values.resolve(texts[i : i + 1]) is not None
            or _expected_classes_of(registry, texts[i : i + 1], expected)
        ):
            # A value, even one only an expected class settles ("drama", a genre and a venue, after a trigger whose
            # segment the author describes as "drama fans"), is the value, not the segment's descriptive word.
            break
        if roles[i] == Role.FILLER and expected and _filler_is_expected_value(registry, texts, i, expected):
            # The tagger's guess ("health_beauty" as PRON) loses to the A-Box: a word in the value
            # slot that IS a value of the class the trigger expects is that value.
            roles = [*roles[:i], Role.CONTENT, *roles[i + 1 :]]
            break
        i += 1
    end = _content_end(texts, roles, i, registry)
    if end == i and expected and i < len(texts) and roles[i] == Role.CONTENT:
        # Another metric's phrase starts in the value slot ("watch FAMILY shows", where
        # "families" is a segment). The trigger asks for a value of its class; a word that is
        # one is that value, not a new condition.
        hit = _resolve_at(registry, texts[i : _content_end(texts, roles, i + 1, registry)])
        hit = numeric_value_binding(texts[i:], hit)
        if hit is not None and hit.cls in expected:
            return hit, i + hit.n_tokens
    if end == i:
        return None, i
    resolved = _resolve_at(registry, texts[i:end])
    # A shared or shortened name is read only under a trigger that specifies its class, and a class whose stored
    # values were not all read cannot settle between classes.
    incomplete = getattr(registry.values, "incomplete_classes", ())
    settle = bool(expected) and not (len(set(expected)) > 1 and set(expected).intersection(incomplete))
    resolve_as = getattr(registry.values, "resolve_as", None)
    if resolved is None and settle and resolve_as is not None:
        # Ambiguous on its own ("history"); the trigger's expected class settles it — if exactly one does.
        hits = [h for c in dict.fromkeys(expected) if (h := resolve_as(texts[i:end], c)) is not None]
        resolved = hits[0] if len(hits) == 1 else None
        if len(hits) > 1 and in_classes is not None:
            in_classes.extend((" ".join(texts[i : i + h.n_tokens]), h.cls) for h in hits if h.cls)
    resolve_short = getattr(registry.values, "resolve_short_as", None)
    if resolved is None and settle and resolve_short is not None:
        # A shortened name ("watched BIG BANG"): only here, where the trigger expects its class.
        hits = [h for c in dict.fromkeys(expected) if (h := resolve_short(texts[i:end], c)) is not None]
        resolved = hits[0] if len(hits) == 1 else None
    resolved = numeric_value_binding(texts[i:end], resolved)
    if resolved is None:
        return None, i
    return resolved, i + resolved.n_tokens


def _bind_standalone(
    texts: list[str], roles: list[str], i: int, registry: MetricRegistry, exclude: bool
) -> tuple[Condition, int] | None:
    """Resolve a bare value at ``i`` and bind it by class.

    Returns ``(condition, next_index, dimension_or_None)`` — the dimension is set when
    the value bound to a member attribute, so the caller can treat a following bare
    dimension name as a restatement. A value whose class matches a metric's entity param
    binds that metric instead. None when nothing resolves (caller declines).
    """
    end = _content_end(texts, roles, i, registry)
    if end == i:
        return None
    resolved = _resolve_at(registry, texts[i:end])
    if resolved is None:
        # Shared with a metric's value: the member's attribute only in attribute position —
        # after an attribute preposition ("customers in Bellevue") or before the subject
        # ("Bellevue customers").
        hit = _member_level_hit(registry, texts[i:end], attribute_position=True)
        k = i - 1
        while (
            hit is not None
            and k >= 0
            and texts[k] not in _lex().attribute_prepositions
            and (roles[k] == Role.FILLER or texts[k] == hit.cls)  # "in the CITY of Bellevue"
        ):
            k -= 1
        before = k >= 0 and roles[k] == Role.PREP
        after = (
            hit is not None and i + hit.n_tokens < len(texts) and is_subject(texts[i + hit.n_tokens], registry.space)
        )
        resolved = hit if before or after else None
    resolved = numeric_value_binding(texts[i:end], resolved)
    if resolved is None or resolved.cls is None:
        return None
    polarity = Polarity.EXCLUDE if exclude else Polarity.INCLUDE
    space = registry.space
    column = space.dimensions.get(resolved.cls)
    if column is not None and column.split(".", 1)[0] == space.alias:
        # Member-level dimension → a filter on the member itself, no join.
        metric = FragmentMetric(name=f"attr:{resolved.cls}", filters=(Filter(column, Op.EQ, value=resolved.value),))
        return Condition(metric, params={}, polarity=polarity), i + resolved.n_tokens
    join = space.dimension_joins.get(resolved.cls)
    if column is not None and join is not None:
        # Dimension on a joined fact table ("studio_city" on the workouts join): bind as
        # a filter on that join, which the composer renders (and uniquifies) like any
        # metric join. This is a member attribute reached through a join, not a metric.
        metric = FragmentMetric(
            name=f"attr:{resolved.cls}", joins=(join,), filters=(Filter(column, Op.EQ, value=resolved.value),)
        )
        return Condition(metric, params={}, polarity=polarity), i + resolved.n_tokens
    hit = registry.metric_for_class(resolved.cls)
    if hit is not None:
        metric, param = hit
        return Condition(metric, params={param: resolved.value}, polarity=polarity), i + resolved.n_tokens
    return None
