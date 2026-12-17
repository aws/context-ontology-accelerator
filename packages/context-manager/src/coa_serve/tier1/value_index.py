# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Value resolution for the fragment path: which class a word in the question belongs to.

The matcher binds a bare value by its class ("jazz" → genre, "us" → country), so it needs
an exact label → class lookup. For SQL-backed sources the values live in table columns, not
the graph, so :class:`SqlValueIndex` builds that lookup from the data itself: one
``SELECT DISTINCT`` per value-bearing column (member dimensions + the columns entity
parameters filter on), cached per namespace with a TTL. Lookup stays exact — a paraphrase
or unseen value misses and the matcher declines, never guesses.

A graph-backed A-Box lookup (ADR Part B) can plug in later as another
:class:`ValueResolverProvider`.

Visibility: the index is built WITH the caller's own authorization profile (same firewall
and grants as the answer query) and cached per namespace + profile, so a principal only
ever binds values it could read — no cross-principal "does this value exist" oracle.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Protocol

import structlog

from coa_serve.tier1 import lexicon
from coa_serve.tier1.lexicon import DEFAULT_LANGUAGE
from coa_serve.tier1.metric_types import MemberSpace, MetricDefinition
from coa_serve.tier1.values import (
    MappingValueResolver,
    ValueResolver,
    fold_base_forms,
    identifier_words,
    normalize_label,
)
from coa_serve.timeouts import env_fraction

if TYPE_CHECKING:
    from spacy.tokens import Doc

logger = structlog.get_logger(__name__)

# (sql, namespace, data_source_id, caller profile) -> rows, or None when the read failed or was
# denied. Supplied by serve: firewall + executor, authorized as the caller.
RunSql = Callable[[str, str, str, dict], Awaitable[list[dict] | None]]

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A source table may be schema- or catalog-qualified ("data_dumps.genres", "metadata.data_dumps.genres"), as a
# Databricks or federated source names its tables; each part is still a plain identifier.
_TABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){0,2}")


class ValueResolverProvider(Protocol):
    """Supplies the value resolver for a namespace's fragment metrics (or None)."""

    async def preview_resolver_for(
        self, namespace: str, definitions: list[MetricDefinition], profile: dict, language: str = DEFAULT_LANGUAGE
    ) -> ValueResolver:
        """Use only authored values or an existing authorized index, without source discovery."""
        ...

    async def resolver_for(
        self, namespace: str, definitions: list[MetricDefinition], profile: dict, language: str = DEFAULT_LANGUAGE
    ) -> ValueResolver | None:
        """Return the resolver to use for this namespace, or None to skip the fragment path.

        ``language`` is the namespace's: stored names are parsed and folded with its model,
        the same one the matcher folds the question with, or the two sides would disagree.
        """
        ...


@dataclass
class StaticValueProvider:
    """A fixed resolver for every namespace — tests and offline evaluation."""

    resolver: ValueResolver

    async def preview_resolver_for(
        self, namespace: str, definitions: list[MetricDefinition], profile: dict, language: str = DEFAULT_LANGUAGE
    ) -> ValueResolver:
        """Return the fixed resolver without discovering source values."""
        return self.resolver

    async def resolver_for(
        self, namespace: str, definitions: list[MetricDefinition], profile: dict, language: str = DEFAULT_LANGUAGE
    ) -> ValueResolver | None:
        """Return the fixed resolver."""
        return self.resolver


@dataclass(frozen=True)
class ValueColumn:
    """A column whose distinct values are labels of one class."""

    cls: str
    table: str
    column: str


def value_columns(definitions: list[MetricDefinition]) -> list[ValueColumn]:
    """The columns to index: categorical member dimensions + entity-parameter filter columns.

    Numeric dimensions (age) are skipped — they bind through ranges, and indexing every
    number would make a stray "25" bind as an equality. A column is only indexed when its
    table is known (the member table, a dimension join, or the metric's own join).
    """
    frags = [d for d in definitions if d.fragment is not None and d.member_space is not None]
    if not frags:
        return []
    space = frags[0].member_space
    candidates = _dimension_columns(space) + [c for d in frags for c in _entity_filter_columns(d, space)]
    return list(dict.fromkeys(c for c in candidates if _TABLE.fullmatch(c.table) and _IDENT.fullmatch(c.column)))


def _dimension_columns(space: MemberSpace) -> list[ValueColumn]:
    """Categorical dimensions whose column is on the member table or on their dimension join."""
    out: list[ValueColumn] = []
    for name, col in space.dimensions.items():
        if name in space.numeric or "." not in col:
            continue
        alias, column = col.split(".", 1)
        if alias == space.alias:
            out.append(ValueColumn(name, space.source_table, column))
        elif name in space.dimension_joins:
            out.append(ValueColumn(name, space.dimension_joins[name].table, column))
    return out


def _entity_filter_columns(definition: MetricDefinition, space: MemberSpace) -> list[ValueColumn]:
    """Columns the metric's value parameters (ENTITY, ENUM) filter on, where the column's table is known."""
    fragment = definition.fragment
    tables = {j.alias: j.table for j in fragment.joins}
    tables[space.alias] = space.source_table
    out: list[ValueColumn] = []
    for f in fragment.filters:
        param = fragment.parameters.get(f.param or "")
        if param is None or not param.value_class or "." not in f.column:
            continue
        alias, column = f.column.split(".", 1)
        if alias in tables:
            out.append(ValueColumn(param.value_class, tables[alias], column))
    return out


# Distinct values read per column. Also the row cap main.py hands the executor, so a
# column at the cap is reported truncated rather than silently cut by a lower engine cap.
MAX_VALUES = 5000

_INT_TYPES = frozenset({"tinyint", "smallint", "integer", "int", "bigint"})
_FLOAT_TYPES = frozenset({"real", "float", "double"})


def _typed(value: object, engine_type: str) -> object:
    """``value`` as the engine column type says it is; unchanged if unknown or unparseable."""
    if not isinstance(value, str):
        return value
    base = engine_type.split("(", 1)[0].strip()
    try:
        if base in _INT_TYPES:
            return int(value)
        if base in _FLOAT_TYPES:
            return float(value)
        if base == "decimal":
            return Decimal(value)
    except (ValueError, ArithmeticError):
        return value
    if base == "boolean" and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    return value


def typed_rows(rows: list[dict], column_types: dict[str, str]) -> list[dict]:
    """Restore native value types from the engine's column types.

    Athena returns every value as a string. Bound back as ``'1'`` against a ``bigint``
    column, the engine rejects the filter (TYPE_MISMATCH), so values are typed by the
    column type the engine reported — never guessed from what the string looks like.
    """
    if not column_types:
        return rows
    return [{k: _typed(v, column_types.get(k, "")) for k, v in row.items()} for row in rows]


_PARENTHETICAL = re.compile(r"^(?P<outer>.*?)\s*\((?P<inner>[^()]+)\)\s*$")
_SYMBOL_WORDS = (("&", " and "), ("+", " plus "))
# An absolute IRI as a stored value (a graph identity kept in a SQL column), lower-cased.
_IRI = re.compile(r"[a-z][a-z0-9+.-]*://\S+")


@dataclass(frozen=True)
class _NameParse:
    """What the model's parse of one stored name contributes to its surfaces."""

    nouns: frozenset[str] = frozenset()  # its common nouns: the words with inflections


_PARSED_NAMES: collections.OrderedDict[tuple[str, str], _NameParse] = collections.OrderedDict()
_PARSED_NAMES_MAX = 50_000  # names across every catalog view: a rebuilt view reparses only names it has not seen
_PARSED_NAMES_LOCK = threading.Lock()


def _parse_names(names: list[str], language: str) -> dict[str, _NameParse]:
    """Parse every stored name in one batch (``nlp.pipe``; named-entity recognition is unused).

    A parse depends only on the name and the language, so it is kept (bounded, least recently used first out):
    each entity's view, and each rebuild of the catalog, parses the same thousands of names otherwise.
    """
    with _PARSED_NAMES_LOCK:
        known = {n: hit for n in names if (hit := _PARSED_NAMES.get((language, n))) is not None}
        for n in known:
            _PARSED_NAMES.move_to_end((language, n))
    missing = [n for n in dict.fromkeys(names) if n not in known]
    if missing:
        nlp = lexicon.nlp(language)
        # Only the part-of-speech tags are read: the entity recogniser, the dependency parser, the lemmatizer and the
        # sentence segmenter add nothing to them (the same nouns, in about half the time).
        unused = [p for p in ("ner", "parser", "lemmatizer", "senter") if p in nlp.pipe_names]
        parsed = {doc.text: _name_parse(doc) for doc in nlp.pipe(missing, disable=unused)}
        with _PARSED_NAMES_LOCK:
            for n, hit in parsed.items():
                _PARSED_NAMES[(language, n)] = hit
            while len(_PARSED_NAMES) > _PARSED_NAMES_MAX:
                _PARSED_NAMES.popitem(last=False)
        known |= parsed
    return known


def _name_parse(doc: Doc) -> _NameParse:
    """The common nouns of one parsed name (its POS tags, so no word list is involved)."""
    return _NameParse(nouns=frozenset(t.lower_ for t in doc if t.pos_ == "NOUN"))


def spoken_name(literal: str) -> str:
    """The name a question uses for a stored value: an IRI's last ``#`` or ``/`` segment, else the value.

    "https://example.test/affinity/id/app/youtube_tv" is asked about as "youtube tv": the
    question names the thing, never its address. Graph Tier 1 reads values the same way
    (``graph.labels.local_name``).
    """
    if not _IRI.fullmatch(literal):
        return literal
    tail = re.split(r"[#/]", literal.rstrip("/#"))[-1]
    return tail if tail and not tail.isdigit() else literal  # a digits-only tail is an identifier, not a name


NAME_SHARE_ENV = "TIER1_VALUE_NAME_SHARE"
DEFAULT_NAME_SHARE = 0.8
MIN_SHARED_NAME_LETTERS = 4  # a shorter name is read only whole: a share of three letters is no evidence


def name_share() -> float:
    """The share of a value's name (in letters) that a surface must cover to name it (``TIER1_VALUE_NAME_SHARE``)."""
    return env_fraction(NAME_SHARE_ENV, DEFAULT_NAME_SHARE)


def name_letters(text: str) -> int:
    """The letters and digits of ``text`` as a name is compared: case, punctuation and "&" / "and" folded."""
    folded = re.sub(r"\s*&\s*", " and ", normalize_label(text))
    return sum(c.isalnum() for c in folded)


def _covers_name(surface: str, whole: str, share: float) -> bool:
    """Whether ``surface`` covers at least ``share`` of the letters of the value's whole name ``whole``."""
    total = name_letters(whole)
    return total >= MIN_SHARED_NAME_LETTERS and name_letters(surface) >= share * total


def _is_stop_word(word: str) -> bool:
    """Whether the active language's model lists ``word`` as a stop word (its own vocabulary data).

    Read from the language's stop-word set, not ``vocab[word]``: indexing the vocab adds every
    unseen word to it for good, which grows the long-lived serve process on each index build.
    """
    return word in lexicon.nlp(lexicon.active().language).Defaults.stop_words


def value_surfaces(literal: str, cls: str, parse: _NameParse | None = None) -> list[str]:
    """The ways a stored value is written in a question: its whole name, in the forms a question spells it.

    A question may spell the full name differently from how it is stored. Each form below keeps every word of
    the name; no form is a short name, an abbreviation or a part of it, which belong in the graph as a label on
    the node (``skos:altLabel``), where the value read picks them up:

    - case and separators ("credit_card" -> "credit card");
    - symbols spelled out ("paramount+" -> "paramount plus", "home & garden" -> "home and garden");
    - a trailing parenthetical qualifier dropped ("metro plus (it)" -> "metro plus"); the parenthetical itself
      ("it", "edm") is never a surface;
    - a leading or trailing word that only restates the value's class ("northern international broadcasting
      network" in class tv_network -> "northern international broadcasting");
    - base forms of the name's common nouns, so inflections meet ("mysteries" -> "mystery");
      proper nouns and acronyms ("pbs") are kept as written;
    - an IRI by its local name (``spoken_name``), with every form above applied to that
      name; the IRI itself stays a surface and is what binds.

    A derived form covers at least ``name_share()`` of the whole name's letters, and a name under
    ``MIN_SHARED_NAME_LETTERS`` letters has none. No derived surface is a closed-class word of the language ("it",
    "us", "as"): such a word is read as itself.

    ``parse`` is the model's parse of the spoken name (``build_resolver`` parses every name in
    one batch); parsed here when not given. ``build_resolver`` drops any surface two stored values
    claim, so a derived form that is not unique never binds: the question declines instead.
    """
    name = spoken_name(literal)
    if parse is None:
        parse = _parse_names([name], lexicon.active().language)[name]
    out = [literal, normalize_label(literal), name, normalize_label(name)]
    for symbol, word in _SYMBOL_WORDS:
        if symbol in name:
            out.append(normalize_label(re.sub(r"\s+", " ", name.replace(symbol, word))))
    share = name_share()
    derived: list[str] = []
    m = _PARENTHETICAL.match(name)
    if m:
        derived.append(normalize_label(m.group("outer")))
    class_words = set(identifier_words(cls))
    for base in [*out, *derived]:
        words = lexicon.tokens(base)
        if len(words) > 2 and words[-1] in class_words:
            derived.append(" ".join(words[:-1]))
        if len(words) > 2 and words[0] in class_words:
            derived.append(" ".join(words[1:]))
    # A shortened form names the value only where it covers most of the whole name (``TIER1_VALUE_NAME_SHARE``).
    out += [d for d in derived if _covers_name(d, name, share)]
    out += [" ".join(lexicon.base_form(w) if w in parse.nouns else w for w in lexicon.tokens(s)) for s in out]
    # No derived surface is a closed-class word of the question ("it", "us", "as"): only the value's own name may be.
    own = {literal, normalize_label(literal), name, normalize_label(name)}
    return list(dict.fromkeys(s for s in out if s and (s in own or not lexicon.names_function_words(s))))


def _inner_runs(name: str) -> list[str]:
    """A name without its first or its last word, when two or more words remain ("amazon prime video" -> "prime video").

    How people shorten a long name: never to a single word, and never to less than all its words but one. A word
    of the language that is only grammar ("the", "of") at either end is no word of the name ("the big bang theory"
    is "big bang theory", also "big bang"). These are NOT general surfaces: "new york" is no run of "the real
    housewives of new york city", and "members in new york" must never bind it. ``build_resolver`` keeps them per
    class, unique in that class, and only a trigger that expects the class reads them ("watched big bang").
    Names longer than ``_RUN_MAX_WORDS`` words get none.
    """
    words = lexicon.tokens(name)
    if len(words) > _RUN_MAX_WORDS:
        return []

    def grammar(word: str) -> bool:
        return _is_stop_word(word) or not any(c.isalnum() for c in word)

    start, end = 0, len(words)
    while start < end and grammar(words[start]):
        start += 1
    while end > start and grammar(words[end - 1]):
        end -= 1
    core = words[start:end]
    candidates = [core] if len(core) < len(words) else []
    if len(core) >= 3:
        candidates += [core[1:], core[:-1]]
    return [" ".join(run) for run in candidates if len(run) >= 2 and not any(grammar(w) for w in (run[0], run[-1]))]


_RUN_MAX_WORDS = 6


def build_resolver(
    values_by_class: dict[str, set[object]],
    language: str | None = None,
) -> MappingValueResolver:
    """Case-insensitive label → class lookup that binds the value exactly as stored.

    The question is matched lower-case ("beverages"), but the SQL filter must use the
    stored value ("Beverages") or it silently returns no rows. So each stored value is
    registered canonical, with its lower-case and separator-folded forms as surfaces.
    A surface claimed by two different stored values (another class, or a case-only
    duplicate like "USA"/"usa") is ambiguous and dropped — decline rather than guess.

    ``language`` (default: the active one) is the language the names are parsed and folded
    in; it must be the language the questions are read in.

    CPU-bound (one batched parse of every name, then one pass): call it off the event loop.
    """
    if language is None:
        return _build_resolver(values_by_class)
    with lexicon.using(language):
        return _build_resolver(values_by_class)


def _build_resolver(values_by_class: dict[str, set[object]]) -> MappingValueResolver:
    """``build_resolver`` in the active language."""
    entries = [(value, cls, str(value).strip().lower()) for cls, values in values_by_class.items() for value in values]
    parses = _parse_names(list(dict.fromkeys(spoken_name(lit) for _, _, lit in entries)), lexicon.active().language)
    # A value's own name outranks a form derived from any other value: "science" stays the
    # topic Science even though the genre "science & technology" derives it too.
    own_names: dict[str, set[tuple[object, str]]] = collections.defaultdict(set)
    for value, cls, literal in entries:
        name = spoken_name(literal)
        for surface in {literal, normalize_label(literal), name, normalize_label(name)}:
            own_names[surface].add((value, cls))
    # The stored value keeps its type (an integer category binds as `= 3`, not `= '3'`, which
    # the engine would reject); only the matching surface is a lower-cased string.
    claims: dict[str, set[tuple[object, str]]] = collections.defaultdict(set)
    for value, cls, literal in entries:
        for surface in value_surfaces(literal, cls, parses[spoken_name(literal)]):
            owners = own_names.get(surface)
            if owners and (value, cls) not in owners:
                continue
            claims[surface].add((value, cls))
    canonical: dict[str, tuple[object, str]] = {}  # surface -> (stored value, class)
    # A surface claimed by values of DIFFERENT classes ("history": a network and a genre) is
    # ambiguous on its own but not in context — a trigger that expects one class settles it.
    # Kept per class for that; a same-class duplicate has no context to settle it and is dropped.
    by_class: dict[str, dict[str, object]] = {}
    for surface, claimants in claims.items():
        if len(claimants) == 1:
            canonical[surface] = next(iter(claimants))
            continue
        classes = [c for _, c in claimants]
        if len(classes) == len(set(classes)):
            by_class[surface] = {c: v for v, c in claimants}
    known = {value: cls for value, cls in canonical.values()}
    synonyms = {surface: value for surface, (value, _cls) in canonical.items() if surface != value}
    # Shortened names (inner runs), per class, only where unique in the class and not already a
    # surface of anything: read only through ``resolve_short_as`` by a trigger expecting the class.
    taken = set(claims)
    share = name_share()
    runs: dict[str, dict[str, set[object]]] = collections.defaultdict(lambda: collections.defaultdict(set))
    for value, cls, literal in entries:
        m = _PARENTHETICAL.match(literal)
        for run in _inner_runs(normalize_label(m.group("outer") if m else literal)):
            if not _covers_name(run, spoken_name(literal), share):
                continue
            for key in {run, fold_base_forms(run)}:  # folded too: "big bangs" reads as "big bang"
                if key not in taken:
                    runs[key][cls].add(value)
    short = {run: {c: next(iter(vs)) for c, vs in by.items() if len(vs) == 1} for run, by in runs.items()}
    short = {run: by for run, by in short.items() if by}
    return MappingValueResolver(known, synonyms, fold=fold_base_forms, by_class=by_class, short_by_class=short)


def _declared_resolver(declared: dict[str, set[object]], columns: tuple[ValueColumn, ...]) -> MappingValueResolver:
    """Use whole declared labels for a cold preview. A derived alias needs a completed source read."""
    claims: dict[str, set[tuple[object, str]]] = collections.defaultdict(set)
    for cls, values in declared.items():
        for value in values:
            claims[str(value).strip().lower()].add((value, cls))
    known = {}
    synonyms = {}
    by_class = {}
    for label, owners in claims.items():
        if len(owners) == 1:
            ((value, cls),) = owners
            known[value] = cls
            synonyms[label] = value
        classes = {cls: value for value, cls in owners}
        if len(classes) == len(owners):
            by_class[label] = classes
    return MappingValueResolver(
        known, synonyms, by_class=by_class, incomplete_classes=frozenset(c.cls for c in columns)
    )


class SqlValueIndex:
    """Per-namespace value index built from ``SELECT DISTINCT`` over value columns."""

    def __init__(
        self,
        run_sql: RunSql,
        *,
        ttl_s: float = 300.0,
        partial_ttl_s: float = 30.0,
        max_values: int = MAX_VALUES,
        max_concurrency: int = 8,
        max_entries: int = 256,
    ) -> None:
        """Create the index; ``run_sql`` executes an authorized read and returns rows.

        ``max_entries`` bounds the cache (LRU): one entry per namespace x authorization
        context x member space, each holding up to columns x ``max_values`` labels. A build
        where any column failed is kept only ``partial_ttl_s`` so a transient error doesn't
        hide those values for the full TTL.
        """
        self._run_sql = run_sql
        self._ttl_s = ttl_s
        self._partial_ttl_s = partial_ttl_s
        self._max_values = max_values
        self._max_concurrency = max_concurrency
        self._max_entries = max_entries
        self._cache: collections.OrderedDict[str, tuple[float, MappingValueResolver]] = collections.OrderedDict()
        self._builds: dict[str, asyncio.Task[MappingValueResolver]] = {}

    @staticmethod
    def _key(namespace: str, source: str, columns: tuple[ValueColumn, ...], profile: dict, language: str) -> str:
        return f"{namespace}|{language}|{source}|{_profile_key(profile)}|{_columns_key(columns)}"

    async def preview_resolver_for(
        self, namespace: str, definitions: list[MetricDefinition], profile: dict, language: str = DEFAULT_LANGUAGE
    ) -> ValueResolver:
        """Reuse a fresh index for this caller or match the definition's declared values alone."""
        columns = tuple(value_columns(definitions))
        if columns:
            cached = self._fresh(self._key(namespace, definitions[0].data_source_id, columns, profile, language))
            if cached is not None:
                return cached
        declared: dict[str, set[object]] = {}
        for definition in definitions:
            if definition.fragment is None:
                continue
            for param in definition.fragment.parameters.values():
                if param.value_class and param.allowed_values:
                    declared.setdefault(param.value_class, set()).update(param.allowed_values)
        return _declared_resolver(declared, columns)

    async def resolver_for(
        self, namespace: str, definitions: list[MetricDefinition], profile: dict, language: str = DEFAULT_LANGUAGE
    ) -> ValueResolver | None:
        """Return the cached resolver for ``namespace``, (re)building it when stale."""
        columns = tuple(value_columns(definitions))
        if not columns:
            return None
        data_source_id = definitions[0].data_source_id
        key = self._key(namespace, data_source_id, columns, profile, language)
        hit = self._fresh(key)
        if hit is not None:
            return hit
        build = self._builds.get(key)
        if build is None:
            # One build per key, owned by the index rather than by the request that started it: a
            # caller whose budget runs out stops waiting, and the build still finishes and is cached
            # for the next caller (who joins it while it runs).
            build = asyncio.create_task(
                self._build_and_cache(key, namespace, data_source_id, columns, profile, language)
            )
            self._builds[key] = build
            build.add_done_callback(lambda done: self._finished(key, done))
        return await asyncio.shield(build)

    async def _build_and_cache(
        self,
        key: str,
        namespace: str,
        data_source_id: str,
        columns: tuple[ValueColumn, ...],
        profile: dict,
        language: str,
    ) -> MappingValueResolver:
        resolver, complete = await self._build(namespace, data_source_id, columns, profile, language)
        ttl = self._ttl_s if complete else self._partial_ttl_s
        self._cache[key] = (time.monotonic() + ttl, resolver)
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_entries:
            self._cache.popitem(last=False)
        return resolver

    def _finished(self, key: str, build: asyncio.Task[MappingValueResolver]) -> None:
        if self._builds.get(key) is build:
            del self._builds[key]
        if not build.cancelled() and (error := build.exception()) is not None:
            logger.warning("value_index_build_failed", error=type(error).__name__)

    def _fresh(self, key: str) -> MappingValueResolver | None:
        cached = self._cache.get(key)
        if cached is None or cached[0] <= time.monotonic():
            return None
        self._cache.move_to_end(key)
        return cached[1]

    async def _build(
        self,
        namespace: str,
        data_source_id: str,
        columns: tuple[ValueColumn, ...],
        profile: dict,
        language: str,
    ) -> tuple[MappingValueResolver, bool]:
        """Build the resolver; also report whether every column was read."""
        # The per-column lookups are independent, so run them concurrently: a cold index
        # costs ~one source round-trip instead of one per column. Bounded so a metric with
        # many value columns can't flood the engine.
        sem = asyncio.Semaphore(self._max_concurrency)

        async def fetch(vc: ValueColumn) -> tuple[ValueColumn, list[dict] | None]:
            # Ordered, so a column with more values than the cap always yields the same first ones:
            # what Tier 1 recognises must not change from one build to the next.
            sql = (
                f"SELECT DISTINCT {vc.column} AS v FROM {vc.table} "
                f"WHERE {vc.column} IS NOT NULL ORDER BY {vc.column} LIMIT {self._max_values}"
            )
            async with sem:
                try:
                    return vc, await self._run_sql(sql, namespace, data_source_id, profile)
                except Exception as e:  # one bad column must not empty the whole index
                    logger.warning(
                        "value_index_column_failed", namespace=namespace, table=vc.table, error=type(e).__name__
                    )
                    return vc, None

        labels: dict[str, set[object]] = {}
        capped: set[str] = set()
        unread: set[str] = set()
        for vc, rows in await asyncio.gather(*(fetch(vc) for vc in columns)):
            if rows is None:
                unread.add(vc.cls)
                continue
            values = {v.strip() if isinstance(v, str) else v for r in rows if (v := r.get("v")) is not None}
            values = {v for v in values if v != ""}
            if values:  # a class with no readable values must not count as indexed
                labels.setdefault(vc.cls, set()).update(values)
            if len(rows) >= self._max_values:
                capped.add(vc.cls)
                logger.info("value_index_column_truncated", namespace=namespace, table=vc.table, cap=self._max_values)
        logger.info(
            "value_index_built",
            namespace=namespace,
            columns=len(columns),
            classes=len(labels),
            values=sum(len(v) for v in labels.values()),
        )
        # Parsing every stored name is CPU-bound: keep it off the event loop.
        incomplete = frozenset(capped | unread)
        # Matchers fold the question's case. Even an observed literal could collide with an unseen
        # differently cased value, and a shortened label could name several rows of the same class.
        complete_labels = {cls: values for cls, values in labels.items() if cls not in incomplete}
        resolver = await asyncio.to_thread(build_resolver, complete_labels, language)
        return replace(resolver, capped=frozenset(capped), incomplete_classes=incomplete), not unread


# The profile fields that decide what a caller may read (the SQL firewall's inputs). The
# cache keys on these only: an unrelated or caller-invented profile field must not force a
# rebuild (one SELECT DISTINCT per column) or grow the cache.
_AUTH_FIELDS = (
    "allowedMetrics",  # the index holds only the permitted metrics' values
    "userId",
    "email",
    "namespace",
    "groups",
    "globalRoles",
    "resourceRoles",
    "tableAllowlist",
    "columnDenylist",
)


def _profile_key(profile: dict) -> str:
    """Stable cache key for a caller's authorization context (different grants → own index)."""
    auth = {k: (profile or {}).get(k) for k in _AUTH_FIELDS}
    return hashlib.sha256(json.dumps(auth, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _columns_key(columns: tuple[ValueColumn, ...]) -> str:
    raw = json.dumps([[c.cls, c.table, c.column] for c in columns])
    return hashlib.sha256(raw.encode()).hexdigest()[:12]
