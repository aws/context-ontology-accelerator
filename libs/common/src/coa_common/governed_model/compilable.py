# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the graph engine can load: a write-time check on graph segment bodies.

Create and update check that the graph engine can compile a segment before storing it. Existing records remain
readable. The rules mirror the engine's grammar and body rules, its member anchors included (``anchor_problem``: the
member is the subject of an outgoing triple and never the object of one); the metric-service parity tests exercise the
engine on admitted definitions.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from coa_common.governed_model.bodies import LANG_PREFIX, SparqlBody, Term
from coa_common.governed_model.refusals import UNSUPPORTED_SYNTAX, ModelError
from coa_common.governed_model.segments import Segment
from coa_common.governed_model.sparql_text import ACCEPTED_EXAMPLE, XSD

MAX_GRAPH_TRIPLES = 16
"""The engine's ``MAX_BODY_TRIPLES``: rdflib parses a run of triples recursively."""

_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_FORBIDDEN_IRI = re.compile(r'[\x00-\x20<>"{}|^`\\\x7f\ud800-\udfff]')
_BAD_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_UNRENDERABLE = re.compile(r"[\x00-\x08\x0b-\x1f\ud800-\udfff]")  # render escapes only \n and \t


def _refuse(problem: str, advice: str = "") -> None:
    raise ModelError(
        UNSUPPORTED_SYNTAX,
        f"{problem}, which the graph engine cannot evaluate{'; ' + advice if advice else ''}. For example:\n"
        f"{ACCEPTED_EXAMPLE}",
    )


def _iri(value: str) -> None:
    if not _SCHEME.match(value) or _FORBIDDEN_IRI.search(value) or _BAD_PERCENT.search(value):
        _refuse(f"the IRI <{value}> is not one the graph engine admits")
    try:
        split = urlsplit(value)
    except ValueError:
        _refuse(f"the IRI <{value}> is malformed")
    if not value.split(":", 1)[1] or (split.scheme.lower() in ("http", "https") and not split.netloc):
        _refuse(f"the IRI <{value}> needs a host after {split.scheme}://")


def _term(term: Term) -> None:
    if term.kind == "iri":
        _iri(term.value)
    elif term.kind == "literal" and term.datatype is not None:
        _refuse(_literal_words(term), "use a parameter instead, such as ?score > ?minScore")
    elif term.kind == "literal" and _UNRENDERABLE.search(term.value):
        _refuse("a string literal holds a control character")


def _literal_words(term: Term) -> str:
    shown = term.value if len(term.value) <= 40 else term.value[:40] + "…"
    if term.datatype in (XSD + "integer", XSD + "decimal"):
        return f"the number {shown} is a literal value"
    if term.datatype is not None and term.datatype.startswith(LANG_PREFIX):
        return f"the text {shown!r} has a language tag"
    return f"the value {shown!r} has a datatype"


def _connected(body: SparqlBody) -> bool:
    connected, remaining = {body.member_variable}, list(body.pattern)
    while remaining:
        ready = [t for t in remaining if any(x.kind == "var" and x.value in connected for x in (t.s, t.o))]
        if not ready:
            return False
        for triple in ready:
            connected.update(x.value for x in (triple.s, triple.o) if x.kind == "var")
            remaining.remove(triple)
    return True


def anchor_problem(segment_name: str, body: SparqlBody) -> str | None:
    """Why the engine cannot anchor a graph body on its member variable, or None when it can.

    The engine (``coa_metric_graph.metadata.anchors``) takes a segment's member anchors from the triples whose subject
    is the member variable, and refuses a segment with none or whose member is the object of any triple.
    """
    member = body.member_variable
    outgoing = any(t.s.kind == "var" and t.s.value == member for t in body.pattern)
    incoming = any(t.o.kind == "var" and t.o.value == member for t in body.pattern)
    if outgoing and not incoming:
        return None
    return (
        f"segment {segment_name!r} cannot be used by the graph engine: its member variable ?{member} must be the "
        "subject of an outgoing triple and never the object of one"
    )


def _refuse_count(segment: Segment, threshold: str) -> None:
    """A count threshold compares with a number parameter, and no engine serves one yet: always refused."""
    counted = next((p for p in segment.parameters if p.name == threshold), None)
    if counted is not None and counted.type != "number":
        _refuse(f"the count threshold ?{counted.name} is a {counted.type} parameter; a count compares with a number")
    _refuse(f"segment {segment.name!r} states a count threshold (HAVING); count thresholds are not served yet")


def require_compilable(segment: Segment) -> None:
    """Refuse a graph segment whose body the graph engine cannot load; any other segment passes unchanged."""
    body = segment.body
    if not isinstance(body, SparqlBody):
        return
    if len(body.pattern) > MAX_GRAPH_TRIPLES:
        _refuse(
            f"the body has {len(body.pattern)} triple patterns;"
            f" a graph body holds at most {MAX_GRAPH_TRIPLES} triple patterns"
        )
    for triple in body.pattern:
        if triple.s.kind == "param":
            _refuse(f"the parameter ?{triple.s.value} is the subject of a triple pattern")
        _iri(triple.p)
        _term(triple.s)
        _term(triple.o)
    for comparison in body.filters:
        _term(comparison.value)
    used = {t.value for triple in body.pattern for t in (triple.s, triple.o) if t.kind == "param"}
    used |= {f.value.value for f in body.filters if f.value.kind == "param"}
    used |= {body.count.param} if body.count else set()
    unused = sorted({p.name for p in segment.parameters} - used)
    if unused:
        _refuse(f"the parameters {', '.join('?' + name for name in unused)} are declared but the body never uses them")
    if body.count is not None:
        _refuse_count(segment, body.count.param)
    if not _connected(body):
        _refuse(f"a triple pattern is not connected to ?{body.member_variable} through variables")
    problem = anchor_problem(segment.name, body)
    if problem is not None:
        raise ModelError(UNSUPPORTED_SYNTAX, f"{problem}. For example:\n{ACCEPTED_EXAMPLE}")
