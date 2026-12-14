# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""How many triples each condition of a generated query matches, so a query that starts from a large one is rewritten.

A conjunctive query is fast when the store starts from its most selective condition. Conditions joined plainly in the
main pattern are ordered by the store's planner; a condition tested per row (``FILTER EXISTS``) is not, so a query
that starts from a condition matching millions of triples and tests a much smaller one per row reads every one of
those matches first. The model cannot know the sizes, so before the query runs each **condition** is counted on the
source, with a cap:

- a triple with a constant object (``?a ind:forTopic <t>``, ``?m ind:scheme "x"``), or
- a triple whose object variable a constant binds: one ``VALUES`` row, or a triple giving it a literal
  (``?a ind:forGenre ?g . ?g ind:genreLabel "Reality"``, counted together).

``rdf:type`` triples are not conditions (class membership is rarely what a question restricts on). Each count is one
bounded index scan (``LIMIT cap``), cached per source. When the main pattern (outside EXISTS and OPTIONAL) holds a
condition at least ``SERVE_SPARQL_SELECTIVITY_LARGE`` matches large and at least ``SERVE_SPARQL_SELECTIVITY_RATIO``
times the size of another condition, and no other plain join of the main pattern is that much smaller (the store's
planner can start from one), the model gets one rewrite with the sizes. Nothing here is specific to an ontology: the
conditions and their sizes are read off the query and the data.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

import structlog
from rdflib import RDF, Literal, URIRef, Variable
from rdflib.plugins.sparql.parserutils import CompValue

from ...clients.ttl_cache import TtlLruCache
from ...timeouts import env_seconds
from ..sparql_algebra import exists_body, parse
from .query_rules import algebra_nodes

logger = structlog.get_logger(__name__)

Rows = list[dict[str, Any]]
Confine = Callable[[str], tuple[str, int]]
Run = Callable[[str], Awaitable[Rows]]


def _env_int(name: str, default: int) -> int:
    """A positive whole number from ``name``; ``default`` when unset or invalid (logged)."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    logger.warning("selectivity_setting_invalid", setting=name, value=raw, default=default)
    return default


def cap() -> int:
    """``SERVE_SPARQL_SELECTIVITY_CAP``: matches counted per condition at most (one bounded index scan)."""
    return _env_int("SERVE_SPARQL_SELECTIVITY_CAP", 1_000_000)


def large() -> int:
    """``SERVE_SPARQL_SELECTIVITY_LARGE``: a main-pattern condition this large is worth a rewrite."""
    return _env_int("SERVE_SPARQL_SELECTIVITY_LARGE", 200_000)


def ratio() -> float:
    """``SERVE_SPARQL_SELECTIVITY_RATIO``: how many times larger than the smallest condition it must be (> 1)."""
    raw = os.environ.get("SERVE_SPARQL_SELECTIVITY_RATIO", "").strip()
    try:
        value = float(raw) if raw else 3.0
    except ValueError:
        value = 0.0
    if not value > 1:
        logger.warning("selectivity_setting_invalid", setting="SERVE_SPARQL_SELECTIVITY_RATIO", value=raw, default=3.0)
        return 3.0
    return value


@dataclass(frozen=True)
class Condition:
    """One condition of a query: the triples that identify its matches, its subject, and where it sits."""

    patterns: tuple[tuple[Any, Any, Any], ...]  # the condition's triple and the triples binding its object, if any
    subject: Variable
    main: bool  # in the query's required main pattern (not EXISTS, OPTIONAL, MINUS's right side or a UNION branch)
    restricts: bool = False  # every answer satisfies it: in the main pattern or a positive FILTER EXISTS of it

    def body(self) -> str:
        """The condition's triple patterns, as the query writes them."""
        return " ".join(f"{s.n3()} {p.n3()} {o.n3()} ." for s, p, o in self.patterns)

    def probe(self, limit: int) -> str:
        """The bounded count: at most ``limit`` matches are read."""
        return (
            f"SELECT (COUNT(*) AS ?n) WHERE {{ {{ SELECT {self.subject.n3()} WHERE {{ {self.body()} }} "
            f"LIMIT {limit} }} }}"
        )


def _where(node: object) -> object:
    """The WHERE pattern under a query's solution modifiers and aggregation."""
    while isinstance(node, CompValue) and node.name in (
        "SelectQuery", "Project", "Slice", "OrderBy", "Distinct", "Reduced", "Extend", "AggregateJoin", "Group",
        "ToMultiSet",
    ):  # fmt: skip
        node = node.p
    return node


def _required(
    node: object, filters: list[Any] | None = None, values: list[Any] | None = None
) -> list[tuple[Any, Any, Any]]:
    """The main pattern's triples: not an OPTIONAL's or MINUS's right side, a UNION branch, an EXISTS or a subquery.

    ``filters`` collects the main pattern's FILTER expressions (HAVING included), for its positive EXISTS tests;
    ``values`` its VALUES blocks.
    """
    if not isinstance(node, CompValue):
        return []
    if node.name == "BGP":
        return list(node.triples)
    if node.name in ("LeftJoin", "Minus"):
        return _required(node.p1, filters, values)
    if node.name == "Join":
        return _required(node.p1, filters, values) + _required(node.p2, filters, values)
    if node.name == "Filter":
        if filters is not None:
            filters.append(node.expr)
        return _required(node.p, filters, values)
    if node.name == "values":
        if values is not None:
            values.append(node)
        return []
    if node.name in ("Extend", "Graph", "AggregateJoin", "Group", "ToMultiSet"):
        return _required(node.p, filters, values)
    return []  # a UNION's branches each hold for some answers only


def _positive_exists(expr: object) -> list[Any]:
    """The EXISTS bodies every row passing ``expr`` satisfies: conjuncts only, never under NOT, || or NOT EXISTS."""
    if not isinstance(expr, CompValue):
        return []
    if expr.name == "Builtin_EXISTS":
        return [exists_body(expr)]
    if expr.name == "ConditionalAndExpression":
        return [b for part in [expr.expr, *(expr.other or [])] for b in _positive_exists(part)]
    return []  # UnaryNot, ConditionalOrExpression, NOT EXISTS and anything else: not a restriction of every row


def conditions(sparql: str) -> list[Condition]:
    """The query's conditions (see the module docstring); none if it does not parse."""
    try:
        algebra = parse(sparql).algebra
    except Exception:
        return []
    nodes = list(algebra_nodes(algebra))  # EXISTS bodies included
    triples = [t for n in nodes if n.name == "BGP" for t in n.triples]
    filters: list[Any] = []
    main_values: list[Any] = []
    main = set(_required(_where(algebra), filters, main_values))
    restricting = set(main)
    for expr in filters:
        for body in _positive_exists(expr):
            restricting |= set(_required(body))
    single_values: dict[Variable, URIRef] = {}
    for n in main_values:  # a VALUES row binds for every answer only in the main pattern
        if len(n.res) == 1:
            for var, value in n.res[0].items():
                if isinstance(var, Variable) and isinstance(value, URIRef):
                    single_values[var] = value
    literal_binding: dict[Variable, list[tuple[Any, Any, Any]]] = {}
    for s, p, o in triples:
        if isinstance(s, Variable) and isinstance(p, URIRef) and isinstance(o, Literal) and p != RDF.type:
            literal_binding.setdefault(s, []).append((s, p, o))

    def usable(t: tuple[Any, Any, Any]) -> bool:
        s, p, _ = t
        return isinstance(s, Variable) and isinstance(p, URIRef) and p != RDF.type

    # an object variable a literal names, linked from a condition: its literals are counted with that condition
    named = {o for t in triples if usable(t) and isinstance(o := t[2], Variable) and o in literal_binding}
    found: list[Condition] = []
    for t in triples:
        s, p, o = t
        if not usable(t):
            continue
        if isinstance(o, (URIRef, Literal)):
            if isinstance(o, Literal) and s in named:
                continue
            patterns: tuple[tuple[Any, Any, Any], ...] = ((s, p, o),)
        elif isinstance(o, Variable) and o in single_values:
            patterns = ((s, p, single_values[o]),)
        elif isinstance(o, Variable) and o in literal_binding:
            patterns = ((s, p, o), *literal_binding[o])
        else:
            continue
        # main / restricting only when every triple it is counted with is: a name under NOT EXISTS or OPTIONAL does
        # not restrict the answer, even when the triple linking to it does
        triples_of = [t] + [x for x in patterns if x != t and x in set(triples)]
        if isinstance(o, Variable) and o in single_values:
            triples_of = [t]  # the VALUES row is in the main pattern by construction
        found.append(
            Condition(patterns, s, all(x in main for x in triples_of), all(x in restricting for x in triples_of))
        )
    return list({c.body(): c for c in found}.values())


@dataclass(frozen=True)
class SlowShape:
    """A query that joins a large condition in its main pattern and has no plain join much smaller than it."""

    sizes: tuple[tuple[str, int, bool], ...]  # (condition, matches, whether the count reached the cap)
    largest: str

    def hint(self) -> str:
        """The feedback line for the rewrite (condition text is the query's own, not data)."""
        listed = "; ".join(f"{text} -> {'at least ' if capped else ''}{n:,} matches" for text, n, capped in self.sizes)
        return (
            f"The conditions of this query match these numbers of triples in the data: {listed}. The query "
            f"joins {self.largest} in its main pattern, so the store may read all of its matches before the smaller "
            "conditions remove most of them. Rewrite it to start from the condition with the fewest matches "
            "and join the other conditions as plain triple patterns after it (with the entity's IRI where it "
            "is known), counting entities with COUNT(DISTINCT). Test a condition with FILTER EXISTS { ... } "
            "only when it matches many times per entity and none of its variables is selected, grouped, "
            "ordered or aggregated. When the output needs values from a large pattern, find the matching "
            "entities first in a subquery and join the values to them. Keep the same answer."
        )


class Selectivity:
    """Counts a query's conditions on the source (cached) and reports a slow shape."""

    def __init__(self) -> None:
        """Counts per (scope, condition), read again after an hour; failures are retried after 30 s."""
        self._counts: TtlLruCache[tuple[str, ...], int] = TtlLruCache(
            ttl_s=env_seconds("SERVE_SPARQL_SELECTIVITY_TTL_S", 3600.0), max_size=2048
        )
        self._failed: TtlLruCache[tuple[str, ...], bool] = TtlLruCache(
            ttl_s=env_seconds("SERVE_SPARQL_SELECTIVITY_FAILED_TTL_S", 30.0), max_size=2048
        )
        # One read per count at a time: a question that gives up (the check is bounded by the request deadline)
        # leaves the read running, and its result serves the next question instead of being read again.
        self._reads: dict[tuple[str, ...], asyncio.Future[int | None]] = {}

    async def slow_shape(self, sparql: str, scope: tuple[str, ...], confine: Confine, run: Run) -> list[SlowShape]:
        """The query's slow shape, if any (a list for ``bounded_check``); never raises.

        Off unless ``SERVE_SPARQL_SELECTIVITY_ENABLED`` is true: a count reads up to ``SERVE_SPARQL_SELECTIVITY_CAP``
        index entries per condition on a question, more than the index lookups a question may cost the source.
        """
        if os.environ.get("SERVE_SPARQL_SELECTIVITY_ENABLED", "").strip().lower() not in ("true", "1", "yes"):
            return []
        try:
            found = conditions(sparql)
            if len(found) < 2 or not any(c.main for c in found):
                return []
            limit = cap()
            counts = await asyncio.gather(*(self._count(c, limit, scope, confine, run) for c in found))
        except Exception as e:  # the check must never break a query that would otherwise run
            logger.warning("sparql_selectivity_failed", error=type(e).__name__)
            return []
        known = [(c, n) for c, n in zip(found, counts, strict=True) if n is not None]
        main = [(c, n) for c, n in known if c.main]
        if not main or len(known) < 2:
            return []
        biggest, top = max(main, key=lambda x: x[1])
        # Only a condition every answer satisfies can be started from without changing the answer: not one under
        # NOT EXISTS, OPTIONAL, MINUS or in another UNION branch.
        others = [(c, n) for c, n in known if c.restricts and c is not biggest]
        if not others:
            return []
        smallest = min(n for _, n in others)
        logger.info(
            "sparql_selectivity",
            conditions=len(known),
            largest_main=top,
            smallest=smallest,
        )
        if smallest == 0 or top < large() or top < ratio() * smallest:
            return []  # (a condition nothing matches: the answer is empty however it is written)
        if any(c.main and top >= ratio() * n for c, n in others):
            return []  # a much smaller plain join in the main pattern: the store's planner can start from it
        sizes = tuple((c.body(), n, n >= limit) for c, n in known if c.restricts)
        return [SlowShape(sizes, biggest.body())]

    async def _count(
        self, condition: Condition, limit: int, scope: tuple[str, ...], confine: Confine, run: Run
    ) -> int | None:
        try:
            text, _ = confine(condition.probe(limit))  # confined before the cache is read
        except Exception:
            return None
        key = (*scope, condition.body(), str(limit))
        cached = self._counts.get(key)
        if cached is not None:
            return cached
        if self._failed.get(key):
            return None
        pending = self._reads.get(key)
        if pending is None:

            async def read() -> int | None:
                try:
                    rows = await run(text)
                    n = int(str(rows[0]["n"])) if rows else 0
                except Exception as e:
                    logger.info("sparql_selectivity_count_skipped", error=type(e).__name__)
                    self._failed.set(key, True)
                    return None
                self._counts.set(key, n)
                return n

            pending = asyncio.ensure_future(read())
            self._reads[key] = pending
            pending.add_done_callback(lambda _: self._reads.pop(key, None))
        return await asyncio.shield(pending)


def shapes_hint(shapes: Iterable[SlowShape]) -> str:
    """The rewrite feedback for the slow shapes found."""
    return " ".join(s.hint() for s in shapes)
