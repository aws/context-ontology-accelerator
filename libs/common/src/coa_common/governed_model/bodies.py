# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Typed bodies, a union keyed by language.

A body is stored as a syntax tree, never as query text. SQL predicate text is only an
authoring syntax, parsed against a finite allow-list grammar (comparisons of a field
with a literal or a parameter, joined by AND). A SPARQL body is a list of typed triple
patterns plus comparison filters, or the triple patterns of a count threshold (``count``). Neither tree has a
subquery node.

``BODY_CODECS`` maps each language member to its (decoder, encoder) pair, so adding a
language adds one entry and leaves every existing document unchanged.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from coa_common.governed_model import _shape
from coa_common.governed_model._values import exact_number, stored_number
from coa_common.governed_model.refusals import (
    SCHEMA_VALIDATION,
    UNSUPPORTED_KIND,
    UNSUPPORTED_SYNTAX,
    ModelError,
)

UNBOUND_VARIABLE = "unbound_variable"
LANG_PREFIX = "urn:coa:lang:"
_LANG_TAG = re.compile(r"^[a-z]+(?:-[a-z0-9]+)*$")
DISCONNECTED_BODY = "disconnected_body"
OPS = {"=": "EQ", "<>": "NE", "!=": "NE", ">": "GT", "<": "LT", ">=": "GTE", "<=": "LTE"}
_RENDER_OPS = {"EQ": "=", "NE": "<>", "GT": ">", "LT": "<", "GTE": ">=", "LTE": "<="}
_TOKEN = re.compile(
    r"\s*(?:(?P<string>'(?:[^']|'')*')|(?P<number>[+-]?(?:\d+(?:\.\d*)?|\.\d+))(?![\w.])"
    r'|(?P<quoted>"[A-Za-z_][A-Za-z0-9_]*")'
    r"|(?P<param>:[A-Za-z_][A-Za-z0-9_]*)|(?P<op><>|!=|>=|<=|=|>|<)|(?P<word>[A-Za-z_][A-Za-z0-9_]*))"
)


@dataclass(frozen=True)
class Param:
    """A reference to a declared parameter."""

    name: str


@dataclass(frozen=True)
class Literal:
    """A typed constant: a string, an exact number or a boolean."""

    value: str | Decimal | bool


@dataclass(frozen=True)
class Comparison:
    """``field op value``."""

    field: str
    op: str
    value: Param | Literal


@dataclass(frozen=True)
class SqlBody:
    """A conjunction of comparisons over the scope dataset's fields."""

    conditions: tuple[Comparison, ...]
    dialect: str | None = None


@dataclass(frozen=True)
class Term:
    """A graph term: ``var``, ``iri``, ``param`` or ``literal`` (with an optional datatype)."""

    kind: str
    value: str
    datatype: str | None = None


@dataclass(frozen=True)
class Triple:
    """One triple pattern with a fixed predicate."""

    s: Term
    p: str
    o: Term


@dataclass(frozen=True)
class GraphFilter:
    """``?var op value``."""

    var: str
    op: str
    value: Term


@dataclass(frozen=True)
class CountTest:
    """``COUNT(DISTINCT ?var) op ?param`` per member over the pattern; a member it never reaches counts 0."""

    var: str
    op: str
    param: str


@dataclass(frozen=True)
class SparqlBody:
    """A basic graph pattern whose members bind ``member_variable``; with ``count``, the members it counts."""

    language_version: str
    member_variable: str
    pattern: tuple[Triple, ...]
    filters: tuple[GraphFilter, ...] = ()
    count: CountTest | None = None


# -- SQL predicate grammar ---------------------------------------------------------------


def _tokens(text: str, *, quoted_columns: bool) -> list[tuple[str, str]]:
    tokens, pos = [], 0
    while pos < len(text.rstrip()):
        match = _TOKEN.match(text, pos)
        if match is None or match.lastgroup is None:
            raise ModelError(UNSUPPORTED_SYNTAX, f"unsupported text at offset {pos}")
        if match.lastgroup == "quoted" and not quoted_columns:
            raise ModelError(UNSUPPORTED_SYNTAX, f"unsupported text at offset {match.start('quoted')}")
        tokens.append((match.lastgroup, match.group(match.lastgroup)))
        pos = match.end()
    return tokens


def _value(kind: str, raw: str) -> Param | Literal:
    if kind == "string":
        return Literal(raw[1:-1].replace("''", "'"))
    if kind == "number":
        return Literal(Decimal(raw))
    if kind == "param":
        return Param(raw[1:])
    if kind == "word" and raw.upper() in ("TRUE", "FALSE"):
        return Literal(raw.upper() == "TRUE")
    raise ModelError(UNSUPPORTED_SYNTAX, f"expected a literal or :parameter, got {raw!r}")


def _comparison(tokens: list[tuple[str, str]]) -> Comparison:
    if len(tokens) != 3 or tokens[0][0] != "word" or tokens[1][0] != "op":
        raise ModelError(UNSUPPORTED_SYNTAX, "expected <field> <comparison> <value>")
    return Comparison(tokens[0][1], OPS[tokens[1][1]], _value(*tokens[2]))


def parse_sql_predicate(text: str, *, quoted_columns: bool = False) -> SqlBody:
    """Parse authoring text such as ``status = 'completed' AND score >= :threshold``."""
    groups: list[list[tuple[str, str]]] = [[]]
    for kind, raw in _tokens(text, quoted_columns=quoted_columns):
        if quoted_columns and kind == "quoted" and not groups[-1]:
            groups[-1].append(("word", raw[1:-1]))
        elif kind == "word" and raw.upper() == "AND":
            groups.append([])
        else:
            groups[-1].append((kind, raw))
    return SqlBody(tuple(_comparison(group) for group in groups))


def _render_value(value: Param | Literal) -> str:
    if isinstance(value, Param):
        return f":{value.name}"
    if isinstance(value.value, bool):
        return "TRUE" if value.value else "FALSE"
    if isinstance(value.value, Decimal):
        return stored_number(value.value)
    return "'" + value.value.replace("'", "''") + "'"


def render_sql(body: SqlBody) -> str:
    """Render the authoring text; parsing it again yields an equal body."""
    return " AND ".join(f"{c.field} {_RENDER_OPS[c.op]} {_render_value(c.value)}" for c in body.conditions)


# -- SQL tree codec ----------------------------------------------------------------------


def _decode_sql_value(value: Any) -> Param | Literal:
    doc = _shape.mapping(value, "comparison.value")
    if len(doc) != 1:
        raise ModelError(SCHEMA_VALIDATION, "comparison.value needs exactly one of param, string, number, boolean")
    ((kind, raw),) = doc.items()
    decoders: dict[str, Callable[[Any], Param | Literal]] = {
        "param": lambda v: Param(_shape.ident(v, "value.param")),
        "string": lambda v: Literal(_shape.text(v, "value.string") if v != "" else ""),
        "number": lambda v: Literal(exact_number(v, "value.number")),
        "boolean": lambda v: Literal(_shape.flag(v, "value.boolean")),
    }
    if kind not in decoders:
        raise ModelError(SCHEMA_VALIDATION, f"comparison.value has unknown member {kind!r}")
    return decoders[kind](raw)


def _decode_comparison(value: Any) -> Comparison:
    doc = _shape.mapping(value, "comparison")
    _shape.members(doc, "comparison", ("field", "op", "value"))
    op = _shape.choice(doc["op"], frozenset(_RENDER_OPS), "comparison.op")
    return Comparison(_shape.ident(doc["field"], "comparison.field"), op, _decode_sql_value(doc["value"]))


def _decode_sql(value: Any) -> SqlBody:
    doc = _shape.mapping(value, "body.sql")
    _shape.members(doc, "body.sql", ("predicate",), ("dialect",))
    dialect = None if "dialect" not in doc else _shape.text(doc["dialect"], "body.sql.dialect")
    predicate = doc["predicate"]
    if isinstance(predicate, str):
        return SqlBody(parse_sql_predicate(predicate).conditions, dialect)
    tree = _shape.mapping(predicate, "body.sql.predicate")
    _shape.members(tree, "body.sql.predicate", ("all",))
    return SqlBody(
        tuple(_decode_comparison(c) for c in _shape.listed(tree["all"], "predicate.all", allow_empty=True)), dialect
    )


def _encode_sql_value(value: Param | Literal) -> dict[str, Any]:
    if isinstance(value, Param):
        return {"param": value.name}
    if isinstance(value.value, bool):
        return {"boolean": value.value}
    if isinstance(value.value, Decimal):
        return {"number": stored_number(value.value)}
    return {"string": value.value}


def _encode_sql(body: SqlBody) -> dict[str, Any]:
    conditions = [{"field": c.field, "op": c.op, "value": _encode_sql_value(c.value)} for c in body.conditions]
    out: dict[str, Any] = {"predicate": {"all": conditions}}
    if body.dialect is not None:
        out["dialect"] = body.dialect
    return {"sql": out}


# -- SPARQL tree codec -------------------------------------------------------------------

_TERM_VALUES: dict[str, Callable[[Any, str], str]] = {
    "var": _shape.ident,
    "param": _shape.ident,
    "iri": _shape.iri,
    "literal": lambda v, where: v if isinstance(v, str) else _shape.text(v, where),
}


def _decode_term(value: Any, where: str) -> Term:
    doc = _shape.mapping(value, where)
    kinds = [k for k in doc if k in _TERM_VALUES]
    if len(kinds) != 1:
        raise ModelError(SCHEMA_VALIDATION, f"{where} needs exactly one of {sorted(_TERM_VALUES)}")
    kind = kinds[0]
    _shape.members(doc, where, (kind,), ("datatype",) if kind == "literal" else ())
    datatype = _shape.iri(doc["datatype"], f"{where}.datatype") if "datatype" in doc else None
    if datatype is not None and datatype.startswith(LANG_PREFIX) and not _LANG_TAG.match(datatype[len(LANG_PREFIX) :]):
        raise ModelError(SCHEMA_VALIDATION, f"{where}.datatype language tag must be lowercase and non-empty")
    return Term(kind, _TERM_VALUES[kind](doc[kind], where), datatype)


def _decode_triple(value: Any) -> Triple:
    doc = _shape.mapping(value, "pattern[]")
    _shape.members(doc, "pattern[]", ("s", "p", "o"))
    return Triple(
        _decode_term(doc["s"], "pattern[].s"), _shape.iri(doc["p"], "pattern[].p"), _decode_term(doc["o"], "o")
    )


def _decode_graph_filter(value: Any) -> GraphFilter:
    doc = _shape.mapping(value, "filters[]")
    _shape.members(doc, "filters[]", ("var", "op", "value"))
    op = _shape.choice(doc["op"], frozenset(_RENDER_OPS), "filters[].op")
    return GraphFilter(_shape.ident(doc["var"], "filters[].var"), op, _decode_term(doc["value"], "filters[].value"))


def _pattern_variables(pattern: tuple[Triple, ...]) -> set[str]:
    return {t.value for triple in pattern for t in (triple.s, triple.o) if t.kind == "var"}


def _decode_count(value: Any, member: str, bound: set[str], filters: tuple[GraphFilter, ...]) -> CountTest:
    doc = _shape.mapping(value, "body.sparql.count")
    _shape.members(doc, "body.sparql.count", ("var", "op", "param"))
    count = CountTest(
        _shape.ident(doc["var"], "count.var"),
        _shape.choice(doc["op"], frozenset(_RENDER_OPS), "count.op"),
        _shape.ident(doc["param"], "count.param"),
    )
    if count.var == member or count.var not in bound:
        raise ModelError(UNBOUND_VARIABLE, f"the counted ?{count.var} must be a pattern variable other than ?{member}")
    if filters:
        raise ModelError(UNSUPPORTED_SYNTAX, "a counted pattern has no FILTER")
    return count


def _decode_sparql(value: Any) -> SparqlBody:
    doc = _shape.mapping(value, "body.sparql")
    _shape.members(doc, "body.sparql", ("languageVersion", "memberVariable", "pattern"), ("filters", "count"))
    pattern = tuple(_decode_triple(t) for t in _shape.listed(doc["pattern"], "body.sparql.pattern"))
    filters = tuple(_decode_graph_filter(f) for f in _shape.listed(doc.get("filters", []), "filters", True))
    member = _shape.ident(doc["memberVariable"], "body.sparql.memberVariable")
    bound = _pattern_variables(pattern)
    if member not in bound:
        raise ModelError(DISCONNECTED_BODY, f"no triple pattern binds ?{member}")
    used = {f.var for f in filters} | {f.value.value for f in filters if f.value.kind == "var"}
    unbound = sorted(used - bound)
    if unbound:
        raise ModelError(UNBOUND_VARIABLE, f"filters use variables no pattern binds: {unbound}")
    version = _shape.choice(doc["languageVersion"], frozenset({"1.1"}), "body.sparql.languageVersion")
    count = _decode_count(doc["count"], member, bound, filters) if "count" in doc else None
    return SparqlBody(version, member, pattern, filters, count)


def _encode_term(term: Term) -> dict[str, Any]:
    out: dict[str, Any] = {term.kind: term.value}
    if term.datatype is not None:
        out["datatype"] = term.datatype
    return out


def _encode_sparql(body: SparqlBody) -> dict[str, Any]:
    out: dict[str, Any] = {
        "languageVersion": body.language_version,
        "memberVariable": body.member_variable,
        "pattern": [{"s": _encode_term(t.s), "p": t.p, "o": _encode_term(t.o)} for t in body.pattern],
    }
    if body.filters:
        out["filters"] = [{"var": f.var, "op": f.op, "value": _encode_term(f.value)} for f in body.filters]
    if body.count is not None:
        out["count"] = {"var": body.count.var, "op": body.count.op, "param": body.count.param}
    return {"sparql": out}


# -- the union ---------------------------------------------------------------------------

Body = SqlBody | SparqlBody
BODY_CODECS: dict[str, tuple[Callable[[Any], Any], Callable[[Any], dict[str, Any]]]] = {
    "sql": (_decode_sql, _encode_sql),
    "sparql": (_decode_sparql, _encode_sparql),
}


def decode_body(value: Any, codecs: Mapping[str, tuple[Callable[[Any], Any], Any]] | None = None) -> Any:
    """Decode the one language member of a body union."""
    doc = _shape.mapping(value, "body")
    if len(doc) != 1:
        raise ModelError(SCHEMA_VALIDATION, f"a body has exactly one language member, not {len(doc)}")
    ((language, member),) = doc.items()
    codec = (codecs if codecs is not None else BODY_CODECS).get(language)
    if codec is None:
        raise ModelError(UNSUPPORTED_KIND, f"body language {language!r} is not implemented")
    return codec[0](member)


BODY_TYPES: dict[type, str] = {SqlBody: "sql", SparqlBody: "sparql"}
"""Body class -> its union member key; a registered language adds its own (languages.registered)."""


def encode_body(body: Any) -> dict[str, Any]:
    """The tagged stored form of a body."""
    return BODY_CODECS[BODY_TYPES[type(body)]][1](body)


def body_parameters(body: Any) -> set[str]:
    """Every parameter name the body references (none for a language without parameters)."""
    if isinstance(body, SqlBody):
        return {c.value.name for c in body.conditions if isinstance(c.value, Param)}
    if not isinstance(body, SparqlBody):
        return set()
    terms = [t for triple in body.pattern for t in (triple.s, triple.o)] + [f.value for f in body.filters]
    return {t.value for t in terms if t.kind == "param"} | ({body.count.param} if body.count else set())


def parameter_operators(body: Any) -> dict[str, set[str]]:
    """Each parameter the body compares, with the comparison operators (``>``, ``>=``, …) it is compared with."""
    if isinstance(body, SqlBody):
        pairs = [(c.value.name, c.op) for c in body.conditions if isinstance(c.value, Param)]
    elif isinstance(body, SparqlBody):
        pairs = [(f.value.value, f.op) for f in body.filters if f.value.kind == "param"]
        pairs += [(body.count.param, body.count.op)] if body.count else []
    else:
        pairs = []
    out: dict[str, set[str]] = {}
    for name, op in pairs:
        out.setdefault(name, set()).add(_RENDER_OPS[op])
    return out


def body_fields(body: Any) -> set[str]:
    """Every scope-dataset field an SQL body compares (a graph body names predicates instead)."""
    return {c.field for c in body.conditions} if isinstance(body, SqlBody) else set()


def body_language(body: Any) -> str:
    """The union member's language key."""
    return BODY_TYPES[type(body)]


_LITERAL_FITS = {
    str: frozenset({"string", "date", "dateTime", "dateTimeStamp", "iri"}),
    Decimal: frozenset({"integer", "decimal", "double"}),
    bool: frozenset({"boolean"}),
}
_PARAMETER_FITS = {
    "number": frozenset({"integer", "decimal", "double"}),
    "enum": frozenset({"string"}),
    "entity": frozenset({"string", "iri"}),
}


def check_comparison_types(segment: Any, dataset: Any) -> None:
    """Every SQL comparison's literal or parameter fits the compared field's datatype (schema_validation)."""
    if not isinstance(segment.body, SqlBody):
        return
    params = {p.name: p.type for p in segment.parameters}
    for c in segment.body.conditions:
        datatype = dataset.field(c.field).datatype
        if isinstance(c.value, Param):
            fits, what = _PARAMETER_FITS[params[c.value.name]], f"{params[c.value.name]} parameter :{c.value.name}"
        else:
            fits, what = _LITERAL_FITS[type(c.value.value)], f"literal {c.value.value!r}"
        if datatype not in fits:
            raise ModelError(SCHEMA_VALIDATION, f"{what} cannot be compared with {c.field} ({datatype})")
