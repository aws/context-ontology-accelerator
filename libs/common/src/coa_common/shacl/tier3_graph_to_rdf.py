# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier-3 graph-to-RDF adapter for runtime SHACL validation.

The row-based :class:`~coa_common.shacl.row_to_rdf.RowToRdf` turns a Tier-1/Tier-2
result set into an RDF data graph whose focus nodes are ``urn:row:{i}``. Tier-3
(unstructured document synthesis) produces **no rows** — it answers from
retrieved passages — so that adapter cannot feed it. But the namespace's typed
A-Box instances (e.g. ``ind:req-TR-1002-bad a ind:DistributionRequest`` with
``ind:permittedUse`` / ``ind:fromTrust``) ARE persisted in the graph store and
are exactly the focus nodes the published node shapes target.

``Tier3GraphToRdf`` fetches those instances' typed facts straight from the graph
store (via the injected :class:`NeptuneGraphClient`) and builds an rdflib
``Graph`` suitable for ``pyshacl``. It issues a single bounded ``CONSTRUCT`` over
the namespace's named graphs so the whole instance neighbourhood (the request
node's literals AND the one-hop object-property targets it references, such as
``ind:fromTrust ind:TR-1003`` → ``ind:TR-1003 ind:permitsTuition false``) lands
in the data graph. The cross-node SHACL-AF rule needs that hop to
compare ``permittedUse`` against the linked trust's ``permitsTuition``.

Unlike the row adapter this adapter preserves the instances' REAL IRIs as the
focus nodes — a graph validation's identity IS the entity IRI, and the
orchestrator surfaces it on each ``ConformanceWarning.focus`` so the Playground
DQ panel can name the offending instance. The validator's result parser accepts
IRI focus nodes directly (see ``runtime_validator._focus_key``).
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol
from urllib.parse import quote

import structlog
from rdflib import BNode, Graph, Literal, URIRef
from rdflib.namespace import XSD

from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID
from coa_common.sparql import graph_scoped_body, named_graphs_sparql

logger = structlog.get_logger(__name__)


class _GraphQueryClient(Protocol):
    """Structural type for the injected graph client (NeptuneGraphClient).

    Declared as a Protocol rather than importing the concrete client so this
    adapter keeps zero hard dependency on the Neptune layer. ``query`` yields flat
    ``{var: value}`` dicts (used for the graph-IRI lookup); ``query_bindings``
    yields the raw SPARQL JSON bindings (``type``, ``value``, ``datatype``,
    ``xml:lang``) so each term keeps its real type.
    """

    async def query(self, sparql: str, *, max_results: int | None = ...) -> list[dict[str, Any]]: ...

    async def query_bindings(self, sparql: str, *, max_results: int | None = ...) -> list[dict[str, Any]]: ...


# Bound the CONSTRUCT result so a large namespace cannot build an unbounded data
# graph on the serve hot path. The trust demo has a handful of instances; a real
# namespace could have many, but runtime SHACL is informational and fail-open —
# truncation here degrades to "validated a bounded subset", never an error.
DEFAULT_MAX_TRIPLES = 5000

# The governed-metrics graph's last path segment, as the Tier-3 traverser names it.
GOVERNED_GRAPH_SEGMENT = quote(GOVERNED_METRICS_ONTOLOGY_ID, safe="")

# Named-graph IRI resolution (for constant-GRAPH scoping): a namespace holds one
# graph per published ontology, so the cap is a generous backstop, and the
# resolve gets its own short timeout so a hung resolve cannot eat the main query
# budget — it falls back to the (slow but correct) prefix filter instead.
_MAX_NAMESPACE_GRAPHS = 50
_GRAPH_IRI_RESOLVE_TIMEOUT_S = 3.0


class Tier3GraphToRdf:
    """Build an rdflib data graph of a namespace's typed instances from the store.

    The graph client is the SAME injected :class:`NeptuneGraphClient` the Tier-3
    traverser uses, so no new connection/credential path is introduced. The
    ``graph_uri_prefix`` scopes the CONSTRUCT to the namespace's named graphs
    (``{base}/{namespace}/...``), matching how the traverser scopes its reads.
    """

    def __init__(self, graph_client: _GraphQueryClient, *, max_triples: int = DEFAULT_MAX_TRIPLES) -> None:
        """Store the graph client and the per-build triple cap."""
        self._graph = graph_client
        self._max_triples = max_triples
        # Set by build_graph: whether the namespace had more triples than the cap
        # (the graph then holds only whole instances up to it) and how many
        # distinct subjects the graph holds.
        self.truncated = False
        self.subject_count = 0
        # Set by build_graph when the store read itself failed, so a caller that
        # must tell "no data" from "couldn't read" (the dry-run) can.
        self.fetch_failed = False

    async def build_graph(self, namespace: str, graph_uri_prefix: str, *, hide_governed: bool = False) -> Graph:
        """Return an rdflib ``Graph`` of the namespace's A-Box instance facts.

        Issues ONE ``CONSTRUCT`` that pulls, for every typed subject in the
        namespace's named graphs: its ``rdf:type``, every literal-valued property
        it asserts, and every one-hop object-property edge PLUS the literal facts
        of the edge target (so the cross-node rule can hop
        ``request → fromTrust → trust → permitsTuition``). The result is parsed
        into an rdflib graph with the instances' real IRIs as subjects.

        Fail-open: on any client/parse error an EMPTY graph is returned and the
        caller records a benign skip — runtime SHACL never breaks a query.

        ``hide_governed`` leaves the governed-metrics graph out, for a caller
        whose grant declares ``allowedMetrics`` (the traverser hides it too).
        """
        # Resolve the namespace's named-graph IRIs first so the main query is
        # scoped with a constant ``GRAPH <iri>`` per graph rather than a
        # cluster-wide ``GRAPH ?g`` + ``STRSTARTS`` scan. The bare-prefix form
        # matches in EVERY graph on the cluster and filters afterwards, so its
        # cost is set by the whole store: with the trust demo's one graph it
        # measured a 16.5s Neptune ReadTimeout (RetryError) here, exactly the
        # failure graph_scoped_body() documents. This mirrors the established
        # OntologyGraphSource/_resolve_graph_iris pattern (best-effort, own short
        # timeout, falls back to the prefix filter when resolution fails).
        graph_iris = await self._resolve_graph_iris(graph_uri_prefix)
        sparql = self._build_construct(graph_uri_prefix, graph_iris, hide_governed=hide_governed)
        self.truncated = False
        self.subject_count = 0
        self.fetch_failed = False
        try:
            # One row past the cap tells us the namespace was larger than the cap.
            rows = await self._graph.query_bindings(sparql, max_results=self._max_triples + 1)
        except Exception as e:  # service boundary: informational feature never breaks a query
            logger.warning("tier3_shacl_graph_fetch_error", namespace=namespace, error=type(e).__name__)
            self.fetch_failed = True
            return Graph()
        if len(rows) > self._max_triples:
            # Rows are ordered by subject, so only the last subject can be cut
            # part-way. Drop all of its rows: a half-read instance would fail
            # sh:minCount for properties that are simply past the cap.
            rows = rows[: self._max_triples]
            last = _binding_value(rows[-1].get("s")) if rows else None
            while rows and _binding_value(rows[-1].get("s")) == last:
                rows.pop()
            self.truncated = True
        return self._rows_to_graph(rows, namespace)

    def _build_construct(
        self, graph_uri_prefix: str, graph_iris: list[str] | None = None, *, hide_governed: bool = False
    ) -> str:
        """Build the bounded SELECT-of-triples query scoped to the namespace graphs.

        Emits two shapes of triple row, UNION-ed:
          (a) every typed subject's OWN asserted triples — ``(?s, ?p, ?o)``;
          (b) the one-hop neighbourhood: for an object-property edge
              ``?s ?edge ?mid`` (``?mid`` an IRI), the TARGET node's own triples
              ``(?mid, ?p, ?o)`` — emitted with ``?mid`` as the SUBJECT so the
              target's facts are attached to the TARGET, not collapsed onto ``?s``.

        Branch (b) is what lets the cross-node rule hop
        ``request --fromTrust--> trust --permitsTuition--> value``: the rule's
        SPARQL binds ``?other_node <permitsTuition> ?other`` and therefore needs
        the triple ``(trust, permitsTuition, …)`` to carry the TRUST as subject.
        Selecting ``?s`` for both branches would attribute the trust's
        ``permitsTuition`` to the request node, so the cross-node rule would
        never fire.

        ``graph_uri_prefix`` is matched with ``STRSTARTS`` exactly as the Tier-3
        traverser scopes reads, so only this namespace's named graphs contribute.
        """
        # The prefix is a server-derived URI (never user input): it comes from
        # GRAPH_URI_TEMPLATE formatted with the resolved namespace. Still, keep it
        # inside a STRSTARTS filter (not string-concatenated into a GRAPH clause)
        # so a malformed template degrades to "matches nothing", never to an
        # injected clause.
        escaped_prefix = graph_uri_prefix.replace("\\", "\\\\").replace('"', '\\"')
        # Body goes INSIDE a GRAPH block and must NOT reference ?g — graph_scoped_body
        # repeats it once per resolved constant-graph IRI (or wraps it in the
        # ?g+STRSTARTS fallback when the graphs could not be resolved).
        # Each UNION branch binds its own subject. A branch is evaluated on its
        # own before it is joined with what is outside it, so a ``BIND(?subj AS
        # ?s)`` whose ``?subj`` is bound OUTSIDE the branch binds nothing there:
        # the branch then reads every triple in the graph, and the join with the
        # typed subjects is a cross product (rows = typed subjects x triples).
        body = """    {
      ?s a ?cls .
      ?s ?p ?o .
    } UNION {
      ?subj a ?cls .
      ?subj ?edge ?s .
      FILTER(isIRI(?s))
      ?s ?p ?o .
    }"""
        scoped = graph_scoped_body(
            body, escaped_prefix, graph_iris, without_graph=GOVERNED_GRAPH_SEGMENT if hide_governed else None
        )
        # A bare ``LIMIT`` with no ``ORDER BY`` makes the slice
        # NONDETERMINISTIC on a namespace exceeding ``_max_triples`` — a different
        # arbitrary subset each run, and an instance's triples can be split across
        # the cap so a required property lands outside the window and SHACL reports
        # a SPURIOUS violation. ``ORDER BY ?s ?p ?o`` makes the truncation stable
        # AND groups every subject's triples contiguously, so the cap falls on a
        # subject boundary far more often than at random and whole-instance
        # neighbourhoods are kept together up to the limit. ``DISTINCT``: a
        # subject with several types, or a target reached by several edges,
        # would otherwise repeat its triples and spend the cap on duplicates.
        return f"""
SELECT DISTINCT ?s ?p ?o WHERE {{
{scoped}
}}
ORDER BY ?s ?p ?o
LIMIT {self._max_triples + 1}
""".strip()

    async def _resolve_graph_iris(self, graph_uri_prefix: str) -> list[str] | None:
        """Resolve the namespace's named-graph IRIs for constant-GRAPH scoping.

        Returns the resolved IRIs, or ``None`` when resolution fails, times out,
        or yields nothing — in which case :func:`graph_scoped_body` degrades to
        the cluster-wide prefix filter (slow but correct). The resolve gets its
        OWN short timeout so a hung resolve cannot eat the whole budget and leave
        no time for the fallback. Never raises: this is a cheap optimisation, not
        a correctness dependency. Mirrors
        ``OntologyGraphSource._resolve_graph_iris``.
        """
        try:
            rows = await asyncio.wait_for(
                self._graph.query(named_graphs_sparql(graph_uri_prefix, limit=_MAX_NAMESPACE_GRAPHS)),
                timeout=_GRAPH_IRI_RESOLVE_TIMEOUT_S,
            )
        except TimeoutError:
            logger.warning("tier3_shacl_graph_iri_resolve_timeout", timeout_s=_GRAPH_IRI_RESOLVE_TIMEOUT_S)
            return None
        except Exception as exc:  # noqa: BLE001 - best-effort; fall back to the prefix filter
            logger.warning("tier3_shacl_graph_iri_resolve_failed", error=str(exc), error_type=type(exc).__name__)
            return None
        iris = [r["g"] for r in rows if r.get("g")]
        return iris or None

    def _rows_to_graph(self, rows: list[dict], namespace: str) -> Graph:
        """Assemble SPARQL JSON binding rows (``s``, ``p``, ``o``) into an rdflib graph.

        Every term is built from its binding's own type, datatype and language
        (see :func:`term_from_binding`), so dates stay dates, ``"02139"`` stays a
        string and a URL-valued string stays a literal.
        """
        g = Graph()
        for row in rows:
            subj, pred, obj = (term_from_binding(row.get(k)) for k in ("s", "p", "o"))
            if subj is None or pred is None or obj is None:
                continue
            g.add((subj, pred, obj))
        self.subject_count = len(set(g.subjects()))
        logger.info(
            "tier3_shacl_graph_built",
            namespace=namespace,
            triples=len(g),
            subjects=self.subject_count,
            truncated=self.truncated,
        )
        return g


def _binding_value(binding: object) -> str | None:
    return binding.get("value") if isinstance(binding, dict) else None


def term_from_binding(binding: object) -> Any:
    """Build an rdflib term from one SPARQL 1.1 JSON results binding.

    ``uri`` → ``URIRef``; ``bnode`` → ``BNode``; a literal with a ``datatype`` →
    a literal of that datatype; with ``xml:lang`` → a language-tagged literal; a
    plain literal → ``xsd:string`` (RDF 1.1: a simple literal is an
    ``xsd:string``, which is also what string ``sh:in`` members are). Returns
    None for anything that is not a binding.
    """
    if not isinstance(binding, dict) or "value" not in binding:
        return None
    kind = binding.get("type")
    value = str(binding["value"])
    if kind == "uri":
        return URIRef(value)
    if kind == "bnode":
        return BNode(value)
    if kind not in ("literal", "typed-literal"):
        return None
    if binding.get("datatype"):
        return Literal(value, datatype=URIRef(binding["datatype"]))
    if binding.get("xml:lang"):
        return Literal(value, lang=binding["xml:lang"])
    return Literal(value, datatype=XSD.string)


__all__ = ["DEFAULT_MAX_TRIPLES", "Tier3GraphToRdf", "term_from_binding"]
