# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Execution on a remote SPARQL engine for the deployed graph route.

Only a final query the execution firewall accepted reaches an engine: guarded() runs check_final_query and issues a
GuardedQuery authenticated over its text and source; an engine sends only a GuardedQuery whose signature holds, checked
by
recheck() just before it is sent. guarded() and select() are not an API: the deployed route calls
deployed.evaluate_graph, which sends only compiler output that passed the structural guards.
The engine returns the SPARQL 1.1 JSON results document, decoded here under the row cap and the 4 MiB cell bound into
the same rows the local operations return. Engine failures become the local path's typed refusals.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from collections.abc import Iterator
from typing import Literal, Protocol

from pydantic import ValidationError

from coa_metric_graph.measure_models import MalformedResult, MeasureCell, MeasureRows, PendingDecision
from coa_metric_graph.models import AdmissionError, QueryCell, QueryRows, Source
from coa_metric_graph.query_firewall import check_final_query
from coa_metric_graph.runtime import MAX_RESULT_BYTES, is_unicode_text

XSD_STRING = "http://www.w3.org/2001/XMLSchema#string"
LANG_STRING = "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString"
Kind = Literal["iri", "literal", "blank", "unbound"]
KINDS: dict[object, Kind] = {"uri": "iri", "literal": "literal", "typed-literal": "literal", "bnode": "blank"}
Cell = tuple[Kind, str | None, str | None]  # kind, value, datatype
UNBOUND: Cell = ("unbound", None, None)
_ISSUED = object()
_SEAL_KEY = secrets.token_bytes(32)  # per process: changing an issued query invalidates its signature


class RowCapExceeded(AdmissionError):
    """The decoder counted more bindings than its configured row budget."""

    def __init__(self, columns: list[str], bindings: list[object], cap: int) -> None:
        """Keep the parsed document available for checking a bounded member sentinel."""
        super().__init__("execution", "resource_limit", f"Query result exceeds {cap} rows")
        self.columns = tuple(columns)
        self.bindings = bindings


class EngineTimeout(Exception):
    """The engine did not answer before the execution deadline."""


class EngineResourceLimit(Exception):
    """The engine refused the query, or its result, for a resource bound."""


class EngineFailure(Exception):
    """Any other engine or transport failure."""


class GuardedQuery:
    """A final query the execution firewall accepted for one source; issued only by guarded()."""

    __slots__ = ("anchored", "dfe", "query", "seal", "source")
    query: str
    source: Source
    seal: bytes
    anchored: bool  # compiled with a segment anchor (the spec's), so the engine may keep the anchor first
    dfe: bool  # compiled in the flat form (the spec's), so the engine may answer it on Neptune's DFE engine

    def __init__(self, query: str, source: Source, token: object, *, anchored: bool = False, dfe: bool = False) -> None:
        """Refuse construction outside guarded()."""
        if token is not _ISSUED:
            raise TypeError("A GuardedQuery is issued only by guarded()")
        object.__setattr__(self, "query", query)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "anchored", anchored)
        object.__setattr__(self, "dfe", dfe)
        object.__setattr__(self, "seal", _sealed(query, source))

    def __setattr__(self, name: str, value: object) -> None:
        """An issued query is immutable."""
        raise AttributeError("A GuardedQuery is immutable")


class RemoteEngine(Protocol):
    """An engine that sends a guarded query and returns its SPARQL 1.1 JSON results document."""

    @property
    def row_cap(self) -> int:
        """The most result rows the engine's answers may hold."""
        ...

    def select(self, query: GuardedQuery, timeout_seconds: float) -> bytes:
        """Return the results document, or raise EngineTimeout, EngineResourceLimit or EngineFailure."""
        ...


def _sealed(query: str, source: Source) -> bytes:
    """The seal over a query's exact text and its source."""
    message = query.encode("utf-8", "surrogatepass") + b"\0" + source.model_dump_json().encode("utf-8")
    return hmac.new(_SEAL_KEY, message, hashlib.sha256).digest()


def guarded(query: str, source: Source, *, anchored: bool = False, dfe: bool = False) -> GuardedQuery:
    """The firewall's acceptance of one final query: read-only SELECT, in scope.

    ``anchored`` is the compiler's own record that the query opens with the spec's segment anchor (never read from the
    query text); it decides whether the engine adds its join-order hint.
    """
    check_final_query(query, source)
    return GuardedQuery(query, source, _ISSUED, anchored=anchored, dfe=dfe)


def recheck(query: object) -> str:
    """The text an engine may send: an issued GuardedQuery whose text the firewall accepts again."""
    if not isinstance(query, GuardedQuery):
        raise AdmissionError("guard", "unsupported_query", "Only a firewall-accepted compiled query is executed")
    if not hmac.compare_digest(query.seal, _sealed(query.query, query.source)):
        raise AdmissionError("guard", "unsupported_query", "The query changed after the firewall accepted it")
    check_final_query(query.query, query.source)
    return query.query


def results_document(body: bytes) -> tuple[list[str], list[object]]:
    """The head variables and the bindings of a SELECT results document."""
    try:
        document = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise MalformedResult("The engine result is not JSON") from None
    head = document.get("head") if isinstance(document, dict) else None
    found = document.get("results") if isinstance(document, dict) else None
    columns = head.get("vars") if isinstance(head, dict) else None
    bindings = found.get("bindings") if isinstance(found, dict) else None
    if not isinstance(columns, list) or not all(isinstance(name, str) for name in columns):
        raise MalformedResult("The engine result has no SELECT variables")
    if not isinstance(bindings, list):
        raise MalformedResult("The engine result has no bindings")
    return columns, bindings


def term_cell(term: object) -> Cell:
    """One bound term as the local operations record it (a plain literal is xsd:string)."""
    if not isinstance(term, dict) or not isinstance(term.get("type"), str):
        raise MalformedResult("A result cell is not an RDF term")
    kind = KINDS.get(term["type"])
    value = term.get("value")
    if kind is None or not isinstance(value, str):
        raise MalformedResult("A result cell is not an RDF term")
    if kind != "literal":
        return kind, value, None
    datatype = LANG_STRING if term.get("xml:lang") else term.get("datatype", XSD_STRING)
    if not isinstance(datatype, str):
        raise MalformedResult("A literal's datatype is not an IRI")
    return "literal", value, datatype


def decoded(body: bytes, row_cap: int) -> tuple[tuple[str, ...], list[list[Cell]]]:
    """Every row by column (an absent variable is unbound), within the row cap and the cell byte bound."""
    columns, bindings = results_document(body)
    if len(bindings) > row_cap:
        raise RowCapExceeded(columns, bindings, row_cap)
    return tuple(columns), list(binding_rows(tuple(columns), bindings))


def binding_rows(columns: tuple[str, ...], bindings: list[object]) -> Iterator[list[Cell]]:
    """Decode one row at a time within the document's cumulative cell byte budget."""
    budget = MAX_RESULT_BYTES
    for binding in bindings:
        if not isinstance(binding, dict):
            raise MalformedResult("A result row is not a binding")
        row = [term_cell(binding[name]) if name in binding else UNBOUND for name in columns]
        texts = [value or "" for _, value, _ in row]
        if not all(is_unicode_text(text) for text in texts):
            raise AdmissionError("execution", "invalid_member", "A result cell is not a valid Unicode string")
        budget -= sum(len(text.encode("utf-8")) for text in texts)
        if budget < 0:
            raise AdmissionError("execution", "resource_limit", "Query result exceeds 4 MiB")
        yield row


def executed(
    query: str, source: Source, engine: RemoteEngine, *, anchored: bool = False, dfe: bool = False
) -> tuple[tuple[str, ...], list[list[Cell]]]:
    """One answer execution of a guarded query under the source's deadline, as typed refusals on failure."""
    sent = guarded(query, source, anchored=anchored, dfe=dfe)
    try:
        body = engine.select(sent, source.timeout_seconds)
    except EngineTimeout:
        raise AdmissionError("execution", "timeout", "The configured execution deadline expired") from None
    except EngineResourceLimit as error:
        raise AdmissionError("execution", "resource_limit", f"The engine refused a resource bound ({error})") from None
    except EngineFailure as error:  # an engine failure is a typed refusal, pending its public code (engine_error)
        raise PendingDecision("execution", "PD-B6", f"The query engine failed ({error})") from None
    return decoded(body, engine.row_cap)


def engine_rows(query: str, source: Source, engine: RemoteEngine) -> QueryRows:
    """A members/count read's rows from the engine."""
    columns, rows = executed(query, source, engine)
    try:
        return QueryRows(
            columns=columns,
            rows=tuple(tuple(QueryCell(kind=k, value=v or "", datatype=d) for k, v, d in row) for row in rows),
        )
    except ValidationError:
        raise MalformedResult("The engine result does not match the result model") from None


def engine_measure_rows(
    query: str, source: Source, engine: RemoteEngine, *, anchored: bool = False, dfe: bool = False
) -> MeasureRows:
    """A measure read's rows from the engine, unbound cells kept; ``anchored``/``dfe``: the spec's anchor/flat form."""
    columns, rows = executed(query, source, engine, anchored=anchored, dfe=dfe)
    try:
        return MeasureRows(
            columns=columns,
            rows=tuple(tuple(MeasureCell(kind=k, value=v, datatype=d) for k, v, d in row) for row in rows),
        )
    except ValidationError:
        raise MalformedResult("The engine result does not match the result model") from None
