# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Look up names for the native SPARQL strategy before executing a generated query.

``confine`` authorizes each lookup and ``run`` executes it. Scope caches by source, graph and caller access.
Try indexed name variants before reading a class's label catalog.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import replace
from typing import Any

import structlog
from coa_common.settings import env_count, env_seconds

from ...clients.neptune import DEFAULT_MAX_RESULTS
from ...clients.ttl_cache import TtlLruCache
from ..sparql_algebra import SAFE_URI_RE, parse
from .label_catalog import LabelCatalog, catalog_query
from .query_rules import algebra_nodes
from .stored_labels import (
    MAX_MATCHES,
    LabelMatch,
    LabelUse,
    MislabeledName,
    NameFinding,
    alt_label_properties,
    decide,
    elsewhere_matches,
    elsewhere_query,
    elsewhere_types_query,
    exact_query,
    hidden_label_properties,
    label_properties,
    label_uses,
    name_forms,
    with_types,
)
from .vocabulary import LABEL_PROPERTIES

logger = structlog.get_logger(__name__)

Rows = list[Mapping[str, Any]]
# (the text the source runs, the result cap it applies) for a lookup; raises when the caller may not run it.
Confine = Callable[[str], tuple[str, int]]
Run = Callable[[str], Awaitable[Rows]]
_Key = tuple[str, ...]
_Outcome = tuple[LabelUse, str, tuple[LabelMatch, ...], str]  # (use, status, matches, reason), as decide gives
_DEFECTS = (AttributeError, KeyError, TypeError)  # a fault in the check itself, not in the source it reads


def _failed(event: str, e: Exception, *, warn: bool = False) -> None:
    # Source and parser exceptions can quote the caller's query.
    log = logger.warning if warn or isinstance(e, _DEFECTS) else logger.info
    log(event, error_type=type(e).__name__)


async def bounded_check(check: Awaitable[list[Any]], deadline: Any) -> list[Any]:
    """Reserve half the remaining time for the answer query. Shielded catalog reads may serve later questions."""
    remaining = deadline.remaining_s() if deadline is not None else None
    try:
        return await asyncio.wait_for(check, timeout=remaining / 2 if remaining is not None else None)
    except TimeoutError:
        logger.info("sparql_label_check_timed_out", budget_s=remaining)
        return []


def empty_answer(sparql: str, rows: Iterable[Mapping[str, Any]]) -> bool:
    """Recognize empty rows or an all-zero aggregate. A nonaggregate label or ID of zero is still an answer."""
    rows = list(rows)
    if not rows:
        return True
    counted = _aggregate_columns(sparql)

    def zero(value: object) -> bool:
        try:
            return float(str(value)) == 0
        except ValueError:
            return False

    return bool(counted) and all(set(row) <= counted and all(zero(v) for v in row.values()) for row in rows)


def _aggregate_columns(sparql: str) -> set[str]:
    """The projected variables bound to an aggregate (not to a group key, which rdflib binds through SAMPLE)."""
    try:
        algebra = parse(sparql).algebra
    except Exception as e:  # rdflib raises a bare Exception for an unknown prefix, a ParseException for syntax
        _failed("sparql_aggregate_columns_unparsed", e)
        return set()
    aggregates = {
        str(a.res)
        for n in algebra_nodes(algebra)
        if n.name == "AggregateJoin"
        for a in n.A
        if a.name != "Aggregate_Sample"
    }
    return {str(n.var) for n in algebra_nodes(algebra) if n.name == "Extend" and str(n.expr) in aggregates}


class NameLookup:
    """Caches and runs name lookups for one strategy."""

    def __init__(self) -> None:
        """Cache scoped exact matches and bounded class catalogs."""
        self._rows: TtlLruCache[_Key, tuple[tuple[dict, ...], tuple[dict, ...], bool, tuple[dict, ...]]] = TtlLruCache(
            ttl_s=3600.0, max_size=512
        )
        max_catalogs = max(1, env_count("SERVE_NAME_CATALOG_CACHE_MAX", 16))
        self._catalogs: TtlLruCache[_Key, LabelCatalog] = TtlLruCache(ttl_s=3600.0, max_size=max_catalogs)
        self._too_large: TtlLruCache[_Key, bool] = TtlLruCache(ttl_s=3600.0, max_size=1024)
        self._reads: dict[_Key, asyncio.Future[LabelCatalog | None]] = {}
        self._unknown: TtlLruCache[_Key, bool] = TtlLruCache(ttl_s=30.0, max_size=1024)  # failed a moment ago
        self._holds: TtlLruCache[_Key, bool] = TtlLruCache(ttl_s=3600.0, max_size=1024)
        self._held_not: TtlLruCache[_Key, bool] = TtlLruCache(ttl_s=300.0, max_size=1024)
        self._values_gate = asyncio.Semaphore(max(1, env_count("SERVE_SPARQL_CONTEXT_VALUES_CONCURRENCY", 4)))

    async def mislabeled(
        self,
        sparql: str,
        tbox: Any,
        denied: frozenset[str],
        scope: _Key,
        confine: Confine,
        run: Run,
        *,
        catalogs: bool = True,
    ) -> list[MislabeledName]:
        """Check names in ``sparql``. Without catalogs, use only exact lookups."""
        outcomes = await self._outcomes(sparql, tbox, denied, scope, confine, run, catalogs=catalogs)
        return [MislabeledName(u, matches, reason) for u, status, matches, reason in outcomes if status == "mismatch"]

    async def findings(
        self,
        sparql: str,
        tbox: Any,
        denied: frozenset[str],
        scope: _Key,
        confine: Confine,
        run: Run,
        *,
        catalogs: bool = True,
    ) -> list[NameFinding]:
        """Report exact or equivalent name findings from cache. An incomplete lookup cannot establish absence."""
        outcomes = await self._outcomes(sparql, tbox, denied, scope, confine, run, cached_only=True, catalogs=catalogs)
        return [
            NameFinding.of(u, status, matches)
            for u, status, matches, reason in outcomes
            # a name another class holds is not reported: the class it was tested on may be incompletely searched
            if not u.negated and not u.partial and status != "unknown" and reason != "other_class"
        ]

    async def _outcomes(
        self,
        sparql: str,
        tbox: Any,
        denied: frozenset[str],
        scope: _Key,
        confine: Confine,
        run: Run,
        cached_only: bool = False,
        catalogs: bool = True,
    ) -> list[_Outcome]:
        try:
            labels = label_properties(tbox) - denied
            uses = label_uses(sparql, labels)
            declared = tuple(p for p in alt_label_properties(tbox) if p not in denied)
            # Probe only stored properties, but key rows by the declared grant-visible alternatives.
            looked_up = [u for u in uses if u.how != "pattern"]
            alternatives = await self._stored(declared, scope, confine, run, cached_only) if looked_up else declared
            hidden = hidden_label_properties(tbox)
            classes = () if tbox is None else tuple(str(c["uri"]) for c in tbox.classes if c.get("uri"))
            others = tuple(sorted(labels - set(LABEL_PROPERTIES) - hidden)) if classes else ()
            domains = {str(p["uri"]): str(p.get("domain") or "") for p in getattr(tbox, "properties", None) or []}
            if not cached_only:
                # Warm the firewall cache before CPU checks can consume another lookup's I/O timeout.
                for u in looked_up:
                    with contextlib.suppress(Exception):  # refused: reported by the lookup itself
                        confine(exact_query(u, alternatives))
                    await asyncio.sleep(0)  # other requests' reads are served between the checks
            found = await asyncio.gather(
                *(
                    self._lookup(
                        u,
                        alternatives,
                        hidden,
                        scope,
                        confine,
                        run,
                        cached_only,
                        others,
                        classes,
                        domains,
                        declared,
                        catalogs,
                    )
                    for u in uses
                )
            )
        except Exception as e:  # the check must never break a query that would otherwise run
            _failed("sparql_label_check_failed", e, warn=True)
            return []
        return [o for o in found if o is not None]

    async def _stored(
        self, props: tuple[str, ...], scope: _Key, confine: Confine, run: Run, cached_only: bool
    ) -> tuple[str, ...]:
        """Cache held properties for an hour, missing ones for five minutes. Retain unknowns without caching failure."""

        async def holds(prop: str) -> bool | None:
            key = (*scope, "holds", prop)
            known = True if self._holds.get(key) else (False if self._held_not.get(key) else None)
            if known is not None or cached_only or not SAFE_URI_RE.match(prop):
                return known
            try:
                rows = await asyncio.wait_for(
                    run(confine(f"SELECT ?s WHERE {{ ?s <{prop}> ?o . }} LIMIT 1")[0]),
                    timeout=env_seconds("SERVE_SPARQL_LABEL_EXACT_TIMEOUT_S", 3.0),
                )
            except Exception as e:  # unknown: searched
                _failed("sparql_label_property_check_skipped", e)
                return None
            cache = self._holds if rows else self._held_not
            cache.set(key, True)
            return bool(rows)

        found = await asyncio.gather(*(holds(p) for p in props))
        return tuple(p for p, held in zip(props, found, strict=True) if held is not False)

    async def _lookup(
        self,
        use: LabelUse,
        alternatives: tuple[str, ...],
        hidden: frozenset[str],
        scope: _Key,
        confine: Confine,
        run: Run,
        cached_only: bool,
        others: tuple[str, ...],
        classes: tuple[str, ...],
        domains: Mapping[str, str],
        declared: tuple[str, ...],
        catalogs: bool,
    ) -> _Outcome | None:
        """Return the use and verdict, or None if unchecked. A hit only on another class yields other_class."""
        if use.how == "pattern":  # no name to look up: ask for the name itself (see xpath_regex)
            logger.info("sparql_label_lookup", how=use.how, status="mismatch", reason="pattern")
            return use, "mismatch", (), "pattern"
        props = (use.prop, *alternatives)
        # Authorize before reading or updating shared caches.
        try:
            exact_text, _ = confine(exact_query(use, alternatives))
        except Exception as e:
            _failed("sparql_label_lookup_refused", e)
            return None
        # The grant controls which other label properties can contribute rows.
        key = (
            *scope,
            "label:" + " ".join((use.prop, *declared)),
            "others:" + " ".join(others),
            use.class_iri,
            f"{use.literal}@{use.lang.lower()}",
            f"catalogs:{catalogs}",  # rows found with a catalog are never served to an exact-only lookup
        )
        cached = self._rows.get(key)
        tested_class = use.class_iri or domains.get(use.prop, "")
        catalog_class = use.class_iri or (tested_class if tested_class in classes else "")
        if cached is None:
            if cached_only or self._unknown.get(key):
                return None
            try:
                found_rows = await asyncio.wait_for(
                    run(exact_text), timeout=env_seconds("SERVE_SPARQL_LABEL_EXACT_TIMEOUT_S", 3.0)
                )
                exact = tuple(dict(r) for r in found_rows)
                # the class's catalog too (read once an hour): an exact label may not hide another entity the name
                # stands for (an abbreviation, another spelling)
                primary = any(str(r.get("p") or "") in ("", use.prop) for r in exact)
                catalog = await self._catalog(props, catalog_class, scope, confine, run) if catalogs else None
                found = catalog.matches(use.literal, MAX_MATCHES + 1) if catalog else []
                elsewhere: tuple[dict, ...] | None = ()
                if not primary and others:  # whatever the test: the rows are cached for every use of the name
                    rest = tuple(p for p in others if p not in props)
                    if rest:
                        elsewhere = await self._elsewhere(use, rest, classes, key, confine, run)
                cached = (
                    exact,
                    tuple(found),
                    primary or catalog is not None,
                    elsewhere or (),
                )
            except Exception as e:  # a name that cannot be looked up is not reported: the query runs as written
                _failed("sparql_label_lookup_skipped", e)
                self._unknown.set(key, True)
                return None
            if elsewhere is not None:
                self._rows.set(key, cached)
        exact, scanned, complete, elsewhere = cached
        status, matches, reason = decide(use, exact, scanned, hidden=hidden)
        # Another class holding the name exactly is offered only when the tested class has no candidate as good: no
        # match at all, or only word and spelling look-alikes (tier 2 and up). A same-class abbreviation, other
        # spelling or alternative name is kept. Not for an exclusion or a partial test, which do not name an entity.
        weak = status == "none" or (status in ("mismatch", "ambiguous") and all(m.tier >= 2 for m in matches))
        if weak and not use.negated and not use.partial:
            other = tuple(m for m in elsewhere_matches(elsewhere, classes) if m.cls != tested_class)
            if other:
                status, matches, reason = "mismatch", other, "other_class"
                use = replace(use, class_iri=tested_class)  # the hint names the class the query tested
        if status == "none" and not complete:
            status = "unknown"  # nothing found, but not everything was searched
        logger.info("sparql_label_lookup", how=use.how, status=status, reason=reason, count=len(matches))
        return use, status, matches, reason

    async def _elsewhere(
        self,
        use: LabelUse,
        props: tuple[str, ...],
        classes: tuple[str, ...],
        key: _Key,
        confine: Confine,
        run: Run,
    ) -> tuple[dict, ...] | None:
        """Look up a name on other classes, then fetch its queryable types within a single timeout.

        If either lookup fails, retain the tested class's results and briefly suppress retries.
        """
        failed = (*key, "elsewhere")
        if self._unknown.get(failed):
            return None

        async def read() -> tuple[dict, ...]:
            per = max(1, env_count("SERVE_SPARQL_LOOKUP_BRANCHES_MAX", 96) // max(1, len(name_forms(use))))
            parts = [props[i : i + per] for i in range(0, len(props), per)]
            found = await asyncio.gather(*(run(confine(elsewhere_query(use, part))[0]) for part in parts))
            rows = [dict(r) for part, batch in zip(parts, found, strict=True) for r in batch if r.get("p") in part]
            types_query = elsewhere_types_query((str(r.get("s") or "") for r in rows), classes)
            if types_query is None:
                return ()
            return tuple(with_types(rows, await run(confine(types_query)[0])))

        try:
            return await asyncio.wait_for(read(), timeout=env_seconds("SERVE_SPARQL_ELSEWHERE_TIMEOUT_S", 5.0))
        except Exception as e:  # TimeoutError included: the step's own budget, not the request's, ran out
            _failed("sparql_label_elsewhere_skipped", e)
            self._unknown.set(failed, True)
            return None

    async def stored_values(
        self, tbox: Any, denied: frozenset[str], scope: _Key, confine: Confine, run: Run, most: int
    ) -> dict[tuple[str, str], list[str]]:
        """Return authorized public labels of small, typed properties for the prompt.

        Skip incomplete or unavailable catalogs and reads already in flight. Apply per-value and total character
        budgets, smallest catalogs first, and limit concurrent reads across questions.
        """
        if tbox is None or most <= 0:
            return {}
        labels = label_properties(tbox) - denied - hidden_label_properties(tbox)
        classes = {str(c.get("uri") or "") for c in tbox.classes} - {""}
        wanted = list(
            dict.fromkeys(
                (str(p["uri"]), str(p.get("domain") or ""))
                for p in tbox.properties
                if str(p.get("uri") or "") in labels and str(p.get("domain") or "") in classes
            )
        )

        async def read(prop: str, cls: str) -> LabelCatalog | None:
            async with self._values_gate:  # shared by every question: the source sees at most that many reads
                return await self._catalog((prop,), cls, scope, confine, run, wait=False)

        catalogs = await asyncio.gather(*(read(p, c) for p, c in wanted))
        longest = env_count("SERVE_SPARQL_CONTEXT_VALUE_CHARS", 80)
        budget = env_count("SERVE_SPARQL_CONTEXT_VALUES_CHARS", 4000)
        listed = []
        for (prop, cls), catalog in zip(wanted, catalogs, strict=True):
            values = catalog.labels(prop) if catalog is not None else []
            if 0 < len(values) <= most and all(len(v) <= longest for v in values):
                cost = sum(len(v) + 4 for v in values)  # quotes, comma and space
                listed.append((cost, (prop, cls), values))
        found: dict[tuple[str, str], list[str]] = {}
        for cost, key, values in sorted(listed, key=lambda item: item[0]):
            if cost <= budget:
                budget -= cost
                found[key] = values
        return found

    async def _catalog(
        self,
        props: tuple[str, ...],
        class_iri: str,
        scope: _Key,
        confine: Confine,
        run: Run,
        *,
        wait: bool = True,
    ) -> LabelCatalog | None:
        """Return the class label catalog while fresh. With ``wait=False``, leave any in-flight read to complete."""
        if not class_iri and props[0] in LABEL_PROPERTIES:
            return None  # a generic label property with no class: the catalog would hold every name in the source
        try:
            query = catalog_query(props, class_iri, DEFAULT_MAX_RESULTS)
            text, limit = confine(query)
        except Exception as e:  # confined before the cache is read, as the exact lookup is
            _failed("sparql_label_catalog_refused", e)
            return None
        key = (*scope, "catalog:" + " ".join(props), class_iri)
        cached = self._catalogs.get(key)
        if cached is not None:
            return cached
        if self._too_large.get(key) or self._unknown.get(key):
            return None  # failed a moment ago: the exact lookup only, without waiting out the failure again
        # A cancelled waiter leaves the shared read running to populate the cache.
        pending = self._reads.get(key)
        if pending is not None and not wait:
            return None
        if pending is None:
            pending = asyncio.ensure_future(self._read(key, text, limit, run))
            self._reads[key] = pending
            pending.add_done_callback(lambda _: self._reads.pop(key, None))
        return await asyncio.shield(pending)

    async def _read(self, key: _Key, text: str, limit: int, run: Run) -> LabelCatalog | None:
        try:
            rows = await run(text)
            catalog = await asyncio.to_thread(LabelCatalog.from_rows, rows, limit)
        except Exception as e:  # unreadable: retried soon, not held for the catalog TTL
            _failed("sparql_label_catalog_skipped", e)
            self._unknown.set(key, True)
            return None
        logger.info("sparql_label_catalog", labels=len(catalog), complete=catalog.complete)
        if not catalog.complete:
            self._too_large.set(key, True)
            return None
        self._catalogs.set(key, catalog)
        return catalog
