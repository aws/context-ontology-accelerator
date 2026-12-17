# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The member IRIs a governed graph segment's entity parameter takes, read from the segment's own graph source.

A value parameter typed ``entity`` declares a class, not its values: ``?member :appAffinity ?a . ?a :target ?app``
takes any IRI the graph holds there. The values are read from the parameter's ``entityClass``: its typed nodes
(``?app rdf:type <entityClass>``; with ``SERVE_GRAPH_VALUE_SUBCLASSES`` on, ``rdf:type/rdfs:subClassOf*``, the
subclasses' nodes too), a read the size of the class, not of the facts. Only when that
class holds no typed node (or the parameter declares no class) are they the distinct bindings of the parameter in
the segment's own pattern, its FILTERs dropped: that read walks every member's facts, so on a large graph it is slow,
and it is the fallback. Either
read takes the labels of the node (``rdfs:label``, ``skos:prefLabel``, ``skos:altLabel``, ``skos:hiddenLabel``, or a
predicate named like a label) and runs as a
read-only SELECT per (namespace, segment, parameter), on the view's graph source through its per-source client and the
``SPARQLFirewall`` (one named graph, LIMIT capped, the store's own timeout). ``matcher_catalog`` names each IRI by each
of its labels and its local name: a short form of a value ("EDM") is a ``skos:altLabel`` (or a ``shortLabel``) on its
node, never derived from the name.

A successful read is kept for ``SERVE_GRAPH_VALUE_TTL_S``. A failed or empty one is retried after a delay that starts
at ``SERVE_GRAPH_VALUE_RETRY_BASE_S`` and doubles with each further miss, up to ``SERVE_GRAPH_VALUE_RETRY_MAX_S``, so
a read the source cannot answer in time is not sent again every few seconds. A read that reaches
``SERVE_GRAPH_VALUE_LIMIT`` distinct values binds none, counts as not read, and is logged
(``governed_tier1_value_read_capped``); the matcher's decline names the cap. A re-read that fails keeps serving the
values read before.

The answer is still the EvaluateMetrics route's: this read only lets the matcher recognise a value in a question.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import structlog
from coa_common.constants import GRAPH_BACKED_SUB_TYPES
from coa_common.governed_model.bodies import SparqlBody
from coa_common.governed_model.segments import Segment
from coa_common.governed_model.sparql_text import render_sparql
from coa_common.neptune_endpoints import (
    GRAPH_CLUSTER_CLAIM_ATTR,
    PLATFORM_ENDPOINT_ENV,
    graph_cluster_refusal,
    is_graph_cluster_claim_pk,
    platform_refusal,
)
from coa_common.sparql_config import (
    SparqlConfigurationError,
    SparqlSourceConfig,
    SparqlStore,
    parse_sparql_configuration,
)

from ..clients.neptune import DEFAULT_MAX_RESULTS
from ..clients.sparql_clients import SparqlClientCache
from ..clients.ttl_cache import TtlLruCache
from ..tier2.sparql.firewall import SPARQLFirewall, UnsafeSPARQLError
from ..tier2.sparql.vocabulary import ALT_LABEL_PROPERTIES, LABEL_PROPERTIES, LABEL_SUFFIXES
from ..timeouts import GRAPH_VALUE_TIMEOUT_S, env_count, env_seconds

if TYPE_CHECKING:
    from ..clients.sources_registry import SourcesRegistry
    from ..deadline import Deadline

logger = structlog.get_logger(__name__)

RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
RDFS_SUB_CLASS_OF = "http://www.w3.org/2000/01/rdf-schema#subClassOf"
SKOS_PREF_LABEL = "http://www.w3.org/2004/02/skos/core#prefLabel"
# The label properties a read names outright: rdfs:label, skos:prefLabel and the SKOS alternative names
# (skos:altLabel, skos:hiddenLabel), where a short form of a value is authored. A predicate whose local name ends
# like a label ("shortLabel", "networkName") is read too.
LABEL_PREDICATES: tuple[str, ...] = (*LABEL_PROPERTIES, *ALT_LABEL_PROPERTIES)
LABEL_NAME_PATTERN = "(" + "|".join(LABEL_SUFFIXES) + ")$"  # a predicate's local name ends so: a label property
# The most rows one value read takes: a value has one per label, and a read that fills it is cut short. Its own bound,
# apart from the cap on the queries a model writes (``DEFAULT_MAX_RESULTS``): a customer's classes can have tens of
# thousands of members, and the answer must fit the client's body cap (``sparql_clients.MAX_RESPONSE_BYTES``).
ROW_LIMIT = max(env_count("SERVE_GRAPH_VALUE_ROW_LIMIT", 100_000) or 100_000, DEFAULT_MAX_RESULTS)
# The most distinct values one read binds; a read past it binds none. Below the rows a read may take, so a class of
# exactly this many values, each with a label or two, is read whole.
VALUE_LIMIT = min(env_count("SERVE_GRAPH_VALUE_LIMIT", 50_000) or 50_000, ROW_LIMIT - 1)
VALUE_TTL_S = env_seconds("SERVE_GRAPH_VALUE_TTL_S", 3600.0)
RETRY_BASE_S = env_seconds("SERVE_GRAPH_VALUE_RETRY_BASE_S", 30.0)
RETRY_MAX_S = env_seconds("SERVE_GRAPH_VALUE_RETRY_MAX_S", 1800.0)
# How long after the last successful read its values are still served while re-reads miss.
STALE_TTL_S = env_seconds("SERVE_GRAPH_VALUE_STALE_TTL_S", 14400.0)
SUBCLASSES_ENV = "SERVE_GRAPH_VALUE_SUBCLASSES"  # on: the class read takes subclass members (a path; slower)
FAILED_READ_TTL_S = 30.0  # the governed catalog's own failed-read memory (``governed_route``)
VALUE_CACHE_MAX_SIZE = 256
# Value reads in flight at once, across requests: one full read is a body of tens of MiB and several times that parsed.
MAX_CONCURRENT_READS = max(1, env_count("SERVE_GRAPH_VALUE_MAX_CONCURRENT", 2) or 2)
VALUE_READ_TIMEOUT_S = GRAPH_VALUE_TIMEOUT_S

Rows = tuple[tuple[str, str | None], ...]


@dataclass(frozen=True)
class ValueRead:
    """One segment's entity parameter whose values come from the graph."""

    segment: str
    parameter: str
    query: str  # the segment's pattern: the fallback
    class_query: str | None = None  # the declared class's typed nodes: read first


@dataclass(frozen=True)
class _Entry:
    """One read's outcome: its rows (None: failed), until when it stands, and the misses in a row behind it.

    ``capped``: the last read found more values than the cap. ``stale``: the rows are an earlier read's, kept while a
    re-read misses, until ``succeeded_at`` (the last success) is the stale TTL old; then ``missed`` (the last miss's
    own rows: None failed, () empty or capped) stands instead.
    """

    rows: Rows | None
    until: float
    misses: int
    capped: bool = False
    stale: bool = False
    succeeded_at: float | None = None
    missed: Rows | None = None


@dataclass(frozen=True)
class _Outcome:
    rows: Rows | None  # None: the read failed
    capped: bool = False


def value_reads(segments: Iterable[Segment]) -> list[ValueRead]:
    """The graph segments with exactly one entity parameter bound in their pattern and no declared values."""
    out = []
    for segment in segments:
        body = segment.body
        if not isinstance(body, SparqlBody):
            continue
        bound = {t.o.value for t in body.pattern if t.o.kind == "param"}
        entity = [p for p in segment.parameters if p.type == "entity" and p.name in bound]
        if len(entity) == 1 and not entity[0].allowed_values:
            parameter = entity[0]
            by_class = (
                class_value_query(parameter.name, parameter.entity_class, subclasses=subclasses_enabled())
                if parameter.entity_class
                else None
            )
            out.append(ValueRead(segment.name, parameter.name, value_query(body, parameter.name), by_class))
    return out


def _label(parameter: str) -> str:
    return (
        f"?{parameter} ?labelPredicate ?label . FILTER(isLiteral(?label) && (?labelPredicate IN "
        f"({', '.join(f'<{p}>' for p in LABEL_PREDICATES)}) || "
        f'REGEX(STR(?labelPredicate), "{LABEL_NAME_PATTERN}", "i")))'
    )


def subclasses_enabled() -> bool:
    """Whether the class read also takes the members of the class's subclasses (``SERVE_GRAPH_VALUE_SUBCLASSES``)."""
    return os.environ.get(SUBCLASSES_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def class_value_query(parameter: str, entity_class: str, *, subclasses: bool = False) -> str:
    """The class's members and their labels: the values read first (the class IRI is validated by the model).

    A member is a node typed with the class (``rdf:type``); with ``subclasses``, also one typed with a subclass of it
    (``rdf:type/rdfs:subClassOf*``, the subclass axioms as the source's named graph holds them), a path that is slower
    to evaluate. An untyped node is not a member: it is read only by the fallback, when the class has no member.
    """
    typed = f"<{RDF_TYPE}>/<{RDFS_SUB_CLASS_OF}>*" if subclasses else f"<{RDF_TYPE}>"
    return (
        f"SELECT DISTINCT ?{parameter} ?label WHERE {{ ?{parameter} {typed} <{entity_class}> . "
        f"OPTIONAL {{ {_label(parameter)} }} }} LIMIT {ROW_LIMIT}"
    )


def value_query(body: SparqlBody, parameter: str) -> str:
    """The segment's pattern without its FILTERs, projecting the parameter and its label.

    The label is any literal under rdfs:label, skos:prefLabel, skos:altLabel, skos:hiddenLabel, or a predicate named
    like a label (``ind:genreLabel``, ``ind:networkName``, ``ind:shortLabel``), the names Tier 2 reads
    (``stored_labels.label_properties``). Tier 1 has no T-Box, so the predicate is matched by its local name, as an
    OPTIONAL on the bound member: no predicate list is enumerated.
    """
    pattern = render_sparql(replace(body, filters=(), count=None))
    return (
        f"SELECT DISTINCT ?{parameter} ?label WHERE {{ {pattern} OPTIONAL {{ {_label(parameter)} }} }} "
        f"LIMIT {ROW_LIMIT}"
    )


class GraphValueReader:
    """Reads and caches each segment's entity values from the view's graph source."""

    def __init__(
        self,
        sources_registry: SourcesRegistry,
        *,
        client_cache: SparqlClientCache | None = None,
        firewall: SPARQLFirewall | None = None,
        ttl_s: float = VALUE_TTL_S,
        max_size: int = VALUE_CACHE_MAX_SIZE,
        time_fn: Callable[[], float] = time.monotonic,
        timeout_s: float = VALUE_READ_TIMEOUT_S,
        retry_base_s: float = RETRY_BASE_S,
        retry_max_s: float = RETRY_MAX_S,
        limit: int = VALUE_LIMIT,
        stale_ttl_s: float = STALE_TTL_S,
    ) -> None:
        """Read through the registry's source records; the client cache, firewall, clock and policy are injectable."""
        self._sources = sources_registry
        # ``is None``, not ``or``: the cache defines ``__len__``, so an empty one is falsy.
        self._clients = client_cache if client_cache is not None else SparqlClientCache()
        self._firewall = firewall if firewall is not None else SPARQLFirewall(default_max_results=ROW_LIMIT)
        self._timeout_s = timeout_s
        self._reading = asyncio.Semaphore(MAX_CONCURRENT_READS)
        self._ttl_s = ttl_s
        self._retry_base_s = retry_base_s
        self._retry_max_s = max(retry_max_s, retry_base_s)
        self._limit = max(1, min(limit, ROW_LIMIT - 1))
        self._stale_ttl_s = stale_ttl_s
        self._time = time_fn
        # Each entry carries its own expiry; the cache keeps it past that (twice the longest) so a miss count survives
        # to the next read, and bounds the entries by LRU.
        self._entries: TtlLruCache[tuple[str, ...], _Entry] = TtlLruCache(
            ttl_s=2 * max(ttl_s, self._retry_max_s, stale_ttl_s), max_size=max_size, time_fn=time_fn
        )

    @property
    def client_cache(self) -> SparqlClientCache:
        """The data-endpoint client cache, for closing at shutdown."""
        return self._clients

    def _retry_in(self, misses: int) -> float:
        """The delay before a read that missed ``misses`` times in a row is sent again: doubling, capped."""
        return min(self._retry_base_s * 2.0 ** max(0, misses - 1), self._retry_max_s)

    async def values(
        self, namespace: str, data_source_id: str, reads: Iterable[ValueRead], deadline: Deadline | None = None
    ) -> tuple[dict[str, Rows], bool]:
        """Each read segment's values, and whether every one was read; the due ones are read concurrently.

        A read is due when it was never made or its outcome has lapsed: a success after the value TTL, a failed or
        empty read after its back-off delay. A re-read that misses keeps the earlier values (stale) while it backs off.
        A read with no values that failed or found more than the cap counts as not read. A request whose deadline
        leaves less than the read timeout reads nothing: its cut-short read would say nothing about the source.
        """
        keyed = {_key(namespace, data_source_id, r): r for r in reads}
        now = self._time()
        entries = {k: self._unexpired(namespace, keyed[k], k, self._entries.get(k), now) for k in keyed}
        due = [k for k, e in entries.items() if e is None or now >= e.until]
        short = deadline is not None and deadline.remaining_s() < self._timeout_s
        if due and short:
            logger.info(
                "governed_tier1_value_read_deferred",
                namespace=namespace,
                segments=[keyed[k].segment for k in due],
                remaining_s=deadline.remaining_s() if deadline is not None else None,
            )
        elif due:
            config = await self._config(namespace, data_source_id)
            if config is None:  # a registry read, not a graph read: retried at the base delay, no miss counted
                for key in due:
                    entries[key] = self._next(namespace, keyed[key], entries[key], _Outcome(None), now, graph=False)
                    self._entries.set(key, entries[key])
            else:
                results = await asyncio.gather(
                    *(self._bounded(namespace, data_source_id, config, keyed[k]) for k in due)
                )
                now = self._time()
                for key, outcome in zip(due, results, strict=True):
                    entries[key] = self._next(namespace, keyed[key], entries[key], outcome, now)
                    self._entries.set(key, entries[key])
        complete = all(_read_whole(e) for e in entries.values())
        return {read.segment: _rows_of(entries[key]) for key, read in keyed.items()}, complete

    async def _bounded(
        self, namespace: str, data_source_id: str, config: SparqlSourceConfig, read: ValueRead
    ) -> _Outcome:
        """One read, started once fewer than ``SERVE_GRAPH_VALUE_MAX_CONCURRENT`` are in flight."""
        async with self._reading:
            return await self._read(namespace, data_source_id, config, read, self._timeout_s)

    def _next(
        self,
        namespace: str,
        read: ValueRead,
        previous: _Entry | None,
        outcome: _Outcome,
        now: float,
        *,
        graph: bool = True,
    ) -> _Entry:
        """The entry after a read: a success for the TTL, a miss backed off (keeping earlier values, if any).

        ``graph`` False: no graph read was made (the source record could not be read): retried at the base delay, the
        miss count unchanged.
        """
        if outcome.rows:
            return _Entry(outcome.rows, now + self._ttl_s, 0, succeeded_at=now)
        misses = (previous.misses if previous is not None else 0) + (1 if graph else 0)
        retry_in = self._retry_in(misses) if graph else self._retry_base_s
        succeeded_at = previous.succeeded_at if previous is not None else None
        had_rows = previous is not None and bool(previous.rows)
        stale = had_rows and succeeded_at is not None and now - succeeded_at < self._stale_ttl_s
        if had_rows and not stale:
            self._log_stale_expired(namespace, read, succeeded_at, now)
        rows = previous.rows if stale and previous is not None else outcome.rows
        logger.info(
            "governed_tier1_value_read_backoff",
            namespace=namespace,
            segment=read.segment,
            outcome="no_source"
            if not graph
            else "failed"
            if outcome.rows is None
            else "capped"
            if outcome.capped
            else "empty",
            misses=misses,
            retry_in_s=retry_in,
            stale=stale,
        )
        return _Entry(rows, now + retry_in, misses, outcome.capped, stale, succeeded_at, outcome.rows)

    def _unexpired(
        self, namespace: str, read: ValueRead, key: tuple[str, ...], entry: _Entry | None, now: float
    ) -> _Entry | None:
        """The entry, with stale values past the stale TTL replaced by the last miss's own outcome."""
        if entry is None or not entry.stale or entry.succeeded_at is None:
            return entry
        if now - entry.succeeded_at < self._stale_ttl_s:
            return entry
        self._log_stale_expired(namespace, read, entry.succeeded_at, now)
        expired = replace(entry, rows=entry.missed, stale=False)
        self._entries.set(key, expired)
        return expired

    def _log_stale_expired(self, namespace: str, read: ValueRead, succeeded_at: float | None, now: float) -> None:
        logger.warning(
            "governed_tier1_value_read_stale_expired",
            namespace=namespace,
            segment=read.segment,
            since_success_s=None if succeeded_at is None else round(now - succeeded_at),
            stale_ttl_s=self._stale_ttl_s,
        )

    def notes(self, namespace: str, data_source_id: str, reads: Iterable[ValueRead]) -> dict[str, str]:
        """Why a segment has no values, where the reason is not the source's: its values exceed the cap."""
        out = {}
        for read in reads:
            entry = self._entries.peek(_key(namespace, data_source_id, read))
            if entry is not None and entry.capped and not entry.rows:
                out[read.segment] = f"values for {read.parameter} exceed SERVE_GRAPH_VALUE_LIMIT ({self._limit})"
        return out

    async def _config(self, namespace: str, data_source_id: str) -> SparqlSourceConfig | None:
        """The source's SPARQL configuration, or None when it is not a readable graph source with a named graph."""
        try:
            item = await self._sources.get_source(namespace, data_source_id)
        except Exception as e:  # registry boundary: no source read is no values
            logger.warning("governed_tier1_value_source_failed", namespace=namespace, error=type(e).__name__)
            return None
        if (
            not item
            or item.get("sourceSubType") not in GRAPH_BACKED_SUB_TYPES
            or item.get("queryable") is not True
            or item.get("status") in _LEAVING_STATUSES
        ):
            logger.info("governed_tier1_no_value_source", namespace=namespace, source=data_source_id)
            return None
        try:
            config = parse_sparql_configuration(item.get("configuration"))
        except SparqlConfigurationError as e:
            logger.warning("governed_tier1_no_value_source", namespace=namespace, detail=f"invalid configuration: {e}")
            return None
        refusal = await self._cluster_refusal(item, config)
        if refusal:  # never COA's own catalog cluster, nor one the namespace holds no claim on
            logger.warning("governed_tier1_no_value_source", namespace=namespace, detail=refusal)
            return None
        if not config.data_named_graph:  # read alone, the endpoint's default graph is every graph on it
            logger.warning("governed_tier1_no_value_source", namespace=namespace, detail="declares no named graph")
            return None
        return config

    async def _cluster_refusal(self, item: dict[str, Any], config: SparqlSourceConfig) -> str | None:
        """Why the source's cluster may not be read, as Tier 2's SPARQL strategy decides it, or None."""
        claim_pk = item.get(GRAPH_CLUSTER_CLAIM_ATTR)
        noted = claim_pk if is_graph_cluster_claim_pk(claim_pk) else None
        refusal = platform_refusal(config.host, os.environ.get(PLATFORM_ENDPOINT_ENV, ""), noted)
        if refusal:
            return refusal
        if noted is None:
            return "the source notes no claim on its cluster; verify the source again"
        try:
            claim = await self._sources.get_graph_cluster_claim(noted)
        except Exception as e:  # registry boundary: a claim that cannot be read refuses
            return f"the cluster's claim could not be read ({type(e).__name__})"
        return graph_cluster_refusal(claim, str(item.get("namespaceId", "")))

    async def _read(
        self, namespace: str, data_source_id: str, config: SparqlSourceConfig, read: ValueRead, timeout_s: float
    ) -> _Outcome:
        """The class's members, or the pattern's bindings when the class has none.

        A failed class read does not fall back: the source that could not answer the small read will not answer the
        walk over every member's facts in time either.
        """
        started = self._time()
        paths = [("class", read.class_query)] if read.class_query else []
        paths.append(("fallback" if read.class_query else "pattern", read.query))
        rows: Rows = ()
        for path, query in paths:
            remaining = max(0.0, timeout_s - (self._time() - started))
            bindings = await self._query(namespace, data_source_id, config, read, path, query, remaining)
            if bindings is None:
                return _Outcome(None)
            rows = _rows(bindings, read.parameter)
            distinct = len({iri for iri, _ in rows})
            # Past the cap in values, or rows cut short at the row limit (how many values is then unknown).
            capped = distinct > self._limit or len(bindings) >= ROW_LIMIT
            logger.info(
                "governed_tier1_value_read",
                namespace=namespace,
                segment=read.segment,
                path=path,
                rows=len(bindings),
                values=distinct,
                capped=capped,
                duration_ms=round((self._time() - started) * 1000),
            )
            if capped:
                # Only part of the values: a name shared with a member past the cap would bind the one read, so none
                # binds. Raise SERVE_GRAPH_VALUE_LIMIT to read them all.
                logger.warning(
                    "governed_tier1_value_read_capped",
                    namespace=namespace,
                    segment=read.segment,
                    path=path,
                    cap=self._limit,
                    values=distinct,
                )
                return _Outcome((), capped=True)
            if rows:
                return _Outcome(rows)
        return _Outcome(())

    async def _query(
        self,
        namespace: str,
        data_source_id: str,
        config: SparqlSourceConfig,
        read: ValueRead,
        path: str,
        query: str,
        timeout_s: float,
    ) -> list[dict[str, Any]] | None:
        """One firewall-checked SELECT on the source, bounded by the client's and the store's timeout."""
        # Neptune stops the query itself at the timeout, so a read given up on does not go on loading the store.
        server_ms = max(1, int(timeout_s * 1000)) if config.store == SparqlStore.NEPTUNE else None
        try:
            safe = self._firewall.check(
                query, named_graph=config.data_named_graph, max_results=ROW_LIMIT, query_timeout_ms=server_ms
            )
        except UnsafeSPARQLError as e:  # Tier 1's own query: a refusal is a defect, not a miss
            logger.error(
                "governed_tier1_value_query_refused", namespace=namespace, segment=read.segment, path=path, rule=e.rule
            )
            return None
        started = self._time()
        try:
            with self._clients.lease(namespace, data_source_id, config) as client:
                return await asyncio.wait_for(
                    client.query(safe.sparql, max_results=safe.limit or ROW_LIMIT), timeout=timeout_s
                )
        except Exception as e:  # endpoint boundary: a failed read binds no values
            logger.warning(
                "governed_tier1_value_read_failed",
                namespace=namespace,
                segment=read.segment,
                path=path,
                error=type(e).__name__,
                duration_ms=round((self._time() - started) * 1000),
            )
            return None


# A source being deleted answers nothing (Tier 2's SPARQL strategy refuses the same statuses).
_LEAVING_STATUSES = frozenset({"DELETING", "DELETE_FAILED"})


def _key(namespace: str, data_source_id: str, read: ValueRead) -> tuple[str, ...]:
    """Per (namespace, source, segment, parameter), and the queries themselves, so an edited segment is read afresh."""
    digest = hashlib.sha256(f"{read.class_query or ''}\n{read.query}".encode()).hexdigest()[:16]
    return namespace, data_source_id, read.segment, read.parameter, digest


def _read_whole(entry: _Entry | None) -> bool:
    """Whether the entry stands for a read: values (fresh or stale), or a read that found none, not past the cap."""
    return entry is not None and bool(entry.rows or (entry.rows is not None and not entry.capped))


def _rows_of(entry: _Entry | None) -> Rows:
    return (entry.rows or ()) if entry is not None else ()


def _rows(bindings: list[dict[str, Any]], variable: str) -> Rows:
    pairs = {(str(b[variable]), str(b["label"]) if b.get("label") else None) for b in bindings if b.get(variable)}
    return tuple(sorted(pairs, key=lambda pair: (pair[0], pair[1] or "")))


__all__ = ["GraphValueReader", "ValueRead", "class_value_query", "subclasses_enabled", "value_query", "value_reads"]
