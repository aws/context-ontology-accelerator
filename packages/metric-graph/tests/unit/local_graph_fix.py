# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Test-only: RDFLib evaluation of GRAPH <iri> that answers an anchored read correctly.

The service never sends an anchored read to RDFLib (the anchor is for the remote engine only), so this hook is
registered only by the tests that check the anchor's answers on the local dataset, and removed after each.
"""

from __future__ import annotations

from collections.abc import Generator, Iterator

import pytest
from rdflib import URIRef
from rdflib.plugins.sparql import CUSTOM_EVALS
from rdflib.plugins.sparql.evaluate import evalPart
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import FrozenBindings, QueryContext

HOOK = "coa_test_local_graph"


def graph_rows(ctx: QueryContext, part: CompValue) -> Generator[FrozenBindings, None, None]:
    """GRAPH <iri> { ... } for the local engine, each solution leaving it in its own context.

    RDFLib restores the outer graph by assigning it on the context each solution carries, and a join hands one
    context to every solution it merges from one left row. With a subquery as the left operand (the segment anchor)
    the first solution's restore moved the later ones' FILTER EXISTS to the default graph, which is empty here, and
    dropped them. Each solution gets a copy of its context instead, so nothing shared is assigned.
    """
    outer, copies = ctx.graph, {}
    inner = ctx.clone().pushGraph(ctx.dataset.get_context(part.term))
    for row in evalPart(inner, part.p):
        copy = copies.get(id(row.ctx))
        if copy is None:
            copy = copies[id(row.ctx)] = (row.ctx, row.ctx.clone())
            copy[1].graph = outer
        yield FrozenBindings(copy[1], row.items())


def local_graph(ctx: QueryContext, part: CompValue) -> Generator[FrozenBindings, None, None]:
    """A GRAPH over a fixed IRI; any other part is left to RDFLib."""
    if part.name != "Graph" or not isinstance(part.get("term"), URIRef):
        raise NotImplementedError
    try:
        ctx.dataset  # noqa: B018 - raises where the query runs on a single graph, which RDFLib then refuses itself
    except Exception as error:
        raise NotImplementedError from error
    return graph_rows(ctx, part)


@pytest.fixture
def local_graph_fix() -> Iterator[None]:
    CUSTOM_EVALS[HOOK] = local_graph
    try:
        yield
    finally:
        CUSTOM_EVALS.pop(HOOK, None)
