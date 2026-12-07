# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The spaCy matcher: a question shaped into a ``ResolvedCall`` with no LLM, or declined to Tier 2."""

from __future__ import annotations

import contextlib
import functools
import itertools
import re
import string
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from spacy.language import Language
    from spacy.matcher import PhraseMatcher
    from spacy.tokens import Doc, Token

from coa_serve.tier1 import lexicon
from coa_serve.tier1.matcher.base import MatchDecline, MatchResult
from coa_serve.tier1.matcher.spacy import grouping
from coa_serve.tier1.matcher.spacy.binding import (
    _tok_eq,
    as_number,
    concept_tokens,
    is_subject,
    merge_fact_condition,
    numeric_value_binding,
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
)


def _lex() -> lexicon.Lexicon:
    return lexicon.active()


_FILLER_POS = {"DET", "PRON", "AUX", "CCONJ", "SCONJ", "PART", "ADV", "ADP", "INTJ"}
_JOINED = re.compile(r"[^\W\d_][-\u2010-\u2015\u00ad][^\W\d_]")  # "non-Netflix", "non‑Netflix", "k-pop"
_NOMINAL_POS = {"NOUN", "PROPN", "NUM"}
_NOUN_POS = {"NOUN", "PROPN"}


def _nlp() -> Language:
    return lexicon.nlp()


def _name_lemmas(name: str) -> frozenset[str]:
    return _name_lemmas_in(name, _lex().language)


@functools.lru_cache(maxsize=1024)
def _name_lemmas_in(name: str, language: str) -> frozenset[str]:
    words = " ".join(identifier_words(name))
    return frozenset({*lexicon.tokens(words, language), *(t.lemma_.lower() for t in lexicon.nlp(language)(words))})


def _names_predicate(metric: FragmentMetric, verb_lemma: str) -> bool:
    """Whether ``verb_lemma`` is a word of the metric's own name — a declared predicate."""
    return bool(verb_lemma) and verb_lemma.lower() in _name_lemmas(metric.name)


def _phrase_tokens(phrase: str) -> tuple[str, ...]:
    """A phrase's words, punctuation-stripped as the sentence's are, so "$200k" meets "200k"."""
    return tuple(w for t in lexicon.tokens(phrase) if (w := _strip_punct(t)))


def _nouns(texts: tuple[str, ...]) -> frozenset[str]:
    """The content words and lemmas of free text, by POS: how the author describes a metric, never a qualifier."""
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
    """A sentence word with the roles spaCy assigned to it, mapped back by character overlap."""

    text: str
    pos: str
    is_sup: bool  # superlative/comparative by the model's morphology (Degree=Sup|Cmp), in any language
    is_neg: bool
    is_or: bool
    # A number reads by what it modifies: "one" on a fact noun is a count, "18" on the subject an age bound.
    head_pos: str = ""
    head_text: str = ""
    lemma: str = ""  # spaCy lemma ("doing" → "do"), for matching triggers across inflections
    neg_on: str = ""  # for a negator inside a relative clause on a noun: that noun ("orders")
    in_value: bool = False  # part of a known A-Box value merged before tagging
    raw: str = ""  # the word as written, punctuation and brackets included
    bare_verb: bool = False  # a verb in its bare form (UD VerbForm=Inf): may share an earlier auxiliary
    punct_after: bool = False  # the word as written ended in punctuation ("cnn,"): a clause boundary
    indefinite: bool = False  # an indefinite pronoun by the model's morphology (PronType=Ind: "nobody", "anything")
    adverbial: bool = False  # a noun the parse reads as an adverbial ("every YEAR", "last WEEK"): when or how often


def _is_negation(t: Token) -> bool:
    """Negation by dep label OR Polarity=Neg (neither alone is reliable: "but NOT Y" is ``conj``), or a negator."""
    lex = _lex()
    return (
        t.dep_ in lexicon.dep_labels("negation")
        or "Neg" in t.morph.get("Polarity")
        or t.lower_ in lex.negators
        or t.lemma_.lower() in lex.negators
    )


def _value_matcher(values: object) -> PhraseMatcher | None:
    """A PhraseMatcher over the resolver's multi-token values, cached per resolver and language (vocab)."""
    from spacy.matcher import PhraseMatcher  # lazy, like the model itself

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
    """A PhraseMatcher over the lexicon words the model's tokenizer would split (``model`` mode only)."""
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
    return c in string.punctuation or unicodedata.category(c).startswith("P")


def _strip_punct(word: str) -> str:
    start, end = 0, len(word)
    while start < end and _is_punct(word[start]):
        start += 1
    while end > start and _is_punct(word[end - 1]):
        end -= 1
    return word[start:end]


def _word_spans(sentence: str, doc: Doc) -> list[tuple[int, int]]:
    """Word spans: whole under ``whitespace`` ("k-pop", "30+"), the model's tokens under ``model`` (ja, zh)."""
    if _lex().tokenization == "whitespace":
        return [(m.start(), m.end()) for m in re.finditer(r"\S+", sentence)]
    return [(t.idx, t.idx + len(t.text)) for t in doc if not (t.is_space or t.is_punct)]


def _resolves_whole(values: object, word: str) -> bool:
    resolve = getattr(values, "resolve", None)
    hit = resolve([word]) if resolve is not None else None
    return hit is not None and getattr(hit, "n_tokens", 1) == 1


def _merge_value_words(words: list[tuple[int, int]], value_spans: set[tuple[int, int]]) -> list[tuple[int, int]]:
    """Fold a known value's words into one, or "alternative & punk" binds its pieces as extra conditions."""
    out: list[tuple[int, int]] = []
    for start, end in words:
        # Overlap, not containment: "training." still belongs to the value "strength training".
        value = next(((vs, ve) for vs, ve in value_spans if vs < end and start < ve), None)
        if value is None:
            out.append((start, end))
        elif not out or out[-1] != value:
            out.append(value)
    return out


def _analyze(sentence: str, values: object = None) -> list[_WTok]:
    """The sentence's words with spaCy's tags; known values merge into one PROPN token BEFORE parsing."""
    nlp = _nlp()
    doc = nlp.make_doc(sentence)
    value_spans: set[tuple[int, int]] = set()
    matcher = _value_matcher(values) if values is not None else None
    found = [(doc[a:b], True) for _, a, b in matcher(doc)] if matcher is not None else []
    # Lexicon words the tokenizer splits ("または" -> また|は) are merged back the same way.
    lex_matcher = _lexicon_matcher()
    if lex_matcher is not None:
        found += [(doc[a:b], False) for _, a, b in lex_matcher(doc)]
    if found:
        from spacy.util import filter_spans

        is_value = {(sp.start, sp.end): v for sp, v in found}
        spans = filter_spans([sp for sp, _ in found])
        value_spans = {(sp.start_char, sp.end_char) for sp in spans if is_value[(sp.start, sp.end)]}
        with doc.retokenize() as retok:
            for sp in spans:
                retok.merge(sp)
    for _, proc in nlp.pipeline:
        doc = proc(doc)
    out: list[_WTok] = []
    for start, end in _merge_value_words(_word_spans(sentence, doc), value_spans):
        raw = sentence[start:end].lower()
        # Strip punctuation only from words not known as written ("paramount+" is an app).
        known_as_written = (start, end) in value_spans or (values is not None and _resolves_whole(values, raw))
        text = raw if known_as_written else _strip_punct(raw)
        if re.fullmatch(r"\d+\+", raw):  # keep "30+" (a >= range), don't strip the "+"
            text = raw
        if not text:
            continue
        sp = [t for t in doc if t.idx < end and t.idx + len(t.text) > start]
        rep = next((t for t in sp if t.pos_ not in ("PUNCT", "SPACE")), None)
        in_value = rep is not None and (rep.idx, rep.idx + len(rep.text)) in value_spans
        pos = "PROPN" if in_value else (rep.pos_ if rep else "")
        # The tagger's guess for a merged value is noise, so a value is never a superlative.
        is_sup = not in_value and rep is not None and bool({"Sup", "Cmp"} & set(rep.morph.get("Degree")))
        head_pos = rep.head.pos_ if rep else ""
        head_text = rep.head.lower_ if rep else ""
        is_neg = not in_value and any(_is_negation(t) for t in sp)
        is_or = not in_value and any(t.lower_ in _lex().disjunction for t in sp)
        lemma = text if in_value else (rep.lemma_.lower() if rep else text)
        # A negation in a relative clause ("orders that are NOT delivered") describes that noun.
        neg_on = ""
        if is_neg and rep is not None:
            neg = next(t for t in sp if _is_negation(t))
            if neg.head.dep_ in lexicon.dep_labels("relative_clause") and neg.head.head.pos_ in _NOUN_POS:
                neg_on = neg.head.head.lower_
        bare_verb = rep is not None and rep.pos_ == "VERB" and "Inf" in rep.morph.get("VerbForm")
        punct_after = bool(raw) and _is_punct(raw[-1]) and not known_as_written
        indefinite = not in_value and rep is not None and "Ind" in rep.morph.get("PronType")
        adverbial = not in_value and rep is not None and rep.pos_ in _NOUN_POS and rep.dep_ in _ADVERBIAL_DEPS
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
                raw,
                bare_verb,
                punct_after,
                indefinite,
                adverbial,
            )
        )
    return out


@dataclass
class _Phrase:
    tokens: tuple[str, ...]
    metric: FragmentMetric
    preset: str | None
    is_trigger: bool


@dataclass
class MetricRegistry:
    """Fragment metrics over one :class:`MemberSpace`, triggered by name, extra triggers and presets."""

    space: MemberSpace
    values: ValueResolver = field(default_factory=NullValueResolver)
    _phrases: list[_Phrase] = field(default_factory=list)
    _vocabulary: dict[str, frozenset[str]] = field(default_factory=dict)
    _fixed_values: dict[str, set[tuple[str, ...]]] = field(default_factory=dict)
    _value_classes: frozenset[str] | None = None

    def add(
        self, metric: FragmentMetric, *, triggers: tuple[str, ...] = (), vocabulary: tuple[str, ...] = ()
    ) -> MetricRegistry:
        """Register a metric; a ``vocabulary`` noun after its value restates it rather than being unknown."""
        self._vocabulary[metric.name] = _nouns(vocabulary)
        names = (" ".join(identifier_words(metric.name)), *triggers)
        if metric.parameters and all(p.type is ParamType.NUMBER for p in metric.parameters.values()):
            # A fixed name can spell out both the value and the trigger noun ("reality_fans", "fans of").
            name = tuple(identifier_words(metric.name))
            trigger_words = {w for phrase in triggers for w in _phrase_tokens(phrase)}
            end = len(name)
            while end and name[end - 1] in trigger_words:
                end -= 1
            self._fixed_values[metric.name] = {name[:end]} if end else set()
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

    def phrase_words(self) -> frozenset[str]:
        """Every word of every registered trigger and preset phrase."""
        return frozenset(t for p in self._phrases for t in p.tokens)

    def vocabulary(self, metric: FragmentMetric) -> frozenset[str]:
        """Nouns of the author's description/synonyms for ``metric`` (empty when none were given)."""
        return self._vocabulary.get(metric.name, frozenset())

    def metric_for_class(self, cls: str) -> tuple[FragmentMetric, str] | None:
        """A registered metric with a value param (ENTITY or ENUM) of class ``cls``, and that param's name."""
        hits: dict[str, tuple[FragmentMetric, str]] = {}
        for metric in self.metrics():
            for name, param in metric.parameters.items():
                if param.value_class == cls:
                    hits.setdefault(metric.name, (metric, name))
        # Two metrics on one class leave the predicate unknown: decline, don't pick by registration order.
        return next(iter(hits.values())) if len(hits) == 1 else None

    def metric_for_fact(self, noun: str) -> FragmentMetric | None:
        """The one metric whose fact ``noun`` names (a join table or filter column word)."""
        hits = {m.name: m for m in self.metrics() if any(_tok_eq(noun, c) for c in concept_tokens(m))}
        return next(iter(hits.values())) if len(hits) == 1 else None

    def matches_at(self, tokens: list[str], i: int, lemmas: list[str] | None = None) -> list[_Phrase]:
        """Every phrase of the longest length at ``i``: metrics may share one ("a lot of") and the value picks."""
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
        """The longest registered phrase at ``i``, a token also matching by lemma ("doing" → "do"), or None."""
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

    def metrics(self) -> list[FragmentMetric]:
        """Every registered metric, once each, in registration order."""
        return list({p.metric.name: p.metric for p in self._phrases}.values())

    def schema_concepts(self) -> set[str]:
        """Every schema word a concept can be named by: dimensions, entity-classes, join tables."""
        tokens: set[str] = set()
        for name in self.space.dimensions:
            tokens.update(identifier_words(name))
        for metric in self.metrics():
            tokens.update(p.value_class for p in metric.parameters.values() if p.value_class)
            tokens.update(j.table for j in metric.joins)
        return tokens


class Role(StrEnum):
    """The query role a token plays."""

    FILLER = "filler"  # scaffolding: count/presentation words, function-word POS
    BY = "by"  # "by"/"per" → group-by
    DECLINE = "decline"  # "or"/superlative/ranking → hand to Tier 2
    EXCLUDE = "exclude"  # negation / "without" → NOT
    RANGE = "range"  # numeric/temporal range preposition
    PREP = "prep"  # attribute introducer ("in"/"on"/"at")
    CONTENT = "content"  # a candidate metric phrase or A-Box value


def _in_value_position(k: int, wtoks: list[_WTok], texts: list[str], registry: MetricRegistry) -> bool:
    """Whether token ``k`` sits where a value is expected (see the promotion in match())."""
    j = k - 1
    while j >= 0 and wtoks[j].pos == "DET":
        j -= 1
    if j >= 0 and (wtoks[j].pos == "ADP" or texts[j] in _lex().attribute_prepositions):
        return True
    nxt = texts[k + 1] if k + 1 < len(texts) else ""
    return bool(nxt) and (is_subject(nxt, registry.space) or nxt in registry.space.dimensions)


def _listed(w: _WTok, words: frozenset[str]) -> bool:
    """Whether a lexicon list names ``w`` by surface form, or by lemma unless nominal ("shows" stays content)."""
    if w.text in words:
        return True
    return w.pos not in _NOMINAL_POS and w.lemma in words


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
    if w.pos in _FILLER_POS and not _JOINED.search(w.text):  # a joined word is content, whatever its tag
        return Role.FILLER
    return Role.CONTENT


def match(sentence: str, registry: MetricRegistry, language: str | None = None) -> MatchResult:
    """Shape a sentence into a ``ResolvedCall``, or decline; build the registry under the same ``language``."""
    if language is None:
        return _match(sentence, registry)
    with lexicon.using(language):
        return _match(sentence, registry)


def _tagged(sentence: str, registry: MetricRegistry) -> tuple[list[_WTok], list[str], list[Role]]:
    """The sentence's words, their texts and their query roles, with the value-driven role corrections."""
    wtoks = _analyze(sentence, registry.values)
    texts = [w.text for w in wtoks]
    roles = [_role(w) for w in wtoks]
    # The A-Box overrules a POS guess for a value ("plus" CCONJ, "us" PRON), only in value position
    # and never for a DET, or articles bind as values ("a premium plan" → grade='A').
    for k, role in enumerate(roles):
        if (
            role == Role.FILLER
            and wtoks[k].pos != "DET"
            and _in_value_position(k, wtoks, texts, registry)
            and _resolve_at(registry, [texts[k]]) is not None
        ):
            roles[k] = Role.CONTENT
    # A range/group-by word that is also an attribute preposition ("from", "by") introduces a value after it.
    for k, role in enumerate(roles):
        if role not in (Role.RANGE, Role.BY) or not _listed(wtoks[k], _lex().attribute_prepositions):
            continue
        nxt = k + 1
        while nxt < len(texts) and wtoks[nxt].pos == "DET":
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
                # "customers FROM Bellevue": after an attribute preposition, a shared value is the member's.
                or _member_level_hit(registry, texts[nxt : nxt + 1], attribute_position=True) is not None
            )
        ):
            roles[k] = Role.PREP
    return wtoks, texts, roles


def _match(sentence: str, registry: MetricRegistry) -> MatchResult:
    """Shape a sentence in the active language (see ``match``).

    Grammar comes from spaCy POS/dependency tags, phrases and values from the registry and A-Box. An
    unrecognised content word or leftover span declines rather than being silently skipped.
    """
    wtoks, texts, roles = _tagged(sentence, registry)
    result = _shape(registry, wtoks, texts, roles)
    if not isinstance(result, ResolvedCall):
        return result
    return _unread_wording(sentence, wtoks, texts, roles, registry) or _misread(result) or result


def _shape(registry: MetricRegistry, wtoks: list[_WTok], texts: list[str], roles: list[Role]) -> MatchResult:
    """The body of ``_match``: the tagged sentence's call, or a decline."""
    lemmas = [w.lemma for w in wtoks]
    concepts = registry.schema_concepts()
    marked = _grouping_tokens(wtoks, roles)
    if grouping.shape(marked):  # only the grouping note's new shapes; every other sentence is read as before
        return grouping.read(marked, lambda clause: _match(clause, registry))
    read = _read_mode(texts)
    if (d := _unsupported_marker_order(wtoks, texts, roles)) is not None:
        return d
    if (d := _asks_for_another_entity(wtoks, texts, registry)) is not None:
        return d

    group_by: str | None = None
    conditions: list[Condition] = []
    exclude_next = False
    neg_kind: str | None = None  # "prep" (excluding/except/without/…) or "verbal" (not/never)
    last_excl_end: int | None = None
    bound_at = 0  # where the last-bound condition's words ended (for a threshold right after it)
    n_seen = (0, 0)  # (conditions, merges) when last_end was set
    merges = 0  # conditions folded into the previous one: a bind that doesn't grow the list
    last_end = -1  # index right after the most recently bound condition
    by_trigger: set[int] = set()  # indices into conditions of those a registered trigger bound
    saw_subject = False  # a member-noun subject ("customers") seen — enables all-members
    # Words naming the last condition's concept: a trailing noun restating one ("boxing workout") is redundant.
    last_concept: set[str] = set()
    pending_verb: _WTok | None = None  # a skipped content verb that may govern the next value
    pending_next = ""  # the word after it (a phrasal particle: "work OUT")
    after_prep = False  # the token just before was an attribute preposition
    pending_at = -1
    carried: list[_Phrase] = []  # intensity presets seen before a trigger, for the condition it binds
    lead_ins: list[tuple[str, int]] = []  # (concept noun before its value, index of the condition to confirm it)
    lead_in_words: set[str] = set().union(*(_lead_in_words(m) for m in registry.metrics()))
    # verb triggers that bound no value — every metric sharing the verb, with where it stood
    bare_triggers: list[tuple[list[FragmentMetric], int]] = []

    def coordinated_with_exclusion(start: int) -> bool:
        """Whether only a CCONJ (so "but" too), no new verb or negation, joins ``start`` to the last exclusion."""
        if last_excl_end is None or start < last_excl_end:
            return False
        gap = range(last_excl_end, start)
        return any(wtoks[k].pos == "CCONJ" for k in gap) and not any(
            (wtoks[k].pos in {"VERB", "AUX"} and not wtoks[k].bare_verb) or roles[k] == Role.EXCLUDE for k in gap
        )

    def emit(cond: Condition, start: int | None = None) -> MatchDecline | None:
        # Every bind goes through here, so the set/merge invariants apply to all. ``start`` is given only
        # for a value with no predicate of its own ("... and ESPN"), which an earlier negation may reach.
        nonlocal exclude_next, pending_verb, merges
        exclude_next, pending_verb = False, None
        if start is not None and cond.polarity is Polarity.INCLUDE and coordinated_with_exclusion(start):
            if neg_kind != "prep":  # "don't do yoga and running": neither, or not both?
                return MatchDecline("negation over 'X and Y' is ambiguous (neither, or not both?)", final=True)
            cond = Condition(cond.metric, params=cond.params, polarity=Polarity.EXCLUDE)  # "excluding X and Y"
        if start is not None and conditions and _elides_intensity(conditions[-1], cond, wtoks, last_end, start):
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
            conditions[-1], i = threshold
            bound_at = i
            continue
        # Ranges are tried before the range/ranking declines, which "under"/"more" would hit.
        range_start = i
        ranged = _try_range(texts, roles, wtoks, i, registry, exclude_next) or _try_comparison(
            texts, roles, i, registry, exclude_next
        )
        if ranged is not None:
            new_conditions, i = ranged
            if (d := emit(new_conditions[0], range_start)) is not None:
                return d
            continue
        if role == Role.DECLINE:
            # OR and ranking are final; a comparative ("more") may be a range another mode reads.
            final = wtoks[i].is_or or _listed(wtoks[i], _lex().ranking)
            return MatchDecline(f"unsupported term {tok!r}", final=final)
        if role == Role.RANGE or tok in _lex().comparisons:
            return MatchDecline(f"numeric/temporal range not supported here ({tok!r})")
        if role == Role.EXCLUDE:
            if wtoks[i].neg_on and any(restates(wtoks[i].neg_on, concept_tokens(m)) for m in registry.metrics()):
                # "orders that are NOT delivered" negates the order, not the member (schema fact nouns only).
                return MatchDecline(f"negation describes {wtoks[i].neg_on!r}, not the member")
            if exclude_next:
                # A second negator before a bind ("NOT bought … that WASN'T by X"): one NOT EXISTS can't say it.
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
            # A non-ADP group-by word at the end ("how many EACH") or before the subject ("EACH customer") is skipped.
            i += 1
            continue
        if role == Role.BY:
            result = _parse_group_by(texts, i, registry, group_by)
            if isinstance(result, MatchDecline):
                return result
            group_by, i = result
            continue
        if role == Role.PREP:
            i += 1
            after_prep = True
            continue

        candidates = _phrase_candidates(registry, texts, wtoks, lemmas, i)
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
                # "REGULARLY tune in to …": an intensity before the verb carries to the condition it binds.
                prev = wtoks[i - 1] if i > 0 else None
                if (
                    prev is not None
                    and prev.pos == "ADV"
                    and not prev.in_value
                    and roles[i - 1] == Role.FILLER
                    and prev.head_text in candidates[0].tokens
                ):
                    # "HARDLY ever watch": an adverb headed by the preset grades it (one headed by the verb doesn't).
                    return MatchDecline(f"{texts[i - 1]!r} qualifies {' '.join(candidates[0].tokens)!r}")
                carried, i = candidates, j
                continue
        phrase = candidates[0] if candidates else None
        if phrase is not None and any(w.in_value for w in wtoks[i : i + len(phrase.tokens)]):
            # A trigger word inside a known value ("bought PURCHASED aac audio file") is part of the value.
            phrase = None
        if phrase is not None and len(phrase.tokens) == 1 and wtoks[i].pos == "AUX":
            # A one-word trigger tagged AUX is scaffolding: "do" in "do we have", not "do yoga".
            phrase = None
        if phrase is None:
            if role == Role.FILLER:
                i += 1
                continue
            if restates(tok, last_concept):
                i += 1
                continue
            if tok in registry.space.dimensions:
                if _restates_dimension(conditions, tok, last_end, i) or _names_value_of(texts, roles, i, tok, registry):
                    # "Sao Paulo STATE", "the STATE of CA": a dimension named next to its value restates it.
                    i += 1
                    continue
                return MatchDecline(f"dimension {tok!r} named without 'by' — say 'by {tok}'")
            # A bare value ("Germany", "jazz") binds by class: a member dimension or that class's metric.
            bound_start = i
            bound = _bind_standalone(texts, roles, i, registry, exclude_next)
            if bound is not None:
                condition, i = bound
                if (
                    prev_prep
                    and not condition.metric.name.startswith("attr:")
                    and any(not c.metric.name.startswith("attr:") for c in conditions)
                ):
                    # "tracks FROM Amy Winehouse": one track must satisfy both; two conditions could split them.
                    return MatchDecline(f"{texts[bound_start]!r} qualifies the previous fact; not supported")
                if condition.metric.name.startswith("attr:") and pending_verb is not None:
                    if not _verb_states_attribute(pending_verb, pending_next, condition.metric.name, registry.space):
                        # "customers BILLED in Germany": the verb makes it the invoice's country.
                        return MatchDecline(f"unrecognised predicate {pending_verb.text!r} for {texts[i - 1]!r}")
                elif pending_verb is not None and not _names_predicate(
                    condition.metric, pending_verb.lemma or pending_verb.text
                ):
                    # "who HATE jazz" must not become "listens to"; a verb of the metric's name is its predicate.
                    return MatchDecline(f"unrecognised predicate {pending_verb.text!r} for {texts[i - 1]!r}")
                if (d := emit(condition, bound_start)) is not None:
                    return d
                continue
            # An exclusion over a bare fact noun ("never logged a single workout") means "has none".
            if exclude_next:
                neg = _try_fact_existence(wtoks, texts, roles, i, registry)
                if neg is not None:
                    metric, i = neg
                    if (d := emit(Condition(metric, params={}, polarity=Polarity.EXCLUDE))) is not None:
                        return d
                    continue
            # A VERB that isn't a registered trigger is skipped (by POS, no verb list).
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
            # "any activity": a concept named with no value never narrowed the set.
            if i > 0 and texts[i - 1] in _lex().existential_quantifiers and restates(tok, concepts):
                if not restates(tok, _whole_concepts(registry)):  # "every YEAR": a word of signup_year, a period
                    return MatchDecline(f"{tok!r} says when or how often, which Tier 1 can't express", final=True)
                i += 1
                continue
            # A concept noun ahead of its value ("a review score of 1"): unconfirmed, it declines after the loop.
            if wtoks[i].pos in _NOUN_POS and restates(tok, lead_in_words):
                lead_ins.append((tok, len(conditions)))
                i += 1
                continue
            support = _support_noun(wtoks, texts, roles, lemmas, i, registry)
            if support is not None:
                k, presets = support
                bare_triggers = [b for b in bare_triggers if b[1] != len(conditions)]  # the support verb
                carried, i = presets, k
                continue
            # Any other unresolved content declines, so it is never silently dropped.
            return _unrecognised(tok, registry)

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
            # "didn't watch CNN and WATCH ESPN": the bare verb may share the negated auxiliary, or not.
            return MatchDecline("a negation whose reach over the next verb is unclear", final=True)
        if neg_kind == "prep" and not exclude_next and coordinated_with_exclusion(trigger_at):
            # "except those who bought auto AND paid with boleto" excludes the PAIR, which needs OR.
            return MatchDecline("an exclusion over 'X and Y' needs OR", final=True)
        verb_before = pending_verb is not None and pending_at == trigger_at - 1  # "KEEP getting …"
        i += len(phrase.tokens)
        trigger_end = i
        as_written = tuple(texts[trigger_at:trigger_end]) == phrase.tokens
        if (d := _unread_predicate(pending_verb, wtoks, trigger_end, as_written)) is not None:
            return d
        pending_verb = None  # a registered trigger is the predicate
        # A preset between trigger and value ("watch A LOT OF CNN"), per metric so the value can still choose.
        lead, i = _predicate_preset(registry, candidates, carried, texts, lemmas, i)
        carried = []
        selected = registry.shared_fixed_value(candidates, texts, roles, i)
        if isinstance(selected, MatchDecline):
            return selected
        candidates, i = selected
        phrase = candidates[0]
        value_from = i
        entity = _entity_param(phrase.metric)
        polarity = Polarity.EXCLUDE if exclude_next else Polarity.INCLUDE
        exclude_next = False
        if entity is not None:
            expected = tuple(p.metric.parameters[e].value_class for p in candidates if (e := _entity_param(p.metric)))
            descriptive = frozenset().union(*(registry.vocabulary(p.metric) for p in candidates))
            resolved, i = _read_value(texts, roles, i, registry, expected, descriptive)
            if resolved is None and _names_last_value(
                phrase, lead, conditions, polarity, roles, range(bound_at, trigger_at)
            ):
                # "a YouTube APP AFFINITY above 0.8": a trigger after its value names the same condition.
                bound_at = i
                continue
            if resolved is None:
                # No value: a noun restating the fact ("follow a coach at all") means ANY, so bind existence.
                existence = _try_fact_existence(
                    wtoks, texts, roles, i, registry, phrase.metric, negated=polarity is Polarity.EXCLUDE
                )
                if existence is not None:
                    metric, i = existence
                    if (d := emit(Condition(metric, params={}, polarity=polarity))) is not None:
                        return d
                    continue
                if len(phrase.tokens) == 1 and wtoks[trigger_at].pos == "VERB":
                    # A bare verb trigger with no value ("never LOGGED a workout"): step past it.
                    i = trigger_at + 1
                    exclude_next = polarity is Polarity.EXCLUDE
                    # A LATER condition must bind that fact, or "members who follow" would mean all members.
                    sharing = list({p.metric.name: p.metric for p in candidates}.values())
                    bare_triggers.append((sharing, len(conditions)))
                    continue
                return _missing_value(texts, value_from, expected, phrase.metric, registry)
            # The value's class picks among metrics sharing the phrase; else the class guard decides.
            fits = [
                p
                for p in candidates
                if (e := _entity_param(p.metric))
                and resolved.cls
                and p.metric.parameters[e].value_class == resolved.cls
            ]
            # Spellings on one metric ("keep getting" / "keeps getting") are not rivals.
            if len({p.metric.name for p in fits}) > 1:
                return MatchDecline("a shared phrase and value name several segments", final=True)
            if len(candidates) > 1 and fits:
                phrase, entity = fits[0], _entity_param(fits[0].metric)
            param = phrase.metric.parameters[entity]
            # Class guard: a value of another class ("play Bad Bunny" under genre) re-routes to that class's metric.
            if param.value_class and resolved.cls and resolved.cls != param.value_class:
                # A preset's bindings belong to THIS metric's params; re-routing would silently drop them.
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
                    # "watch SCIENCE and tech SHOWS": the head noun names this metric's values, so don't re-route.
                    return MatchDecline(
                        f"{resolved.value!r} is a {resolved.cls}, but {head!r} names a {param.value_class}"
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
                return MatchDecline(
                    f"{resolved.value!r} conflicts with preset {phrase.preset!r} ({entity}={params[entity]!r})"
                )
            params[entity] = resolved.value
            value_at = i - resolved.n_tokens
            vocab = registry.vocabulary(phrase.metric)
            descriptive = vocab | concept_tokens(phrase.metric)

            def skippable(k: int, words: frozenset[str] = descriptive) -> bool:
                # A conjunction ends this condition: a preset after it belongs to the next one.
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
                # An adverb right after the value modifies it too ("use STARZ regularly").
                dropped = _dropped_qualifier(phrase.metric, params, wtoks, texts, i, i + 1, False, vocab)
            if dropped is not None:
                return dropped
            by_trigger.add(len(conditions))
            if (
                d := emit(Condition(phrase.metric, params={**phrase_bindings, **params}, polarity=polarity))
            ) is not None:
                return d
            continue
        params = dict(phrase.metric.presets.get(phrase.preset, {})) if phrase.preset else {}
        if (d := emit(Condition(phrase.metric, params=params, polarity=polarity))) is not None:
            return d

    if exclude_next:
        return MatchDecline("an exclusion ('not' / 'excluding') with nothing to exclude")
    if pending_verb is not None and not _listed(pending_verb, _lex().attribute_verbs):
        # An unconfirmed content verb ("did each country SPEND") would be dropped; "SIGNED UP" restates membership.
        return MatchDecline(f"unrecognised predicate {pending_verb.text!r}")
    for word, at in lead_ins:
        if at >= len(conditions) or not restates(word, _lead_in_words(conditions[at].metric)):
            return MatchDecline(f"unrecognised term {word!r}")
    for metrics, start in bare_triggers:
        # A verb shared by metrics ("watch") is satisfied by a later condition on ANY of them.
        tables = {j.table for m in metrics for j in m.joins}
        if not any(tables & {j.table for j in c.metric.joins} for c in conditions[start:]):
            return MatchDecline(f"{metrics[0].name!r} has no value and nothing after it binds that fact")
    if not conditions and not (saw_subject or group_by is not None):
        return MatchDecline("no known metric in the sentence")
    if group_by is not None and read is Read.MEMBERS:
        read = Read.COUNT  # a bare "by <dimension>" means a count per group
    return ResolvedCall(space=registry.space, conditions=tuple(conditions), read=read, group_by=group_by)


def _unrecognised(tok: str, registry: MetricRegistry) -> MatchDecline:
    """The decline for a word nothing resolves; it may be a value a capped value read left out."""
    if getattr(registry.values, "capped", ()):
        return MatchDecline(f"too many values to recognise {tok!r}: the value index is capped")
    return MatchDecline(f"unrecognised term {tok!r}")


def _missing_value(
    texts: list[str], at: int, expected: tuple[str, ...], metric: FragmentMetric, registry: MetricRegistry
) -> MatchDecline:
    """The decline for a trigger whose value resolves to nothing; a capped class may simply not hold it."""
    if at < len(texts) and set(expected) & set(getattr(registry.values, "capped", ())):
        return _unrecognised(texts[at], registry)
    return MatchDecline(f"{metric.name!r} expects a value that resolves to a known entity")


def _grouping_tokens(wtoks: list[_WTok], roles: list[Role]) -> list[grouping.Token]:
    """Each word as the grouping reader sees it; a word inside a known value is only ever a word."""
    out: list[grouping.Token] = []
    for w, role in zip(wtoks, roles, strict=True):
        raw = w.raw or w.text
        if w.in_value:
            out.append(grouping.Token(raw, grouping.Mark.WORD, value=True))
            continue
        tail = raw.rstrip("?!.,;:")
        opens, closes = len(raw) - len(raw.lstrip("(")), len(tail) - len(tail.rstrip(")"))
        if w.is_or:
            mark = grouping.Mark.OR
        elif role == Role.EXCLUDE:
            mark = grouping.Mark.NOT
        elif w.pos == "CCONJ":
            mark = grouping.Mark.AND if w.text in _lex().list_joiners else grouping.Mark.BUT
        else:
            mark = grouping.Mark.WORD
        out.append(grouping.Token(raw, mark, opens, closes, contrast=_listed(w, _lex().exclusion)))
    return out


def _predicate_preset(
    registry: MetricRegistry,
    candidates: list[_Phrase],
    carried: list[_Phrase],
    texts: list[str],
    lemmas: list[str],
    i: int,
) -> tuple[list[_Phrase], int]:
    """Presets next to a trigger belong only to candidates for that predicate."""
    names = {p.metric.name for p in candidates}
    lead = [p for p in registry.matches_at(texts, i, lemmas) if p.preset and p.metric.name in names]
    if lead:
        return lead, i + len(lead[0].tokens)
    return [p for p in carried if p.metric.name in names], i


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
        and wtoks[i].pos in _NOUN_POS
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


def _support_noun(
    wtoks: list[_WTok], texts: list[str], roles: list[str], lemmas: list[str], i: int, registry: MetricRegistry
) -> tuple[int, list[_Phrase]] | None:
    """(trigger index, presets) for a noun carrying the trigger ("any INTEREST IN watching"), else None.

    Any modifier but a determiner that is a preset ("a STRONG interest") would grade by a guess, so None.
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
    """Handle "by <dimension>"; the longest run of words that joins to a dimension wins ("signup year")."""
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
    # A second dimension ("by region and segment") is not supported: decline, don't drop it.
    nxt = texts[nextt] if nextt < len(texts) else None
    if nxt is not None and (
        nxt in _lex().list_joiners or nxt in registry.space.dimensions or is_subject(nxt, registry.space)
    ):
        return MatchDecline("more than one group-by is not supported", final=True)
    return dim, nextt


def _threshold_after(
    texts: list[str], roles: list[str], i: int, conditions: list[Condition], gap: range, concept: set[str]
) -> tuple[Condition, int] | MatchDecline | None:
    """A threshold at ``i`` for the last condition, when only filler or its own words come between."""
    if not conditions or not all(roles[k] == Role.FILLER or restates(texts[k], concept) for k in gap):
        return None
    return _try_threshold(texts, i, conditions[-1])


def _try_threshold(texts: list[str], i: int, cond: Condition) -> tuple[Condition, int] | MatchDecline | None:
    """Bind "<bound> N" at ``i`` to the just-bound condition's one unset NUMBER parameter.

    The bound must be the operator the metric declares ("above" for ``score > :minScore``), else the
    question declines: a threshold is never bent to fit. None when nothing here is a threshold for ``cond``.
    """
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


def _try_comparison(
    texts: list[str], roles: list[str], i: int, registry: MetricRegistry, exclude: bool
) -> tuple[list[Condition], int] | None:
    """Bind "before/after/since/until <value>" to the value's member-level dimension, else None."""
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
        # "before premium": only a number (a year, a count) has a before/after.
        return None
    metric = FragmentMetric(name=f"attr:{resolved.cls}", filters=(Filter(column, op, value=value),))
    cond = Condition(metric, params={}, polarity=Polarity.EXCLUDE if exclude else Polarity.INCLUDE)
    return [cond], j + resolved.n_tokens


# Pre-nominal modifiers between a negation and its fact noun ("a single", "any"), skipped by tag.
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
    """Bind a bare fact noun ("never logged a workout") as that fact's existence: (metric, next index) or None."""
    j = i
    while j < len(texts) and (roles[j] == Role.FILLER or wtoks[j].pos in _MODIFIER_POS):
        # A value, number, ranking/range/exclusion word ("the MOST tracks") or a non-negated ADJ ("GOOD
        # shows") qualifies the fact; under negation an ADJ only stresses the denial ("a SINGLE workout").
        if roles[j] != Role.FILLER and (
            wtoks[j].pos == "NUM"
            or roles[j] in (Role.DECLINE, Role.EXCLUDE, Role.RANGE)
            or registry.values.resolve([texts[j]]) is not None
            or (wtoks[j].pos == "ADJ" and not negated)
        ):
            return None
        j += 1
    # The fact must be a NOUN: a verb spelling a fact table ("did not ORDER seafood") is the predicate.
    if j >= len(texts) or wtoks[j].pos not in _NOUN_POS:
        return None
    if hint is not None:
        metric = hint if restates(texts[j], concept_tokens(hint)) else None
    else:
        metric = registry.metric_for_fact(texts[j])
    if metric is None:
        return None
    # "never gave a review score OF 1": the noun leads in to a value of the fact, not "no reviews at all".
    k = j + 1
    while k < len(texts) and (roles[k] in (Role.FILLER, Role.PREP) or restates(texts[k], _lead_in_words(metric))):
        k += 1
    param = _entity_param(metric)
    if param is not None and k < len(texts):
        rv = _resolve_at(registry, texts[k : _content_end(texts, roles, k, registry)])
        if rv is not None and rv.cls == metric.parameters[param].value_class:
            return None
    # A trailing "in <value>" filters the SAME fact join ("no workouts in mumbai"), not dropped.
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
    """Whether ``w`` is ``word`` or its inflection, by lemma or ``same_word`` (the ADJ participle "aged")."""
    t = w.text
    return w.lemma == word or t == word or lexicon.same_word(t, word)


def _numeric_dimension_at(wtoks: list[_WTok], i: int, space: MemberSpace) -> tuple[str, int] | None:
    """The numeric dimension the tokens at ``i`` name by its words ("aged" -> age), and its length."""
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
    """A numeric range at ``i`` ("over N", "N-M", "N+"): ``([condition], next index)`` or None.

    The column must be stated ("age over 40", "between 2021 and 2023"); a bare "over 40" or "twenty" declines.
    """

    def num(k: int) -> bool:
        return k < len(texts) and as_number(texts[k]) is not None

    space = registry.space
    named = _numeric_dimension_at(wtoks, i, space)
    named_dim = named[0] if named else None
    lead_in = named is not None and i + named[1] < len(texts)
    if lead_in:
        i += named[1]

    def ranged(bounds: list[tuple[Op, str]], nxt: int) -> tuple[list[Condition], int] | None:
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
    compact = re.fullmatch(r"(\d+)-(\d+)", t)
    if compact:
        lo, hi = compact.groups()
        return ranged([(Op.GTE, lo), (Op.LTE, hi)], i + 1)
    plus = re.fullmatch(r"(\d+)\+", t)
    if plus:
        return ranged([(Op.GTE, plus.group(1))], i + 1)
    syn = _lex().range
    if t in syn.between and num(i + 1) and i + 3 < len(texts) and texts[i + 2] in syn.between_and and num(i + 3):
        return ranged([(Op.GTE, texts[i + 1]), (Op.LTE, texts[i + 3])], i + 4)
    if num(i) and i + 2 < len(texts) and texts[i + 1] in syn.span and num(i + 2):
        return ranged([(Op.GTE, texts[i]), (Op.LTE, texts[i + 2])], i + 3)
    if num(i) and i + 1 < len(texts) and texts[i + 1] in syn.exact:
        return ranged([(Op.EQ, texts[i])], i + 2)
    if t in syn.exact and num(i + 1):
        return ranged([(Op.EQ, texts[i + 1])], i + 2)
    # A named dimension with a lone number, not the start of a range ("age 30"), is equality.
    if lead_in and num(i) and not (i + 1 < len(texts) and (texts[i + 1] in syn.span or num(i + 1))):
        return ranged([(Op.EQ, texts[i])], i + 1)
    op, j = None, i
    for phrase, bound_op in sorted(syn.bounds.items(), key=lambda kv: -len(kv[0])):
        if tuple(texts[i : i + len(phrase)]) == phrase:
            op, j = bound_op, i + len(phrase)
            break
    if op is not None and num(j):
        # A number modifying a fact noun ("at least one workout") is a count, unless the dimension was named.
        head = wtoks[j]
        if named_dim is None and head.head_pos in _NOUN_POS and not is_subject(head.head_text, space):
            return None
        return ranged([(op, texts[j])], j + 1)
    return None


def _verb_states_attribute(verb: _WTok, nxt: str, attr_name: str, space: MemberSpace) -> bool:
    """Whether ``verb`` (+ particle) predicates ``attr:<dim>``: a lexicon attribute verb or its join table's."""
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
    """Length of the longest multi-word subject phrase ("tv households") at ``i``, else 0; the last word may inflect."""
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
    """A preset after the value setting an unset param; without its adposition ("cnn A LOT") at clause end only."""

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
    """Length of a denial emphasis ("at all") at ``k``, else 0; it grades nothing ("MUCH" still declines)."""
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
    """Decline when a skipped qualifier ("shown ANY ads") would leave a NUMBER parameter at its default."""
    defaulted = [p for n, p in metric.parameters.items() if p.type is ParamType.NUMBER and n not in params]
    if not defaulted:
        return None
    if verb_before:
        return MatchDecline(f"qualifier before {metric.name!r} would leave {defaulted[0].name!r} at its default")
    for k in range(lo, max(lo, hi)):
        w = wtoks[k]
        if texts[k] in vocabulary or w.lemma in vocabulary:  # the author's own words for the metric
            continue
        if not w.in_value and (w.pos in ("ADV", "ADJ", "NUM") or texts[k] in _lex().existential_quantifiers):
            return MatchDecline(f"qualifier {texts[k]!r} would leave {defaulted[0].name!r} at its default")
    return None


def _asks_for_another_entity(wtoks: list[_WTok], texts: list[str], registry: MetricRegistry) -> MatchDecline | None:
    """Decline when the requested noun (the first content word) is a fact table: only members are returned."""
    count_words = _lex().count_words
    for j, w in enumerate(wtoks):
        if w.in_value or registry.values.resolve([texts[j]]) is not None:
            return None
        if w.pos in ("DET", "ADJ", "PRON", "SCONJ", "ADV", "AUX") or texts[j] in count_words:
            continue
        if _listed(w, _lex().presentation_words):
            continue
        if _subject_phrase_at(texts, j, registry.space):  # "tv households" names the member
            return None
        if w.pos not in _NOUN_POS or is_subject(texts[j], registry.space) or registry.match_at(texts, j):
            return None
        if any(restates(texts[j], concept_tokens(m)) for m in registry.metrics()):
            return MatchDecline(
                f"asks for {texts[j]!r}, not members — only members can be returned or counted", final=True
            )
        return None
    return None


def _unread_wording(
    sentence: str, wtoks: list[_WTok], texts: list[str], roles: list[Role], registry: MetricRegistry
) -> MatchDecline | None:
    """A final decline for wording no Tier 1 condition expresses, read before anything binds around it.

    An adverb, auxiliary, adposition, interjection or indefinite pronoun is read only where the lexicon lists it
    ("at LEAST", "DO yoga", "IN the us", "EVERYONE"); any other ("hardly do yoga", "might do yoga", "outside the
    us", "nobody") declines rather than being skipped as filler.
    """
    reading = _Reading.of(registry)
    for k in range(len(wtoks)):
        if (d := reading.unread_word(wtoks, texts, roles, k)) is not None:
            return d
    for slash in re.finditer(r"[^\W\d_]\s*/\s*[^\W\d_]", sentence):  # between words: a date's slashes aren't
        word = sentence[: slash.start()].rsplit(" ", 1)[-1] + sentence[slash.start() :].split(" ", 1)[0]
        if " " in slash.group() or not _resolves_whole(registry.values, _strip_punct(word).lower()):
            return MatchDecline(f"{slash.group()!r} may mean either value", final=True)
    negated = next((k for k, w in enumerate(wtoks) if w.is_neg), None)
    if negated is not None and any(
        roles[k] == Role.EXCLUDE and _listed(wtoks[k], _lex().exclusion) for k in range(negated + 1, len(wtoks))
    ):
        return MatchDecline("an exclusion inside a negation: which one scopes what is ambiguous", final=True)
    return _undated_year(texts, roles, registry)


@dataclass(frozen=True)
class _Reading:
    """What `_unread_wording` reads one word against: the registry's own words and the lexicon's lists."""

    registry: MetricRegistry
    own: frozenset[str]
    names: tuple[str, ...]
    read: frozenset[str]
    negating: frozenset[str]
    single: frozenset[str]
    phrases: tuple[tuple[str, ...], ...]

    @classmethod
    def of(cls, registry: MetricRegistry) -> _Reading:
        lex = _lex()
        return cls(
            registry=registry,
            own=frozenset(registry.phrase_words() | set(registry.space.dimensions)),
            names=tuple(m.name for m in registry.metrics()),
            read=_read_words(lex),
            negating=frozenset(p[0] for p in lex.negating_words if len(p) == 1),
            single=frozenset(p[0] for p in lex.unread_wording if len(p) == 1),
            phrases=tuple(p for p in lex.unread_wording if len(p) > 1),
        )

    def unread_word(self, wtoks: list[_WTok], texts: list[str], roles: list[Role], k: int) -> MatchDecline | None:
        """Why the word at ``k`` makes the question decline, or None when Tier 1 reads it."""
        w, text = wtoks[k], texts[k]
        shown = w.raw or w.text
        if text in self.negating and _resolve_at(self.registry, [text]) is not None:  # a value "None"
            return MatchDecline(f"{shown!r} is both a stored value and a negating word", final=True)
        if w.in_value or text in self.own:
            return None
        if self._listed_unread(wtoks, texts, k):  # the safety list
            return MatchDecline(f"{shown!r} qualifies the fact in a way Tier 1 can't express", final=True)
        if w.adverbial and not _listed(w, self.read) and _resolve_at(self.registry, [_strip_punct(text)]) is None:
            return MatchDecline(f"{shown!r} says when or how often, which Tier 1 can't express", final=True)
        if self._unread_filler(w, text, roles[k]):
            return MatchDecline(f"{shown!r} is a word Tier 1 does not read", final=True)
        if re.match(r"[-−+]\d", w.raw) or ("%" in w.raw and any(c.isdigit() for c in w.raw)):
            return MatchDecline(f"signed or percentage number {w.raw!r} not supported", final=True)
        return None

    def _listed_unread(self, wtoks: list[_WTok], texts: list[str], k: int) -> bool:
        if any(tuple(texts[k : k + len(p)]) == p for p in self.phrases):
            return True
        return _listed(wtoks[k], self.single) and not _names_a_noun(wtoks, texts, k, self.registry)

    def _unread_filler(self, w: _WTok, text: str, role: Role) -> bool:
        if role != Role.FILLER or not (w.pos in _UNREAD_POS or w.indefinite) or _listed(w, self.read):
            return False
        return not any(lexicon.same_word(text, n) for n in self.names)  # "members LIKE chess" for "likes"


def _unread_predicate(
    pending_verb: _WTok | None, wtoks: list[_WTok], trigger_end: int, as_written: bool
) -> MatchDecline | None:
    """A decline for a verb around the trigger that would qualify it unread.

    "STOPPED being interested in jazz" (a skipped verb before it no list names); "USED to use Netflix" (the trigger
    heads a verb after it through "to"); "are USED TO Netflix" (the trigger matched by its lemma only, and a particle
    or preposition its phrase doesn't hold follows it: the inflected verb may be another idiom).
    """
    if pending_verb is not None and not _listed(pending_verb, _read_words(_lex())):
        return MatchDecline(f"unrecognised predicate {pending_verb.text!r}", final=True)
    nxt = wtoks[trigger_end : trigger_end + 2]
    if len(nxt) == 2 and nxt[0].pos == "PART" and nxt[1].pos in ("VERB", "AUX") and nxt[0].head_text == nxt[1].text:
        return MatchDecline(f"the trigger {wtoks[trigger_end - 1].text!r} heads another verb", final=True)
    if not as_written and nxt and nxt[0].pos in ("ADP", "PART"):
        return MatchDecline(f"{wtoks[trigger_end - 1].text!r} {nxt[0].text!r} may not be the trigger", final=True)
    return None


def _whole_concepts(registry: MetricRegistry) -> set[str]:
    """The concepts a quantified noun may name whole ("any ACTIVITY"): value classes, join tables, dimensions.

    One word of a compound dimension ("year" of signup_year, "city" of studio_city) is not one: "every year" says
    how often, not which.
    """
    whole = set(registry.space.dimensions)
    for metric in registry.metrics():
        whole.update(p.value_class for p in metric.parameters.values() if p.value_class)
        whole.update(j.table for j in metric.joins)
    return whole


# Parse labels of a noun used as an adverbial (ClearNLP npadvmod/tmod, UD obl:tmod): it says when or how often.
_ADVERBIAL_DEPS = {"npadvmod", "tmod", "obl:tmod"}


def _names_a_noun(wtoks: list[_WTok], texts: list[str], k: int, registry: MetricRegistry) -> bool:
    """Whether the word at ``k`` is a noun, or modifies the field noun right after it ("START date", "MONTHLY fee").

    A word modifying a value ("DAILY Netflix use") qualifies the fact, so it is not exempt.
    """
    if wtoks[k].pos in _NOMINAL_POS:
        return True
    nxt = wtoks[k + 1] if k + 1 < len(wtoks) else None
    return (
        nxt is not None
        and nxt.pos in _NOMINAL_POS
        and wtoks[k].head_text == nxt.text
        and not nxt.in_value
        and _resolve_at(registry, [texts[k + 1]]) is None
    )


# Word classes that are open in practice: a filler of one is read only where the lexicon lists it.
_UNREAD_POS = {"ADV", "AUX", "ADP", "INTJ"}


@functools.cache
def _read_words_for(language: str) -> frozenset[str]:
    lex = lexicon.load(language)
    phrases = (*lex.count_phrases, *lex.denial_emphasis, *lex.range.bounds)
    listed = lex.light_verbs | lex.attribute_verbs | lex.group_by_verbs | lex.negators
    return frozenset(_lexicon_words(lex) | listed | {w for phrase in phrases for w in phrase})


def _read_words(lex: lexicon.Lexicon) -> frozenset[str]:
    """Every word the lexicon lists, in any role: the rule that lists a word reads it."""
    return _read_words_for(lex.language)


_YEAR_LEAD_IN = 2  # "did yoga IN 2022", "AFTER 2022", "AS OF 2022": how many lead-in words a dating year may have
_LEAD_IN_ROLES = (Role.PREP, Role.RANGE, Role.FILLER)


def _undated_year(texts: list[str], roles: list[Role], registry: MetricRegistry) -> MatchDecline | None:
    """Decline a year that dates a fact ("did yoga IN / AFTER / AS OF 2022") but would bind as a member attribute."""
    metric_classes = registry.metric_value_classes()
    for k in range(2, len(texts)):
        if not texts[k].isdigit():
            continue
        # Any number right after a preposition ("did yoga IN 2022"); past other lead-ins only a year ("AFTER 2022").
        reach = _YEAR_LEAD_IN if len(texts[k]) == 4 else 1
        lead_ins = _LEAD_IN_ROLES if len(texts[k]) == 4 else (Role.PREP,)
        j = k - 1
        while j > k - 1 - reach and j > 0 and roles[j] in lead_ins:
            before = _resolve_at(registry, [texts[j - 1]])
            if before is not None and before.cls in metric_classes:
                return MatchDecline(f"{texts[k]!r} dates {texts[j - 1]!r}, not a member attribute", final=True)
            j -= 1
    return None


def _misread(call: ResolvedCall) -> MatchDecline | None:
    """Decline a call that can't be what the question meant.

    "aged 30 to 20" binds an empty range; "never did yoga in london" would bind its place as a separate
    positive EXISTS; "do yoga by studio_city" would group by every workout's city, not the yoga one's.
    """
    conditions = call.conditions
    group_join = call.space.dimension_joins.get(call.group_by) if call.group_by else None
    if group_join is not None and any(j.table == group_join.table for c in conditions for j in c.metric.joins):
        return MatchDecline(f"grouping by {call.group_by!r} is not tied to the row a condition matched", final=True)
    for c in conditions:
        bounds = {f.op: f.value for f in c.metric.filters if c.metric.name.startswith("range:")}
        if Op.GTE in bounds and Op.LTE in bounds and bounds[Op.GTE] > bounds[Op.LTE]:
            return MatchDecline(f"reversed range {bounds[Op.GTE]}..{bounds[Op.LTE]}", final=True)
    for neg, nxt in itertools.pairwise(conditions):
        if (
            neg.polarity is Polarity.EXCLUDE
            and nxt.polarity is Polarity.INCLUDE
            and nxt.metric.name.startswith("attr:")
            and {j.table for j in neg.metric.joins} & {j.table for j in nxt.metric.joins}
        ):
            return MatchDecline("a negation that may or may not cover the place after it", final=True)
    return None


def _unsupported_marker_order(wtoks: list[_WTok], texts: list[str], roles: list[Role]) -> MatchDecline | None:
    """Decline markers that FOLLOW their scope ("X を除く"): the scoping rules read them as preceding it."""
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
    """The name of the metric's value parameter (ENTITY or ENUM: the slot a trailing value fills)."""
    for name, param in metric.parameters.items():
        if param.type in (ParamType.ENTITY, ParamType.ENUM):
            return name
    return None


def _elides_intensity(prev: Condition, cond: Condition, wtoks: list[_WTok], prev_end: int, start: int) -> bool:
    """Whether ``cond`` is a bare value coordinated after an intensity ("Netflix a lot and Hulu")."""
    if prev.metric.name != cond.metric.name or not (0 <= prev_end <= start):
        return False
    graded = {n for n, p in prev.metric.parameters.items() if p.type is not ParamType.ENTITY}
    if not (graded & set(prev.params)) or graded & set(cond.params):
        return False
    gap = wtoks[prev_end:start]
    return bool(gap) and all(w.pos in {"CCONJ", "DET"} for w in gap) and any(w.pos == "CCONJ" for w in gap)


def _member_level_hit(
    registry: MetricRegistry, span: list[str], attribute_position: bool = False
) -> ResolvedValue | None:
    """A value several classes share ("customers in Germany"), settled by its one member-level dimension."""
    resolve_as = getattr(registry.values, "resolve_as", None)
    if resolve_as is None or not span:
        return None
    incomplete = getattr(registry.values, "incomplete_classes", ())
    if set(incomplete).intersection(registry.space.dimensions) or (incomplete and not attribute_position):
        return None
    if not attribute_position and any(resolve_as(span, c) is not None for c in registry.metric_value_classes()):
        # Also a metric's value ("Bellevue"): the member's only in attribute position ("customers IN Bellevue").
        return None
    space = registry.space
    hits = [h for c in space.dimensions if (h := resolve_as(span, c)) is not None]
    member = [h for h in hits if space.dimensions[h.cls].split(".", 1)[0] == space.alias]
    if len(member) != 1 or any(h.n_tokens > member[0].n_tokens for h in hits):
        return None
    return member[0]


def _resolve_at(registry: MetricRegistry, span: list[str]) -> ResolvedValue | None:
    """Resolve a span, else its member-level reading, else a hyphen compound's left ("free-plan" → "free")."""
    resolved = numeric_value_binding(span, registry.values.resolve(span))
    if resolved is not None:
        return resolved
    resolved = numeric_value_binding(span, _member_level_hit(registry, span))
    if resolved is not None:
        return resolved
    if span and "-" in span[0]:
        head, rest = span[0].split("-", 1)
        left = numeric_value_binding([head], registry.values.resolve([head]))
        if left is not None and registry.values.resolve([rest]) is None:  # "anti-Netflix" would drop Netflix
            return numeric_value_binding(span, ResolvedValue(left.value, left.cls, 1))
    return None


def _filler_is_expected_value(registry: MetricRegistry, texts: list[str], i: int, expected: tuple[str, ...]) -> bool:
    """Whether the filler word at ``i`` is a value of an expected class; a determiner never is ("a" ≠ grade 'A')."""
    hit = registry.values.resolve(texts[i : i + 1])
    return hit is not None and hit.cls in expected and not _is_determiner(texts[i], _lex().language)


@functools.lru_cache(maxsize=4096)
def _is_determiner(word: str, language: str) -> bool:
    return any(t.pos_ == "DET" for t in lexicon.nlp(language)(word))


def _content_end(texts: list[str], roles: list[str], i: int, registry: MetricRegistry) -> int:
    """Index of the first non-content word or metric phrase at or after ``i``."""
    end = i
    while end < len(texts):
        if roles[end] != Role.CONTENT:
            break
        if registry.match_at(texts, end) is not None:
            break
        end += 1
    return end


def _expected_value(registry: MetricRegistry, span: list[str], expected: tuple[str, ...]) -> ResolvedValue | None:
    """Read a shared or shortened name only under a trigger that specifies its class."""
    classes = set(expected)
    if len(classes) > 1 and classes.intersection(getattr(registry.values, "incomplete_classes", ())):
        return None
    for read in (getattr(registry.values, "resolve_as", None), getattr(registry.values, "resolve_short_as", None)):
        if read is not None:
            hits = [hit for cls in classes if (hit := read(span, cls)) is not None]
            if hits:
                return hits[0] if len(hits) == 1 else None
    return None


def _read_value(
    texts: list[str],
    roles: list[str],
    i: int,
    registry: MetricRegistry,
    expected: tuple[str, ...] = (),
    descriptive: frozenset[str] = frozenset(),
) -> tuple[ResolvedValue | None, int]:
    """Read the (possibly multi-word) value after a metric phrase: its longest resolving prefix, or None."""
    while i < len(texts) and (roles[i] == Role.FILLER or (descriptive and restates(texts[i], descriptive))):
        if roles[i] != Role.FILLER and registry.values.resolve(texts[i : i + 1]) is not None:
            break
        if roles[i] == Role.FILLER and expected and _filler_is_expected_value(registry, texts, i, expected):
            # The A-Box beats the tagger ("health_beauty" as PRON) for a value of the expected class.
            roles = [*roles[:i], Role.CONTENT, *roles[i + 1 :]]
            break
        i += 1
    end = _content_end(texts, roles, i, registry)
    if end == i and expected and i < len(texts) and roles[i] == Role.CONTENT:
        # Another metric's phrase in the value slot ("watch FAMILY shows") is a value of the expected class.
        hit = _resolve_at(registry, texts[i : _content_end(texts, roles, i + 1, registry)])
        hit = numeric_value_binding(texts[i:], hit)
        if hit is not None and hit.cls in expected:
            return hit, i + hit.n_tokens
    if end == i:
        return None, i
    resolved = _resolve_at(registry, texts[i:end])
    if resolved is None and expected:
        resolved = _expected_value(registry, texts[i:end], expected)
    resolved = numeric_value_binding(texts[i:end], resolved)
    if resolved is None:
        return None, i
    return resolved, i + resolved.n_tokens


def _bind_standalone(
    texts: list[str], roles: list[str], i: int, registry: MetricRegistry, exclude: bool
) -> tuple[Condition, int] | None:
    """Resolve a bare value at ``i`` and bind it by class: ``(condition, next index)`` or None."""
    end = _content_end(texts, roles, i, registry)
    if end == i:
        return None
    resolved = _resolve_at(registry, texts[i:end])
    if resolved is None:
        # Shared with a metric's value: the member's only after an attribute preposition or before the subject.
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
        metric = FragmentMetric(name=f"attr:{resolved.cls}", filters=(Filter(column, Op.EQ, value=resolved.value),))
        return Condition(metric, params={}, polarity=polarity), i + resolved.n_tokens
    join = space.dimension_joins.get(resolved.cls)
    if column is not None and join is not None:
        # A member attribute on a joined fact table ("studio_city" on workouts), joined like any metric join.
        metric = FragmentMetric(
            name=f"attr:{resolved.cls}", joins=(join,), filters=(Filter(column, Op.EQ, value=resolved.value),)
        )
        return Condition(metric, params={}, polarity=polarity), i + resolved.n_tokens
    hit = registry.metric_for_class(resolved.cls)
    if hit is not None:
        metric, param = hit
        return Condition(metric, params={param: resolved.value}, polarity=polarity), i + resolved.n_tokens
    return None
