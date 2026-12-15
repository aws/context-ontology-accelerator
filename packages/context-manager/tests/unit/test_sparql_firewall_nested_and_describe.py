# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A GRAPH or SERVICE the algebra drops, and an unbounded DESCRIBE."""

import pytest
from coa_serve.tier2.sparql.firewall import SPARQLFirewall, UnsafeSPARQLError
from rdflib import Dataset, Literal, URIRef

pytestmark = pytest.mark.unit

G = "https://example.test/affinity/graph"
OTHER = "https://ontology-workbench.local/OTHER-NAMESPACE/some-ontology"
NESTED = "SELECT ?s WHERE {{ ?s ?p ?o FILTER EXISTS {{ ?s ?p ?o FILTER EXISTS {{ {inner} }} }} }}"


@pytest.mark.parametrize("named_graph", [G, None], ids=["named", "default"])
@pytest.mark.parametrize("inner", [f"GRAPH <{OTHER}> {{ ?s ?q ?r }}", "GRAPH ?g { ?s ?q ?r }"], ids=["iri", "var"])
def test_203361_graph_in_a_filter_inside_exists_is_refused(named_graph, inner):
    with pytest.raises(UnsafeSPARQLError):
        SPARQLFirewall().check(NESTED.format(inner=inner), named_graph=named_graph)


@pytest.mark.parametrize("endpoint", ["<https://attacker.example/sparql>", "?ep"])
def test_203361_variant_service_in_a_filter_inside_exists_is_refused(endpoint):
    with pytest.raises(UnsafeSPARQLError):
        SPARQLFirewall().check(NESTED.format(inner=f"SERVICE {endpoint} {{ ?s ?q ?r }}"), named_graph=G)


@pytest.mark.parametrize(
    "query",
    ["DESCRIBE <https://example.test/affinity/id/hub>", "DESCRIBE ?x WHERE { ?x ?p ?o }"],
    ids=["no-where", "where"],
)
def test_203364_describe_cannot_return_more_triples_than_the_cap(query):
    fw = SPARQLFirewall(default_max_results=100)
    try:
        safe = fw.check(query, named_graph=None)
    except UnsafeSPARQLError:
        return  # refusing DESCRIBE is also a fix
    ds = Dataset(default_union=True)
    hub = URIRef("https://example.test/affinity/id/hub")
    for i in range(500):
        ds.add((hub, URIRef("https://example.test/p"), Literal(i)))
    assert len(ds.query(safe.sparql)) <= 100, "DESCRIBE returned more triples than the cap"
