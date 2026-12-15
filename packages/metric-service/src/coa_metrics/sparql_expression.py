# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The write-time rules a metric's ``queryBackend`` sets: its expression's language, SQL (the default) or SPARQL.

A traditional metric holds one pre-written query that Tier 1 runs as written. ``queryBackend`` picks the language
and ``dialect`` stays the within-SQL flavour:

* SQL (the default when absent): one or more statements, each naming its SQL dialect, on a SQL source, with a
  ``sourceTable``. The SQL checks apply as before.
* SPARQL: exactly one query, naming no dialect, on a graph (``RDF_SPARQL``) source; ``sourceTable`` is optional.
  The query must be a read query (``SELECT`` or ``ASK``) the serve-time SPARQL firewall, the same gate Tier 2
  direct SPARQL uses, admits. The firewall is checked here with no named graph, so a ``GRAPH`` block or ``FROM``
  clause is refused; at serve time the query is confined to the source's own graph.
"""

from __future__ import annotations

from typing import Any

from coa_common.definition_refusal import Located, pointer
from coa_common.sparql_parse_lock import PARSE_LOCK
from coa_serve.tier2.sparql.firewall import QueryForm, SPARQLFirewall, UnsafeSPARQLError
from rdflib.plugins.sparql.parser import parseQuery, parseUpdate

from coa_metrics.constants import QUERY_BACKEND_SPARQL, QUERY_BACKEND_SQL

SPARQL_ALONE_MESSAGE = (
    "A SPARQL metric (queryBackend SPARQL) carries exactly one query in expression.dialects: it runs one query on "
    "one graph source"
)
SPARQL_DIALECT_MESSAGE = (
    "A SPARQL metric's query names no SQL dialect: drop `dialect`, or send queryBackend SQL for a SQL statement"
)
SPARQL_FRAGMENT_MESSAGE = "A SPARQL metric is one query, not a fragment: send `expression` alone"
SQL_DIALECT_REQUIRED_MESSAGE = (
    "A SQL metric's statement names its SQL dialect (`dialect`); send queryBackend SPARQL for a SPARQL query"
)
SQL_SOURCE_TABLE_MESSAGE = "sourceTable is required for a SQL metric (queryBackend SQL, the default)"

_READ_FORMS = (QueryForm.SELECT, QueryForm.ASK)
_FIREWALL = SPARQLFirewall()
_PARSE_ERROR_CHARS = 200


def backend_of(value: Any) -> str:
    """A ``queryBackend`` value (generated enum, string or None) as ``SQL`` or ``SPARQL``; absent is SQL."""
    raw = getattr(value, "value", value)
    return QUERY_BACKEND_SPARQL if isinstance(raw, str) and raw.strip().upper() == QUERY_BACKEND_SPARQL else (
        QUERY_BACKEND_SQL
    )  # fmt: skip


def body_refusals(
    backend: str, dialects: list[tuple[Any, str]], source_table: str | None, has_fragment: bool
) -> list[Located]:
    """What the body's ``queryBackend`` refuses in it: the first broken rule, or nothing.

    ``dialects`` is the sent ``(dialect, expression)`` pairs, the dialect None when absent.
    """
    if backend == QUERY_BACKEND_SPARQL:
        return _sparql_refusals(dialects, has_fragment)
    for i, (dialect, _) in enumerate(dialects):
        if dialect is None or not str(getattr(dialect, "value", dialect)).strip():
            at = pointer(pointer("/expression/dialects", i), "dialect")
            return [Located("schema_validation", at, "metric.expression.dialect", SQL_DIALECT_REQUIRED_MESSAGE)]
    if not source_table:
        return [Located("schema_validation", "/sourceTable", "metric.source-table", SQL_SOURCE_TABLE_MESSAGE)]
    return []


def _sparql_refusals(dialects: list[tuple[Any, str]], has_fragment: bool) -> list[Located]:
    if has_fragment:
        return [Located("schema_validation", "/fragment", "metric.query-backend", SPARQL_FRAGMENT_MESSAGE)]
    if len(dialects) != 1:
        return [
            Located("schema_validation", "/expression/dialects", "metric.expression.sparql-alone", SPARQL_ALONE_MESSAGE)
        ]
    dialect, query = dialects[0]
    entry = pointer("/expression/dialects", 0)
    if dialect is not None and str(getattr(dialect, "value", dialect)).strip():
        rule = "metric.expression.sparql-dialect"
        return [Located("schema_validation", pointer(entry, "dialect"), rule, SPARQL_DIALECT_MESSAGE)]
    error = sparql_query_error(query)
    if error:
        return [Located("unsupported_syntax", pointer(entry, "expression"), "metric.expression.sparql", error)]
    return []


def sparql_query_error(sparql: str) -> str | None:
    """Why ``sparql`` cannot be a metric's query, or None when it can.

    Refuses a blank query, an update (INSERT, DELETE, DROP, ...), text that does not parse as SPARQL 1.1, anything
    the serve-time SPARQL firewall refuses (``SERVICE``, ``FROM``, ``GRAPH``, engine hints, ...), and any form other
    than ``SELECT`` or ``ASK``.
    """
    text = (sparql or "").strip()
    if not text:
        return "SPARQL query is empty"
    # RDFLib's SPARQL grammar is not thread-safe: every parse here, the firewall's included, holds the lock.
    with PARSE_LOCK:
        return _query_error(text)


def _query_error(text: str) -> str | None:
    try:
        parseQuery(text)
    except Exception as exc:  # rdflib raises pyparsing errors and others: any of them means "not a query"
        if _parses_as_update(text):
            return "SPARQL query is an update (INSERT, DELETE, DROP, ...): a metric's query is a read query"
        detail = str(exc).splitlines()[0][:_PARSE_ERROR_CHARS] if str(exc) else type(exc).__name__
        return f"SPARQL query does not parse as SPARQL 1.1: {detail}"
    try:
        safe = _FIREWALL.check(text)
    except UnsafeSPARQLError as exc:
        return f"SPARQL query is refused by the SPARQL firewall ({exc.rule.value}): {exc}"
    if safe.form not in _READ_FORMS:
        return f"SPARQL query must be a SELECT or an ASK, not {safe.form.name}: Tier 1 answers with a value"
    return None


def _parses_as_update(text: str) -> bool:
    try:
        parseUpdate(text)
    except Exception:  # not an update either
        return False
    return True
