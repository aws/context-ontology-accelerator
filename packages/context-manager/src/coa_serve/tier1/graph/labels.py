# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The value labels graph Tier 1 binds category words to: question surface to (IRI, class, segment).

Values come from the parameter's declared RDF class in the authorized named graph. A complete empty class read
falls back to the segment pattern for sources that do not type their values. Both queries pass through the
SPARQL firewall and share one timeout. Each IRI's local name and optional label are matching surfaces.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import httpx
import structlog
from botocore.exceptions import BotoCoreError
from coa_common.constants import GRAPH_BACKED_SUB_TYPES
from coa_common.governed_model.sparql_text import render_sparql
from coa_common.neptune_endpoints import (
    GRAPH_CLUSTER_CLAIM_ATTR,
    PLATFORM_ENDPOINT_ENV,
    is_graph_cluster_claim_pk,
    platform_refusal,
)
from coa_common.sparql_config import (
    SparqlConfigurationError,
    SparqlSourceConfig,
    SparqlStore,
    parse_sparql_configuration,
)

from ...clients.neptune import NeptuneClientUnavailableError, SPARQLResponseTooLargeError, server_timeout_ms
from ...clients.sources_registry import SourcesRegistry
from ...clients.sparql_clients import SparqlClientCache
from ...clients.ttl_cache import TtlLruCache
from ...deadline import Deadline
from ...tier2.sparql.firewall import SPARQLFirewall, UnsafeSPARQLError
from ...tier2.sql_firewall import column_denylist_for, tables_visible_to
from .catalog import GraphSegment
from .lexicon_en import tokenize

logger = structlog.get_logger(__name__)

RDFS_LABEL = "http://www.w3.org/2000/01/rdf-schema#label"
SKOS_PREF_LABEL = "http://www.w3.org/2004/02/skos/core#prefLabel"
LABEL_LIMIT = 500
CLASS_LIMIT = 2000
LABEL_TTL_S = 900.0
LABEL_CACHE_MAX_SIZE = 256
LABEL_READ_TIMEOUT_S = 5.0
LABEL_FAILURE_TTL_S = 10.0  # retry a transient class lookup after a short wait
PATTERN_FAILURE_TTL_S = 300.0  # wait five minutes before retrying a failed scan of the fact pattern

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

Rows = tuple[tuple[str, str | None], ...]


def value_query(segment: GraphSegment, *, typed: bool = False) -> str:
    """Project the value and label from its declared class or its legacy segment pattern."""
    value = segment.value_name
    triples = replace(segment.body, filters=(), count=None)
    pattern = f"?{value} a <{segment.value_class}> ." if typed else render_sparql(triples)
    limit = CLASS_LIMIT if typed else LABEL_LIMIT
    return (
        f"SELECT DISTINCT ?{value} ?label WHERE {{ {pattern} "
        f"OPTIONAL {{ ?{value} <{RDFS_LABEL}>|<{SKOS_PREF_LABEL}> ?label "
        f'FILTER(lang(?label) = "" || langMatches(lang(?label), "en")) }} }} '
        f"ORDER BY ?{value} ?label LIMIT {limit}"
    )


def local_name(iri: str) -> str:
    """The IRI's last ``#`` or ``/`` segment."""
    return re.split(r"[#/]", iri.rstrip("/#"))[-1]


def name_tokens(name: str) -> tuple[str, ...]:
    """A schema name as question tokens, split at ``_``, ``-`` and camel case (``appAffinity`` -> app, affinity)."""
    return tuple(tokenize(_CAMEL.sub(" ", name)))


def value_surfaces(iri: str, label: str | None) -> set[tuple[str, ...]]:
    """The token sequences a question may name the value with: its split local name, and its label if any."""
    return {surface for surface in (name_tokens(local_name(iri)), tuple(tokenize(label or ""))) if surface}


@dataclass(frozen=True, order=True)
class GraphValue:
    """One instance a segment's value parameter takes, with the segment it was read for."""

    iri: str
    entity_class: str
    segment: str


NO_NAMED_GRAPH = "the namespace's graph source declares no named graph"
SOURCE_UNREADABLE = "the namespace's graph source could not be looked up"
LABEL_QUERY_REFUSED = "the firewall refused graph Tier 1's own label query"
LABEL_READ_FAILED = "the graph source's values could not be read"
GRANT_RESTRICTED = "the caller's table and column grant does not cover the namespace's graph source"
# What a read of the endpoint raises when the endpoint, not our code, failed: transport and HTTP errors, signing
# (botocore), the wait running out, and the client's refusal of an answer that is too large or not JSON.
_ENDPOINT_ERRORS = (
    httpx.HTTPError,
    BotoCoreError,
    TimeoutError,
    NeptuneClientUnavailableError,
    SPARQLResponseTooLargeError,
    json.JSONDecodeError,
)


class _Defect:
    """A read that failed through a defect in our code: no values, and not remembered as the source's failure."""


_DEFECT = _Defect()


@dataclass(frozen=True)
class _QuestionRows:
    """Complete matches for one question after reading an entire large class."""

    rows: Rows


@dataclass(frozen=True)
class _FullPage:
    rows: Rows
    size: int


ReadResult = Rows | _QuestionRows | str | _Defect | None


def _remember_matches(
    rows: Rows, question: tuple[str, ...], witnesses: dict[tuple[str, ...], dict[str, tuple[str, str | None]]]
) -> None:
    """Two distinct identities prove ambiguity; storage grows with question spans, not class size."""
    for iri, label in rows:
        for surface in value_surfaces(iri, label):
            if any(question[i : i + len(surface)] == surface for i in range(len(question) - len(surface) + 1)):
                identities = witnesses.setdefault(surface, {})
                if len(identities) < 2:
                    identities.setdefault(iri, (iri, label))


class LabelIndex:
    """Surface (a token sequence) to every value it names; a surface two classes claim keeps both."""

    def __init__(
        self,
        surfaces: Mapping[tuple[str, ...], frozenset[GraphValue]],
        unread: str = "",
        *,
        missing: tuple[GraphSegment, ...] = (),
    ) -> None:
        """Index ``surfaces``; build it with :meth:`from_rows`. ``unread`` says why no value could be read, if so."""
        self._surfaces = dict(surfaces)
        self._longest = max(map(len, self._surfaces), default=0)
        self.unread = unread
        self.missing = missing
        self.complete = not (missing or unread)

    @classmethod
    def from_rows(
        cls,
        segments: Iterable[GraphSegment],
        rows: Mapping[str, Iterable[tuple[str, str | None]]],
        unread: str = "",
        *,
        missing: tuple[GraphSegment, ...] = (),
    ) -> LabelIndex:
        """Index ``{segment name: [(iri, label or None), ...]}`` for the given segments."""
        surfaces: dict[tuple[str, ...], set[GraphValue]] = {}
        for segment in segments:
            for iri, label in rows.get(segment.name, ()):
                for surface in value_surfaces(iri, label):
                    surfaces.setdefault(surface, set()).add(GraphValue(iri, segment.value_class, segment.name))
        return cls({surface: frozenset(values) for surface, values in surfaces.items()}, unread, missing=missing)

    def values(self) -> frozenset[GraphValue]:
        """Every indexed value."""
        return frozenset(v for values in self._surfaces.values() for v in values)

    def longest(self, tokens: Sequence[str], start: int) -> tuple[int, frozenset[GraphValue]]:
        """The longest surface at ``tokens[start]``: its length and values, or ``(0, frozenset())``."""
        for size in range(min(self._longest, len(tokens) - start), 0, -1):
            values = self._surfaces.get(tuple(tokens[start : start + size]))
            if values:
                return size, values
        return 0, frozenset()


class GraphLabelReader:
    """Reads and caches each segment's values from the namespace's sole verified graph source."""

    def __init__(
        self,
        sources_registry: SourcesRegistry,
        *,
        client_cache: SparqlClientCache | None = None,
        firewall: SPARQLFirewall | None = None,
        ttl_s: float = LABEL_TTL_S,
        max_size: int = LABEL_CACHE_MAX_SIZE,
        time_fn: Callable[[], float] = time.monotonic,
        timeout_s: float = LABEL_READ_TIMEOUT_S,
    ) -> None:
        """Read through the registry's graph source; the client cache, firewall and clock are injectable."""
        self._sources = sources_registry
        # ``is None``, not ``or``: the cache defines ``__len__``, so an empty one is falsy.
        self._clients = client_cache if client_cache is not None else SparqlClientCache()
        self._firewall = firewall if firewall is not None else SPARQLFirewall()
        self._timeout_s = timeout_s
        self._cache: TtlLruCache[tuple[str, ...], Rows] = TtlLruCache(ttl_s=ttl_s, max_size=max_size, time_fn=time_fn)
        # Question-specific witnesses must never displace complete class dictionaries used by other questions.
        self._question_cache: TtlLruCache[tuple[str, ...], Rows] = TtlLruCache(
            ttl_s=ttl_s, max_size=max_size, time_fn=time_fn
        )
        self._failed: TtlLruCache[tuple[str, ...], bool] = TtlLruCache(
            ttl_s=LABEL_FAILURE_TTL_S, max_size=max_size, time_fn=time_fn
        )
        self._failed_patterns: TtlLruCache[tuple[str, ...], bool] = TtlLruCache(
            ttl_s=PATTERN_FAILURE_TTL_S, max_size=max_size, time_fn=time_fn
        )

    @property
    def client_cache(self) -> SparqlClientCache:
        """The data-endpoint client cache, for closing at shutdown."""
        return self._clients

    async def index(
        self,
        namespace: str,
        segments: Iterable[GraphSegment],
        deadline: Deadline | None = None,
        profile: Mapping[str, Any] | None = None,
        *,
        cache_only: bool = False,
        question: str = "",
    ) -> LabelIndex:
        """The values of each segment; a segment that cannot be read has none, and is read again after a short wait.

        Cache-only requests use previously read values after the same source and grant checks.
        The missing segments are read together, each bounded by the read timeout and by what ``deadline`` has left.
        Under a table or column restriction (``profile``) the source is looked up first, and a grant that does not
        cover it reads no values, cached or not.
        """
        selected = [segment for segment in segments if segment.value_parameter is not None]
        restricted = _restricts(profile)
        if not selected and not restricted:
            return LabelIndex.from_rows((), {})
        source = await self._source(namespace)
        if not isinstance(source, tuple):
            reason = source or (GRANT_RESTRICTED if restricted else "")
            return LabelIndex.from_rows((), {}, reason, missing=tuple(selected))
        if restricted and _source_restricted(source[0], profile or {}):
            return LabelIndex.from_rows((), {}, GRANT_RESTRICTED)
        # A source replacement or configuration change invalidates the previous graph's vocabulary.
        source_key = hashlib.sha256(source[1].model_dump_json().encode()).hexdigest()
        keyed = {(*_key(namespace, s), source[0], source_key): s for s in selected}
        terms = tuple(tokenize(question))
        if cache_only:
            return self._cached_index(keyed, terms)
        return await self._populate(namespace, source, keyed, deadline, terms)

    def _cached(self, key: tuple[str, ...], segment: GraphSegment, terms: tuple[str, ...]) -> Rows | None:
        if segment.value_parameter and segment.value_parameter.allowed_values:
            return tuple((iri, None) for iri in segment.value_parameter.allowed_values)
        complete = self._cache.get(key)
        return self._question_cache.get((*key, *terms)) if complete is None and terms else complete

    async def _populate(
        self,
        namespace: str,
        source: tuple[str, SparqlSourceConfig],
        keyed: dict[tuple[str, ...], GraphSegment],
        deadline: Deadline | None,
        terms: tuple[str, ...],
    ) -> LabelIndex:
        uncached = [key for key, segment in keyed.items() if self._cached(key, segment, terms) is None]
        missing = [key for key in uncached if self._failed.get(key) is None]
        unread = ""
        timeout_s = self._timeout_s if deadline is None else min(self._timeout_s, deadline.remaining_s())
        # A segment whose failure is remembered, or that no time is left to read, is a failed read too.
        failed = len(missing) < len(uncached) or (bool(missing) and timeout_s <= 0)
        if timeout_s > 0:
            class_reads: dict[str, asyncio.Task[ReadResult]] = {}
            reads = await asyncio.gather(
                *(self._read(namespace, keyed[key], source, key, timeout_s, class_reads, terms) for key in missing)
            )
            for key, rows in zip(missing, reads, strict=True):
                if isinstance(rows, str):
                    unread = unread or rows
                elif rows is _DEFECT:
                    failed = True
                elif isinstance(rows, _QuestionRows):
                    self._question_cache.set((*key, *terms), rows.rows)
                elif rows is not None:
                    self._cache.set(key, rows)
                else:
                    failed = True
                    # A read one caller's deadline cut short says nothing of the source, so it is not remembered.
                    if timeout_s >= self._timeout_s:
                        self._failed.set(key, True)
        return self._cached_index(keyed, terms, unread, failed=failed)

    def _cached_index(
        self,
        keyed: dict[tuple[str, ...], GraphSegment],
        terms: tuple[str, ...],
        unread: str = "",
        *,
        failed: bool = False,
    ) -> LabelIndex:
        # A successfully empty result is cached. A missing entry leaves a possible competing label unknown.
        rows = {
            segment.name: rows
            for key, segment in keyed.items()
            if (rows := self._cached(key, segment, terms)) is not None
        }
        if failed and not any(rows.values()):
            unread = unread or LABEL_READ_FAILED
        missing = tuple(segment for segment in keyed.values() if segment.name not in rows)
        return LabelIndex.from_rows(keyed.values(), rows, unread, missing=missing)

    async def _source(self, namespace: str) -> tuple[str, SparqlSourceConfig] | str | None:
        """The source to read labels from, or why a graph source can't be read (``NO_NAMED_GRAPH``), or None."""
        try:
            item = await self._sources.find_sole_graph_source(namespace)
        except RuntimeError as e:  # registry outage: no source read is no values, and the decline says so
            logger.warning("graph_tier1_label_source_failed", namespace=namespace, error=type(e).__name__)
            return SOURCE_UNREADABLE
        except Exception as e:  # a defect, not an outage: still no values, but logged as one
            logger.error("graph_tier1_label_source_defect", namespace=namespace, error=type(e).__name__, exc_info=True)
            return SOURCE_UNREADABLE
        if not item or item.get("sourceSubType") not in GRAPH_BACKED_SUB_TYPES or item.get("queryable") is not True:
            logger.info("graph_tier1_no_label_source", namespace=namespace)
            return None
        try:
            config = parse_sparql_configuration(item.get("configuration"))
        except SparqlConfigurationError as e:
            logger.warning("graph_tier1_no_label_source", namespace=namespace, detail=f"invalid configuration: {e}")
            return None
        claim_pk = item.get(GRAPH_CLUSTER_CLAIM_ATTR)
        noted = claim_pk if is_graph_cluster_claim_pk(claim_pk) else None
        refusal = platform_refusal(config.host, os.environ.get(PLATFORM_ENDPOINT_ENV, ""), noted)
        if refusal:  # never COA's own catalog cluster, whatever the record says
            logger.warning("graph_tier1_no_label_source", namespace=namespace, detail=refusal)
            return None
        if not config.data_named_graph:  # read alone, the endpoint's default graph is every graph on it
            logger.warning("graph_tier1_no_label_source", namespace=namespace, detail="declares no named graph")
            return NO_NAMED_GRAPH
        return str(item.get("sourceId") or ""), config

    async def _read(
        self,
        namespace: str,
        segment: GraphSegment,
        source: tuple[str, SparqlSourceConfig],
        key: tuple[str, ...],
        timeout_s: float,
        class_reads: dict[str, asyncio.Task[ReadResult]],
        terms: tuple[str, ...],
    ) -> ReadResult:
        started = time.monotonic()
        # One authorized source, graph and deadline per batch. _query decodes its chosen
        # variable to (IRI, label) pairs, which any segment of that class can reuse.
        read = class_reads.get(segment.value_class)
        if read is None:
            read = asyncio.create_task(self._class_rows(namespace, segment, source, timeout_s, terms))
            class_reads[segment.value_class] = read
        rows = await read
        if rows != ():
            return rows
        remaining = timeout_s - (time.monotonic() - started)
        if remaining <= 0 or self._failed_patterns.get(key):
            return None
        rows = await self._query(namespace, segment, *source, remaining, typed=False)
        if isinstance(rows, _FullPage):
            logger.warning("graph_tier1_label_limit_hit", namespace=namespace, segment=segment.name, limit=rows.size)
            rows = None
        if rows is None and timeout_s >= self._timeout_s:
            self._failed_patterns.set(key, True)
        return rows

    async def _class_rows(
        self,
        namespace: str,
        segment: GraphSegment,
        source: tuple[str, SparqlSourceConfig],
        timeout_s: float,
        terms: tuple[str, ...],
    ) -> ReadResult:
        """Cache a small class whole; for a larger one finish every page before exposing a match."""
        expires = time.monotonic() + timeout_s
        page = await self._query(namespace, segment, *source, timeout_s, typed=True)
        if not isinstance(page, _FullPage):
            return page
        if not terms:
            logger.warning("graph_tier1_label_limit_hit", namespace=namespace, segment=segment.name, limit=page.size)
            return None
        witnesses: dict[tuple[str, ...], dict[str, tuple[str, str | None]]] = {}
        offset = 0
        previous: _FullPage | None = None
        while isinstance(page, _FullPage):
            if page == previous:  # A store ignoring OFFSET cannot prove an unambiguous match.
                return None
            previous = page
            _remember_matches(page.rows, terms, witnesses)
            offset += page.size
            remaining = expires - time.monotonic()
            if remaining <= 0:
                return None
            page = await self._query(namespace, segment, *source, remaining, typed=True, offset=offset)
        if not isinstance(page, tuple):
            return page
        _remember_matches(page, terms, witnesses)
        if time.monotonic() >= expires:
            return None
        return _QuestionRows(tuple(dict.fromkeys(pair for values in witnesses.values() for pair in values.values())))

    async def _query(
        self,
        namespace: str,
        segment: GraphSegment,
        data_source_id: str,
        config: SparqlSourceConfig,
        timeout_s: float,
        *,
        typed: bool,
        offset: int = 0,
    ) -> Rows | _FullPage | str | _Defect | None:
        limit = CLASS_LIMIT if typed else LABEL_LIMIT
        within_ms = max(1, min(server_timeout_ms(), int(timeout_s * 1000)))  # the store stops before the client
        try:
            safe = self._firewall.check(
                value_query(segment, typed=typed) + (f" OFFSET {offset}" if offset else ""),
                named_graph=config.data_named_graph,
                max_results=limit,
                query_timeout_ms=within_ms if config.store == SparqlStore.NEPTUNE else None,
            )
        except UnsafeSPARQLError as e:  # Tier 1's own query: a refusal is a defect, not a miss
            logger.error("graph_tier1_label_query_refused", namespace=namespace, segment=segment.name, rule=e.rule)
            return LABEL_QUERY_REFUSED
        except Exception as e:  # the firewall failing on our own query: the same decline, with its traceback
            logger.error(
                "graph_tier1_label_query_failed",
                namespace=namespace,
                segment=segment.name,
                error=type(e).__name__,
                exc_info=True,
            )
            return LABEL_QUERY_REFUSED
        try:
            lease = self._clients.lease(namespace, data_source_id, config)
            try:
                with lease as client:
                    bindings = await asyncio.wait_for(
                        client.query(safe.sparql, max_results=safe.limit or limit), timeout=timeout_s
                    )
            except _ENDPOINT_ERRORS as e:  # the endpoint failed: no values (index() decides whether to remember it)
                logger.warning(
                    "graph_tier1_label_read_failed", namespace=namespace, segment=segment.name, error=type(e).__name__
                )
                return None
        except Exception as e:  # a defect, not the source: the same decline, logged as one and not remembered
            logger.error(
                "graph_tier1_label_read_defect",
                namespace=namespace,
                segment=segment.name,
                error=type(e).__name__,
                exc_info=True,
            )
            return _DEFECT
        if len(bindings) >= (safe.limit or limit):
            return _FullPage(_rows(bindings, segment.value_name), len(bindings))
        return _rows(bindings, segment.value_name)


def _restricts(profile: Mapping[str, Any] | None) -> bool:
    return bool(profile) and ("tableAllowlist" in profile or "columnDenylist" in profile)


def _source_restricted(source_id: str, profile: Mapping[str, Any]) -> bool:
    """Whether the grant keeps its holder from the graph source, as Tier 2 reads it.

    An allowlist must name the source's id, and any denied name on it restricts the whole source; a restriction that
    cannot be read restricts.
    """
    if profile.get("tableAllowlist") is not None and not tables_visible_to([source_id], dict(profile)):
        return True
    denied = column_denylist_for(source_id, dict(profile))  # keys matched as Tier 2 matches them
    return denied is None or bool(denied)


def _key(namespace: str, segment: GraphSegment) -> tuple[str, ...]:
    """Per (namespace, segment, parameter), and the query itself, so an edited segment is read afresh."""
    digest = hashlib.sha256(value_query(segment).encode()).hexdigest()[:16]
    allowed = segment.value_parameter.allowed_values if segment.value_parameter else ()
    return namespace, segment.name, segment.value_name, segment.value_class, digest, *allowed


def _rows(bindings: list[dict[str, Any]], variable: str) -> Rows:
    pairs = {(str(b[variable]), str(b["label"]) if b.get("label") else None) for b in bindings if b.get(variable)}
    return tuple(sorted(pairs, key=lambda pair: (pair[0], pair[1] or "")))
