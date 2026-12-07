# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A GRAPH or SERVICE the algebra drops, and an unbounded DESCRIBE."""

import pytest
from coa_serve.tier2.sparql.firewall import FirewallRule, SPARQLFirewall, UnsafeSPARQLError

pytestmark = pytest.mark.unit

G = "https://example.test/affinity/graph"
OTHER = "https://ontology-workbench.local/OTHER-NAMESPACE/some-ontology"
NESTED = "SELECT ?s WHERE {{ ?s ?p ?o FILTER EXISTS {{ ?s ?p ?o FILTER EXISTS {{ {inner} }} }} }}"


@pytest.mark.parametrize("named_graph", [G, None], ids=["named", "default"])
@pytest.mark.parametrize("inner", [f"GRAPH <{OTHER}> {{ ?s ?q ?r }}", "GRAPH ?g { ?s ?q ?r }"], ids=["iri", "var"])
def test_a_graph_two_filter_exists_deep_is_refused(named_graph, inner):
    with pytest.raises(UnsafeSPARQLError):
        SPARQLFirewall().check(NESTED.format(inner=inner), named_graph=named_graph)


@pytest.mark.parametrize("endpoint", ["<https://attacker.example/sparql>", "?ep"])
def test_a_service_two_filter_exists_deep_is_refused(endpoint):
    with pytest.raises(UnsafeSPARQLError):
        SPARQLFirewall().check(NESTED.format(inner=f"SERVICE {endpoint} {{ ?s ?q ?r }}"), named_graph=G)


@pytest.mark.parametrize(
    "query",
    ["DESCRIBE <https://example.test/affinity/id/hub>", "DESCRIBE ?x WHERE { ?x ?p ?o }"],
    ids=["no-where", "where"],
)
def test_describe_is_refused_because_a_limit_cannot_bound_its_triples(query):
    with pytest.raises(UnsafeSPARQLError) as exc:
        SPARQLFirewall(default_max_results=100).check(query, named_graph=None)
    assert exc.value.rule is FirewallRule.RESULT_BOUND
