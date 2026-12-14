# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Native vocabulary and domain checks across ontology modules; instance IRIs are data, not ontology terms."""

from __future__ import annotations

from typing import Any

import structlog
from coa_common.constants import StructuredBackend
from rdflib import RDF, RDFS, URIRef, Variable
from rdflib.plugins.sparql.parserutils import CompValue

from ...clients.base import GraphClient
from ...query_utils import graph_scoped_body, namespace_graph_prefix
from ..ontop.sparql_validator import SPARQLValidator, ValidationResult
from ..sparql_algebra import SAFE_URI_RE, exists_body, parse
from .stored_terms import descendants, negates, read_terms

logger = structlog.get_logger(__name__)
_MAX_TERMS_CHECKED = 20
_MAX_SUPERCLASSES = 200


class NativeSPARQLValidator(SPARQLValidator):
    """Native checks retain the shared validator's syntax and deterministic contract."""

    def __init__(self, graph_client: GraphClient, graph_uri_template: str | None = None) -> None:
        """Bind the graph client and template for the queries a graph source (``RDF_SPARQL``) answers.

        The ``coa:isMapped false`` property marker comes from the R2RML, which maps no class of a
        graph source, so this validator neither reads the marker nor refuses a query for it. A plain ``COUNT`` of a
        typed entity is not refused either: the native query rules judge counts, and the T-Box's Keys section tells
        the writer to count the instance when a declared key allows it.
        """
        super().__init__(graph_client, graph_uri_template, entity_counts=False, backend=StructuredBackend.RDF_SPARQL)

    def _uris_to_check(self, sparql: str, namespace: str) -> list[str]:
        uris = self._vocabulary_iris(sparql)
        if len(uris) > _MAX_TERMS_CHECKED:
            logger.info(
                "uri_check_capped",
                namespace=namespace,
                total=len(uris),
                checked=_MAX_TERMS_CHECKED,
                unchecked=uris[_MAX_TERMS_CHECKED:][:5],
            )
        return uris[:_MAX_TERMS_CHECKED]

    def _vocabulary_iris(self, sparql: str) -> list[str]:
        """Return domain predicates and rdf:type classes, including prefixed terms, paths and EXISTS bodies."""
        terms = read_terms(sparql)
        predicates, classes = terms.predicates, terms.classes
        return sorted(
            u
            for u in predicates | classes
            if u.startswith(("http://", "https://"))
            and not u.startswith(self._STANDARD_PREFIXES)
            and not u.endswith(("#", "/"))
        )

    async def _validate_domain_range(
        self, sparql: str, namespace: str, graph_iris: list[str] | None = None
    ) -> ValidationResult:
        """Reject clear domain or literal-range mismatches. Missing metadata and lookup errors are inconclusive."""
        try:
            pairs = self._extract_typed_property_uses(sparql)
        except Exception as e:
            logger.warning("domain_range_extract_failed", error=str(e), namespace=namespace)
            return ValidationResult(valid=True)
        if not pairs:
            return ValidationResult(valid=True)

        pairs = [(c, p) for c, p in pairs if SAFE_URI_RE.match(c) and SAFE_URI_RE.match(p)][:_MAX_TERMS_CHECKED]
        if pairs:
            try:
                verdicts = await self._domain_verdicts(pairs, namespace, graph_iris)
                if graph_iris and False in verdicts.values():
                    # A compatible domain published in an unmarked graph would read as a mismatch; confirm over the
                    # full prefix before rejecting.
                    verdicts = await self._domain_verdicts(pairs, namespace, None)
            except Exception as e:
                logger.debug("domain_range_check_skipped", error=str(e))
                verdicts = {}  # fail-open on any error
            mismatch = next((pair for pair in pairs if verdicts.get(pair) is False), None)
            if mismatch is not None:
                class_uri, prop_uri = mismatch
                logger.warning("domain_range_mismatch", class_uri=class_uri, prop_uri=prop_uri)
                return ValidationResult(
                    valid=False,
                    error=f"Property <{prop_uri}> used on incompatible class <{class_uri}> (domain mismatch)",
                )

        return await self._validate_literal_ranges(sparql, namespace, graph_iris, _MAX_TERMS_CHECKED)

    def _extract_typed_property_uses(self, sparql: str) -> list[tuple[str, str]]:
        """Pair typed variables with properties in their lexical scope. Exclude multiple types and sibling scopes."""
        types: list[tuple[tuple[Any, ...], Variable, str]] = []
        uses: list[tuple[tuple[Any, ...], Variable, str]] = []
        _collect_typing(parse(sparql).algebra, (), types, uses)
        pairs: list[tuple[str, str]] = []
        for where, var, prop in uses:
            classes = {cls for at, v, cls in types if v == var and where[: len(at)] == at}
            if len(classes) == 1 and not prop.startswith(self._STANDARD_PREFIXES):
                pairs.append((classes.pop(), prop))
        return list(dict.fromkeys(pairs))

    async def _domain_verdicts(
        self, pairs: list[tuple[str, str]], namespace: str, graph_iris: list[str] | None
    ) -> dict[tuple[str, str], bool | None]:
        """Resolve property domains in bulk. Return None when missing data prevents a definitive comparison."""
        prefix = namespace_graph_prefix(self._graph_uri_template, namespace)
        props = sorted({p for _, p in pairs})
        body = f"VALUES ?p {{ {' '.join(f'<{p}>' for p in props)} }} ?p <{RDFS.domain}> ?d"
        domains = await self._bindings(body, "?p ?d", prefix, graph_iris)
        classes = sorted({c for c, p in pairs if domains.get(p)})
        supers = await self._superclasses(classes, prefix, graph_iris) if classes else {}
        verdicts: dict[tuple[str, str], bool | None] = {}
        for c, p in pairs:
            ancestors, incomplete = supers.get(c, ({c}, False))
            if not domains.get(p):
                verdicts[(c, p)] = None
            elif domains[p] & ancestors:
                verdicts[(c, p)] = True
            else:  # an unfinished closure is no evidence of a mismatch
                verdicts[(c, p)] = None if incomplete else False
        return verdicts

    async def _superclasses(
        self, classes: list[str], graph_uri_prefix: str, graph_iris: list[str] | None
    ) -> dict[str, tuple[set[str], bool]]:
        """Follow superclass chains across modules. Flag incomplete closures so a cap cannot cause a false mismatch."""
        reach: dict[str, set[str]] = {}
        todo = set(classes)
        while todo and len(reach) < _MAX_SUPERCLASSES:
            body = f"VALUES ?c {{ {' '.join(f'<{c}>' for c in sorted(todo))} }} ?c <{RDFS.subClassOf}>* ?sup"
            found = await self._bindings(body, "?c ?sup", graph_uri_prefix, graph_iris)
            for c in todo:
                reach[c] = found.get(c, set()) | {c}
            todo = {s for ups in found.values() for s in ups if SAFE_URI_RE.match(s)} - reach.keys()
        out: dict[str, tuple[set[str], bool]] = {}
        for c in classes:
            seen = {c, *descendants(c, reach)}
            out[c] = (seen, bool(seen - reach.keys()))  # a superclass not expanded: the chain may go on
        return out

    async def _bindings(
        self, body: str, variables: str, graph_uri_prefix: str, graph_iris: list[str] | None
    ) -> dict[str, set[str]]:
        """``SELECT DISTINCT ?k ?v`` over ``body`` (scoped like the other checks), as k -> {v}."""
        key, value = variables.replace("?", "").split()
        scoped = graph_scoped_body(body, graph_uri_prefix, graph_iris)
        rows = await self._graph.query(f"SELECT DISTINCT {variables} WHERE {{ {scoped} }}")
        out: dict[str, set[str]] = {}
        for row in rows or []:
            if row.get(key) is not None and row.get(value) is not None:
                out.setdefault(str(row[key]), set()).add(str(row[value]))
        return out


def _collect_typing(
    node: object,
    where: tuple[Any, ...],
    types: list[tuple[tuple[Any, ...], Variable, str]],
    uses: list[tuple[tuple[Any, ...], Variable, str]],
) -> None:
    """Record ``?v a <C>`` (types) and ``?v <p> ?o`` (uses) with ``where``, the chain of scopes they sit in.

    A type applies to a use when its chain is a prefix of the use's: the same group or one nested in it. A negated
    pattern (NOT EXISTS, !EXISTS, the right of MINUS) is not read: its triples need not hold, so a "mismatch" there
    may be the very thing the query excludes.
    """
    if isinstance(node, (list, tuple)):
        for item in node:
            _collect_typing(item, where, types, uses)
        return
    if not isinstance(node, CompValue):
        return
    name, key = node.name, id(node)
    if negates(node):
        return
    if name == "BGP":
        for s, p, o in node.triples:
            if isinstance(s, Variable) and isinstance(p, URIRef):
                if p != RDF.type:
                    uses.append((where, s, str(p)))
                elif isinstance(o, URIRef):
                    types.append((where, s, str(o)))
    elif name == "Union":
        _collect_typing(node.p1, (*where, (key, 1)), types, uses)
        _collect_typing(node.p2, (*where, (key, 2)), types, uses)
    elif name == "Minus":
        _collect_typing(node.p1, where, types, uses)
    elif name == "LeftJoin":
        _collect_typing(node.p1, where, types, uses)
        _collect_typing([node.p2, node.expr], (*where, (key, 2)), types, uses)
    elif name == "Builtin_EXISTS":
        _collect_typing(exists_body(node), (*where, (key,)), types, uses)  # the algebra of the body
    elif name == "Project" or name.endswith("Query"):
        _collect_typing(node.p, ((key,),), types, uses)  # a (sub)query starts a scope of its own
    else:
        _collect_typing([v for k, v in node.items() if k != "_vars"], where, types, uses)
