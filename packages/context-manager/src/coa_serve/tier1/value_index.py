# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exact label → class lookup for the fragment path, built from ``SELECT DISTINCT`` per value column.

Built with the caller's own authorization profile and cached per profile, so a principal only binds
values it could read (no cross-principal existence oracle). A miss declines, never guesses.
"""

from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Protocol

import structlog

from coa_serve.exceptions import raised_at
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

if TYPE_CHECKING:
    from spacy.tokens import Doc

logger = structlog.get_logger(__name__)

# (sql, namespace, data_source_id, caller profile) -> rows, or None when the read failed or was denied.
# Run through the firewall as the caller.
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
        """Return the namespace's resolver, or None; ``language`` must be the one the matcher folds with."""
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

    Numeric dimensions are skipped: they bind through ranges, and a stray "25" must not bind as equality.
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


# Distinct values per column; also main.py's executor row cap, so a capped column is reported truncated.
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
    """Retype Athena's all-string values by the reported column type, never by how the string looks.

    A ``'1'`` bound against a ``bigint`` column fails with TYPE_MISMATCH.
    """
    if not column_types:
        return rows
    return [{k: _typed(v, column_types.get(k, "")) for k, v in row.items()} for row in rows]


_PARENTHETICAL = re.compile(r"^(?P<outer>.*?)\s*\((?P<inner>[^()]+)\)\s*$")
_SYMBOL_WORDS = (("&", " and "), ("+", " plus "))
# An absolute IRI as a stored value (a graph identity kept in a SQL column), lower-cased.
_IRI = re.compile(r"[a-z][a-z0-9+.-]*://\S+")


_CATEGORY_POS = frozenset({"NOUN", "PROPN", "ADJ"})  # what heads a category a name may coordinate


@dataclass(frozen=True)
class _NameParse:
    parts: tuple[str, ...] = ()  # the categories the name coordinates
    nouns: frozenset[str] = frozenset()  # its common nouns: the words with inflections


def _parse_names(names: list[str], language: str) -> dict[str, _NameParse]:
    nlp = lexicon.nlp(language)
    unused = [p for p in ("ner",) if p in nlp.pipe_names]
    return {doc.text: _name_parse(doc) for doc in nlp.pipe(names, disable=unused)}


def _name_parse(doc: Doc) -> _NameParse:
    """Coordinated categories ("thriller & suspense") and common nouns of one parsed name.

    Only the root's conjuncts split, so a modifier's coordination ("home & garden television") never does.
    """
    nouns = frozenset(t.lower_ for t in doc if t.pos_ == "NOUN")
    root = next((t for t in doc if t.dep_ == "ROOT"), None)
    if root is None or not root.conjuncts:
        return _NameParse(nouns=nouns)
    heads = (root, *root.conjuncts)
    if any(h.pos_ not in _CATEGORY_POS for h in heads):
        # A function word heading a conjunct ("us and them") marks a title; splitting would bind "us".
        return _NameParse(nouns=nouns)
    parts = []
    for h in heads:
        # A head's own words: no nested conjuncts, coordinator or punctuation ("&" is CCONJ or SYM).
        nested = {t.i for o in heads if h.is_ancestor(o) for t in o.subtree}
        words = [t for t in h.subtree if t.i not in nested and not t.is_punct and t.pos_ not in ("CCONJ", "SYM")]
        parts.append("".join(t.text_with_ws for t in words).strip())
    return _NameParse(parts=tuple(p for p in parts if p), nouns=nouns)


def _coordinated_parts(name: str, language: str) -> tuple[str, ...]:
    return _parse_names([name], language)[name].parts


def spoken_name(literal: str) -> str:
    """The name a question uses for a stored value: an IRI's last ``#`` or ``/`` segment, else the value.

    ".../app/youtube_tv" is asked about as "youtube tv": the question names the thing, never its address.
    """
    if not _IRI.fullmatch(literal):
        return literal
    return re.split(r"[#/]", literal.rstrip("/#"))[-1] or literal


def _is_stop_word(word: str) -> bool:
    """Whether ``word`` is a model stop word; not via ``vocab[word]``, which adds unseen words for good."""
    return word in lexicon.nlp(lexicon.active().language).Defaults.stop_words


def value_surfaces(literal: str, cls: str, parse: _NameParse | None = None) -> list[str]:
    """The ways a stored value is written in a question, derived from the value itself.

    Case/separators, symbols spelled out, a parenthetical alternate, class-restating words dropped,
    coordinated categories, initials ("fs1"; under 3 characters they would bind ordinary words),
    common-noun base forms, and an IRI's local name (the IRI itself is what binds).
    ``build_resolver`` drops a surface two values claim, so it never binds.
    """
    name = spoken_name(literal)
    if parse is None:
        parse = _parse_names([name], lexicon.active().language)[name]
    out = [literal, normalize_label(literal), name, normalize_label(name)]
    for symbol, word in _SYMBOL_WORDS:
        if symbol in name:
            out.append(normalize_label(re.sub(r"\s+", " ", name.replace(symbol, word))))
    m = _PARENTHETICAL.match(name)
    if m:
        out += [normalize_label(m.group("inner")), normalize_label(m.group("outer"))]
    out += parse.parts
    class_words = set(identifier_words(cls))
    for base in list(out):
        words = lexicon.tokens(base)
        if len(words) > 1 and words[-1] in class_words:
            out.append(" ".join(words[:-1]))
        if len(words) > 1 and words[0] in class_words:
            out.append(" ".join(words[1:]))
    # Every word counts ("world's" -> w): dropping one turns "blood on the world's hands" into "both".
    words = [w for w in lexicon.tokens(normalize_label(m.group("outer") if m else name)) if any(c.isalnum() for c in w)]
    if len(words) > 1:
        initials = "".join(w if w.isdigit() else next(c for c in w if c.isalnum()) for w in words)
        if len(initials) >= 3 and not _is_stop_word(initials):
            # A code that is an ordinary word of the language ("and", "both") would bind it.
            out.append(initials)
    out += [" ".join(lexicon.base_form(w) if w in parse.nouns else w for w in lexicon.tokens(s)) for s in out]
    return list(dict.fromkeys(s for s in out if s))


def _inner_runs(name: str) -> list[str]:
    """Inner runs of 2+ words ("amazon prime video" -> "prime video"), not edged by a stop word.

    NOT general surfaces ("new york" must not bind via "...of new york city"): only class-expecting triggers read them.
    """
    if len(lexicon.tokens(name)) > _RUN_MAX_WORDS:
        return []
    words = lexicon.tokens(name)
    runs = []
    for n in range(2, len(words)):
        for k in range(len(words) - n + 1):
            run = words[k : k + n]
            edges = (run[0], run[-1])
            if not any(_is_stop_word(w) or not any(c.isalnum() for c in w) for w in edges):
                runs.append(" ".join(run))
    return runs


_RUN_MAX_WORDS = 6


def build_resolver(
    values_by_class: dict[str, set[object]],
    language: str | None = None,
) -> MappingValueResolver:
    """Case-insensitive label → class lookup that binds the value exactly as stored.

    The SQL filter needs the stored form ("Beverages") or it returns no rows; a surface two stored
    values claim is dropped. ``language`` must be the questions'. CPU-bound: call off the event loop.
    """
    if language is None:
        return _build_resolver(values_by_class)
    with lexicon.using(language):
        return _build_resolver(values_by_class)


def _build_resolver(values_by_class: dict[str, set[object]]) -> MappingValueResolver:
    entries = [(value, cls, str(value).strip().lower()) for cls, values in values_by_class.items() for value in values]
    parses = _parse_names(list(dict.fromkeys(spoken_name(lit) for _, _, lit in entries)), lexicon.active().language)
    # A value's own name outranks a form derived from another ("science" vs "science & technology").
    own_names: dict[str, set[tuple[object, str]]] = collections.defaultdict(set)
    for value, cls, literal in entries:
        name = spoken_name(literal)
        for surface in {literal, normalize_label(literal), name, normalize_label(name)}:
            own_names[surface].add((value, cls))
    # The stored value keeps its type (`= 3`, not `= '3'`, which the engine rejects); only surfaces are strings.
    claims: dict[str, set[tuple[object, str]]] = collections.defaultdict(set)
    for value, cls, literal in entries:
        for surface in value_surfaces(literal, cls, parses[spoken_name(literal)]):
            owners = own_names.get(surface)
            if owners and (value, cls) not in owners:
                continue
            claims[surface].add((value, cls))
    canonical: dict[str, tuple[object, str]] = {}  # surface -> (stored value, class)
    # Cross-class ambiguity ("history") is kept per class for a class-expecting trigger; same-class is dropped.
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
    # Inner runs unique in their class and not already a surface; read only through ``resolve_short_as``.
    taken = set(claims)
    runs: dict[str, dict[str, set[object]]] = collections.defaultdict(lambda: collections.defaultdict(set))
    for value, cls, literal in entries:
        m = _PARENTHETICAL.match(literal)
        for run in _inner_runs(normalize_label(m.group("outer") if m else literal)):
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

        A build with a failed column is kept only ``partial_ttl_s``, so a transient error can't hide values.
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
        # Columns are read concurrently (a cold index costs ~one round-trip), bounded so they can't flood the engine.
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
                    logger.warning(  # no message: an engine's error can quote the column's values
                        "value_index_column_failed",
                        namespace=namespace,
                        table=vc.table,
                        column=vc.column,
                        error=type(e).__name__,
                        raised_at=raised_at(e),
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


# The SQL firewall's inputs. The cache keys on these only, so an invented field can't force rebuilds or grow it.
_AUTH_FIELDS = (
    "allowedMetrics",  # the index holds only the permitted metrics' values
    "_coa_metric_names",  # current names resolved from ids; a rename changes the authority of the index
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
