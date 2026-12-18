# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""RDFLib's SPARQL parser, one parse at a time for the whole process.

RDFLib parses with one pyparsing grammar per process, and that grammar is not thread-safe: two threads parsing at
once can corrupt it for the life of the process, whether or not it has parsed before, so a warm-up is not enough. The
local API serves each request on its own thread, so every parse it reaches in this package goes through these
functions, which hold the one process-wide lock (``coa_common.sparql_parse_lock``), shared with metric-service's local
store.

Parsing is slow (pyparsing, tens of milliseconds a query) and the guards parse the same text several times per
request, so query parses and translations are cached by text. A cached result is shared: callers read it and never
change it. Translation changes the parse tree it is given, so ``translated_query`` translates a parse of its own and
never a tree ``parse_query`` returned.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache

from pyparsing import ParseResults
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.parser import parseQuery, parseUpdate
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import Query
from rdflib.term import URIRef

from coa_metric_graph.shared_options import sparql_parse_lock

PARSE_LOCK = sparql_parse_lock.PARSE_LOCK
_CACHED_TEXTS = 4096


@lru_cache(maxsize=_CACHED_TEXTS)
def parse_query(text: str) -> ParseResults:
    """The parse tree of a query text, shared by every caller of the same text."""
    with PARSE_LOCK:
        return parseQuery(text)


def parse_update(text: str) -> CompValue:
    """The parse tree of an update text."""
    with PARSE_LOCK:
        return parseUpdate(text)


@lru_cache(maxsize=_CACHED_TEXTS)
def translated_query(text: str) -> Query:
    """The translated query of a query text, shared by every caller of the same text."""
    with PARSE_LOCK:
        return translateQuery(parseQuery(text))


def prepared_query(text: str, namespaces: Mapping[str, URIRef]) -> Query:
    """A query text parsed and translated under the lock, with ``namespaces`` bound as a dataset's query binds them."""
    with PARSE_LOCK:
        return translateQuery(parseQuery(text), initNs=dict(namespaces))


def query_algebra(text: str) -> CompValue:
    """The translated algebra of a query text."""
    algebra: CompValue = translated_query(text).algebra
    return algebra
