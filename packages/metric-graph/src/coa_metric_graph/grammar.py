# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Parse the deliberately small positive graph-pattern grammar."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast

from rdflib import Literal as RdfLiteral
from rdflib import URIRef
from rdflib.namespace import XSD

from coa_metric_graph.models import AdmissionError, Body, Comparison, Condition, Count, Term, Triple
from coa_metric_graph.values import (
    decimal_text,
    decimal_token,
    decimal_value,
    string_literal,
    unicode_string,
    valid_iri,
)

_TOKEN = re.compile(
    r"(?P<space>\s+)|(?P<variable>\?[A-Za-z_][A-Za-z0-9_]*)"
    r'|(?P<iri><[^<>\s]+>)|(?P<string>"(?:[^"\\\r\n]|\\.)*")'
    r"|(?P<number>[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
    r"|(?P<operator>>=|<=|!=|=|>|<)|(?P<punctuation>[().{}])|(?P<keyword>[A-Za-z_][A-Za-z0-9_]*)"
)
_OPERATORS = {"=", "!=", "<", "<=", ">", ">="}
Op = Literal["=", "!=", "<", "<=", ">", ">="]
MAX_BODY_TRIPLES = 16  # two composed bodies form one run of triples, which rdflib parses recursively


@dataclass(frozen=True)
class Token:
    """A lexical token that cannot mix a variable with literal data."""

    kind: str
    text: str
    offset: int = 0


class BodyRuleError(AdmissionError):
    """A body that parses but breaks a named grammar rule."""

    def __init__(self, code: str, message: str, rule: str) -> None:
        """Construct the definition-stage refusal and keep the rule's identifier."""
        super().__init__("definition", code, message)
        self.rule = rule


class BodySyntaxError(AdmissionError):
    """A refusal at a character offset of the body text, so the author sees where."""

    def __init__(self, code: str, message: str, offset: int) -> None:
        """Construct the definition-stage refusal and keep its offset."""
        super().__init__("definition", code, message)
        self.offset = offset


def tokenize(text: str) -> tuple[Token, ...]:
    """Lex only admitted tokens and reject every unconsumed character."""
    tokens: list[Token] = []
    offset = 0
    while offset < len(text):
        match = _TOKEN.match(text, offset)
        if match is None:
            raise BodySyntaxError("unsupported_syntax", "Unsupported graph-pattern syntax", offset)
        kind = match.lastgroup
        if kind is not None and kind != "space":
            tokens.append(Token(kind, match.group(), match.start()))
        offset = match.end()
    return tuple(tokens)


def token_term(token: Token) -> Term:
    """Convert a scalar lexical token into a validated RDF/variable node."""
    if token.kind == "variable":
        return Term(kind="variable", value=token.text[1:])
    if token.kind == "iri":
        return Term(kind="iri", value=valid_iri(token.text[1:-1]))
    if token.kind == "number":
        value = decimal_value(decimal_token(token.text, stage="definition"), stage="definition")
        return Term(kind="number", value=decimal_text(value, stage="definition"))
    if token.kind == "string":
        try:
            string_value: object = json.loads(token.text)
        except ValueError as error:
            raise AdmissionError("definition", "unsupported_syntax", "Malformed quoted string") from error
        if isinstance(string_value, str):
            return Term(kind="string", value=unicode_string(string_value, stage="definition"))
    raise AdmissionError("definition", "unsupported_syntax", "Expected a variable or RDF scalar")


class Parser:
    """Consume a body with fixed triples and one-comparison FILTER forms."""

    def __init__(self, tokens: tuple[Token, ...], end: int = 0) -> None:
        """Initialize a bounded token cursor; end is the text length, where an incomplete body stops."""
        self.tokens = tokens
        self.index = 0
        self.end = end
        self.selected: Term | None = None  # a count threshold's SELECT and GROUP BY variable

    def take(self, spelling: str | None = None) -> Token:
        """Consume one token, optionally requiring its exact spelling."""
        if self.index >= len(self.tokens):
            raise BodySyntaxError("unsupported_syntax", "Incomplete graph pattern", self.end)
        token = self.tokens[self.index]
        if spelling is not None and token.text.upper() != spelling:
            raise BodySyntaxError("unsupported_syntax", f"Expected {spelling}", token.offset)
        self.index += 1
        return token

    def term(self) -> Term:
        """Consume one scalar token; its refusal is located at the token."""
        token = self.take()
        try:
            return token_term(token)
        except AdmissionError as error:
            raise BodySyntaxError(error.payload.code, error.payload.message, token.offset) from error

    def comparison(self) -> Comparison:
        """Parse a parenthesized simple comparison without expressions."""
        self.take("FILTER")
        self.take("(")
        left = self.term()
        token = self.take()
        operator = token.text
        if operator not in _OPERATORS:
            raise BodySyntaxError("unsupported_syntax", "Unsupported FILTER operator", token.offset)
        right = self.term()
        self.take(")")
        return Comparison(
            left=left,
            operator=cast(Literal["=", "!=", "<", "<=", ">", ">="], operator),
            right=right,
        )

    def triple(self) -> Triple:
        """Parse one complete dot-terminated fixed-predicate triple."""
        first = self.tokens[self.index].offset if self.index < len(self.tokens) else self.end
        subject = self.term()
        at = self.tokens[self.index].offset if self.index < len(self.tokens) else self.end
        predicate = self.term()
        target = self.term()
        self.take(".")
        if subject.kind not in {"variable", "iri"} or predicate.kind != "iri":
            offset = first if subject.kind not in {"variable", "iri"} else at
            raise BodySyntaxError("unsupported_syntax", "Triples require a fixed absolute IRI predicate", offset)
        return Triple(subject=subject, predicate=predicate, object=target)

    def body(self) -> Body:
        """Parse all tokens, refusing unsupported operations or partial input."""
        if self.tokens and self.tokens[0].text.upper() == "SELECT":
            return self.counted()
        triples: list[Triple] = []
        filters: list[Comparison] = []
        while self.index < len(self.tokens):
            if self.tokens[self.index].text.upper() == "FILTER":
                filters.append(self.comparison())
            else:
                triples.append(self.triple())
        return bounded(Body(triples=tuple(triples), filters=tuple(filters)))

    def counted(self) -> Body:
        """``SELECT ?m WHERE { triples filters } GROUP BY ?m HAVING (COUNT(DISTINCT ?x) op term)``: a count threshold.

        The filters are part of the counted pattern: only the rows they admit are counted.
        """
        self.take("SELECT")
        self.selected = self.term()
        self.take("WHERE")
        self.take("{")
        triples: list[Triple] = []
        filters: list[Comparison] = []
        while self.index < len(self.tokens) and self.tokens[self.index].text != "}":
            if self.tokens[self.index].text.upper() == "FILTER":
                filters.append(self.comparison())
            else:
                triples.append(self.triple())
        for spelling in ("}", "GROUP", "BY"):
            self.take(spelling)
        grouped = self.take()
        if token_term(grouped) != self.selected:
            raise BodySyntaxError("unsupported_syntax", "A count groups by its selected member", grouped.offset)
        for spelling in ("HAVING", "(", "COUNT", "(", "DISTINCT"):
            self.take(spelling)
        counted = self.term()
        self.take(")")
        token = self.take()
        if token.text not in _OPERATORS:
            raise BodySyntaxError("unsupported_syntax", "Unsupported HAVING operator", token.offset)
        test = Comparison(left=counted, operator=cast(Op, token.text), right=self.term())
        self.take(")")
        if self.index < len(self.tokens):
            raise BodySyntaxError("unsupported_syntax", "Unexpected text after HAVING", self.tokens[self.index].offset)
        count = Count(counted=counted, tests=(test,))
        return bounded(Body(triples=tuple(triples), filters=tuple(filters), count=count))


def bounded(body: Body) -> Body:
    """A body with at least one and at most MAX_BODY_TRIPLES triples."""
    if not body.triples:
        raise BodyRuleError("bad_definition", "A fragment requires a positive triple", "segment.body.positive-triple")
    if len(body.triples) > MAX_BODY_TRIPLES:
        raise BodyRuleError(
            "unsupported_syntax", f"A body may hold at most {MAX_BODY_TRIPLES} triples", "segment.body.triple-limit"
        )
    return body


def variables(body: Body) -> set[str]:
    """Return every parsed variable, including filter-only parameters."""
    terms = [term for triple in body.triples for term in (triple.subject, triple.object)]
    terms.extend(term for item in body.filters for term in (item.left, item.right))
    tests = body.count.tests if body.count is not None else ()
    terms.extend(term for item in tests for term in (item.left, item.right))
    return {term.value for term in terms if term.kind == "variable"}


def validate_body(body: Body, member: str, parameters: set[str]) -> None:
    """Check rooted connectivity and variable binding (the parser already fixed every predicate to an IRI)."""
    triple_variables = {
        term.value for triple in body.triples for term in (triple.subject, triple.object) if term.kind == "variable"
    }
    if member not in triple_variables or member in parameters:
        raise BodyRuleError(
            "bad_definition", "The member must be a bound nonparameter variable", "segment.body.member-bound"
        )
    if not parameters <= variables(body):
        raise BodyRuleError(
            "bad_definition", "Every declared parameter must be consumed", "segment.body.parameters-consumed"
        )
    if any(triple.subject.kind == "variable" and triple.subject.value in parameters for triple in body.triples):
        raise BodyRuleError(
            "unsupported_syntax", "A parameter may not be a triple subject", "segment.body.parameter-subject"
        )
    filter_variables = {
        term.value for item in body.filters for term in (item.left, item.right) if term.kind == "variable"
    }
    if not filter_variables <= triple_variables | parameters:
        raise BodyRuleError("unbound_variable", "A FILTER variable is not bound", "segment.body.filter-bound")
    if body.count is not None:
        validate_count(body.count, member, parameters, triple_variables)
    validate_connectivity(body, member, parameters)


def validate_count(count: Count, member: str, parameters: set[str], bound: set[str]) -> None:
    """A count threshold counts a bound helper variable and compares it with a parameter."""
    counted = count.counted
    if counted.kind != "variable" or counted.value in parameters | {member} or counted.value not in bound:
        raise BodyRuleError("unbound_variable", "A count counts a bound helper variable", "segment.body.count-bound")
    if any(test.right.kind != "variable" or test.right.value not in parameters - bound for test in count.tests):
        raise BodyRuleError("unbound_variable", "A count compares a parameter of its own", "segment.body.count-bound")


def validate_connectivity(body: Body, member: str, parameters: set[str]) -> None:
    """Require all witness triples to connect through nonparameter variables."""
    connected = {member}
    remaining = list(body.triples)
    while remaining:
        ready = [
            triple
            for triple in remaining
            if any(term.kind == "variable" and term.value in connected for term in (triple.subject, triple.object))
        ]
        if not ready:
            raise BodyRuleError(
                "disconnected_body", "A fragment contains disconnected witness triples", "segment.body.connected"
            )
        for triple in ready:
            connected.update(
                term.value
                for term in (triple.subject, triple.object)
                if term.kind == "variable" and term.value not in parameters
            )
            remaining.remove(triple)


def parse_body(text: str, member: str, parameters: set[str]) -> Body:
    """Parse and validate the entire finite graph fragment."""
    parser = Parser(tokenize(text), len(text))
    body = parser.body()
    if parser.selected is not None and parser.selected != Term(kind="variable", value=member):
        raise BodyRuleError("bad_definition", "A count selects the member", "segment.body.member-bound")
    validate_body(body, member, parameters)
    return body


STATED = {"eq": "=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}


def stated_body(condition: Condition) -> Body:
    """The condition's body, each comparison of a stated parameter compared the caller's way.

    The data value is compared with the bound (``data OP bound``), ``between`` being ``>= low`` and ``<= high``;
    a stated parameter that is a triple's object (equality) becomes a fresh data value compared the same way, as SQL
    compares the column. Every other triple and comparison is as authored.
    """
    stated = {name: (operator, bounds) for name, operator, bounds in condition.stated}
    body = condition.metric.body
    if not stated:
        return body
    count = body.count
    if count is not None:
        tests = [
            test
            for item in count.tests
            for test in (
                compared(count.counted, *stated[item.right.value])
                if item.right.kind == "variable" and item.right.value in stated
                else [item]
            )
        ]
        count = count.model_copy(update={"tests": tuple(tests)})
    taken = variables(body)
    triples: list[Triple] = []
    filters: list[Comparison] = []
    for triple in body.triples:
        name = triple.object.value if triple.object.kind == "variable" else None
        if name not in stated:
            triples.append(triple)
            continue
        fresh = Term(kind="variable", value=unused(f"{name}_value", taken))
        taken.add(fresh.value)
        triples.append(triple.model_copy(update={"object": fresh}))
        filters.extend(compared(fresh, *stated[name]))
    for item in body.filters:
        named = [t.value for t in (item.left, item.right) if t.kind == "variable" and t.value in stated]
        if not named:
            filters.append(item)
            continue
        data = item.left if item.right.kind == "variable" and item.right.value == named[0] else item.right
        if len(named) > 1 or data.kind != "variable":
            raise AdmissionError("binding", "unsupported_feature", "A stated comparison needs a data value to compare")
        filters.extend(compared(data, *stated[named[0]]))
    return Body(triples=tuple(triples), filters=tuple(filters), count=count)


def compared(data: Term, operator: str, bounds: tuple[object, ...]) -> list[Comparison]:
    """``data OP bound``, or for ``between`` ``data >= low`` and ``data <= high``."""
    pairs = (("gte", bounds[0]), ("lte", bounds[1])) if operator == "between" else ((operator, bounds[0]),)
    return [
        Comparison(left=data, operator=cast(Op, STATED[op]), right=Term(kind="number", value=number(bound)))
        for op, bound in pairs
    ]


def unused(name: str, taken: set[str]) -> str:
    """``name``, or it with trailing underscores, not already a variable of the body."""
    while name in taken:
        name += "_"
    return name


def number(value: object) -> str:
    """A bound's exact xsd:decimal lexical form."""
    return decimal_text(decimal_value(value))


def render_term(term: Term, names: dict[str, str], constants: Mapping[str, str] | None = None) -> str:
    """Render typed nodes while renaming variable nodes only; a bound parameter renders as its constant."""
    if term.kind == "variable":
        if constants and term.value in constants:
            return constants[term.value]
        return f"?{names[term.value]}"
    if term.kind == "iri":
        return URIRef(term.value).n3()
    if term.kind == "number":
        return RdfLiteral(term.value, datatype=XSD.decimal, normalize=False).n3()
    return string_literal(term.value)


def render_filter(
    item: Comparison, names: dict[str, str], numbers: frozenset[str], constants: Mapping[str, str] | None = None
) -> str:
    """Guard a data variable compared with a number by isNumeric, so a non-numeric value never qualifies (D3)."""
    left, right = render_term(item.left, names, constants), render_term(item.right, names, constants)
    comparison = f"{left} {item.operator} {right}"

    def is_number(term: Term) -> bool:
        return term.kind == "number" or term.kind == "variable" and term.value in numbers

    guarded = [
        data
        for data, other in ((item.left, item.right), (item.right, item.left))
        if data.kind == "variable" and data.value not in numbers and is_number(other)
    ]
    if guarded:
        return f"FILTER (isNumeric({render_term(guarded[0], names, constants)}) && {comparison})"
    return f"FILTER ({comparison})"


def render_body(
    body: Body, names: dict[str, str], numbers: frozenset[str] = frozenset(), constants: Mapping[str, str] | None = None
) -> list[str]:
    """Emit the positive AST without retaining raw imported syntax.

    ``constants`` maps a parameter to its bound RDF term, rendered in place of the variable: Neptune cannot push a
    VALUES block inside FILTER EXISTS into the pattern, so a segment bound that way scans every member (minutes on
    thousands of members) where the same segment with its constants in place answers in seconds. A count threshold
    is a measure-route helper (measure_compiler.count_parts), never a body of its own.
    """
    if body.count is not None:
        raise AdmissionError("binding", "unsupported_feature", "A count threshold needs the catalog's memberClass")
    lines = [
        " ".join(render_term(term, names, constants) for term in (triple.subject, triple.predicate, triple.object))
        + " ."
        for triple in body.triples
    ]
    lines.extend(render_filter(item, names, numbers, constants) for item in body.filters)
    return lines
