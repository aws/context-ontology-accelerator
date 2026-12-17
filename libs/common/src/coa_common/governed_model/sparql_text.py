# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SPARQL authoring text for segment bodies.

Text is only an authoring syntax: it parses to the typed tree that ``bodies`` stores, and
``render_sparql`` turns a stored tree back into text that parses to the identical tree.
The grammar is finite. It has triple patterns whose predicate is an IRI, with variables,
IRIs and literals (a datatype or language tag) as subjects and objects, plus
``FILTER (?var op term)`` comparisons. As in the prototype, a variable named after a declared
parameter is that parameter. Normal SPARQL pastes in: ``PREFIX`` declarations and prefixed
names, ``a``, ``;`` and ``,`` lists, ``&&`` between comparisons, a ``SELECT ?member WHERE { }``
wrapper or outer braces, and ``#`` comments; each becomes the tree of its expanded text.
One nested form is a count threshold, ``SELECT ?member WHERE { triples } GROUP BY ?member
HAVING (COUNT(DISTINCT ?f) op ?param)`` (braced or not): the triples plus a ``count`` node.
Everything else (OPTIONAL, UNION, nested groups, property paths, blank nodes, BIND, VALUES, IN,
``||``, functions, variable predicates, solution modifiers) is ``unsupported_syntax``, named with
its line and column and ``ACCEPTED_EXAMPLE``. A language-tagged literal is stored with the
datatype ``urn:coa:lang:<tag>``, so the tree keeps one literal shape.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import Any, NoReturn

from coa_common.governed_model.bodies import SparqlBody, Term
from coa_common.governed_model.refusals import UNSUPPORTED_SYNTAX, ModelError

XSD = "http://www.w3.org/2001/XMLSchema#"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
ACCEPTED_EXAMPLE = """PREFIX s: <https://example.test/affinity/schema/>
PREFIX app: <https://example.test/affinity/id/app/>
PREFIX genre: <https://example.test/affinity/id/genre/>
SELECT ?member WHERE {
  ?member s:appAffinity ?a ; s:genreAffinity ?g .
  ?a s:target app:streamflix ; s:score ?appScore .
  ?g s:target genre:sports ; s:score ?genreScore .
  FILTER (?appScore > ?minAppScore && ?genreScore > ?minGenreScore)
}"""
"""Every comparison is a strict ``>`` with a parameter, so the console form creates it as shown."""
_HELP = "A body can use PREFIX, triple patterns with 'a', ';' and ',', and FILTER comparisons joined with &&."
_IRI = r"<[^<>\"{}|^`\\\s]+>"
_TOKEN = re.compile(
    r"\s*(?:(?P<comment>#[^\r\n]*)|(?P<iri>" + _IRI + r")|(?P<var>\?[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<string>\"(?:[^\"\\\n\r\x00]|\\[\"\\nt])*\"(?:@[A-Za-z]+(?:-[A-Za-z0-9]+)*)?)"
    r"|(?P<number>[+-]?\d+(?:\.\d+)?)(?![\w.])|(?P<blank>_:[A-Za-z0-9_]+|\[)"
    r"|(?P<pname>(?:[A-Za-z](?:[\w.-]*[\w-])?)?:(?:\w(?:[\w.-]*[\w-])?)?)"
    r"|(?P<op>&&|\|\||>=|<=|!=|=|>|<|!)|(?P<punct>\^\^|[.(){};,*/^|+])|(?P<word>[A-Za-z][A-Za-z0-9_]*)"
    r"|(?P<other>\S))",
)
_UNESCAPE = {'\\"': '"', "\\\\": "\\", "\\n": "\n", "\\t": "\t"}
_OPS = {"=": "EQ", "!=": "NE", ">": "GT", "<": "LT", ">=": "GTE", "<=": "LTE"}
_RENDER_OPS = {v: k for k, v in _OPS.items()}
_NAMED_WORDS = frozenset(
    {
        "OPTIONAL",
        "UNION",
        "MINUS",
        "GRAPH",
        "SERVICE",
        "BIND",
        "VALUES",
        "IN",
        "NOT",
        "EXISTS",
        "LIMIT",
        "OFFSET",
        "ORDER",
        "GROUP",
        "HAVING",
        "CONSTRUCT",
        "ASK",
        "DESCRIBE",
        "BASE",
        "FROM",
    }
)
_NAMED_SYMBOLS = {"||": "'||' (or)", "!": "'!' (not)", "[": "a blank node"}
_PATH = frozenset("/|*+^")
_END = ("end", "")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
MAX_FILTER_DEPTH = 32
"""How deep FILTER parentheses nest, the FILTER's own included; deeper is refused by name."""


def _tokens(text: str) -> list[tuple[str, str, int]]:
    out, pos, end = [], 0, len(text.rstrip())
    while pos < end:
        match = _TOKEN.match(text, pos)
        assert match is not None and match.lastgroup is not None  # ``other`` matches any non-space character
        if match.lastgroup != "comment":
            out.append((match.lastgroup, match.group(match.lastgroup), match.start(match.lastgroup)))
        pos = match.end()
    return out


def _literal(raw: str) -> dict[str, Any]:
    body, _, suffix = raw[1:].rpartition('"')
    value = re.sub(r'\\["\\nt]', lambda m: _UNESCAPE[m.group(0)], body)
    if suffix.startswith("@"):
        return {"literal": value, "datatype": f"urn:coa:lang:{suffix[1:].lower()}"}
    return {"literal": value}


class _Parser:
    def __init__(self, text: str, member_variable: str, parameters: Collection[str]) -> None:
        self.text, self.member, self.parameters = text, member_variable, parameters
        self.tokens, self.i = _tokens(text), 0
        self.prefixes: dict[str, str] = {}
        self.depth = 0

    # -- position and refusals -------------------------------------------------------------------------------------

    def peek(self, ahead: int = 0) -> tuple[str, str]:
        at = self.i + ahead
        return self.tokens[at][:2] if at < len(self.tokens) else _END

    def at(self, kind: str, value: str | None = None) -> bool:
        k, v = self.peek()
        return k == kind and (value is None or v.upper() == value)

    def where(self) -> str:
        offset = self.tokens[self.i][2] if self.i < len(self.tokens) else len(self.text.rstrip())
        lines = _LINE_BREAK.split(self.text[:offset])  # CR, LF and CRLF each end a line
        return f"line {len(lines)}, column {len(lines[-1]) + 1}"

    def unsupported(self, construct: str) -> NoReturn:
        raise ModelError(
            UNSUPPORTED_SYNTAX,
            f"{construct} is not supported in a graph metric body ({self.where()}). {_HELP} For example:\n"
            f"{ACCEPTED_EXAMPLE}",
        )

    def expected(self, what: str) -> NoReturn:
        kind, value = self.peek()
        if kind != "end" and (named := self.named()) is not None:
            self.unsupported(named)
        found = "the end of the text" if kind == "end" else repr(value)
        raise ModelError(
            UNSUPPORTED_SYNTAX,
            f"expected {what} but found {found} ({self.where()}). {_HELP} For example:\n{ACCEPTED_EXAMPLE}",
        )

    def named(self) -> str | None:
        kind, value = self.peek()
        if kind == "word" and value.upper() in _NAMED_WORDS:
            return value.upper()
        if kind == "word" and value.lower() in ("true", "false"):
            return f"the boolean {value.lower()}"
        if kind == "word" and self.peek(1) == ("punct", "("):
            return f"the function {value}"
        if kind == "blank":
            return "a blank node"
        if kind in ("op", "punct", "blank"):
            return _NAMED_SYMBOLS.get(value)
        return None

    def take(self, kind: str, value: str | None = None, what: str | None = None) -> str:
        if not self.at(kind, value):
            self.expected(what or (repr(value) if value else f"a {kind}"))
        self.i += 1
        return self.tokens[self.i - 1][1]

    # -- the prologue and the query form ---------------------------------------------------------------------------

    def prologue(self) -> None:
        while self.at("word", "PREFIX"):
            self.i += 1
            if not self.at("pname") or not self.peek()[1].endswith(":"):
                self.expected("a prefix such as s: after PREFIX")
            name = self.take("pname")
            iri = self.take("iri", what="an IRI in <...> after the prefix")[1:-1]
            if self.prefixes.get(name, iri) != iri:
                self.i -= 2
                self.unsupported(f"the prefix {name!r} declared twice with different IRIs")
            self.prefixes[name] = iri

    def select(self) -> None:
        self.i += 1
        if self.at("word", "DISTINCT"):
            self.i += 1
        kind, value = self.peek()
        if kind != "var":
            self.unsupported(f"a SELECT of anything but ?{self.member}")
        if value[1:] != self.member:
            self.unsupported(f"SELECT {value} (the member variable is ?{self.member})")
        self.i += 1
        if not self.at("word", "WHERE") and not self.at("punct", "{"):
            self.unsupported(f"a SELECT of anything but ?{self.member}")

    def body(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str] | None]:
        self.prologue()
        nested = self.i if self.at("punct", "{") and self.peek(1)[1].upper() == "SELECT" else None
        self.i += nested is not None
        selected = self.at("word", "SELECT")
        if selected:
            self.select()
        pattern, filters = self.selection()
        count = self.having(filters) if selected and self.at("word", "GROUP") else None
        if nested is not None:
            if count is None:
                self.i = nested + 1
                self.unsupported("a nested SELECT")
            self.take("punct", "}", "'}' to close the nested SELECT")
        if self.peek() != _END:
            self.expected("the end of the body")
        if not pattern:
            raise ModelError(UNSUPPORTED_SYNTAX, "a SPARQL body needs at least one triple pattern")
        return pattern, filters, count

    def selection(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if self.at("word", "WHERE"):
            self.i += 1
            if not self.at("punct", "{"):
                self.expected("'{' after WHERE")
        braced = self.at("punct", "{")
        if braced:
            self.i += 1
        pattern, filters = self.group(braced)
        if braced:
            self.take("punct", "}", "'}' to close the group")
        return pattern, filters

    def having(self, filters: list[dict[str, Any]]) -> dict[str, str]:
        """``GROUP BY ?member HAVING (COUNT(DISTINCT ?f) op ?param)``: the one count threshold a body may state."""
        start = self.i
        self.i += 1
        self.take("word", "BY", "BY after GROUP")
        if self.peek() != ("var", f"?{self.member}"):
            self.i = start
            self.unsupported(f"a GROUP BY of anything but ?{self.member}")
        self.i += 1
        if not self.at("word", "HAVING"):
            self.expected(f"HAVING (COUNT(DISTINCT ?variable) op ?parameter) after GROUP BY ?{self.member}")
        self.i += 1
        self.take("punct", "(", "'(' after HAVING")
        if (self.peek()[1].upper(), self.peek(1)[1], self.peek(2)[1].upper()) != ("COUNT", "(", "DISTINCT"):
            self.unsupported("a HAVING test other than COUNT(DISTINCT ?variable) op ?parameter")
        self.i += 3
        counted = self.take("var", what="the counted ?variable")[1:]
        self.take("punct", ")", "')' after the counted variable")
        if not self.at("op") or self.peek()[1] not in _OPS:
            self.expected("a comparison operator (=, !=, <, <=, >, >=)")
        op = _OPS[self.take("op")]
        if not self.at("var") or self.peek()[1][1:] not in self.parameters:
            self.unsupported("a count threshold that is not a declared parameter")
        param = self.take("var")[1:]
        self.take("punct", ")", "')' to close HAVING")
        if filters:
            self.i = start
            self.unsupported("a FILTER inside a counted pattern")
        return {"var": counted, "op": op, "param": param}

    # -- the group: triple patterns and filters --------------------------------------------------------------------

    def closes(self, braced: bool) -> bool:
        return self.peek() == _END or (braced and self.at("punct", "}"))

    def group(self, braced: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        pattern: list[dict[str, Any]] = []
        filters: list[dict[str, Any]] = []
        while not self.closes(braced):
            if self.at("word", "FILTER"):
                filters.extend(self.filter())
            else:
                self.nested()
                pattern.extend(self.triples())
                if not (self.at("punct", ".") or self.at("word", "FILTER") or self.closes(braced)):
                    self.expected("'.' between triple patterns")
            if self.at("punct", "."):
                self.i += 1
        return pattern, filters

    def nested(self) -> None:
        if self.at("word", "SELECT"):
            self.unsupported("a nested SELECT")
        if self.at("punct", "{"):
            self.unsupported("a nested SELECT" if self.peek(1)[1].upper() == "SELECT" else "a nested group")

    def triples(self) -> list[dict[str, Any]]:
        subject = self.term(("var", "iri", "pname"), "a subject (a ?variable or an IRI)")
        out = []
        while True:
            predicate = self.verb()
            out.append({"s": subject, "p": predicate, "o": self.object()})
            while self.at("punct", ","):
                self.i += 1
                out.append({"s": subject, "p": predicate, "o": self.object()})
            if not self.at("punct", ";"):
                return out
            while self.at("punct", ";"):
                self.i += 1
            if self.at("punct", ".") or self.at("word", "FILTER") or self.at("punct", "}") or self.peek() == _END:
                return out

    def verb(self) -> str:
        kind, value = self.peek()
        if kind == "word" and value == "a":
            self.i += 1
            iri = RDF_TYPE
        elif kind in ("iri", "pname"):
            iri = self.term(("iri", "pname"), "a predicate")["iri"]
        elif kind == "var":
            self.unsupported("a variable predicate")
        elif value in _PATH:
            self.unsupported("a property path")
        else:
            self.expected("a predicate (an IRI, a prefixed name or 'a')")
        if self.peek()[0] == "punct" and self.peek()[1] in _PATH:
            self.unsupported("a property path")
        return iri

    def object(self) -> dict[str, Any]:
        if self.at("punct", "{"):
            self.nested()
        return self.value("an object (a ?variable, an IRI or a literal)")

    def value(self, what: str) -> dict[str, Any]:
        term = self.term(("var", "iri", "pname", "string", "number"), what)
        if "literal" in term and self.at("punct", "^^"):
            self.i += 1
            if "datatype" in term:
                self.expected("a literal with either a language tag or a datatype")
            term["datatype"] = self.term(("iri", "pname"), "a datatype IRI after ^^")["iri"]
        return term

    def term(self, kinds: tuple[str, ...], what: str) -> dict[str, Any]:
        kind, raw = self.peek()
        if kind not in kinds:
            self.expected(what)
        if kind == "pname":
            return {"iri": self.expand(raw)}
        self.i += 1
        if kind == "var":
            return {"param" if raw[1:] in self.parameters else "var": raw[1:]}
        if kind == "iri":
            return {"iri": raw[1:-1]}
        if kind == "string":
            return _literal(raw)
        return {"literal": raw, "datatype": XSD + ("decimal" if "." in raw else "integer")}

    def expand(self, raw: str) -> str:
        name, _, local = raw.partition(":")
        if f"{name}:" not in self.prefixes:
            self.unsupported(f"the undeclared prefix {name + ':'!r}")
        self.i += 1
        return self.prefixes[f"{name}:"] + local

    # -- FILTER: comparisons joined with && ------------------------------------------------------------------------

    def filter(self) -> list[dict[str, Any]]:
        self.i += 1
        if (named := self.named()) is not None and not self.at("punct", "("):
            self.unsupported(named)
        self.take("punct", "(", "'(' after FILTER")
        self.depth = 1
        comparisons = self.conjunction()
        self.take("punct", ")", "')' to close the FILTER")
        return comparisons

    def conjunction(self) -> list[dict[str, Any]]:
        comparisons = self.operand()
        while self.at("op", "&&"):
            self.i += 1
            comparisons += self.operand()
        if self.at("op", "||"):
            self.unsupported("'||' (or)")
        return comparisons

    def operand(self) -> list[dict[str, Any]]:
        if not self.at("punct", "("):
            return [self.comparison()]
        if self.depth >= MAX_FILTER_DEPTH:
            self.unsupported(f"parentheses nested more than {MAX_FILTER_DEPTH} deep")
        self.i += 1
        self.depth += 1
        inner = self.conjunction()
        self.take("punct", ")", "')' to close the parenthesis")
        self.depth -= 1
        return inner

    def comparison(self) -> dict[str, Any]:
        if not self.at("var"):
            self.expected("a ?variable to compare")
        var = self.peek()[1][1:]
        if var in self.parameters:
            self.expected(f"a pattern variable on the left of a comparison (?{var} is a parameter)")
        self.i += 1
        if not self.at("op") or self.peek()[1] not in _OPS:
            self.expected("a comparison operator (=, !=, <, <=, >, >=)")
        op = _OPS[self.take("op")]
        return {"var": var, "op": op, "value": self.value("a value to compare with")}


def parse_sparql(text: str, member_variable: str, parameters: Collection[str]) -> dict[str, Any]:
    """Parse authoring text to the stored ``body.sparql`` tree (it is then decoded and checked as usual)."""
    pattern, filters, count = _Parser(text, member_variable, parameters).body()
    tree: dict[str, Any] = {"languageVersion": "1.1", "memberVariable": member_variable, "pattern": pattern}
    if filters:
        tree["filters"] = filters
    if count is not None:
        tree["count"] = count
    return tree


def _render_term(term: Term) -> str:
    if term.kind in ("var", "param"):
        return f"?{term.value}"
    if term.kind == "iri":
        return f"<{term.value}>"
    text = '"' + term.value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t") + '"'
    if term.datatype is None:
        return text
    if term.datatype.startswith("urn:coa:lang:"):
        return f"{text}@{term.datatype.removeprefix('urn:coa:lang:')}"
    return f"{text}^^<{term.datatype}>"


def render_sparql(body: SparqlBody) -> str:
    """Render a stored SPARQL tree as authoring text; parsing it yields the identical tree."""
    lines = [f"{_render_term(t.s)} <{t.p}> {_render_term(t.o)} ." for t in body.pattern]
    lines += [f"FILTER (?{f.var} {_RENDER_OPS[f.op]} {_render_term(f.value)})" for f in body.filters]
    if body.count is None:
        return "\n".join(lines)
    member, count = body.member_variable, body.count
    test = f"COUNT(DISTINCT ?{count.var}) {_RENDER_OPS[count.op]} ?{count.param}"
    return f"SELECT ?{member} WHERE {{\n" + "\n".join(lines) + f"\n}} GROUP BY ?{member} HAVING ({test})"
