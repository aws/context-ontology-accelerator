# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-language data for the Tier-1 matcher — only what no language model can supply.

The matcher takes from spaCy everything a model provides for any language: POS, lemmas
(inflection), morphology (negation ``Polarity=Neg``, superlatives/comparatives ``Degree``),
syntactic heads, and the parser's dependency labels (looked up by annotation scheme in
``dep_labels``). What remains here is the role vocabulary a model cannot express — that "by"
groups, "before" bounds a range, "without" excludes, "or" is a disjunction, "how many" asks
for a count — one folder per language (``lexicon/en/``), one small file per role, plus three
settings (``model.txt``, ``tokenization.txt``, ``marker_position.txt``). Supporting another
language means adding its folder (and a spaCy model for it), not editing matcher code.

File formats: ``*.txt`` holds one word or phrase per line; ``*.tsv`` holds tab-separated
columns. Blank lines and ``#`` comments are ignored. List base forms only: inflections match
through the model's lemma.
"""

from __future__ import annotations

import contextlib
import functools
import re
import threading
from collections.abc import Callable, Iterator, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from importlib import resources
from typing import TYPE_CHECKING

import structlog

from coa_serve.tier1.metric_types import Op

if TYPE_CHECKING:
    from spacy.language import Language

logger = structlog.get_logger(__name__)

DEFAULT_LANGUAGE = "en"
TOKENIZATION_MODES = ("whitespace", "model")
MARKER_POSITIONS = ("before", "after")

# The language the matcher reads in for the current call. A ContextVar, not a global: serve
# matches questions from namespaces of different languages concurrently (worker threads copy
# the context), and each must see its own lexicon and model.
_active: ContextVar[str] = ContextVar("tier1_language", default=DEFAULT_LANGUAGE)


@dataclass(frozen=True)
class RangeSyntax:
    """How a numeric range is spelled: bound phrases and the between / span / exact markers."""

    bounds: dict[tuple[str, ...], Op]  # ("at", "least") -> GTE, ("over",) -> GT
    between: frozenset[str]  # "between" N <between_and> M
    between_and: frozenset[str]
    span: frozenset[str]  # N "to" M
    exact: frozenset[str]  # N "exactly" / "exactly" N
    postfix: dict[tuple[str, ...], Op]  # N [noun] ("or", "more") -> GTE
    prefix: dict[tuple[str, ...], Op]  # ("up", "to") N -> LTE, read only by the model-path check


@dataclass(frozen=True)
class Lexicon:
    """Every closed-class word list the matcher uses, for one language."""

    language: str
    spacy_model: str  # the spaCy pipeline that tags this language
    tokenization: str  # "whitespace" or "model" — see tokens()
    marker_position: str  # "before" or "after" what a scoping marker scopes
    negators: frozenset[str]  # negating words the model may not mark ("never", "aldri", ない)
    exclusion: frozenset[str]
    ranking: frozenset[str]
    unsupported_range: frozenset[str]
    attribute_prepositions: frozenset[str]
    member_examples: re.Pattern[str] | None
    count_phrases: tuple[tuple[str, ...], ...]
    denial_emphasis: tuple[tuple[str, ...], ...]  # strengthens a denial, grades nothing ("at all")
    unread_wording: tuple[tuple[str, ...], ...]  # changes a fact in a way no condition expresses ("hardly")
    clause_breaks: frozenset[str]  # "BUT", "HOWEVER", ";": a negation before one scopes nothing after it
    aspect_verbs: frozenset[str]  # "KEEP streaming", "STOPPED doing": they scope a fact when a verb follows
    verb_scoping_adverbs: frozenset[str]  # "once SUBSCRIBED": they scope the fact when a verb follows directly
    grading_adverbs: frozenset[str]  # "regularly", "still", "heavily": grade a fact, never dropped as filler
    linking_prepositions: frozenset[str]  # "a lot OF", "a lot ABOUT": link a degree phrase to its object
    count_equivalents: dict[str, str]  # "once" -> "one": a count as an adverb and as a number
    request_subjects: frozenset[str]  # "could YOU tell me", "I want to know"
    request_verbs: frozenset[str]  # "could you TELL me", "I want to KNOW"
    request_fillers: tuple[tuple[str, ...], ...]  # "would you BE ABLE TO tell me"
    time_words: tuple[tuple[str, ...], ...]  # "every Sunday", "last quarter": the model-path check fails closed on them
    named_times: tuple[tuple[str, ...], ...]  # "in March", "at Christmas": model-path only, excused only where written
    yearly_dimensions: frozenset[str]  # "income", "annual": dimension-name words whose amounts are yearly
    amount_periods: frozenset[str]  # "mo", "biweekly": periods after an amount no stored value is compared in
    negating_words: tuple[tuple[str, ...], ...]  # "none of", "missing", "nor": negations the parser doesn't mark
    non_negating_phrases: tuple[tuple[str, ...], ...]  # "if nothing else", "none the less": they negate nothing
    scale_words: frozenset[str]  # "thousand", "million", "grand": they scale the number before them
    approximators: tuple[tuple[str, ...], ...]  # "about", "strictly": they make the number after them inexact
    light_verbs: frozenset[str]
    attribute_verbs: frozenset[str]  # verbs that state a member attribute ("live", "sign up")
    presentation_words: frozenset[str]
    group_by_verbs: frozenset[str]  # verbs that introduce a later group-by ("break down ... by", "grouped by")
    group_by: frozenset[str]
    list_joiners: frozenset[str]
    existential_quantifiers: frozenset[str]
    verified_function_words: frozenset[str]  # "the", "with", "who": change no condition, value or number
    value_joiners: frozenset[str]  # "and", "as well as", "but not": may stand between two values of one fact
    list_quantifiers: frozenset[str]  # "any", "one", "either": before a list of values, ask for some of them
    follow_up_cues: dict[str, tuple[str, ...]]  # "and" (connector), "what about" (opening), "too" (closing)
    vowels: frozenset[str]  # "a", "e": "boy" takes a plain "s" in the plural, "mystery" takes "ies" (see ``_genuine``)
    number_units: frozenset[str]  # "years", "old": a number's unit that changes neither its value nor its scale
    disjunction: frozenset[str]
    member_nouns: frozenset[str]
    noun_joiners: frozenset[str]  # "customers/orders": symbols that join two listed nouns
    container_nouns: frozenset[str]  # "a LIST of orders": the noun after "of" is the listed one
    comparisons: dict[str, Op]
    range: RangeSyntax
    grammar_words: dict[str, dict[str, tuple[str, ...]]]  # the query grammar's terminals: table -> key -> words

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


GRAMMAR_TABLES = frozenset(
    {
        *("aggregate", "at_place", "comparative", "count", "cue", "date_article", "date_ordinal", "date_period"),
        *("date_prefix", "date_year_lead", "dimension_prep", "framing", "ignorable", "keep", "postfix"),
        *("quantifier", "relative", "tail_word", "word_class"),
    }
)


def group_grammar_words(
    rows: list[list[str]], lang: str, lines: Sequence[int] | None = None
) -> dict[str, dict[str, tuple[str, ...]]]:
    """Rows of table, key, word as table -> key -> words (a set's rows share the key "-"), each in file order.

    An error names the file line when ``lines`` gives each row's, else the row's position.
    """
    tables: dict[str, dict[str, list[str]]] = {}
    seen: set[tuple[str, str, str]] = set()
    for index, row in enumerate(rows):
        place = f"line {lines[index]}" if lines is not None else f"row {index + 1}"
        where = f"lexicon {lang!r} grammar_words.tsv {place}"
        if len(row) != 3:
            raise ValueError(f"{where}: expected 3 columns (table, key, word), got {len(row)}")
        if not all(row):
            raise ValueError(f"{where}: empty cell in {row}")
        table, key, word = row
        if table not in GRAMMAR_TABLES:
            raise ValueError(f"{where}: unknown table {table!r}")
        if (table, key, word) in seen:
            raise ValueError(f"{where}: duplicate row {row}")
        seen.add((table, key, word))
        tables.setdefault(table, {}).setdefault(key, []).append(word)
    return {table: {key: tuple(words) for key, words in keys.items()} for table, keys in tables.items()}


def parse_grammar_words(text: str, lang: str) -> dict[str, dict[str, tuple[str, ...]]]:
    """grammar_words.tsv text as tables, past comment and blank lines.

    Every cell is lower-cased, so a reader upper-cases terminal names itself. Only the line ending is stripped
    before the split, so an empty first or last cell is reported, not dropped.
    """
    numbered = [
        (n, ln.rstrip("\r\n"))
        for n, ln in enumerate(text.removeprefix("\ufeff").splitlines(), 1)
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    rows = [[c.strip().lower() for c in ln.split("\t")] for _, ln in numbered]
    return group_grammar_words(rows, lang, [n for n, _ in numbered])


def _grammar_words(lang: str) -> dict[str, dict[str, tuple[str, ...]]]:
    text = resources.files(__package__).joinpath(lang, "grammar_words.tsv").read_text(encoding="utf-8-sig")
    return parse_grammar_words(text, lang)


def available(lang: str) -> bool:
    """Whether ``lang`` names a lexicon that loads: a folder with every file ``load`` reads, each valid."""
    if not lang:
        return False
    try:
        load(lang)
    except OSError:
        return False
    except ValueError as exc:
        logger.warning("lexicon_invalid", language=lang, error=str(exc))
        return False
    return True


def _member_examples_prefix(lang: str) -> re.Pattern[str] | None:
    """Optional anchored member-page syntax for this namespace language."""
    path = resources.files(__package__).joinpath(lang, "member_examples.txt")
    if not path.is_file():
        return None
    (pattern,) = _lines(lang, "member_examples.txt")
    return re.compile(pattern, re.IGNORECASE)


def language_for_tag(tag: str | None) -> str:
    """The lexicon language for a namespace's BCP-47 tag: its primary subtag ("en-US" -> "en").

    An untagged namespace (created before namespaces carried a language) reads English.
    """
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
    """The spaCy pipeline for ``lang`` (default: the active language), loaded once.

    ``functools.cache`` does not serialise concurrent cold calls, and matching runs in worker
    threads — without the lock, parallel first requests would each load the model.
    """
    with _MODEL_LOCK:
        return _load_model(_model_name(lang or _active.get()))


@functools.cache
def _model_name(lang: str) -> str:
    """The language's spaCy model name, read from its ``model.txt`` once: ``nlp`` is called per word."""
    return _lines(lang, "model.txt")[0]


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
    """Split ``text`` into lower-case words the way the matcher reads a sentence.

    The ONE tokenization path: sentences, lexicon phrases ("how many", "at least") and metric
    trigger phrases all go through it, so a phrase always splits exactly like the question it
    must be found in — in any script.
    """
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
    cues = _rows(lang, "follow_up_cues.tsv")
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
        member_examples=_member_examples_prefix(lang),
        count_phrases=_phrases(split, lang, "count_phrases.txt"),
        denial_emphasis=_phrases(split, lang, "denial_emphasis.txt"),
        unread_wording=_phrases(split, lang, "unread_wording.txt"),
        clause_breaks=_words(lang, "clause_breaks.txt"),
        aspect_verbs=_words(lang, "aspect_verbs.txt"),
        verb_scoping_adverbs=_words(lang, "verb_scoping_adverbs.txt"),
        grading_adverbs=_words(lang, "grading_adverbs.txt"),
        linking_prepositions=_words(lang, "linking_prepositions.txt"),
        count_equivalents={adverb: number for adverb, number in _rows(lang, "count_equivalents.tsv")},
        request_subjects=_words(lang, "request_subjects.txt"),
        request_verbs=_words(lang, "request_verbs.txt"),
        request_fillers=_phrases(split, lang, "request_fillers.txt"),
        time_words=_phrases(split, lang, "time_words.txt"),
        named_times=_phrases(split, lang, "named_times.txt"),
        yearly_dimensions=_words(lang, "yearly_dimensions.txt"),
        amount_periods=_words(lang, "amount_periods.txt"),
        negating_words=_phrases(split, lang, "negating_words.txt"),
        non_negating_phrases=_phrases(split, lang, "non_negating_phrases.txt"),
        scale_words=_words(lang, "scale_words.txt"),
        approximators=_phrases(split, lang, "approximators.txt"),
        light_verbs=_words(lang, "light_verbs.txt"),
        attribute_verbs=_words(lang, "attribute_verbs.txt"),
        presentation_words=_words(lang, "presentation_words.txt"),
        group_by_verbs=_words(lang, "group_by_verbs.txt"),
        group_by=_words(lang, "group_by.txt"),
        list_joiners=_words(lang, "list_joiners.txt"),
        existential_quantifiers=_words(lang, "existential_quantifiers.txt"),
        verified_function_words=_words(lang, "verified_function_words.txt"),
        value_joiners=_words(lang, "value_joiners.txt"),
        list_quantifiers=_words(lang, "list_quantifiers.txt"),
        follow_up_cues={role: tuple(r[1] for r in cues if r[0] == role) for role in dict.fromkeys(r[0] for r in cues)},
        vowels=_words(lang, "vowels.txt"),
        number_units=_words(lang, "number_units.txt"),
        disjunction=_words(lang, "disjunction.txt"),
        member_nouns=_words(lang, "member_nouns.txt"),
        container_nouns=_words(lang, "container_nouns.txt"),
        noun_joiners=_words(lang, "noun_joiners.txt"),
        comparisons={word: Op(op) for word, op in _rows(lang, "comparisons.tsv")},
        range=RangeSyntax(
            bounds={split(r[1]): Op(r[2]) for r in rng if r[0] == "bound"},
            between=kinds["between"],
            between_and=kinds["between_and"],
            span=kinds["span"],
            exact=kinds["exact"],
            postfix={split(r[1]): Op(r[2]) for r in rng if r[0] == "postfix"},
            prefix={split(r[1]): Op(r[2]) for r in rng if r[0] == "prefix"},
        ),
        grammar_words=_grammar_words(lang),
    )


# Dependency labels for the two grammatical relations the matcher reads. Labels are a property
# of the model's annotation SCHEME, not of a language — so the scheme constants live here and the
# labels a model actually uses are found by intersecting with its parser's label set.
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


# Universal Dependencies tags of the words that are the question's grammar: a pronoun, determiner, auxiliary,
# preposition, conjunction, particle or numeral. Such a word alone is never the name of a stored value.
CLOSED_CLASS_POS: frozenset[str] = frozenset({"PRON", "DET", "AUX", "ADP", "SCONJ", "CCONJ", "PART", "NUM"})


def closed_class_words(text: str) -> frozenset[str]:
    """The lower-cased words of ``text`` the active model tags as grammar (``CLOSED_CLASS_POS``), digits excepted.

    A numeric value ("3") is a value, not the numeral's word, so a token of digits is never one.
    """
    return frozenset(
        t.lower_
        for t in nlp(_active.get())(text)
        if t.pos_ in CLOSED_CLASS_POS and not t.is_punct and not any(c.isdigit() for c in t.text)
    )


def is_function_word(word: str) -> bool:
    """Whether ``word`` is a closed-class word of the active language (pronoun, determiner, preposition, ...).

    Read from the language model's own stop-word set and the language's verified function words, never a list of
    ours: "it", "us", "as" and "the" are such words, so no name can stand for one of them in a question.
    """
    lowered = word.lower()
    return lowered in nlp(_active.get()).Defaults.stop_words or lowered in active().verified_function_words


def names_function_words(phrase: str) -> bool:
    """Whether every word of ``phrase`` is a closed-class word ("it", "as it"): it names only the question's grammar."""
    words = [w for w in tokens(phrase) if any(c.isalnum() for c in w)]
    return bool(words) and all(is_function_word(w) for w in words)


_LEMMA_POS = ("NOUN", "VERB", "ADJ")


@dataclass(frozen=True)
class _RuleData:
    """What a rule lemmatizer lists as words and how it strips a suffix; ``complete`` is False when it lacks a table."""

    complete: bool
    listed: dict[str, frozenset[str]]  # base forms per part of speech ("noun", "verb", "adj", "adv")
    plural_rules: tuple[tuple[str, str], ...]  # the noun rules: (suffix, replacement)
    vowels: frozenset[str]


@functools.lru_cache(maxsize=16)
def _rule_data(lang: str) -> _RuleData | None:
    """The active model's rule-lemmatizer data, or None when its lemmas can never be invented.

    A rule lemmatizer strips a suffix by rule and, when no listed form results, keeps the stripped string anyway
    ("press" -> "pres", "glass" -> "glas", "kidss" -> "kids"). A lookup lemmatizer, or none, returns only what its
    table holds or the word itself, so there is nothing to check. A rule lemmatizer without its word listing or its
    rules cannot be checked, and its lemmas are not trusted at all (a warning says so once).
    """
    model = nlp(lang)
    if "lemmatizer" not in model.pipe_names:
        return None
    lemmatizer = model.get_pipe("lemmatizer")
    if lemmatizer.mode != "rule":
        return None
    lookups = lemmatizer.lookups
    if not (lookups.has_table("lemma_index") and lookups.has_table("lemma_rules")):
        logger.warning("tier1_lemma_table_missing", language=lang, model=model.meta.get("name"))
        return _RuleData(False, {}, (), frozenset())
    index = lookups.get_table("lemma_index")
    rules = lookups.get_table("lemma_rules").get("noun", ())
    return _RuleData(
        True,
        {pos: frozenset(w.lower() for w in index.get(pos, ())) for pos in ("noun", "verb", "adj", "adv")},
        tuple((suffix, replacement) for suffix, replacement in rules),
        load(lang).vowels,
    )


def _plural_s_is_regular(word: str, lemma: str, data: _RuleData) -> bool:
    """Whether ``word`` = ``lemma`` + "s" is how the language forms that plural, by the model's own noun rules.

    A lemma that takes "es" (its rules strip "es" after it: "glass", "watch", "box") or "ies" after a consonant and
    "y" ("mystery") has no plural in plain "s": "glasss", "watchs" and "mysterys" are misspellings, and so is "kidss"
    (the stripped "kids" is itself a plural).
    """
    for suffix, replacement in data.plural_rules:
        if not replacement or not lemma.endswith(replacement):
            continue
        if suffix == replacement + "es":  # "glass" + "es": the "es" is inserted, never a bare "s"
            return False
        if suffix.endswith("es") and replacement == "y":  # "mystery" -> "mysteries", but "boy" -> "boys"
            before = lemma[-2:-1]
            if before and before not in data.vowels:
                return False
    return True


def _genuine(lemma: str, word: str, lang: str, pos: str) -> str:
    """``lemma`` when it is a regular base form of ``word`` the model supports, else ``word`` unchanged.

    A lemma the model lists as a ``pos`` word is a base form ("mysteries" -> "mystery"). One it does not list is a
    stripped string, taken only for a word the model does not list either (an inflection of a word it has never
    seen, "signups" -> "signup"); a word the model lists is a base form itself, so it loses no letter: "press" is
    not "pres", "glass" not "glas", "lens" not "len". Either way the word must be the regular inflection of the
    base form: "kidss", "glasss" and "mysterys" are misspellings, not plurals. Without the model's word listing
    nothing is stripped.
    """
    if lemma == word:
        return word
    data = _rule_data(lang)
    if data is None:
        return lemma
    if not data.complete:
        return word
    if lemma not in data.listed[pos.lower()] and any(word in words for words in data.listed.values()):
        return word
    return lemma if word != lemma + "s" or _plural_s_is_regular(word, lemma, data) else word


def is_language_word(word: str) -> bool:
    """Whether ``word`` (or a base form of it) is a word the active model lists: never a name or a misspelling.

    A model that lists no words reads every word as known, so a caller that must not mistake a name or a
    misspelling for a word (a decline's reason) says nothing there rather than guessing.
    """
    data = _rule_data(_active.get())
    if data is None or not data.complete:
        return True
    forms = {word.lower(), *lemmas(word)}
    return any(form in words for form in forms for words in data.listed.values())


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
        lemma = " ".join(t.lemma_.lower() for t in lemmatizer(doc))
        forms.add(_genuine(lemma, word, lang, pos))
    return frozenset(forms)


def lemmas(word: str) -> frozenset[str]:
    """``word`` and its lemmas as a noun, verb and adjective, from the active model's lemmatizer.

    Out of context, so a schema identifier ("categories", "ages") and a question word ("aged")
    are compared by base form without per-language suffix rules. A lemma the model does not list as a word
    of that part of speech is no lemma ("pres" is not the base form of "press").
    """
    return _lemmas(word.lower(), _active.get())


@functools.lru_cache(maxsize=8192)
def _base_form(word: str, lang: str) -> str:
    model = nlp(lang)
    if "lemmatizer" not in model.pipe_names:
        return word
    doc = model.make_doc(word)
    for t in doc:
        t.pos_ = "NOUN"
    lemma = " ".join(t.lemma_.lower() for t in model.get_pipe("lemmatizer")(doc)) or word
    return _genuine(lemma, word, lang, "NOUN")


def base_form(word: str) -> str:
    """The noun base form of ``word`` ("mysteries" -> "mystery"), from the active model's lemmatizer.

    Only a form the model lists as a noun counts: "press" stays "press", not "pres", so a word never meets a value
    by losing a letter it does not lose as an inflection.
    """
    return _base_form(word.lower(), _active.get())


def same_word(a: str, b: str) -> bool:
    """Whether ``a`` and ``b`` are the same word up to inflection (members == member, aged == age)."""
    return a == b or bool(lemmas(a) & lemmas(b))


def member_words(question: str) -> list[str]:
    """Tokenize member references, normalizing case and possessives."""
    return [w.casefold().removesuffix("'s").rstrip("'") for w in re.findall(r"\w+(?:[-']\w+)*'?", question)]


def names_phrase(words: list[str], phrases: tuple[str, ...]) -> bool:
    """Return whether the question names one of the supplied member phrases."""
    for phrase in phrases:
        parts = phrase.casefold().split()
        if parts and any(_phrase_at(words, i, parts) for i in range(len(words) - len(parts) + 1)):
            return True
    return False


def _phrase_at(words: list[str], i: int, parts: list[str]) -> bool:
    """``parts`` at ``words[i]``: every word equal, the last one up to inflection ("gold members")."""
    *head, last = parts
    return words[i : i + len(head)] == head and same_word(words[i + len(head)], last)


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
