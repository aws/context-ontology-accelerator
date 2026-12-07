# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Safety controls for running user-authored SHACL and SPARQL.

Rule definitions are pasted or imported by stewards and then executed by
pyshacl and rdflib's SPARQL engine on every query. Two independent layers keep
that safe:

1. **Engine guards** (:func:`install_engine_guards`). The SPARQL engine cannot
   reach the network: ``SERVICE`` raises and ``FROM <url>`` no longer loads a
   remote graph. User regexes (``sh:pattern`` and SPARQL ``REGEX``/``REPLACE``)
   match through RE2, which runs in linear time, so no pattern can backtrack
   catastrophically. These hold even if a screen below is bypassed.
2. **Allowlist screen** (:func:`screen_shapes_graph`). A shapes graph may use
   only SHACL Core, plain ``sh:sparql`` constraints and ``sh:SPARQLRule``
   (CONSTRUCT) / ``sh:TripleRule`` inference rules. Every embedded query is
   parsed (with its declared prefixes) and its algebra is checked against an
   allowlist of operators and functions. Anything else, including a query that
   cannot be parsed, is refused. Queries are size-capped, may not contain the
   constructs SHACL forbids in pre-bound queries (MINUS, VALUES, SERVICE,
   re-binding a pre-bound variable), may not build cartesian products, and are
   capped in triple patterns. Used at the write boundary and again when serve
   loads a published artifact.

pyshacl's own pre-bound-query check scans query text with backtracking Python
regexes, once per focus node; :func:`install_engine_guards` replaces it with a
linear token scan (:func:`prebound_violation`) that enforces the same rules.

:func:`check_pattern` is the shared pattern check (RE2 compile + length bound)
used when a rule is created, updated, imported or published.
"""

from __future__ import annotations

import functools
import re
import threading
from collections.abc import Iterable
from typing import Any

import re2
import structlog
from rdflib import RDF, BNode, Graph, Literal, Namespace, URIRef
from rdflib.namespace import OWL, XSD

logger = structlog.get_logger(__name__)

SH = Namespace("http://www.w3.org/ns/shacl#")
_SH_NS = str(SH)

# ── Patterns ──────────────────────────────────────────────────────────────

MAX_PATTERN_LENGTH = 512

# Python ``re`` flag bits the shimmed call sites pass, mapped to RE2 inline flags.
_FLAG_LETTERS = ((re.IGNORECASE, "i"), (re.MULTILINE, "m"), (re.DOTALL, "s"))
_SUPPORTED_FLAG_BITS = re.IGNORECASE | re.MULTILINE | re.DOTALL | re.UNICODE

_RE2_OPTIONS = re2.Options()
_RE2_OPTIONS.log_errors = False


class PatternError(ValueError):
    """A pattern RE2 cannot run (or one over the length bound)."""


def _with_inline_flags(pattern: str, flags: int) -> str:
    if flags & ~_SUPPORTED_FLAG_BITS:
        raise PatternError(f"unsupported regex flags: {flags}")
    letters = "".join(letter for bit, letter in _FLAG_LETTERS if flags & bit)
    return f"(?{letters}){pattern}" if letters else pattern


class _Re2Pattern:
    """A compiled RE2 pattern that accepts ``str`` subclasses such as rdflib ``Literal``."""

    __slots__ = ("_compiled", "pattern")

    def __init__(self, compiled: Any, pattern: str) -> None:
        self._compiled = compiled
        self.pattern = pattern

    def search(self, string: str) -> Any:
        return self._compiled.search(str(string))

    def match(self, string: str) -> Any:
        return self._compiled.match(str(string))

    def fullmatch(self, string: str) -> Any:
        return self._compiled.fullmatch(str(string))

    def sub(self, repl: str, string: str, count: int = 0) -> str:
        return self._compiled.sub(str(repl), str(string), count)


@functools.lru_cache(maxsize=1024)
def _compile_re2(pattern: str, flags: int) -> _Re2Pattern:
    try:
        compiled = re2.compile(_with_inline_flags(pattern, flags), options=_RE2_OPTIONS)
    except re2.error as e:
        raise PatternError(_re2_reason(e)) from e
    return _Re2Pattern(compiled, pattern)


def _re2_reason(e: Exception) -> str:
    raw = e.args[0] if e.args else ""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    if "invalid escape sequence: \\" in text and any(c.isdigit() for c in text.rsplit("\\", 1)[-1][:1]):
        return "backreferences are not supported"
    if "invalid perl operator: (?=" in text or "invalid perl operator: (?!" in text or "(?<" in text:
        return "lookahead and lookbehind are not supported"
    return text or "invalid regular expression"


class _Re2Module:
    """RE2-backed stand-in for the ``re`` module.

    Covers what pyshacl's ``sh:pattern`` and rdflib's ``REGEX``/``REPLACE`` call.
    """

    I = IGNORECASE = re.IGNORECASE  # noqa: E741 — mirrors the stdlib names
    M = MULTILINE = re.MULTILINE
    S = DOTALL = re.DOTALL
    U = UNICODE = re.UNICODE
    error = PatternError

    @staticmethod
    def compile(pattern: str, flags: int = 0) -> Any:
        return _compile_re2(str(pattern), int(flags))

    # rdflib passes ``Literal`` (a ``str`` subclass) values; RE2 rebuilds results
    # with the argument's type, so every text argument is coerced to plain ``str``.

    @staticmethod
    def search(pattern: str, string: str, flags: int = 0) -> Any:
        return _compile_re2(str(pattern), int(flags)).search(str(string))

    @staticmethod
    def match(pattern: str, string: str, flags: int = 0) -> Any:
        return _compile_re2(str(pattern), int(flags)).match(str(string))

    @staticmethod
    def fullmatch(pattern: str, string: str, flags: int = 0) -> Any:
        return _compile_re2(str(pattern), int(flags)).fullmatch(str(string))

    @staticmethod
    def sub(pattern: str, repl: str, string: str, count: int = 0, flags: int = 0) -> str:
        return _compile_re2(str(pattern), int(flags)).sub(str(repl), str(string), count)


RE2_MODULE = _Re2Module()


def check_pattern(pattern: object) -> str | None:
    """Return a readable reason ``pattern`` cannot be used, or None when it can.

    A usable pattern is a non-empty string of at most :data:`MAX_PATTERN_LENGTH`
    characters that RE2 compiles. RE2 has no backreferences or lookaround; such
    patterns are refused with that reason.
    """
    if not isinstance(pattern, str) or not pattern:
        return "the pattern is empty"
    if len(pattern) > MAX_PATTERN_LENGTH:
        return f"the pattern is longer than {MAX_PATTERN_LENGTH} characters"
    try:
        _compile_re2(pattern, 0)
    except PatternError as e:
        return str(e)
    return None


# ── Engine guards ─────────────────────────────────────────────────────────


class SparqlEgressBlockedError(RuntimeError):
    """A SPARQL query tried to reach another endpoint."""


def _refuse_service(ctx: object, part: object) -> None:
    raise SparqlEgressBlockedError("SPARQL SERVICE is disabled")


_GUARDS_INSTALLED = False
# rdflib's own SERVICE evaluator, kept so tests can prove the guard is what stops egress.
STOCK_EVAL_SERVICE: Any = None


class _LiteralReplacementRe:
    """The ``re`` module, except that ``sub`` treats its replacement as plain text.

    pyshacl fills ``{$var}`` placeholders in a ``sh:message`` with ``re.sub``,
    passing the bound value (row data) as the replacement template, so a
    backslash in the data raised ``re.error`` and stopped validation.
    """

    def __getattr__(self, name: str) -> Any:
        return getattr(re, name)

    @staticmethod
    def sub(pattern: Any, repl: Any, string: str, count: int = 0, flags: int = 0) -> str:
        if isinstance(repl, str):
            text = repl
            return re.sub(pattern, lambda _m: text, string, count=count, flags=flags)
        return re.sub(pattern, repl, string, count=count, flags=flags)


LITERAL_REPLACEMENT_RE = _LiteralReplacementRe()


def _check_invalid_sparql(
    self: Any, sparql_text: str, valuenode: object = None, extravars: Iterable[str] | None = None
) -> bool:
    """Linear stand-in for pyshacl's ``SPARQLQueryHelper.check_invalid_sparql``."""
    from pyshacl.errors import ValidationFailure

    prebound = {"this", "shapesGraph", "currentShape"}
    if valuenode is not None:
        prebound.add("value")
    prebound.update(extravars or ())
    reason = prebound_violation(sparql_text, prebound)
    if reason:
        raise ValidationFailure(reason)
    return True


# rdflib's SPARQL grammar is a pyparsing expression, and pyparsing works out each
# parse action's call signature the first time that action runs, by trial calls
# that are not thread-safe. Two parses that first reach the same action at once
# can leave it with the wrong signature for the life of the process, and every
# later parse through it raises TypeError. Which actions a parse reaches depends
# on the query, so a warm-up parse cannot reach them all; every parse of the two
# grammars is therefore made under one lock. A parse takes milliseconds.
_PARSE_LOCK = threading.Lock()
_parser_ready = False


def _serialized_parse(parse: Any) -> Any:
    @functools.wraps(parse)
    def run(*args: Any, **kwargs: Any) -> Any:
        with _PARSE_LOCK:
            return parse(*args, **kwargs)

    run.coa_serialized = True  # type: ignore[attr-defined]
    return run


def _grammars() -> tuple[Any, ...]:
    from rdflib.plugins.sparql import parser as rdflib_parser

    return (rdflib_parser.Query, rdflib_parser.UpdateUnit)


def install_engine_guards() -> None:
    """Make rdflib's SPARQL engine network-free and route user regexes through RE2.

    ponytail: process-wide module patches, applied once at import of
    ``coa_common.shacl``. The upgrade path is a sandboxed validator process with
    no network, or upstream hooks in pyshacl/rdflib for the regex engine.
    """
    global _GUARDS_INSTALLED, STOCK_EVAL_SERVICE
    if _GUARDS_INSTALLED:
        return
    import pyshacl.constraints.constraint_component as pyshacl_component
    import pyshacl.constraints.core.string_based_constraints as pyshacl_strings
    import rdflib.plugins.sparql as rdflib_sparql
    import rdflib.plugins.sparql.evaluate as rdflib_evaluate
    import rdflib.plugins.sparql.operators as rdflib_operators
    from pyshacl.helper.sparql_query_helper import SPARQLQueryHelper

    rdflib_sparql.SPARQL_LOAD_GRAPHS = False
    STOCK_EVAL_SERVICE = rdflib_evaluate.evalServiceQuery
    rdflib_evaluate.evalServiceQuery = _refuse_service
    # setattr, not assignment: the attributes are typed as the stdlib module.
    setattr(pyshacl_strings, "re", RE2_MODULE)  # noqa: B010
    setattr(rdflib_operators, "re", RE2_MODULE)  # noqa: B010
    setattr(pyshacl_component, "re", LITERAL_REPLACEMENT_RE)  # noqa: B010
    setattr(SPARQLQueryHelper, "check_invalid_sparql", _check_invalid_sparql)  # noqa: B010
    for grammar in _grammars():
        # An instance attribute, so every caller of the grammar is covered,
        # including modules that imported parseQuery / prepareQuery before this ran.
        grammar.parse_string = _serialized_parse(grammar.parse_string)
    _GUARDS_INSTALLED = True


def engine_guards_active() -> bool:
    """True when every guard :func:`install_engine_guards` sets is still in place."""
    import pyshacl.constraints.constraint_component as pyshacl_component
    import pyshacl.constraints.core.string_based_constraints as pyshacl_strings
    import rdflib.plugins.sparql as rdflib_sparql
    import rdflib.plugins.sparql.evaluate as rdflib_evaluate
    import rdflib.plugins.sparql.operators as rdflib_operators
    from pyshacl.helper.sparql_query_helper import SPARQLQueryHelper

    return (
        rdflib_sparql.SPARQL_LOAD_GRAPHS is False
        and rdflib_evaluate.evalServiceQuery is _refuse_service
        and pyshacl_strings.re is RE2_MODULE
        and rdflib_operators.re is RE2_MODULE
        and pyshacl_component.re is LITERAL_REPLACEMENT_RE
        and SPARQLQueryHelper.__dict__.get("check_invalid_sparql") is _check_invalid_sparql
        and all(getattr(g.__dict__.get("parse_string"), "coa_serialized", False) for g in _grammars())
    )


# ── Allowlist screen ──────────────────────────────────────────────────────


class UnsafeShapesError(ValueError):
    """A shapes graph uses a construct outside the allowlist."""


_ALLOWED_SH_PREDICATES: frozenset[str] = frozenset(
    _SH_NS + local
    for local in (
        # standard targets
        "targetClass",
        "targetNode",
        "targetSubjectsOf",
        "targetObjectsOf",
        # paths
        "path",
        "alternativePath",
        "inversePath",
        "zeroOrMorePath",
        "oneOrMorePath",
        "zeroOrOnePath",
        # Core constraint components
        "datatype",
        "class",
        "nodeKind",
        "minCount",
        "maxCount",
        "minInclusive",
        "maxInclusive",
        "minExclusive",
        "maxExclusive",
        "minLength",
        "maxLength",
        "pattern",
        "flags",
        "languageIn",
        "uniqueLang",
        "equals",
        "disjoint",
        "lessThan",
        "lessThanOrEquals",
        "not",
        "and",
        "or",
        "xone",
        "node",
        "property",
        "qualifiedValueShape",
        "qualifiedMinCount",
        "qualifiedMaxCount",
        "qualifiedValueShapesDisjoint",
        "closed",
        "ignoredProperties",
        "hasValue",
        "in",
        # metadata
        "name",
        "description",
        "message",
        "severity",
        "deactivated",
        "order",
        "group",
        "defaultValue",
        # SPARQL constraints and SHACL-AF rules
        "sparql",
        "select",
        "ask",
        "prefixes",
        "declare",
        "prefix",
        "namespace",
        "rule",
        "construct",
        "condition",
        "subject",
        "predicate",
        "object",
    )
)

_ALLOWED_SH_TYPES: frozenset[str] = frozenset(
    _SH_NS + local
    for local in ("NodeShape", "PropertyShape", "SPARQLConstraint", "SPARQLRule", "TripleRule", "PropertyGroup")
)

# SHACL IRIs that may appear as plain values (node kinds, severities, sh:this).
_ALLOWED_SH_VALUES: frozenset[str] = frozenset(
    _SH_NS + local
    for local in (
        "IRI",
        "Literal",
        "BlankNode",
        "BlankNodeOrIRI",
        "BlankNodeOrLiteral",
        "IRIOrLiteral",
        "Violation",
        "Warning",
        "Info",
        "this",
    )
)

# Non-SHACL predicates that are not inert metadata.
_DENIED_PREDICATES: frozenset[URIRef] = frozenset({OWL.imports})

_ALLOWED_FLAG_CHARS = frozenset("ims")

# SPARQL algebra (and the untranslated EXISTS / sub-pattern) node names a rule
# body may use. Built-in functions (``Builtin_*``) and aggregates
# (``Aggregate_*``) are allowed by prefix: rdflib names only the standard SPARQL
# ones that way; an extension function is a ``Function`` node, checked below.
_ALLOWED_ALGEBRA_NODES: frozenset[str] = frozenset(
    {
        "SelectQuery",
        "AskQuery",
        "ConstructQuery",
        "Project",
        "BGP",
        "Filter",
        "TrueFilter",
        "Extend",
        "Join",
        "LeftJoin",
        "Union",
        "Group",
        "AggregateJoin",
        "OrderBy",
        "OrderCondition",
        "Slice",
        "Distinct",
        "Reduced",
        "ToMultiSet",
        "GroupGraphPatternSub",
        "TriplesBlock",
        "OptionalGraphPattern",
        "GroupOrUnionGraphPattern",
        "Bind",
        "SubSelect",
        "RelationalExpression",
        "ConditionalAndExpression",
        "ConditionalOrExpression",
        "AdditiveExpression",
        "MultiplicativeExpression",
        "UnaryNot",
        "UnaryMinus",
        "UnaryPlus",
        "Function",
    }
)
_ALLOWED_ALGEBRA_PREFIXES = ("Builtin_", "Aggregate_")
_XSD_NS = str(XSD)
_QUERY_FORM = {SH.select: "SelectQuery", SH.ask: "AskQuery", SH.construct: "ConstructQuery"}

# Size and cost bounds for one embedded query. Parsing costs grow with length,
# and pyshacl runs constraint queries once per focus node.
MAX_QUERY_BYTES = 16 * 1024
MAX_QUERY_LINES = 400
MAX_TRIPLE_PATTERNS = 32

# Characters RFC 3987 does not allow in an IRI. rdflib accepts them through
# \u escapes, and pyshacl writes the sh:path IRI into query text unescaped.
_IRI_FORBIDDEN = frozenset('<>"{}|\\^`') | {chr(c) for c in range(0x21)}

# Variables pyshacl may pre-bind; a query may not re-bind them with AS.
_PREBOUND_VARS = frozenset({"this", "value", "PATH", "currentShape", "shapesGraph"})

# Linear tokenizer (RE2) for the pre-bound check: string literals, IRIs and
# comments are single tokens, so keywords inside them are ignored.
_SPARQL_TOKEN = re2.compile(
    r"\'\'\'(?s:.)*?\'\'\'|\"\"\"(?s:.)*?\"\"\"|'(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\""
    r"|<[^<>\"{}|^`\\\x00-\x20]*>|#[^\n]*|[$?][A-Za-z_][A-Za-z0-9_]*"
    r"|[A-Za-z_][A-Za-z0-9_.\-]*:[A-Za-z0-9_.\-]*|:[A-Za-z0-9_.\-]+|[A-Za-z_][A-Za-z0-9_]*|\S",
    options=_RE2_OPTIONS,
)
_PATH_VAR = re2.compile(r"[$?]PATH\b", options=_RE2_OPTIONS)


def prebound_violation(text: str, prebound: Iterable[str] = _PREBOUND_VARS) -> str | None:
    """Why ``text`` breaks SHACL's rules for pre-bound queries, or None.

    SHACL forbids MINUS, VALUES and SERVICE in these queries, re-binding a
    pre-bound variable with ``AS``, and a nested SELECT that does not project
    ``$this`` (or uses ``SELECT *``). The scan is linear in the query length.
    """
    bound = set(prebound)
    tokens = [m.group(0) for m in _SPARQL_TOKEN.finditer(text)]
    depth = 0
    for i, tok in enumerate(tokens):
        word = tok.upper()
        if tok == "{":
            depth += 1
        elif tok == "}":
            depth -= 1
        elif word == "MINUS":
            return "A SPARQL Constraint must not contain a MINUS clause."
        elif word == "VALUES":
            return "A SPARQL Constraint must not contain a VALUES clause."
        elif word == "SERVICE":
            return "A SPARQL Constraint must not contain a federated query (SERVICE)."
        elif word == "AS" and i + 1 < len(tokens) and tokens[i + 1][:1] in "$?" and tokens[i + 1][1:] in bound:
            return f"Cannot use AS to re-bind potentially pre-bound variables such as {tokens[i + 1][1:]}"
        elif word == "SELECT" and depth > 0:
            projected: set[str] = set()
            for nxt in tokens[i + 1 :]:
                if nxt == "{" or nxt.upper() == "WHERE":
                    break
                if nxt == "*":
                    return "Using 'SELECT *' in a nested SELECT query does not select potentially pre-bound variables."
                if nxt[:1] in "$?":
                    projected.add(nxt[1:])
            if "this" in bound and "this" not in projected:
                return "All potentially pre-bound variables must be selected from a nested SELECT query."
    return None


def _local(term: object) -> str:
    text = str(term)
    return "sh:" + text[len(_SH_NS) :] if text.startswith(_SH_NS) else text


def _bad_iri(term: object) -> bool:
    return isinstance(term, URIRef) and any(c in _IRI_FORBIDDEN for c in str(term))


def _check_terms(g: Graph) -> None:
    for s, p, o in g:
        datatype = o.datatype if isinstance(o, Literal) else None
        if _bad_iri(s) or _bad_iri(p) or _bad_iri(o) or _bad_iri(datatype):
            raise UnsafeShapesError("an IRI in a rule contains characters IRIs may not contain")
        if isinstance(s, URIRef) and str(s).startswith(_SH_NS):
            raise UnsafeShapesError(f"{_local(s)} cannot be redefined in a rule")
        if p in _DENIED_PREDICATES:
            raise UnsafeShapesError(f"{p.n3(g.namespace_manager)} is not allowed in a rule")
        if str(p).startswith(_SH_NS) and str(p) not in _ALLOWED_SH_PREDICATES:
            raise UnsafeShapesError(f"{_local(p)} is not allowed in a rule")
        if isinstance(o, URIRef) and str(o).startswith(_SH_NS):
            allowed = _ALLOWED_SH_TYPES if p == RDF.type else _ALLOWED_SH_VALUES
            if str(o) not in allowed:
                raise UnsafeShapesError(f"{_local(o)} is not allowed in a rule")


def _one(g: Graph, node: Any, pred: URIRef) -> list:
    return list(g.objects(node, pred))


def _check_placement(g: Graph) -> None:
    sparql_nodes = set(g.objects(predicate=SH.sparql))
    rule_nodes = set(g.objects(predicate=SH.rule))
    sparql_rules = {n for n in rule_nodes if (n, RDF.type, SH.SPARQLRule) in g}
    triple_rules = {n for n in rule_nodes if (n, RDF.type, SH.TripleRule) in g}

    if rule_nodes - sparql_rules - triple_rules:
        raise UnsafeShapesError("a sh:rule must be a sh:SPARQLRule or a sh:TripleRule")
    for node in sparql_nodes:
        bodies = _one(g, node, SH.select) + _one(g, node, SH.ask)
        if len(bodies) != 1 or _one(g, node, SH.construct):
            raise UnsafeShapesError("a sh:sparql constraint needs exactly one sh:select or sh:ask query")
    for node in sparql_rules:
        if len(_one(g, node, SH.construct)) != 1 or _one(g, node, SH.select) or _one(g, node, SH.ask):
            raise UnsafeShapesError("a sh:SPARQLRule needs exactly one sh:construct query")
    for node in triple_rules:
        if not all(_one(g, node, p) for p in (SH.subject, SH.predicate, SH.object)):
            raise UnsafeShapesError("a sh:TripleRule needs sh:subject, sh:predicate and sh:object")

    for pred, owners in ((SH.select, sparql_nodes), (SH.ask, sparql_nodes), (SH.construct, sparql_rules)):
        for subj in g.subjects(pred, None):
            if subj not in owners:
                raise UnsafeShapesError(
                    f"{_local(pred)} is only allowed inside a sh:sparql constraint or sh:SPARQLRule"
                )
    for pred in (SH.subject, SH.predicate, SH.object):
        for subj in g.subjects(pred, None):
            if subj not in triple_rules:
                raise UnsafeShapesError(f"{_local(pred)} is only allowed inside a sh:TripleRule")


# A prefix name (SPARQL PN_PREFIX, ASCII subset) and an absolute IRI.
_PREFIX_NAME = re2.compile(r"[A-Za-z]([A-Za-z0-9_.\-]*[A-Za-z0-9_\-])?", options=_RE2_OPTIONS)
_ABSOLUTE_IRI = re2.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:.+", options=_RE2_OPTIONS)


def _check_prefix_declarations(g: Graph) -> None:
    """Every ``sh:declare`` must bind a plain prefix name to an absolute IRI, one IRI per name.

    pyshacl writes each declaration into the query text as ``PREFIX p: <ns>``, so
    a namespace holding ``>`` or a newline would add query text of its own. And
    pyshacl merges the declarations of every ``owl:Ontology`` in the graph, so a
    name bound to two IRIs would be resolved in an arbitrary order.
    """
    bound: dict[str, str] = {}
    for decl in g.objects(predicate=SH.declare):
        for prefix in g.objects(decl, SH.prefix):
            if not _PREFIX_NAME.fullmatch(str(prefix)):
                raise UnsafeShapesError("a sh:prefix must be a plain prefix name")
            for ns in g.objects(decl, SH.namespace):
                text = str(ns)
                if not _ABSOLUTE_IRI.fullmatch(text) or any(c in _IRI_FORBIDDEN for c in text):
                    raise UnsafeShapesError(f"the namespace declared for prefix {str(prefix)!r} is not an absolute IRI")
                if bound.setdefault(str(prefix), text) != text:
                    raise UnsafeShapesError(f"prefix {str(prefix)!r} is declared with two different namespaces")


def _query_prefixes(g: Graph, node: Any) -> dict[str, str]:
    """The prefixes pyshacl will give the query on ``node``, assembled by pyshacl's own code.

    The screen must parse exactly the text pyshacl will run: with any other
    prefix set, a prefixed name can resolve to a different IRI (for example an
    allowed ``xsd:`` function) in the screen than at run time.
    """
    from types import SimpleNamespace

    from pyshacl.errors import ConstraintLoadError
    from pyshacl.helper.sparql_query_helper import SPARQLQueryHelper

    helper = SPARQLQueryHelper(None, node, "")
    helper._shape = SimpleNamespace(sg=SimpleNamespace(graph=g))  # noqa: SLF001 - collect_prefixes reads shape.sg.graph
    try:
        helper.collect_prefixes()
    except ConstraintLoadError as e:
        raise UnsafeShapesError(f"a rule's prefix declarations are not valid: {e.args[0]}") from e
    return {str(p): str(ns) for p, ns in helper.prefixes.items()}


def _walk_algebra(node: object, seen: set[int]) -> None:
    from rdflib.plugins.sparql.parserutils import CompValue

    if id(node) in seen:
        return
    if isinstance(node, CompValue):
        seen.add(id(node))
        name = node.name
        if name not in _ALLOWED_ALGEBRA_NODES and not name.startswith(_ALLOWED_ALGEBRA_PREFIXES):
            if name == "ServiceGraphPattern":
                raise UnsafeShapesError("SERVICE (SPARQL federation) is not allowed in a rule")
            if name == "DatasetClause":
                raise UnsafeShapesError("FROM / FROM NAMED is not allowed in a rule")
            raise UnsafeShapesError(f"the SPARQL operation {name} is not allowed in a rule")
        if name == "Function" and not str(node.get("iri") or "").startswith(_XSD_NS):
            raise UnsafeShapesError(f"the SPARQL function <{node.get('iri')}> is not allowed in a rule")
        if name in ("Builtin_REGEX", "Builtin_REPLACE"):
            _check_regex_operand(node)
        for value in node.values():
            _walk_algebra(value, seen)
    elif isinstance(node, dict):
        for value in node.values():
            _walk_algebra(value, seen)
    elif isinstance(node, (list, tuple, set, frozenset)):
        for value in node:
            _walk_algebra(value, seen)


def _check_regex_operand(node: Any) -> None:
    pattern = node.get("pattern")
    if isinstance(pattern, Literal):
        reason = check_pattern(str(pattern))
        if reason:
            raise UnsafeShapesError(f"a REGEX pattern in a rule cannot be used: {reason}")
    flags = node.get("flags")
    if isinstance(flags, Literal) and set(str(flags)) - _ALLOWED_FLAG_CHARS:
        raise UnsafeShapesError("REGEX flags other than i, m and s are not allowed in a rule")


def warm_sparql_parser() -> None:
    """Make the process's first SPARQL parse now; later calls return at once.

    Called at service startup so the parse actions' one-time setup (see
    :func:`_serialized_parse`) happens before any request runs.
    """
    global _parser_ready  # noqa: PLW0603 - one process-wide flag
    if _parser_ready:
        return
    install_engine_guards()
    from rdflib.plugins.sparql.algebra import translateQuery
    from rdflib.plugins.sparql.parser import parseQuery, parseUpdate

    translateQuery(parseQuery("PREFIX ex: <urn:x:> SELECT ?s WHERE { ?s ex:p/ex:q* ?o OPTIONAL { ?o ?p ?v } }"))
    parseUpdate("INSERT DATA { <urn:x:s> <urn:x:p> <urn:x:o> }")
    _parser_ready = True


def screen_query(text: str, prefixes: dict[str, str], form: str) -> None:
    """Parse one embedded query and check its algebra; raise on anything outside the allowlist."""
    from rdflib.plugins.sparql.algebra import translateQuery
    from rdflib.plugins.sparql.parser import parseQuery

    if len(text.encode("utf-8")) > MAX_QUERY_BYTES or text.count("\n") >= MAX_QUERY_LINES:
        raise UnsafeShapesError(f"a rule query may be at most {MAX_QUERY_BYTES // 1024} KB and {MAX_QUERY_LINES} lines")
    if reason := prebound_violation(text):
        raise UnsafeShapesError(f"a rule query is not allowed: {reason}")
    preamble = "".join(f"PREFIX {p}: <{ns}>\n" for p, ns in prefixes.items())
    try:
        algebra = translateQuery(parseQuery(preamble + text)).algebra
    except Exception as e:  # noqa: BLE001 — rdflib raises several parser types
        raise UnsafeShapesError(
            f"a rule query could not be parsed ({type(e).__name__}); only read-only queries are allowed"
        ) from e
    if algebra.name != form:
        raise UnsafeShapesError(f"expected a {form.removesuffix('Query').upper()} query in this position")
    _walk_algebra(algebra, set())
    _check_query_cost(algebra)


def _triple_patterns(node: object, out: list[tuple], seen: set[int]) -> None:
    """Collect every triple pattern matched by a query (the WHERE side, not CONSTRUCT templates)."""
    from rdflib.plugins.sparql.parserutils import CompValue

    if id(node) in seen:
        return
    if isinstance(node, CompValue):
        seen.add(id(node))
        if node.name in ("BGP", "TriplesBlock"):
            out.extend(node.get("triples") or [])
        for key, value in node.items():
            if key != "template":
                _triple_patterns(value, out, seen)
    elif isinstance(node, dict):
        for value in node.values():
            _triple_patterns(value, out, seen)
    elif isinstance(node, (list, tuple, set, frozenset)):
        for value in node:
            _triple_patterns(value, out, seen)


# Variables bound before the query runs, so a path that starts or ends at one is
# walked from a single node.
_BOUND_AT_START = frozenset({"this", "value"})


def _path_iris(path: object, out: list[object]) -> None:
    from rdflib.paths import AlternativePath, InvPath, MulPath, NegatedPath, SequencePath

    if isinstance(path, (SequencePath, AlternativePath)):
        for part in path.args:
            _path_iris(part, out)
    elif isinstance(path, InvPath):
        _path_iris(path.arg, out)
    elif isinstance(path, MulPath):
        _path_iris(path.path, out)
    elif isinstance(path, NegatedPath):
        out.extend(path.args)
    else:
        out.append(path)


def _repeats(path: object) -> bool:
    """True when ``path`` has a ``*`` or ``+`` anywhere in it."""
    from rdflib.paths import AlternativePath, InvPath, MulPath, SequencePath

    if isinstance(path, MulPath):
        return path.mod in ("*", "+") or _repeats(path.path)
    if isinstance(path, (SequencePath, AlternativePath)):
        return any(_repeats(part) for part in path.args)
    if isinstance(path, InvPath):
        return _repeats(path.arg)
    return False


def _anchored(term: object) -> bool:
    from rdflib.term import Variable

    return not isinstance(term, Variable) or str(term) in _BOUND_AT_START


def _check_paths(triples: list[tuple]) -> None:
    """Refuse property paths with unusable IRIs, and repetition the engine cannot bound.

    A ``*`` / ``+`` path is evaluated as a transitive closure. With neither end
    bound (``$this``, ``$value`` or a constant) that closure covers the whole
    data graph for every focus node, and a repetition nested inside another
    multiplies it again.
    """
    from rdflib.paths import AlternativePath, InvPath, MulPath, Path, SequencePath

    def nested_repeat(path: object, inside: bool) -> bool:
        if isinstance(path, MulPath):
            repeats = path.mod in ("*", "+")
            return (repeats and inside) or nested_repeat(path.path, inside or repeats)
        if isinstance(path, (SequencePath, AlternativePath)):
            return any(nested_repeat(part, inside) for part in path.args)
        if isinstance(path, InvPath):
            return nested_repeat(path.arg, inside)
        return False

    for triple in triples:
        for term in triple:
            iris: list[object] = []
            if isinstance(term, Path):
                _path_iris(term, iris)
            else:
                iris.append(term)
            if any(_bad_iri(iri) for iri in iris):
                raise UnsafeShapesError("an IRI in a rule query contains characters IRIs may not contain")
        subject, predicate, obj = triple
        if not isinstance(predicate, Path):
            continue
        if nested_repeat(predicate, False):
            raise UnsafeShapesError("a rule query may not repeat a property path inside another repetition")
        if _repeats(predicate) and not (_anchored(subject) or _anchored(obj)):
            raise UnsafeShapesError(
                "a repeated property path (* or +) in a rule query must start or end at $this, $value or a constant"
            )


class _Scope:
    """Connected groups of triple patterns in one variable scope, by union-find over variables."""

    def __init__(self) -> None:
        self.parent: dict[object, object] = {}
        self.with_patterns: set[object] = set()

    def find(self, v: object) -> object:
        while self.parent.setdefault(v, v) != v:
            self.parent[v] = self.parent[self.parent[v]]
            v = self.parent[v]
        return v

    def group(self, variables: Iterable[object], *, pattern: bool) -> None:
        """Join ``variables`` into one group (a triple pattern's terms, or a subquery's projection)."""
        variables = list(variables)
        if not variables:
            if pattern:
                # A pattern with no variable is a constant lookup: its own group.
                key = object()
                self.parent[key] = key
                self.with_patterns.add(key)
            return
        for other in variables[1:]:
            self.parent[self.find(other)] = self.find(variables[0])
        if pattern:
            self.with_patterns.add(variables[0])

    def groups(self) -> int:
        return len({self.find(v) for v in self.with_patterns})


def _scope_vars(node: object) -> list[object]:
    from rdflib.term import Variable

    return [t for t in node if isinstance(t, Variable)] if isinstance(node, (list, tuple)) else []


def _fill_scope(node: object, scope: _Scope) -> None:
    """Add ``node``'s patterns to ``scope``; a subquery or MINUS is checked as a scope of its own.

    OPTIONAL and EXISTS see the variables of the enclosing group, so their
    patterns join it by name. A subquery shows only its projected variables, so
    it joins the enclosing group through those alone. MINUS is evaluated on its
    own and never extends the solutions it filters.
    """
    from rdflib.plugins.sparql.parserutils import CompValue

    if isinstance(node, CompValue):
        name = node.name
        if name in ("BGP", "TriplesBlock"):
            for triple in node.get("triples") or []:
                scope.group(_scope_vars(triple), pattern=True)
            return
        if name in ("ToMultiSet", "SubSelect"):
            inner = node.get("p") if name == "ToMultiSet" else node
            _check_scope(inner)
            # Only projected variables its own patterns bind can join it to the
            # enclosing group; one it projects unbound joins nothing.
            inner_triples: list[tuple] = []
            _triple_patterns(inner, inner_triples, set())
            bound = {v for triple in inner_triples for v in _scope_vars(triple)}
            projected = (inner.get("PV") if isinstance(inner, CompValue) else None) or []
            scope.group([v for v in projected if v in bound], pattern=True)
            return
        if name == "Minus":
            _fill_scope(node.get("p"), scope)
            _check_scope(node.get("p2"))
            return
        if name == "Extend":
            _fill_scope(node.get("p"), scope)
            from rdflib.term import Variable

            used: list[object] = []
            _collect_vars(node.get("expr"), used)
            scope.group([node.get("var"), *[v for v in used if isinstance(v, Variable)]], pattern=False)
            return
        for key, value in node.items():
            if key not in ("template", "_vars", "PV", "_extra", "var"):
                _fill_scope(value, scope)
    elif isinstance(node, dict):
        for value in node.values():
            _fill_scope(value, scope)
    elif isinstance(node, (list, tuple, set, frozenset)):
        for value in node:
            _fill_scope(value, scope)


def _collect_vars(node: object, out: list[object]) -> None:
    from rdflib.plugins.sparql.parserutils import CompValue
    from rdflib.term import Variable

    if isinstance(node, Variable):
        out.append(node)
    elif isinstance(node, CompValue):
        for key, value in node.items():
            if key != "_vars":
                _collect_vars(value, out)
    elif isinstance(node, (list, tuple, set, frozenset)):
        for value in node:
            _collect_vars(value, out)


def _check_scope(node: object) -> None:
    scope = _Scope()
    _fill_scope(node, scope)
    if scope.groups() > 1:
        raise UnsafeShapesError("a rule query joins groups of patterns that share no variable (a cartesian product)")


def _check_query_cost(algebra: object) -> None:
    """Refuse queries whose matching cost multiplies: too many patterns, unbounded paths, or a cartesian product."""
    triples: list[tuple] = []
    _triple_patterns(algebra, triples, set())
    if len(triples) > MAX_TRIPLE_PATTERNS:
        raise UnsafeShapesError(f"a rule query may have at most {MAX_TRIPLE_PATTERNS} triple patterns")
    _check_paths(triples)
    _check_scope(algebra)


def _owners_have_path(g: Graph, node: Any) -> bool:
    """True when every shape that owns this query node declares a sh:path."""
    owners = list(g.subjects(SH.sparql, node)) + list(g.subjects(SH.rule, node))
    return bool(owners) and all((owner, SH.path, None) in g for owner in owners)


def _check_queries(g: Graph) -> None:
    _check_prefix_declarations(g)
    for pred, form in _QUERY_FORM.items():
        for node, body in g.subject_objects(pred):
            if not isinstance(body, Literal):
                raise UnsafeShapesError(f"{_local(pred)} must be a query string")
            if _PATH_VAR.search(str(body)) and not _owners_have_path(g, node):
                raise UnsafeShapesError("$PATH may only be used in a query on a shape that has a sh:path")
            screen_query(str(body), _query_prefixes(g, node), form)


def _plain_string(term: object) -> bool:
    return isinstance(term, Literal) and term.language is None and term.datatype in (None, XSD.string)


def _check_patterns(g: Graph) -> None:
    for pred in (SH.pattern, SH.flags):
        for value in g.objects(predicate=pred):
            if not _plain_string(value):
                raise UnsafeShapesError(f"{_local(pred)} must be a plain string")
    for pattern in g.objects(predicate=SH.pattern):
        reason = check_pattern(str(pattern))
        if reason:
            raise UnsafeShapesError(f"sh:pattern {str(pattern)!r} cannot be used: {reason}")
    for flags in g.objects(predicate=SH.flags):
        if set(str(flags)) - _ALLOWED_FLAG_CHARS:
            raise UnsafeShapesError("sh:flags other than i, m and s are not allowed")


def ensure_query_prefixes(g: Graph) -> None:
    """Attach a synthesized ``sh:prefixes`` to every embedded query node lacking one.

    pyshacl parses a ``sh:select`` / ``sh:ask`` / ``sh:construct`` query with ONLY
    the prefixes declared through ``sh:prefixes`` + ``sh:declare``; the Turtle
    document's own ``@prefix`` lines are not visible to it, so a prefixed term in
    a query without a declaration raises ``Unknown namespace prefix``. This
    derives the declaration from the graph's own bindings. The write-time screen,
    the publish trial load and serve all call this one function, so a rule that
    is accepted at one stage is accepted at the others.

    Covers ``sh:sparql`` constraints, ``sh:SPARQLRule`` bodies and ``sh:condition``
    shapes (which carry ``sh:sparql``). Idempotent: a node that already has
    ``sh:prefixes`` is untouched, and the default (empty) prefix is skipped
    because ``sh:prefix`` needs a non-empty name.
    """
    nodes = {n for pred in _QUERY_FORM for n in g.subjects(pred, None) if next(g.objects(n, SH.prefixes), None) is None}
    if not nodes:
        return
    decl = BNode()
    g.add((decl, RDF.type, OWL.Ontology))
    declared = False
    for prefix, ns in g.namespaces():
        if not prefix:
            continue
        pn = BNode()
        g.add((decl, SH.declare, pn))
        g.add((pn, SH.prefix, Literal(prefix)))
        g.add((pn, SH.namespace, Literal(str(ns), datatype=XSD.anyURI)))
        declared = True
    if not declared:
        return
    for node in nodes:
        g.add((node, SH.prefixes, decl))


def screen_shapes_graph(g: Graph) -> None:
    """Raise :class:`UnsafeShapesError` unless every construct in ``g`` is allowed."""
    _check_terms(g)
    _check_placement(g)
    _check_patterns(g)
    _check_queries(g)


def screen_shapes_turtle(turtle: str) -> Graph:
    """Parse ``turtle`` and screen it; return the parsed graph.

    Raises :class:`UnsafeShapesError` for an unsafe construct and ``ValueError``
    for text that is not valid Turtle.
    """
    g = Graph()
    try:
        g.parse(data=turtle, format="turtle")
    except Exception as e:  # noqa: BLE001 — rdflib raises several parser types
        detail = str(e).strip() or type(e).__name__
        raise ValueError(f"invalid SHACL/Turtle: {detail}") from e
    ensure_query_prefixes(g)
    screen_shapes_graph(g)
    return g


def blank_node_safe_merge(turtles: Iterable[str]) -> Graph:
    """Parse each document into its own graph and merge them.

    Each parse gets fresh blank nodes, so two pastes that both use ``_:b0`` stay
    separate instead of collapsing into one node (which is what parsing the
    concatenated text would do).
    """
    merged = Graph()
    merged.bind("sh", SH)
    for text in turtles:
        part = Graph()
        part.parse(data=text, format="turtle")
        bound = {p for p, _ in merged.namespaces()}
        for prefix, ns in part.namespaces():
            if prefix and prefix not in bound:
                merged.bind(prefix, ns)
        for triple in part:
            merged.add(triple)
    return merged


# Installed at import so the engine guards (no SPARQL network access, RE2 for user
# regexes) are up before any rule runs: every validator-core path reaches safety,
# directly (runtime_validator, shape_source) or via runtime_validator (plugins).
# install_engine_guards() is idempotent.
install_engine_guards()
