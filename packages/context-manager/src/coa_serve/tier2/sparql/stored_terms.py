# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check class and property usage against stored triples without assuming RDFS inference.

Report unnamed children when a parent is empty or fails to restate their data. Large children are sampled;
a counterexample proves partial coverage, while a miss leaves the query unchanged. Check hierarchy predicates
against the data graph too. The caller confines each probe to the named graph and predicate grant.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from pyparsing import ParseResults
from rdflib import RDF, URIRef, Variable
from rdflib.paths import Path
from rdflib.plugins.sparql.parserutils import CompValue

from ..sparql_algebra import attr_views, parse
from .vocabulary import SCHEMA_PREDICATES

logger = structlog.get_logger(__name__)

MAX_CHILDREN_CHECKED = 32
_MAX_CONCURRENT_ASKS = 8
# Above this size, limit the search for triples the parent does not restate.
RESTATED_FULL_MAX = 100_000
RESTATED_SAMPLE = 10_000
_CACHE_TTL_S = 600.0
_CACHE_MAX = 4096


@dataclass(frozen=True)
class UnstoredTerm:
    """A term the query uses that misses data its children hold, with those children (empty for a schema predicate)."""

    iri: str
    kind: str  # "property" | "class" | "schema"
    stored_children: tuple[str, ...] = ()
    partial: bool = False  # the parent holds data, but not all of its children's
    negated: bool = False  # the query names it only under NOT EXISTS or MINUS

    def hint(self) -> str:
        """The feedback line for the rewrite."""
        if self.kind == "schema":
            return (
                f"<{self.iri}> matches nothing: the ontology is not in the queried graph. Navigate the classes and "
                "properties named in the schema's Hierarchy section instead."
            )
        children = ", ".join(f"<{c}>" for c in self.stored_children)
        state = (
            "holds only part of the data (the store does not infer)"
            if self.partial
            else "has no stored triples in this graph (the store does not infer)"
        )
        if self.negated:  # a count is not what is wrong there: the negation removes too little
            state += ", so a negation on it excludes " + ("only part of what it should" if self.partial else "nothing")
        use = "Negate" if self.negated else "Use"
        count = "" if self.negated else ", and count with COUNT(DISTINCT ...)"
        members = ((self.iri,) if self.partial else ()) + self.stored_children
        if self.kind == "property":
            path = "|".join(f"<{m}>" for m in members)
            how = f"{use} the one the question is about, or combine them in one path ({path}){count}."
            return f"<{self.iri}> {state}. Its sub-properties with data are: {children}. {how}"
        listed = " ".join(f"<{m}>" for m in members)
        return (
            f"<{self.iri}> {state}. Its subclasses with data are: {children}. {use} the one the question is about, "
            f"or bind the type from a list: VALUES ?type {{ {listed} }} ?x a ?type{count}."
        )


@dataclass(frozen=True)
class QueryTerms:
    """The fixed terms a query names, and which of them it names only under a negation."""

    predicates: frozenset[str] = frozenset()
    classes: frozenset[str] = frozenset()
    negated: frozenset[str] = frozenset()  # every occurrence under NOT EXISTS, !EXISTS or the right of MINUS


def read_terms(sparql: str) -> QueryTerms:
    """Read fixed terms and scoped VALUES-bound types, including flattened triples inside EXISTS bodies."""
    try:
        algebra = parse(sparql).algebra
    except Exception:  # the firewall already parsed it; a parse failure here only skips the check
        return QueryTerms()
    only_negated: dict[str, bool] = {}
    predicates: set[str] = set()
    classes: set[str] = set()
    type_vars: dict[tuple[int, Variable], bool] = {}
    values: dict[tuple[int, Variable], set[str]] = {}

    def note(iri: str, negated: bool, into: set[str]) -> None:
        into.add(iri)
        only_negated[iri] = only_negated.get(iri, True) and negated

    for node, negated, scope in _nodes(algebra):
        if node.name == "values":
            for row in node.res or []:
                for var, term in row.items():
                    if isinstance(term, URIRef):
                        values.setdefault((scope, var), set()).add(str(term))
        for entry in node.triples or []:  # attribute access: CompValue.get returns the key for a missing one
            terms = list(entry) if isinstance(entry, (tuple, list, ParseResults)) else []
            for i in range(0, len(terms) - 2, 3):
                predicate, obj = terms[i + 1], terms[i + 2]
                if predicate == RDF.type and isinstance(obj, Variable):
                    key = (scope, obj)
                    type_vars[key] = type_vars.get(key, True) and negated
                for iri, kind in _triple(predicate, obj):
                    note(iri, negated, classes if kind == "class" else predicates)
    for var, negated in type_vars.items():
        for iri in values.get(var, ()):
            note(iri, negated, classes)
    negated_only = frozenset(iri for iri, only in only_negated.items() if only)
    return QueryTerms(frozenset(predicates), frozenset(classes), negated_only)


def query_terms(sparql: str) -> tuple[frozenset[str], frozenset[str]]:
    """The fixed predicates and classes a query names, including locally VALUES-bound types."""
    terms = read_terms(sparql)
    return terms.predicates, terms.classes


def _nodes(root: Any) -> Iterator[tuple[CompValue, bool, int]]:
    """Every node under ``root`` once (items, and a CompValue's attribute views), and whether it is under a negation."""
    seen: set[tuple[int, bool, int]] = set()
    stack = [(root, False, id(root))]
    while stack:
        node, negated, scope = stack.pop()
        key = (id(node), negated, scope)
        if key in seen:
            continue
        seen.add(key)
        if isinstance(node, CompValue):
            yield node, negated, scope
            if node.name == "ToMultiSet" and getattr(node.p, "name", "") != "values":
                scope = id(node)
            if node.name == "Minus":
                stack += [(node.p1, negated, scope), (node.p2, True, scope)]
                continue
            inner = negated or negates(node)
            stack.extend((child, inner, scope) for child in [node[key] for key in list(node.keys())] + attr_views(node))
        elif isinstance(node, (list, tuple, set, frozenset, ParseResults)):
            stack.extend((child, negated, scope) for child in node)


def negates(node: CompValue) -> bool:
    """Whether ``node`` negates the graph pattern under it: ``NOT EXISTS``, or ``!`` applied to ``EXISTS``."""
    return node.name == "Builtin_NOTEXISTS" or (
        node.name == "UnaryNot" and getattr(node.expr, "name", "") == "Builtin_EXISTS"
    )


def _triple(predicate: object, obj: object) -> Iterator[tuple[str, str]]:
    """The (iri, "property" | "class") terms of one triple pattern."""
    if isinstance(predicate, URIRef):
        yield str(predicate), "property"
        if predicate == RDF.type and isinstance(obj, URIRef):
            yield str(obj), "class"
    elif isinstance(predicate, Path):
        for iri in _path_iris(predicate):
            yield iri, "property"


def _path_iris(path: object) -> set[str]:
    if isinstance(path, URIRef):
        return {str(path)}
    out: set[str] = set()
    for attr in ("args", "arg", "path"):
        value = getattr(path, attr, None)
        if isinstance(value, (list, tuple)):
            for item in value:
                out |= _path_iris(item)
        elif value is not None:
            out |= _path_iris(value)
    return out


def descendants(iri: str, hierarchy: Mapping[str, Iterable[str]]) -> tuple[str, ...]:
    """Every declared descendant of ``iri``, nearest first; cycle-safe."""
    seen = {iri}
    pending = deque(hierarchy.get(iri, ()))
    ordered = []
    while pending:
        child = pending.popleft()
        if child not in seen:
            seen.add(child)
            ordered.append(child)
            pending.extend(hierarchy.get(child, ()))
    return tuple(ordered)


class StoredTermCache:
    """Per-source presence answers, so a term is asked about once per TTL, not once per question."""

    def __init__(self, ttl_s: float = _CACHE_TTL_S, max_entries: int = _CACHE_MAX) -> None:
        """Hold answers for ``ttl_s`` seconds, at most ``max_entries`` of them."""
        self._ttl_s = ttl_s
        self._max = max_entries
        self._entries: dict[tuple[str, ...], tuple[float, bool]] = {}

    def get(self, key: tuple[str, ...]) -> bool | None:
        """The cached answer, or None when absent or stale."""
        hit = self._entries.get(key)
        if hit is None or hit[0] <= time.monotonic():
            return None
        return hit[1]

    def put(self, key: tuple[str, ...], value: bool) -> None:
        """Remember ``value``; the oldest entry goes when full."""
        if len(self._entries) >= self._max:
            self._entries.pop(next(iter(self._entries)))
        self._entries[key] = (time.monotonic() + self._ttl_s, value)


def _pattern(kind: str, iri: str) -> tuple[str, str]:
    """The triple pattern of a term and the variables it binds."""
    return (f"?s a <{iri}>", "?s") if kind == "class" else (f"?s <{iri}> ?o", "?s ?o")


def ask_text(kind: str, iri: str, restated_on: str | None = None, sample: int | None = None) -> str:
    """The presence ASK for a property or a class.

    With ``restated_on``, only data that parent does not restate, among the first ``sample`` triples if given.
    """
    pattern, project = _pattern(kind, iri)
    if restated_on is None:
        return f"ASK {{ {pattern} . }}"
    restated = _pattern(kind, restated_on)[0]
    source = f"{{ SELECT {project} WHERE {{ {pattern} }} LIMIT {sample} }}" if sample else f"{pattern} ."
    return f"ASK {{ {source} FILTER NOT EXISTS {{ {restated} }} }}"


def size_text(kind: str, iri: str) -> str:
    """The number of a term's triples, counted up to RESTATED_FULL_MAX + 1 (so it is cheap on a large term)."""
    pattern, project = _pattern(kind, iri)
    return (
        f"SELECT (COUNT(*) AS ?n) WHERE {{ {{ SELECT {project} WHERE {{ {pattern} }} "
        f"LIMIT {RESTATED_FULL_MAX + 1} }} }}"
    )


async def unstored_terms(
    sparql: str,
    hierarchy: Mapping[str, Iterable[str]],
    ask: Callable[[str, str], Awaitable[bool | None]],
    *,
    restated: Callable[[str, str, str], Awaitable[bool | None]] | None = None,
) -> list[UnstoredTerm]:
    """Report missing child coverage and empty hierarchy predicates. An inconclusive probe leaves the query alone."""
    terms = read_terms(sparql)
    predicates, classes = terms.predicates, terms.classes
    named = predicates | classes
    sem = asyncio.Semaphore(_MAX_CONCURRENT_ASKS)

    async def bounded(kind: str, iri: str, restated_on: str | None = None) -> bool | None:
        async with sem:
            if restated_on is None:
                return await ask(kind, iri)
            return await restated(kind, iri, restated_on) if restated else None

    async def judge(kind: str, iri: str) -> UnstoredTerm | None:
        children = [c for c in descendants(iri, hierarchy)[:MAX_CHILDREN_CHECKED] if c not in named]
        if not children:
            return None  # no children, or the query already names every one it could miss
        parent, *child_answers = await asyncio.gather(bounded(kind, iri), *(bounded(kind, c) for c in children))
        stored = tuple(c for c, present in zip(children, child_answers, strict=True) if present)
        if not stored or parent is None:
            return None
        negated = iri in terms.negated
        if parent is False:
            return UnstoredTerm(iri, kind, stored, negated=negated)
        unrestated = await asyncio.gather(*(bounded(kind, c, iri) for c in stored))
        missing = tuple(c for c, present in zip(stored, unrestated, strict=True) if present)
        return UnstoredTerm(iri, kind, missing, partial=True, negated=negated) if missing else None

    async def judge_schema(iri: str) -> UnstoredTerm | None:
        return UnstoredTerm(iri, "schema") if await bounded("property", iri) is False else None

    jobs = [judge_schema(iri) for iri in sorted(predicates & SCHEMA_PREDICATES)]
    jobs += [judge("property", iri) for iri in sorted(predicates) if hierarchy.get(iri)]
    jobs += [judge("class", iri) for iri in sorted(classes) if hierarchy.get(iri)]
    return [term for term in await asyncio.gather(*jobs) if term is not None]
