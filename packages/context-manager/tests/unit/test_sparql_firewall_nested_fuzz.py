# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fuzz pass: a GRAPH or SERVICE at any nesting of EXISTS, NOT EXISTS, MINUS, OPTIONAL, UNION and subqueries.

Every nesting up to three deep, in every read form, wraps an inner pattern. A forbidden inner pattern must be
refused wherever it sits (rdflib's algebra drops some nestings; the endpoint runs the text), and a harmless one
must still be admitted, so the gate refuses by what the query does, not by how deep it is.
"""

from __future__ import annotations

import itertools

import pytest
from coa_serve.tier2.sparql.firewall import FirewallRule, SPARQLFirewall, UnsafeSPARQLError

pytestmark = pytest.mark.unit

_G = "https://example.test/affinity/graph"
_OTHER = "https://ontology-workbench.local/OTHER-NAMESPACE/some-ontology"

# Each wrapper puts ``{x}`` one group deeper.
_WRAPPERS = {
    "filter-exists": "FILTER EXISTS {{ ?s ?p ?o {x} }}",
    "filter-not-exists": "FILTER NOT EXISTS {{ ?s ?p ?o {x} }}",
    "filter-call-exists": "FILTER(EXISTS {{ ?s ?p ?o {x} }})",
    "bind-exists": "BIND(EXISTS {{ ?s ?p ?o {x} }} AS ?b)",
    "minus": "MINUS {{ ?s ?p ?o {x} }}",
    "optional": "OPTIONAL {{ ?s ?p ?o {x} }}",
    "union": "{{ ?s ?p ?o {x} }} UNION {{ ?s ?p ?o }}",
    "subquery": "{{ SELECT ?s WHERE {{ ?s ?p ?o {x} }} }}",
}
_FORMS = {
    "select": "SELECT ?s WHERE {{ ?s ?p ?o {x} }}",
    "ask": "ASK {{ ?s ?p ?o {x} }}",
    "construct": "CONSTRUCT {{ ?s ?p ?o }} WHERE {{ ?s ?p ?o {x} }}",
}
_FORBIDDEN = {
    "service-iri": ("SERVICE <https://attacker.example/sparql> { ?s ?q ?r }", FirewallRule.FEDERATED),
    "service-var": ("SERVICE ?ep { ?s ?q ?r }", FirewallRule.FEDERATED),
    "service-silent": ("SERVICE SILENT <https://attacker.example/sparql> { ?s ?q ?r }", FirewallRule.FEDERATED),
    "graph-other": (f"GRAPH <{_OTHER}> {{ ?s ?q ?r }}", FirewallRule.GRAPH_SCOPE),
    "graph-var": ("GRAPH ?g { ?s ?q ?r }", FirewallRule.GRAPH_SCOPE),
}


def _nestings(depth: int):
    return itertools.product(_WRAPPERS, repeat=depth)


def _query(form: str, path: tuple[str, ...], inner: str) -> str:
    for name in reversed(path):
        inner = _WRAPPERS[name].format(x=inner)
    return _FORMS[form].format(x=inner)


_PATHS = [path for depth in (1, 2) for path in _nestings(depth)]
# Depth three: every wrapper above an EXISTS group holding a FILTER EXISTS (the shape rdflib's algebra drops).
_PATHS += [(outer, "filter-exists", "filter-exists") for outer in _WRAPPERS]
_PATH_IDS = ["/".join(path) for path in _PATHS]


@pytest.mark.parametrize("form", _FORMS)
@pytest.mark.parametrize("path", _PATHS, ids=_PATH_IDS)
@pytest.mark.parametrize("forbidden", _FORBIDDEN)
def test_a_forbidden_pattern_is_refused_at_any_nesting(forbidden, path, form):
    inner, rule = _FORBIDDEN[forbidden]
    with pytest.raises(UnsafeSPARQLError) as exc:
        SPARQLFirewall().check(_query(form, path, inner), named_graph=_G)
    # The rule is the pattern's own, or F4 when only the cross-check between views catches it.
    assert exc.value.rule in (rule, FirewallRule.FAIL_CLOSED)


@pytest.mark.parametrize("form", _FORMS)
@pytest.mark.parametrize("path", _PATHS, ids=_PATH_IDS)
def test_the_sources_own_graph_is_refused_at_any_nesting_on_a_default_graph_source(path, form):
    with pytest.raises(UnsafeSPARQLError):
        SPARQLFirewall().check(_query(form, path, f"GRAPH <{_G}> {{ ?s ?q ?r }}"), named_graph=None)


@pytest.mark.parametrize("form", _FORMS)
@pytest.mark.parametrize("path", _PATHS, ids=_PATH_IDS)
@pytest.mark.parametrize("named_graph", [_G, None], ids=["named", "default"])
def test_a_harmless_pattern_is_admitted_at_any_nesting(named_graph, path, form):
    safe = SPARQLFirewall().check(_query(form, path, "FILTER(?o != 0)"), named_graph=named_graph)
    assert "SERVICE" not in safe.sparql


@pytest.mark.parametrize("form", _FORMS)
@pytest.mark.parametrize("path", _PATHS, ids=_PATH_IDS)
def test_the_sources_own_graph_is_admitted_at_any_nesting(path, form):
    """Including where rdflib's algebra drops a FILTER [NOT] EXISTS nested in another EXISTS group: the gate reads
    the parse tree too, so it sees the GRAPH there and admits the source's own graph rather than failing closed."""
    SPARQLFirewall().check(_query(form, path, f"GRAPH <{_G}> {{ ?s ?q ?r }}"), named_graph=_G)
