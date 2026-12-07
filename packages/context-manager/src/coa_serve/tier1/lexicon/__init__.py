# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-language role vocabulary for the Tier-1 matcher ("by" groups, "without" excludes): what spaCy can't supply.

One folder per language (``lexicon/en/``), one file per role; ``*.txt`` one entry per line, ``*.tsv`` tab-separated,
``#`` comments ignored. List base forms only: inflections match through the model's lemma.
"""

from __future__ import annotations

import contextlib
import functools
import re
import threading
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from importlib import resources
from typing import TYPE_CHECKING

from coa_serve.tier1.metric_types import Op

if TYPE_CHECKING:
    from spacy.language import Language

DEFAULT_LANGUAGE = "en"
TOKENIZATION_MODES = ("whitespace", "model")
MARKER_POSITIONS = ("before", "after")

# A ContextVar, not a global: concurrent questions (threads copy the context) each see their own language.
_active: ContextVar[str] = ContextVar("tier1_language", default=DEFAULT_LANGUAGE)


@dataclass(frozen=True)
class RangeSyntax:
    """How a numeric range is spelled: bound phrases and the between / span / exact markers."""

    bounds: dict[tuple[str, ...], Op]  # ("at", "least") -> GTE, ("over",) -> GT
    between: frozenset[str]  # "between" N <between_and> M
    between_and: frozenset[str]
    span: frozenset[str]  # N "to" M
    exact: frozenset[str]  # N "exactly" / "exactly" N


@dataclass(frozen=True)
class Lexicon:
    """Every closed-class word list the matcher uses, for one language."""

    language: str
    spacy_model: str
    tokenization: str
    marker_position: str  # "before" or "after" what a scoping marker scopes
    negators: frozenset[str]  # negating words the model may not mark ("never", "aldri", ない)
    exclusion: frozenset[str]
    ranking: frozenset[str]
    unsupported_range: frozenset[str]
    attribute_prepositions: frozenset[str]
    count_phrases: tuple[tuple[str, ...], ...]
    denial_emphasis: tuple[tuple[str, ...], ...]  # strengthens a denial, grades nothing ("at all")
    light_verbs: frozenset[str]
    attribute_verbs: frozenset[str]  # verbs that state a member attribute ("live", "sign up")
    presentation_words: frozenset[str]
    group_by_verbs: frozenset[str]  # verbs that introduce a later group-by ("break down ... by", "grouped by")
    group_by: frozenset[str]
    list_joiners: frozenset[str]
    unread_wording: tuple[tuple[str, ...], ...]  # changes a fact in a way no condition expresses ("hardly")
    negating_words: tuple[tuple[str, ...], ...]  # "none", "nobody": a stored value that is one of them declines
    existential_quantifiers: frozenset[str]
    disjunction: frozenset[str]
    member_nouns: frozenset[str]
    comparisons: dict[str, Op]
    range: RangeSyntax

    @property
    def count_words(self) -> frozenset[str]:
        """Every word of a count phrase — scaffolding wherever it appears."""
        return frozenset(w for phrase in self.count_phrases for w in phrase)


def _lines(lang: str, name: str) -> list[str]:
    text = resources.files(__package__).joinpath(lang, name).read_text(encoding="utf-8")
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def _words(lang: str, name: str) -> frozenset[str]:
    return frozenset(ln.lower() for ln in _lines(lang, name))


def _phrases(split: Callable[[str], tuple[str, ...]], lang: str, name: str) -> tuple[tuple[str, ...], ...]:
    """A phrase list, longest first, then alphabetical, never in the process's hash-seed order.

    Where two entries overlap ("leaving", "leaving out"), the longer one is the match.
    """
    return tuple(sorted({split(p) for p in _words(lang, name)}, key=lambda p: (-len(p), p)))


def _rows(lang: str, name: str) -> list[list[str]]:
    return [[c.strip().lower() for c in ln.split("\t")] for ln in _lines(lang, name)]


@functools.cache
def _examples_prefix(lang: str) -> re.Pattern[str] | None:
    if not available(lang) or not resources.files(__package__).joinpath(lang, "member_examples.txt").is_file():
        return None
    (pattern,) = _lines(lang, "member_examples.txt")
    return re.compile(pattern, re.IGNORECASE)


@dataclass(frozen=True)
class MemberExamples:
    """A spoken member limit and the complete cohort phrase that follows it."""

    cohort: str
    quantity: str

    def limit(self, ceiling: int) -> int:
        """Cap a validated quantity at the caller and executor limit."""
        # A positive integer with more digits than the ceiling cannot lower it.
        return ceiling if len(self.quantity) > len(str(ceiling)) else min(ceiling, int(self.quantity))

    @property
    def valid(self) -> bool:
        """Whether the request names both a positive integer and a cohort."""
        return bool(self.cohort and re.fullmatch(r"[1-9][0-9]*", self.quantity))


def member_examples(query: str, lang: str) -> MemberExamples | None:
    """The explicit examples request, including malformed quantities that must decline."""
    prefix = _examples_prefix(lang)
    text = query.lstrip()
    match = prefix.match(text) if prefix else None
    return MemberExamples(text[match.end() :].strip(), match["quantity"]) if match else None


def available(lang: str) -> bool:
    """Whether a lexicon exists for ``lang`` (a folder with its model)."""
    return bool(lang) and resources.files(__package__).joinpath(lang, "model.txt").is_file()


def language_for_tag(tag: str | None) -> str:
    """The lexicon language for a BCP-47 tag: its primary subtag ("en-US" -> "en"); untagged reads English."""
    return tag.split("-", 1)[0].lower() if tag else DEFAULT_LANGUAGE


@contextlib.contextmanager
def using(lang: str) -> Iterator[None]:
    """Make ``lang`` the active language for the enclosed matching."""
    token = _active.set(lang)
    try:
        yield
    finally:
        _active.reset(token)


def active() -> Lexicon:
    """The lexicon of the active language."""
    return load(_active.get())


_MODEL_LOCK = threading.Lock()


@functools.cache
def _load_model(name: str, entities: bool = False) -> Language:
    import spacy

    # The lemmatizer lets an inflected word match its listed base form ("doing" -> "do"). Entities are loaded
    # only for the model-path wording check, which reads DATE and TIME; the matcher never reads them.
    if not entities:
        return spacy.load(name, disable=["ner"])
    pipeline = spacy.load(name)
    if "ner" not in pipeline.pipe_names:
        raise ValueError(f"spaCy model {name!r} has no entity recogniser to read dates and times with")
    return pipeline


def nlp(lang: str | None = None) -> Language:
    """The spaCy pipeline for ``lang`` (default: active), loaded once; the lock serialises cold loads across threads."""
    with _MODEL_LOCK:
        return _load_model(_lines(lang or _active.get(), "model.txt")[0])


def nlp_with_entities(lang: str | None = None) -> Language:
    """The same pipeline with its entity recogniser on (a second cached load), for reading dates and times."""
    with _MODEL_LOCK:
        return _load_model(_lines(lang or _active.get(), "model.txt")[0], entities=True)


def _splitter(lang: str, mode: str) -> Callable[[str], tuple[str, ...]]:
    if mode not in TOKENIZATION_MODES:
        raise ValueError(f"lexicon {lang!r}: tokenization must be one of {TOKENIZATION_MODES}, not {mode!r}")
    if mode == "whitespace":
        return lambda text: tuple(text.lower().split())
    return lambda text: tuple(t.lower_ for t in nlp(lang).make_doc(text) if not (t.is_space or t.is_punct))


def tokens(text: str, lang: str | None = None) -> tuple[str, ...]:
    """Split ``text`` into lower-case words: the ONE path for sentences and phrases, so both always split alike."""
    lex = load(lang or _active.get())
    return _splitter(lex.language, lex.tokenization)(text)


@functools.cache
def load(lang: str = DEFAULT_LANGUAGE) -> Lexicon:
    """Load (once) the lexicon for ``lang`` from ``lexicon/<lang>/``."""
    mode = _lines(lang, "tokenization.txt")[0].lower()
    split = _splitter(lang, mode)
    marker_position = _lines(lang, "marker_position.txt")[0].lower()
    if marker_position not in MARKER_POSITIONS:
        raise ValueError(f"lexicon {lang!r}: marker_position must be one of {MARKER_POSITIONS}")
    rng = _rows(lang, "range.tsv")
    kinds = {kind: frozenset(r[1] for r in rng if r[0] == kind) for kind in ("between", "between_and", "span", "exact")}
    return Lexicon(
        language=lang,
        spacy_model=_lines(lang, "model.txt")[0],
        tokenization=mode,
        marker_position=marker_position,
        negators=_words(lang, "negators.txt"),
        exclusion=_words(lang, "exclusion.txt"),
        ranking=_words(lang, "ranking.txt"),
        unsupported_range=_words(lang, "unsupported_range.txt"),
        attribute_prepositions=_words(lang, "attribute_prepositions.txt"),
        count_phrases=_phrases(split, lang, "count_phrases.txt"),
        denial_emphasis=_phrases(split, lang, "denial_emphasis.txt"),
        light_verbs=_words(lang, "light_verbs.txt"),
        attribute_verbs=_words(lang, "attribute_verbs.txt"),
        presentation_words=_words(lang, "presentation_words.txt"),
        group_by_verbs=_words(lang, "group_by_verbs.txt"),
        group_by=_words(lang, "group_by.txt"),
        list_joiners=_words(lang, "list_joiners.txt"),
        unread_wording=_phrases(split, lang, "unread_wording.txt"),
        negating_words=_phrases(split, lang, "negating_words.txt"),
        existential_quantifiers=_words(lang, "existential_quantifiers.txt"),
        disjunction=_words(lang, "disjunction.txt"),
        member_nouns=_words(lang, "member_nouns.txt"),
        comparisons={word: Op(op) for word, op in _rows(lang, "comparisons.tsv")},
        range=RangeSyntax(
            bounds={split(r[1]): Op(r[2]) for r in rng if r[0] == "bound"},
            between=kinds["between"],
            between_and=kinds["between_and"],
            span=kinds["span"],
            exact=kinds["exact"],
        ),
    )


# Labels belong to the annotation SCHEME, not a language; intersected with the model's parser labels.
_SCHEME_LABELS = {
    "negation": frozenset({"neg", "ng"}),  # ClearNLP (en), TIGER (de); UD uses Polarity=Neg instead
    "relative_clause": frozenset({"relcl", "acl:relcl", "rc"}),  # ClearNLP, UD, TIGER
}


@functools.cache
def _dep_labels(lang: str, relation: str) -> frozenset[str]:
    model = nlp(lang)
    labels = frozenset(model.get_pipe("parser").labels) if "parser" in model.pipe_names else frozenset()
    return _SCHEME_LABELS[relation] & labels


def dep_labels(relation: str) -> frozenset[str]:
    """The active model's dependency labels for ``relation`` ("negation" / "relative_clause")."""
    return _dep_labels(_active.get(), relation)


_LEMMA_POS = ("NOUN", "VERB", "ADJ")


@functools.lru_cache(maxsize=8192)
def _lemmas(word: str, lang: str) -> frozenset[str]:
    model = nlp(lang)
    forms = {word}
    if "lemmatizer" not in model.pipe_names:  # e.g. ja: the tokenizer supplies lemmas in context only
        return frozenset(forms)
    lemmatizer = model.get_pipe("lemmatizer")
    for pos in _LEMMA_POS:
        doc = model.make_doc(word)
        for t in doc:
            t.pos_ = pos
        forms.add(" ".join(t.lemma_.lower() for t in lemmatizer(doc)))
    return frozenset(forms)


def lemmas(word: str) -> frozenset[str]:
    """``word`` and its out-of-context noun/verb/adjective lemmas, so "ages" and "aged" compare by base form."""
    return _lemmas(word.lower(), _active.get())


@functools.lru_cache(maxsize=8192)
def _base_form(word: str, lang: str) -> str:
    model = nlp(lang)
    if "lemmatizer" not in model.pipe_names:
        return word
    doc = model.make_doc(word)
    for t in doc:
        t.pos_ = "NOUN"
    return " ".join(t.lemma_.lower() for t in model.get_pipe("lemmatizer")(doc)) or word


def base_form(word: str) -> str:
    """The noun base form of ``word`` ("mysteries" -> "mystery"), from the active model's lemmatizer."""
    return _base_form(word.lower(), _active.get())


def same_word(a: str, b: str) -> bool:
    """Whether ``a`` and ``b`` are the same word up to inflection (members == member, aged == age)."""
    return a == b or bool(lemmas(a) & lemmas(b))
