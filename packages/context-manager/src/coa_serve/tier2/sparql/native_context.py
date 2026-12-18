# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Native graph context whose class and property declarations may live in different modules."""

from __future__ import annotations

from coa_common.constants import StructuredBackend

from ...query_utils import (
    _MAX_INLINED_GRAPHS,
    MAPPED_DOMAIN_IRI,
    MAPPED_RANGE_IRI,
    PHYSICAL_NAME_IRI,
    graph_scoped_body,
    object_property_parts,
    object_property_select,
    placed_by_mapping,
    safe_graph_iris,
    unmapped_property_filter,
)
from ...query_utils import backend_gate as _single_graph_backend_gate
from ..ontop.tbox_context import (
    _IS_MAPPED_IRI,
    _IS_MAPPED_PATTERN,
    TBoxContextBuilder,
    _property_gate,
    datatype_property_triples,
)


class GraphScope:
    """Scope individual query parts to namespace graphs so a property and its class can live in different modules.

    For prefix-based queries, append :meth:`filters` to the top-level WHERE clause. Use :meth:`group` inside
    OPTIONAL, NOT EXISTS and UNION so unmatched branches retain their original semantics.
    """

    def __init__(self, graph_uri_prefix: str, graph_iris: list[str] | None = None) -> None:
        """Bind the namespace's graphs; see :func:`graph_scoped_body` for the arguments."""
        self._prefix = graph_uri_prefix
        self._graph_iris = safe_graph_iris(graph_iris)
        self._inlined = bool(self._graph_iris) and len(self._graph_iris) <= _MAX_INLINED_GRAPHS
        self._parts = 0
        self._hoisted: list[str] = []

    def __call__(self, body: str) -> str:
        """``body`` scoped to some graph of the namespace, as a top-level part (see the class docstring)."""
        if self._inlined:
            return self._block(body)
        block, graph_filter = self._fallback(body)
        self._hoisted.append(graph_filter)
        return block

    def group(self, *bodies: str) -> str:
        """``bodies``, each scoped to some graph of the namespace, as one self-contained group."""
        if self._inlined:
            parts = [self._block(b) for b in bodies]
        else:
            parts = [part for b in bodies for part in self._fallback(b)]
        return "          {\n" + "\n".join(parts) + "\n          }"

    def filters(self) -> str:
        """The fallback's graph filters of the top-level parts, for the top level of the WHERE clause."""
        return "\n".join(self._hoisted)

    def _block(self, body: str) -> str:
        return f"          {{\n{graph_scoped_body(body, self._prefix, self._graph_iris)}\n          }}"

    def _fallback(self, body: str) -> tuple[str, str]:
        var = "g" if self._parts == 0 else f"g{self._parts}"
        self._parts += 1
        return (
            f"          GRAPH ?{var} {{\n{body}\n          }}",
            f'          FILTER(STRSTARTS(STR(?{var}), "{self._prefix}"))',
        )


def backend_gate(var: str, backend: StructuredBackend, scope: GraphScope | None = None) -> str:
    """For SQL, exclude a class if any scoped module declares the graph-backend marker."""
    if scope is None or backend == StructuredBackend.RDF_SPARQL:
        return _single_graph_backend_gate(var, backend)
    graph_marker = _single_graph_backend_gate(var, StructuredBackend.RDF_SPARQL)
    return f"FILTER NOT EXISTS {{\n{scope.group(f'            {graph_marker}')}\n          }}"


def object_properties_sparql(
    graph_uri_prefix: str,
    *,
    limit: int,
    mapped_gate_iri: str | None = None,
    with_comment: bool = False,
    graph_iris: list[str] | None = None,
    domain_iris: list[str] | None = None,
    physical: bool = False,
    query_backend: StructuredBackend | None = None,
) -> str:
    """Fetch properties, class gates and labels across modules. A property's declaration must share one graph.

    DISTINCT removes repeated solutions across graphs. The limit counts label combinations. As in
    ``query_utils.object_properties_sparql``, an object property deploy marked unmapped is never returned, unless
    `query_backend` is ``RDF_SPARQL``, and `physical` places each edge where the mapping puts it and binds each end's
    table name (``?domainName`` / ``?rangeName``).
    """
    comment_select, comment_pattern, domain_values = object_property_parts(with_comment, domain_iris)
    # Each term in its own module's graph: the property's triples, each end class's gates, and each end class's
    # label (a property in one module routinely joins classes of others, and labels may sit in a translation
    # module; see GraphScope). The anchor goes into both parts that bind ?domain, so each starts from the bound set.
    scope = GraphScope(graph_uri_prefix, graph_iris)
    # Deploy writes the unmapped marker into the property's own graph, so it is matched with the declaration.
    unmapped = ""
    if query_backend != StructuredBackend.RDF_SPARQL:
        unmapped = f"\n            {unmapped_property_filter('?op')}"
    edge_ends = "?op rdfs:domain ?domain .\n            ?op rdfs:range ?range ."
    physical_select = ""
    if physical:
        edge_ends = (
            placed_by_mapping("?op", "domain", MAPPED_DOMAIN_IRI, "?domain")
            + "\n            "
            + placed_by_mapping("?op", "range", MAPPED_RANGE_IRI, "?range")
        )
        physical_select = " ?domainName ?rangeName"
    property_part = (
        f"            {domain_values}?op a owl:ObjectProperty .\n            {edge_ends}{unmapped}\n"
        f"            OPTIONAL {{ ?op rdfs:label ?opLabel }}{comment_pattern}"
    )
    parts = [scope(property_part)]
    exclusions = []
    for end, anchor in (("domain", domain_values), ("range", "")):
        name = f"\n            OPTIONAL {{ ?{end} <{PHYSICAL_NAME_IRI}> ?{end}Name }}" if physical else ""
        parts.append(scope(f"            {anchor}?{end} rdfs:label ?{end}Label .{name}"))
        gates = [f"?{end} <{mapped_gate_iri}> true ." if mapped_gate_iri else ""]
        if query_backend == StructuredBackend.RDF_SPARQL:
            gates.append(backend_gate(end, query_backend))
        elif query_backend is not None:  # "not a graph class": no marker in ANY graph of the namespace
            exclusions.append(f"          {backend_gate(end, query_backend, scope)}")
        if any(gates):
            parts.append(scope("\n".join(f"            {g}" for g in gates if g)))
    body = "\n".join([*parts, scope.filters(), *exclusions])
    return object_property_select(body, comment_select + physical_select, limit, distinct=True)


def _class_gate(backend: StructuredBackend = StructuredBackend.SQL, scope: GraphScope | None = None) -> str:
    """The class gate for ``backend``: the isMapped marker plus the backend signal, per module with ``scope``."""
    return f"{_IS_MAPPED_PATTERN}\n            {backend_gate('class', backend, scope)}"


def _parent_pattern(scope: GraphScope, backend: StructuredBackend = StructuredBackend.SQL) -> str:
    """Retrieve only mapped parents of the same backend. The edge and parent marker can live in different modules."""
    edge = "            ?class rdfs:subClassOf ?parentClass ."
    if backend == StructuredBackend.RDF_SPARQL:
        parent = f"            ?parentClass <{_IS_MAPPED_IRI}> true . {backend_gate('parentClass', backend)}"
        return f"OPTIONAL {{\n{scope.group(edge, parent)}\n          }}"
    parent = f"            ?parentClass <{_IS_MAPPED_IRI}> true ."
    exclusion = backend_gate("parentClass", backend, scope)  # no graph marker in any graph of the namespace
    return f"OPTIONAL {{\n{scope.group(edge, parent)}\n          {exclusion}\n          }}"


class NativeTBoxContextBuilder(TBoxContextBuilder):
    """Scope terms independently across modules and remove duplicate matches with SELECT DISTINCT."""

    _object_properties_sparql = staticmethod(object_properties_sparql)
    _property_select = "SELECT DISTINCT"

    def _count_where(self, graph_uri_prefix: str, graph_iris: list[str] | None, backend: StructuredBackend) -> str:
        scope = GraphScope(graph_uri_prefix, graph_iris)
        body = scope(f"""            ?class a owl:Class .
            {_class_gate(backend, scope)}""")
        return f"{body}\n{scope.filters()}"

    def _classes_where(
        self, graph_uri_prefix: str, graph_iris: list[str] | None, backend: StructuredBackend, match: str = ""
    ) -> str:
        scope = GraphScope(graph_uri_prefix, graph_iris)
        class_part = scope(f"""            ?class a owl:Class .
            {_class_gate(backend, scope)}
            ?class rdfs:label ?label .{match}""")
        return f"{class_part}\n          {_parent_pattern(scope, backend)}\n{scope.filters()}"

    def _properties_where(self, graph_uri_prefix: str, graph_iris: list[str] | None, backend: StructuredBackend) -> str:
        scope = GraphScope(graph_uri_prefix, graph_iris)
        class_gate = f"            ?class a owl:Class .\n            {_class_gate(backend, scope)}"
        properties = datatype_property_triples(require_range=True, gate=_property_gate(backend))
        return f"{scope(class_gate)}\n{scope(properties)}\n{scope.filters()}"

    def _ontology_where(
        self,
        graph_uri_prefix: str,
        graph_iris: list[str] | None,
        backend: StructuredBackend,
        class_values: str,
        prop_values: str,
    ) -> str:
        """UNION operands: each part is a self-contained group, so no graph filter leaves its branch."""
        scope = GraphScope(graph_uri_prefix, graph_iris)
        class_triples = f"""            ?class a owl:Class .
            {_class_gate(backend, scope)}
            ?class rdfs:label ?label ."""
        gate = _property_gate(backend)
        union_clauses: list[str] = []
        if class_values:
            anchored = f"            VALUES (?class) {{ {class_values} }}\n{class_triples}"
            union_clauses.append(f"""
          {{
{scope.group(anchored)}
          {_parent_pattern(scope, backend)}
          OPTIONAL {{
{scope.group(datatype_property_triples(require_range=True, gate=gate))}
          }}
          }}""")
        if prop_values:
            property_triples = f"""            VALUES (?property) {{ {prop_values} }}
{datatype_property_triples(require_range=False, gate=gate)}"""
            union_clauses.append(f"""
          {{
{scope.group(property_triples, class_triples)}
          {_parent_pattern(scope, backend)}
          }}""")
        return " UNION ".join(union_clauses)
