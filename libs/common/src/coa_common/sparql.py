# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SPARQL graph-scoping helpers.

Shared by Serve's query builders and the SHACL Tier-3 graph source.
"""

from __future__ import annotations

import re

import structlog

logger = structlog.get_logger(__name__)

SPARQL_PREFIXES = "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\nPREFIX owl: <http://www.w3.org/2002/07/owl#>\n"

# Above this many resolved graphs we stop inlining and fall back to the prefix
# filter, because the inlined form repeats ``body`` once per graph and a body may
# already carry a 175-IRI ``VALUES ?domain`` anchor. Namespaces publish one graph
# per ontology (1 on Spider 2.0, 2 on BIRD-Interact), so this is a guard against a
# pathological layout, not a working limit.
_MAX_INLINED_GRAPHS = 8

# Graph IRIs are interpolated into ``GRAPH <...>``, so they are guarded at the
# point of interpolation and not only where they are resolved: the resolvers apply
# the same test, but ``graph_iris`` reaches here through plain dataclass fields and
# an ``Any``-typed reuse parameter, neither of which re-validates.
# ``\Z``, not ``$``: ``$`` matches before a trailing newline, so a stray ``\n`` in
# an IRI would pass the guard and reach the interpolation. Stdlib ``re`` is
# enough: the pattern uses nothing from the third-party ``regex`` module.
_SAFE_GRAPH_IRI_RE = re.compile(r"^https?://[^\s<>\"{}|\\^`]+\Z")


def safe_graph_iris(graph_iris: list[str] | None) -> list[str]:
    """Return graph IRIs safe to interpolate into GRAPH <...>."""
    safe = [g for g in graph_iris or [] if _SAFE_GRAPH_IRI_RE.match(g)]
    if graph_iris and len(safe) != len(graph_iris):
        logger.warning(
            "graph_scope_unsafe_iri_dropped",
            dropped=len(graph_iris) - len(safe),
            detail="graph IRI is not safe for angle-bracket interpolation; excluded from the scoped query",
        )
    return safe


def graph_scoped_body(
    body: str, graph_uri_prefix: str, graph_iris: list[str] | None = None, *, without_graph: str | None = None
) -> str:
    """Scope a triple-pattern body to one namespace's named graphs.

    Scoping matters because the bare ``GRAPH ?g`` + ``STRSTARTS`` form matches in
    EVERY graph on the cluster and filters afterwards, so its cost is set by the
    whole store rather than by the namespace: with ~30 ingested namespaces the
    FK-edge query stopped fitting in its timeout (pinning Neptune's CPU at 99%)
    and, because a failed load is never cached, traversal then errored on every
    call.

    SCOPES WITH A CONSTANT ``GRAPH <iri>`` PER GRAPH, NOT ``VALUES ?g`` — do not
    "simplify" it back. Both name the same graphs, but only the constant form is
    pushed into the index scan; a multi-row ``VALUES ?g`` is a materialised solution
    sequence joined against the patterns. That is invisible on a one-graph namespace
    where the row folds to a constant, which is why the ``VALUES`` form measured as a
    large win on Spider 2.0 (1 graph: 16.5s ReadTimeout to 10ms) and then, on the same
    build and an idle cluster, regressed BIRD-Interact (2 graphs) from 1.05s to three
    16.5s ReadTimeouts.

    Falls back to the prefix filter when the caller could not resolve the graphs,
    so an unexpected graph layout degrades to slow rather than to no traversal.

    Args:
        body: The triple patterns to place inside the ``GRAPH`` block. Repeated
            once per graph when several resolve, so ``?g`` must not be projected
            or referenced by the caller — no current caller does.
        graph_uri_prefix: Prefix from :func:`namespace_graph_prefix`, used by the
            fallback filter.
        graph_iris: The namespace's resolved named-graph IRIs, if known. Anything
            that is not a safe IRI ref is dropped here rather than interpolated —
            callers resolve these from the store, so the guard belongs at the point
            of interpolation as well as at the point of resolution.
        without_graph: The last path segment of a graph to leave out, in both
            forms (a resolved IRI ending ``/<segment>``, and a fallback filter).
            None, the default, leaves the query text unchanged.

    Returns:
        The ``GRAPH``-wrapped body: one constant-graph block, a ``UNION`` of them,
        or the ``STRSTARTS``-filtered ``GRAPH ?g`` fallback.
    """
    graph_iris = safe_graph_iris(graph_iris)
    if graph_iris and without_graph is not None:
        graph_iris = [g for g in graph_iris if not g.endswith(f"/{without_graph}")]
    if graph_iris and len(graph_iris) <= _MAX_INLINED_GRAPHS:
        blocks = [f"          GRAPH <{g}> {{\n{body}\n          }}" for g in graph_iris]
        if len(blocks) == 1:
            return blocks[0]
        # UNION operands must be group graph patterns, hence the extra braces.
        return "\n          UNION\n".join(f"          {{\n{b}\n          }}" for b in blocks)
    if graph_iris:
        # Resolution SUCCEEDED and we are still falling back, which is the one
        # degraded case that would otherwise be invisible: the resolver's own cap
        # (tbox_context._MAX_GRAPHS, 50) is well above this one, so a 9..50-graph
        # namespace pays the cluster-wide scan while every log line says the
        # graphs resolved fine. Warn rather than silently degrade — the same
        # reason class truncation warns.
        logger.warning(
            "graph_scope_not_inlined",
            graphs=len(graph_iris),
            max_inlined=_MAX_INLINED_GRAPHS,
            detail="graph IRIs resolved but exceed the inlining cap; falling back to the cluster-wide prefix filter",
        )
    left_out = "" if without_graph is None else f'\n          FILTER(!STRENDS(STR(?g), "/{without_graph}"))'
    prefixed = f'FILTER(STRSTARTS(STR(?g), "{graph_uri_prefix}"))'
    return f"          GRAPH ?g {{\n{body}\n          }}\n          {prefixed}{left_out}"


def named_graphs_sparql(graph_uri_prefix: str, *, limit: int) -> str:
    """Build the query that resolves a namespace's named-graph IRIs.

    Anchored on ``owl:Ontology``, of which there is one subject per published
    graph — a few hundred triples cluster-wide, so this scan is cheap even
    un-bound, unlike the queries it lets :func:`graph_scoped_body` bind.

    Args:
        graph_uri_prefix: Prefix from :func:`namespace_graph_prefix`.
        limit: SPARQL ``LIMIT``; a backstop, since a namespace holds one graph per
            published ontology.

    Returns:
        A SPARQL SELECT binding ``?g``.
    """
    return f"""{SPARQL_PREFIXES}
        SELECT DISTINCT ?g WHERE {{
          GRAPH ?g {{ ?ont a owl:Ontology }}
          FILTER(STRSTARTS(STR(?g), "{graph_uri_prefix}"))
        }} LIMIT {int(limit)}"""


__all__ = ["graph_scoped_body", "named_graphs_sparql", "safe_graph_iris"]
