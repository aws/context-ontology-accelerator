# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rules a generated SPARQL query must follow, checked on the rdflib algebra (never on the query text).

Two kinds, and only two, are rejected; anything else is prompt guidance:

* **Defects** — a construct that cannot mean what it says under SPARQL 1.1, so rejecting it never rejects a correct
  query. On the last attempt a defect discards the query.

  - R1 *scope*: an expression (``BIND``, ``FILTER``, the condition of an ``OPTIONAL``, ``ORDER BY``) reads a variable
    that is not in scope of the pattern it applies to. Groups are evaluated bottom-up (§18.6), so such a variable is
    unbound in every solution: ``{ BIND(?aff AS ?genre) }`` in a UNION branch binds nothing and turns the join that
    follows into a cross product. A ``FILTER`` directly inside an ``OPTIONAL`` also sees the left side
    (LeftJoin, §18.2.2.6), and an ``EXISTS`` body sees the enclosing solution (substitution, §18.6).
  - R3 *MINUS*: a ``MINUS`` that shares no variable with its left side removes nothing (§8.3.1, §18.5).
  - R4 *aggregation*: with ``GROUP BY`` or any aggregate, a ``SELECT`` expression reads a plain variable that is
    neither a group key nor a ``SELECT`` alias, or ``HAVING`` reads a plain variable that is neither a group key nor
    a ``SELECT`` alias (§11.4; aliases are R4b's). An ungrouped variable is silently ``SAMPLE``d (§18.2.4.1), so it
    yields an arbitrary value from each group; rdflib does the same in the algebra, so this is read from the parse
    tree, per (sub)``SELECT``. ``ORDER BY`` is R1's: the algebra keeps it as written.
    A bare-expression key (``GROUP BY (FLOOR(?s))``) counts its variables as keys: lenient (``SELECT ?s`` is then
    missed), never a false positive.

* **Canonical forms** — a legal construct with an accepted spelling for every intent, named in the feedback. On the
  last attempt it is waived (logged), because the query may still be right.

  - R2 *declared predicates*: a triple whose predicate is a variable joins the two ends over every property between
    them, so it silently mixes properties the schema keeps apart (and hides the property from the no-inference
    check). Accepted when the predicate is what the question asks for — projected by an explicit SELECT, grouped,
    read by an expression or bound by ``VALUES`` — and otherwise the feedback names the declared property between
    the two typed ends. It applies inside ``EXISTS`` / ``NOT EXISTS`` too, where a wildcard widens the negation.
    Not covered: ``SELECT *`` inside a subquery (only the top level is read from the parse tree); the prompt asks for
    named projections.
  - R4b *grouped aliases*: in a grouped query, ``HAVING`` or a later ``SELECT`` expression reads a ``SELECT`` alias
    (``HAVING (?n > 1)``, ``(COUNT(DISTINCT ?h) AS ?n) (?n * 2 AS ?d)``, ``(STR(?g) AS ?k) (UCASE(?k) AS ?u)``). Per
    the spec and rdflib it is unbound there (§18.2.4.1-4: aggregate, HAVING, VALUES, Extend), so the filter drops
    every group or the expression yields nothing; engine-dependent (some compute the alias), so rewritten rather than
    refused: the accepted spelling repeats the expression. A query without grouping may read an earlier alias.
  - R5 *counting*: a plain ``COUNT(?x)`` over a node — a variable that is a subject, the object of ``rdf:type`` or
    the object of a T-Box object property — counts join rows, which multiply on every 1-to-many join. Entities are
    counted with ``COUNT(DISTINCT ?x)``, rows with ``COUNT(*)``. A count of a literal-valued variable is left alone.
    Waived where no solution can repeat the counted variable: it determines every other variable of the counted
    pattern through declared single-valued steps (functional, inverse-functional), see ``_one_row_each``.
  - *wrapped equality*: a ``FILTER`` equating a string function (``LCASE`` / ``UCASE`` / ``STR``) of a triple's object
    with a string literal reads and converts every value where the literal in the triple pattern is one index lookup
    (``_wrapped_equalities``). The name lookup tells the query how a name is stored, so the literal belongs in the
    pattern. Slow, not wrong: waived on the last attempt.

Only the defects apply to SPARQL in general (the Ontop path checks those); the canonical forms are the native path's.

A query that does not parse yields no finding (the validator reports it).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from pyparsing import ParseResults
from rdflib import RDF, XSD, BNode, Literal, URIRef, Variable
from rdflib.plugins.sparql.parser import parseQuery
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.term import Node

from ..sparql_algebra import exists_body, parse
from .stored_terms import descendants

logger = structlog.get_logger(__name__)

_EXISTS = ("Builtin_EXISTS", "Builtin_NOTEXISTS")


@dataclass(frozen=True)
class Finding:
    """One rule a query breaks, with the feedback that names the fix."""

    rule: str
    message: str

    @property
    def defect(self) -> bool:
        """A defect: the query provably does not mean what it says (canonical-form findings are not)."""
        # "grouped_alias", "count", "variable_predicate", "wrapped_equality" are canonical forms, not defects
        return self.rule in ("scope", "minus", "aggregation")


def check(
    sparql: str,
    join_paths: Iterable[Mapping[str, Any]] = (),
    hierarchy: Mapping[str, Iterable[str]] | None = None,
    *,
    canonical: bool = True,
    single_valued: Iterable[tuple[str, bool]] = (),
    waived_counts: list[str] | None = None,
) -> list[Finding]:
    """The rules ``sparql`` breaks; only the defects when ``canonical`` is False.

    ``join_paths`` are the T-Box object properties (uri, domain, range_class); ``hierarchy`` the declared
    parent -> children edges, so a path declared on a superclass is suggested for an end typed with a subclass;
    ``single_valued`` the declared functional (p, False) and inverse-functional (p, True) properties.
    The variables of the plain counts the single-valued waiver let pass are appended to ``waived_counts``, so a
    count that relies on declarations the data is not checked against is visible to the caller.
    """
    try:
        algebra = parse(sparql).algebra
        tree = parseQuery(sparql)[1]
    except Exception:  # syntax is the validator's report, not a rule finding
        return []
    try:
        findings: list[Finding] = []
        _walk(algebra, frozenset(), findings)
        findings += _aggregation(tree)
        if not canonical:
            return list(dict.fromkeys(f for f in findings if f.defect))
        paths = list(join_paths)
        findings += _variable_predicates(algebra, paths, hierarchy or {}, _select_star(tree))
        findings += _counts(algebra, paths, frozenset(single_valued), waived_counts)
        findings += _wrapped_equalities(algebra)
        return list(dict.fromkeys(findings))
    except Exception as e:  # a rule that fails on an unforeseen query shape never fails the request
        logger.warning("sparql_query_rules_failed", error=type(e).__name__)
        return []


# ── traversal ─────────────────────────────────────────────────────────────────


def _nodes(root: object, into_exists: bool = False) -> Iterator[CompValue]:
    """Every algebra CompValue under ``root`` once; EXISTS bodies only when ``into_exists`` (and then as algebra)."""
    seen: set[int] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, CompValue):
            if node.name in _EXISTS:
                if into_exists:
                    stack.append(exists_body(node))
                continue  # never the parse-tree item: its nodes are not algebra
            yield node
            stack.extend(node.values())
        elif isinstance(node, (list, tuple)):
            stack.extend(node)


def _iter(
    root: object, enter: Callable[[CompValue], bool], containers: tuple[type, ...] = (list, tuple)
) -> Iterator[Any]:
    """Every item under ``root`` (containers flattened), entering only the CompValues ``enter`` accepts."""
    stack = [root]
    while stack:
        item = stack.pop()
        if isinstance(item, containers):
            stack.extend(item)
            continue
        yield item
        if isinstance(item, CompValue) and enter(item):
            stack.extend(item.values())


def _outside_exists(node: CompValue) -> bool:
    return node.name not in _EXISTS


def algebra_nodes(algebra: object) -> Iterator[CompValue]:
    """Every algebra node of a query, EXISTS bodies included (for checks outside this module)."""
    return _nodes(algebra, into_exists=True)


def _exists_in(expr: object) -> Iterator[CompValue]:
    """The EXISTS / NOT EXISTS nodes of an expression (not nested inside one another's bodies)."""
    return (e for e in _iter(expr, _outside_exists) if isinstance(e, CompValue) and e.name in _EXISTS)


# ── R1 / R3 ───────────────────────────────────────────────────────────────────


def _is_internal(v: Variable) -> bool:
    return str(v).startswith("__")  # rdflib's aggregate temporaries (__agg_1__)


def _scope(node: object) -> set[Variable]:
    """The variables in scope of an algebra pattern (§18.2.1)."""
    if not isinstance(node, CompValue):
        return set()
    name = node.name
    if name == "BGP":
        return {term for triple in node.triples for term in triple if isinstance(term, Variable)}
    if name in ("Join", "LeftJoin", "Union"):
        return _scope(node.p1) | _scope(node.p2)
    if name == "Minus":
        return _scope(node.p1)
    if name in ("Filter", "OrderBy", "Distinct", "Reduced", "Slice", "Group", "ToMultiSet"):
        return _scope(node.p)
    if name == "Extend":
        return _scope(node.p) | {node.var}
    if name == "Graph":
        return _scope(node.p) | ({node.term} if isinstance(node.term, Variable) else set())
    if name == "AggregateJoin":
        keys = {e for e in (node.p.expr or []) if isinstance(e, Variable)}
        return keys | {a.res for a in node.A}
    if name == "Project":
        return set(node.PV)
    if name == "values":
        return {v for row in node.res for v in row}
    if name.endswith("Query"):
        return _scope(node.p)
    return set()


def _reads(expr: object) -> set[Variable]:
    """The variables an expression reads, outside any EXISTS body (those see the enclosing solution)."""
    return {v for v in _iter(expr, _outside_exists) if isinstance(v, Variable) and not _is_internal(v)}


def _grouped(node: object) -> bool:
    """Whether ``node`` is itself grouped: an AggregateJoin reached without entering a subquery (a Project)."""
    below = _iter(node, lambda n: n.name not in ("Project", *_EXISTS))
    return any(isinstance(n, CompValue) and n.name == "AggregateJoin" for n in below)


def _check_expr(where: str, expr: object, visible: set[Variable], findings: list[Finding], *, grouped: bool) -> None:
    """Report variables ``expr`` reads outside ``visible``; walk its EXISTS bodies with ``visible`` inherited."""
    missing = _reads(expr) - visible
    if missing:
        names = ", ".join(f"?{v}" for v in sorted(missing))
        if grouped:
            message = (
                f"{where} reads {names}, which is not a group key. After GROUP BY a variable outside the keys and "
                "aggregates holds an arbitrary value from each group, or none: order or filter by an aggregate such "
                "as DESC(MAX(?x)), or group by the variable."
            )
        else:
            message = (
                f"{where} reads {names}, which is not bound inside the {{ }} group it applies to. SPARQL evaluates "
                "each group on its own (bottom-up), so the variable is unbound there and the condition does nothing "
                "or joins everything. Move it into the group that binds the variable, or bind the variable in that "
                "group."
            )
        findings.append(Finding("scope", message))
    for exists in _exists_in(expr):
        body = exists_body(exists)
        if isinstance(body, CompValue):
            _walk(body, frozenset(visible), findings)


def _walk(root: object, inherited: frozenset[Variable], findings: list[Finding]) -> None:
    """Check every expression under ``root``; ``inherited`` is what an enclosing EXISTS substitutes (§18.6)."""
    for n in _nodes(root):
        name = n.name
        if name == "Extend" and not _is_internal(n.var):
            _check_expr(f"BIND(... AS ?{n.var})", n.expr, _scope(n.p) | inherited, findings, grouped=False)
        elif name == "Filter":
            _check_expr("FILTER", n.expr, _scope(n.p) | inherited, findings, grouped=_grouped(n.p))
        elif name == "LeftJoin" and n.expr is not None and getattr(n.expr, "name", "") != "TrueFilter":
            visible = _scope(n.p1) | _scope(n.p2) | inherited
            _check_expr("The FILTER inside OPTIONAL", n.expr, visible, findings, grouped=False)
        elif name == "OrderBy":
            grouped = _grouped(n.p)
            for cond in n.expr:
                expr = cond.expr if isinstance(cond, CompValue) and "expr" in cond else cond
                _check_expr("ORDER BY", expr, _scope(n.p) | inherited, findings, grouped=grouped)
        elif name == "Minus" and not (_scope(n.p1) & _scope(n.p2)):
            findings.append(
                Finding(
                    "minus",
                    "MINUS shares no variable with the pattern before it, so it removes nothing. To exclude "
                    "matches, use FILTER NOT EXISTS { ... } with the variable they share.",
                )
            )


# ── R2 ────────────────────────────────────────────────────────────────────────


def _select_star(tree: object) -> bool:
    """Whether the top-level query is ``SELECT *`` (the algebra lists every variable then, so it projects nothing)."""
    return getattr(tree, "name", "") == "SelectQuery" and "projection" not in tree


def _variable_predicates(
    algebra: CompValue,
    join_paths: list[Mapping[str, Any]],
    hierarchy: Mapping[str, Iterable[str]],
    select_star: bool,
) -> list[Finding]:
    triples = _triples(algebra)
    wanted = _answer_variables(algebra, select_star)
    types: dict[Variable, set[str]] = {}
    for s, p, o in triples:
        if p == RDF.type and isinstance(s, Variable) and isinstance(o, URIRef):
            types.setdefault(s, set()).add(str(o))
    # A fixed declared property types its ends too: ?h ind:hasGenreAffinity ?aff makes ?aff a GenreAffinity.
    by_uri = {str(path["uri"]): path for path in join_paths if path.get("uri")}
    for s, p, o in triples:
        path = by_uri.get(str(p)) if isinstance(p, URIRef) else None
        if path is None:
            continue
        if isinstance(s, Variable) and path.get("domain"):
            types.setdefault(s, set()).add(str(path["domain"]))
        if isinstance(o, Variable) and path.get("range_class"):
            types.setdefault(o, set()).add(str(path["range_class"]))

    def fits(end: object, cls: object) -> bool:
        # An untyped variable end fits any class; a typed one must hold the class or a declared subclass of it.
        if not isinstance(end, Variable) or end not in types:
            return True
        return str(cls) in types[end] or any(d in types[end] for d in descendants(str(cls), hierarchy))

    findings = []
    for s, p, o in triples:
        if not isinstance(p, Variable) or p in wanted:
            continue
        typed = any(isinstance(end, Variable) and end in types for end in (s, o))
        declared = sorted(
            {
                str(path["uri"])
                for path in join_paths
                if typed and path.get("uri") and fits(s, path.get("domain")) and fits(o, path.get("range_class"))
            }
        )
        named = " or ".join(f"<{u}>" for u in declared[:5])
        fix = f"Use the declared property {named}." if declared else "Use the declared property from the schema."
        findings.append(
            Finding(
                "variable_predicate",
                f"The triple {_term(s)} ?{p} {_term(o)} joins over every property between them. {fix}",
            )
        )
    return findings


def _answer_variables(algebra: CompValue, select_star: bool) -> set[Variable]:
    """Variables the question asks for: explicitly projected, grouped, read by an expression, or bound by VALUES.

    ASK and CONSTRUCT get a synthetic top-level projection of every variable, and so does ``SELECT *``: those project
    nothing. A CONSTRUCT's template variables are what it asks for.
    """
    synthetic = algebra.name in ("AskQuery", "ConstructQuery") or select_star
    top = None
    if synthetic:
        # The synthetic projection sits under the solution modifiers: Slice(Distinct(Project(...))) and the like.
        node = algebra.p
        while isinstance(node, CompValue) and node.name in ("Slice", "Distinct", "Reduced", "OrderBy"):
            node = node.p
        top = node if isinstance(node, CompValue) and node.name == "Project" else None
    out: set[Variable] = set()
    if algebra.name == "ConstructQuery":
        out |= {term for triple in (algebra.template or []) for term in triple if isinstance(term, Variable)}
    for n in _nodes(algebra, into_exists=True):
        if n.name == "Project" and n is not top:
            out |= set(n.PV)
        elif n.name == "values":
            out |= {v for row in n.res for v in row}
        elif n.name == "Group":
            out |= {e for e in (n.expr or []) if isinstance(e, Variable)}
        elif n.name in ("Extend", "Filter") or (n.name == "LeftJoin" and n.expr is not None):
            out |= _reads(n.expr)
        elif n.name == "AggregateJoin":
            out |= {v for a in n.A for v in _reads(a.vars)}
    return out


def _term(term: object) -> str:
    return f"?{term}" if isinstance(term, Variable) else f"<{term}>"


def _triples(algebra: CompValue) -> list[tuple[Any, Any, Any]]:
    """Every triple pattern of the query, EXISTS bodies and subqueries included."""
    return [t for n in _nodes(algebra, into_exists=True) if n.name == "BGP" for t in n.triples]


# ── R4 ────────────────────────────────────────────────────────────────────────

_SELECTS = ("SelectQuery", "SubSelect")
_TREE_CONTAINERS = (list, tuple, ParseResults)


def _tree_nodes(root: object, stop: tuple[str, ...] = ()) -> Iterator[CompValue]:
    """Every CompValue of a parse tree, not descending below a node named in ``stop``."""
    nodes = _iter(root, lambda n: n.name not in stop, _TREE_CONTAINERS)
    return (n for n in nodes if isinstance(n, CompValue))


def _is_aggregate(node: object) -> bool:
    return isinstance(node, CompValue) and node.name.startswith("Aggregate_")


def _plain_reads(expr: object) -> set[Variable]:
    """The variables a parse-tree expression reads outside aggregates and EXISTS bodies (neither reads the row)."""
    reads = _iter(expr, lambda n: not (_is_aggregate(n) or n.name in _EXISTS), _TREE_CONTAINERS)
    return {v for v in reads if isinstance(v, Variable)}


def _conditions(clause: object) -> list[Any]:
    return list(clause.condition) if isinstance(clause, CompValue) else []


def _group_keys(group: object) -> set[Variable]:
    """GROUP BY keys; a bare expression's variables count as keys too, so it never causes a finding."""
    keys: set[Variable] = set()
    for cond in _conditions(group):
        if isinstance(cond, Variable):
            keys.add(cond)
        elif isinstance(cond, CompValue) and cond.name == "GroupAs" and cond.var is not None:
            keys.add(cond.var)
        else:
            keys |= _plain_reads(cond)
    return keys


def _aggregation(tree: object) -> list[Finding]:
    """R4 for every (sub)SELECT of the parse tree; each has its own GROUP BY scope."""
    findings: list[Finding] = []
    for node in _tree_nodes(tree):
        if node.name in _SELECTS:
            findings += _ungrouped(node)
    return findings


def _ungrouped(select: CompValue) -> list[Finding]:
    # Attribute access, not .get(): CompValue.get returns the key itself for a missing one.
    projection = list(select.projection or [])
    having = _conditions(select.having)
    clauses = [*projection, *having, *_conditions(select.orderby)]
    grouped = select.groupby is not None or any(
        _is_aggregate(n) for c in clauses for n in _tree_nodes(c, stop=(*_EXISTS, *_SELECTS))
    )
    if not grouped:
        return []
    if "projection" not in select:
        return [
            Finding(
                "aggregation",
                "SELECT * cannot be combined with GROUP BY or an aggregate: name the group keys and aggregates to "
                "return.",
            )
        ]
    keys = _group_keys(select.groupby)
    aliases: dict[Variable, object] = {}  # SELECT alias -> its expression, in order
    missing: set[Variable] = set()
    alias_reads: set[Variable] = set()
    for item in projection:
        expr = item.expr
        reads = _plain_reads(expr) if expr is not None else {item.var}
        missing |= reads - keys - aliases.keys()
        alias_reads |= reads & aliases.keys()
        if item.evar is not None:
            aliases[item.evar] = expr
    having_reads = {v for cond in having for v in _plain_reads(cond)} - keys
    findings = []
    if missing:
        x = f"?{min(missing)}"
        findings.append(
            Finding(
                "aggregation",
                f"SELECT returns {_names(missing)}, which is neither a group key nor aggregated, so each group returns "
                f"an arbitrary one of its values. Group by it (GROUP BY {_names(missing)}) or aggregate it, e.g. "
                f"SAMPLE({x}) or MIN({x}).",
            )
        )
    for v in sorted(having_reads & aliases.keys()):
        agg = _aggregate_in(aliases[v])
        fix = f"write {agg} where HAVING reads ?{v}" if agg else "repeat the expression"
        findings.append(
            Finding(
                "grouped_alias",
                f"HAVING runs before SELECT expressions, so ?{v} is unbound there and the filter drops every group; "
                f"repeat the aggregate: {fix}.",
            )
        )
    if having_reads - aliases.keys():
        findings.append(
            Finding(
                "aggregation",
                f"HAVING reads {_names(having_reads - aliases.keys())}, which is not a group key, so it tests an "
                "arbitrary value from each group. Filter on an aggregate such as MAX(?x), or group by the variable.",
            )
        )
    for v in sorted(alias_reads):
        agg = _aggregate_in(aliases[v])
        findings.append(
            Finding(
                "grouped_alias",
                f"A SELECT expression reads ?{v}, an alias of the same grouped SELECT; per the spec it is unbound "
                "there, and engines differ. Repeat the "
                + (f"aggregate expression instead: {agg}." if agg else "expression that defines it instead."),
            )
        )
    return findings


_AGGREGATE_NAMES = {"GroupConcat": "GROUP_CONCAT"}


def _aggregate_in(expr: object) -> str | None:
    """The first aggregate of a parse-tree expression, written out when its argument is ``*`` or a variable."""
    for node in _tree_nodes(expr, stop=(*_EXISTS, *_SELECTS)):
        if _is_aggregate(node):
            kind = node.name.split("_", 1)[1]
            func = _AGGREGATE_NAMES.get(kind, kind.upper())
            args = node.vars
            inner = next(iter(_plain_reads(args)), None) if args != "*" else "*"
            if inner is None or (args != "*" and len(_plain_reads(args)) != 1):
                return f"{func}(...)"
            distinct = "DISTINCT " if node.distinct else ""
            return f"{func}({distinct}{'*' if inner == '*' else f'?{inner}'})"
    return None


def _names(variables: Iterable[Variable]) -> str:
    return ", ".join(f"?{v}" for v in sorted(variables))


# ── R5 ────────────────────────────────────────────────────────────────────────


def plain_counts(algebra: CompValue) -> list[Variable]:
    """The variables counted with a plain ``COUNT(?x)`` (no DISTINCT) in any (sub)query, HAVING and ORDER BY too."""
    out = [
        a.vars
        for n in _nodes(algebra, into_exists=True)
        if n.name == "AggregateJoin"
        for a in n.A
        if a.name == "Aggregate_Count" and not a.distinct and isinstance(a.vars, Variable)
    ]
    return list(dict.fromkeys(out))


def typed_plain_counts(sparql: str) -> list[Variable]:
    """Plain ``COUNT(?x)`` over a variable typed with ``rdf:type``; empty if the query does not parse."""
    try:
        algebra = parse(sparql).algebra
    except Exception:
        return []
    typed = {s for s, p, _ in _triples(algebra) if p == RDF.type and isinstance(s, Variable)}
    return [v for v in plain_counts(algebra) if v in typed]


def _node_variables(triples: list[tuple[Any, Any, Any]], object_properties: set[str]) -> set[Variable]:
    """Variables that denote nodes: subjects, ``rdf:type`` objects and objects of a declared object property."""
    nodes: set[Variable] = set()
    for s, p, o in triples:
        if isinstance(s, Variable):
            nodes.add(s)
        if isinstance(o, Variable) and (p == RDF.type or (isinstance(p, URIRef) and str(p) in object_properties)):
            nodes.add(o)
    return nodes


def _required(node: object) -> set[Variable]:
    """Variables bound on every solution: by a triple, BIND or VALUES outside OPTIONAL, MINUS, EXISTS, one UNION side.

    Such a variable is never unbound, so COUNT(*) is the row count to offer.
    """
    if not isinstance(node, CompValue) or node.name in _EXISTS:
        return set()
    if node.name == "BGP":
        return {term for triple in node.triples for term in triple if isinstance(term, Variable)}
    if node.name == "Extend":
        return _required(node.p) | {node.var}
    if node.name == "values":
        return {v for row in node.res for v in row}
    if node.name in ("LeftJoin", "Minus"):
        return _required(node.p1)
    if node.name == "Union":
        return _required(node.p1) & _required(node.p2)
    return {v for k, child in node.items() if k != "_vars" for v in _required(child)}


# The algebra a single-valued count is read through; any other node (UNION, MINUS, GRAPH, BIND, SERVICE, a subquery,
# a nested aggregate) can repeat a solution, so it keeps the DISTINCT.
_ONE_ROW_NODES = frozenset({"BGP", "Join", "Filter", "LeftJoin", "ToMultiSet", "values"})


def _pattern_nodes(node: object) -> Iterator[CompValue]:
    """The graph-pattern nodes under ``node``, not their expressions (a FILTER condition cannot repeat a solution)."""
    if not isinstance(node, CompValue):
        return
    yield node
    for child in ("p", "p1", "p2"):
        if node.name in _ONE_ROW_NODES and child in node:
            yield from _pattern_nodes(node[child])


def _required_triples(node: object) -> list[tuple[Any, Any, Any]]:
    """The triple patterns every solution matches: not those of an OPTIONAL's right side (unbound when it fails)."""
    if not isinstance(node, CompValue):
        return []
    if node.name == "BGP":
        return list(node.triples)
    if node.name == "LeftJoin":
        return _required_triples(node.p1)
    if node.name == "Join":
        return _required_triples(node.p1) + _required_triples(node.p2)
    if node.name == "Filter":
        return _required_triples(node.p)
    return []


def _one_row_each(v: Variable, algebra: CompValue, single_valued: frozenset[tuple[str, bool]]) -> bool:
    """Whether every solution counted by a plain ``COUNT(?v)`` binds a different ``?v``: then it needs no DISTINCT.

    Holds when ?v determines every other variable of the grouped pattern through declared single-valued steps of
    its required triples (a functional property from subject to object, an inverse-functional one from object to
    subject, from ``?v`` or a constant), and every triple, OPTIONAL ones too, then has all its terms determined: an
    RDF graph is a set, so a fully bound triple matches at most once and no solution repeats ``?v``. Only basic
    graph patterns, joins, filters, OPTIONALs and VALUES with distinct, fully bound rows are read (see
    ``_ONE_ROW_NODES``); a blank node in a pattern is an existential variable no step determines, so it keeps the
    DISTINCT, as does a property path.
    """
    if not single_valued:
        return False
    patterns = [
        n.p.p
        for n in _nodes(algebra, into_exists=False)
        if n.name == "AggregateJoin"
        and isinstance(n.p, CompValue)
        and any(a.name == "Aggregate_Count" and not a.distinct and a.vars == v for a in n.A)
    ]
    if len(patterns) != 1 or not isinstance(patterns[0], CompValue):
        return False
    nodes = list(_pattern_nodes(patterns[0]))
    if any(n.name not in _ONE_ROW_NODES for n in nodes):
        return False
    triples = [t for n in nodes if n.name == "BGP" for t in n.triples]
    rows = [r for n in nodes if n.name == "values" for r in n.res]
    if not triples or any(not isinstance(p, URIRef) for _, p, _ in triples):
        return False
    if any(isinstance(term, BNode) for t in triples for term in t):
        return False
    if any(isinstance(value, str) and not isinstance(value, Node) for r in rows for value in r.values()):
        return False  # rdflib keeps UNDEF as the plain string "UNDEF": a row that binds nothing there
    if len({tuple(sorted(r.items())) for r in rows}) != len(rows):
        return False  # a repeated VALUES row repeats every solution it joins
    determined = {v}

    def known(term: object) -> bool:
        return not isinstance(term, Variable) or term in determined

    required = _required_triples(patterns[0])
    grown = True
    while grown:
        grown = False
        for s, p, o in required:
            if known(s) and isinstance(o, Variable) and o not in determined and (str(p), False) in single_valued:
                determined.add(o)
                grown = True
            if known(o) and isinstance(s, Variable) and s not in determined and (str(p), True) in single_valued:
                determined.add(s)
                grown = True
    return all(known(s) and known(o) for s, _, o in triples) and all(known(k) for r in rows for k in r)


def _counts(
    algebra: CompValue,
    join_paths: list[Mapping[str, Any]],
    single_valued: frozenset[tuple[str, bool]] = frozenset(),
    waived: list[str] | None = None,
) -> list[Finding]:
    object_properties = {str(path["uri"]) for path in join_paths if path.get("uri")}
    nodes = _node_variables(_triples(algebra), object_properties)
    required = _required(algebra)
    findings = []
    for v in plain_counts(algebra):
        if v not in nodes:
            continue  # a literal value: whether its repeats count is the question's call
        if _one_row_each(v, algebra, single_valued):
            if waived is not None:
                waived.append(str(v))
            continue  # every solution binds a different ?v: COUNT(?v) is already the distinct count
        rows = (
            "COUNT(*) counts rows"
            if v in required
            else f"to count the rows where it is bound, use SUM(IF(BOUND(?{v}), 1, 0))"
        )
        findings.append(
            Finding(
                "count",
                f"COUNT(?{v}) counts join rows, and ?{v} is an entity: rows repeat on every 1-to-many join. Count "
                f"entities with COUNT(DISTINCT ?{v}); {rows}.",
            )
        )
    return findings


# ── wrapped equality ──────────────────────────────────────────────────────────

_STRING_WRAPPERS = ("Builtin_LCASE", "Builtin_UCASE", "Builtin_STR")


def _unwrapped(term: object) -> tuple[object, bool]:
    """The term under LCASE / UCASE / STR, and whether any wrapper was there."""
    wrapped = False
    while isinstance(term, CompValue) and term.name in _STRING_WRAPPERS:
        term, wrapped = term.arg, True
    return term, wrapped


def _wrapped_equalities(algebra: CompValue) -> list[Finding]:
    """A FILTER condition equating a string function of a triple's object with a string literal.

    ``?c ind:title ?t . FILTER(LCASE(STR(?t)) = LCASE("Game of Thrones"))`` asks the store to read and convert every
    title, where ``?c ind:title "Game of Thrones"`` is one index lookup. The name lookup handles case and spelling
    (the query is told how a name is stored), so the literal belongs in the triple pattern. Only a FILTER's own
    conditions (``&&`` conjuncts) are read: an expression in BIND, SELECT or an aggregate computes a value, it does
    not select rows. Canonical, not a defect: the query means what it says, it is only slow, so the finding is
    waived on the last attempt.
    """
    objects = {o for n in _nodes(algebra, into_exists=True) if n.name == "BGP" for _, _, o in n.triples}
    found: dict[str, list[str]] = {}
    for node in _nodes(algebra, into_exists=True):
        if node.name != "Filter":
            continue
        for condition in _conjuncts(node.expr):
            if not (isinstance(condition, CompValue) and condition.name == "RelationalExpression"):
                continue
            if condition.op != "=":
                continue
            for side, other in ((condition.expr, condition.other), (condition.other, condition.expr)):
                var, wrapped = _unwrapped(side)
                value, _ = _unwrapped(other)
                if wrapped and isinstance(var, Variable) and var in objects and _string_literal(value):
                    shown = f'"{value}"' + (f"@{value.language}" if value.language else "")
                    found.setdefault(str(var), []).append(shown)
    return [
        Finding(
            "wrapped_equality",
            f"?{var} is compared with {', '.join(dict.fromkeys(values))} through LCASE/UCASE/STR, so the store reads "
            'every value. Put the name in the triple pattern instead (?x <property> "Name" ., or VALUES for '
            "several names), in its stored form; how a name is stored is looked up for you before the query runs. "
            f"If ?{var} is needed elsewhere, bind it with VALUES rather than dropping it.",
        )
        for var, values in found.items()
    ]


def _conjuncts(expr: object) -> list[object]:
    """A condition's ``&&`` parts (one part when it has none)."""
    if isinstance(expr, CompValue) and expr.name == "ConditionalAndExpression":
        return [part for e in [expr.expr, *(expr.other or [])] for part in _conjuncts(e)]
    return [expr]


def _string_literal(term: object) -> bool:
    return isinstance(term, Literal) and (term.language is not None or term.datatype in (None, XSD.string))
