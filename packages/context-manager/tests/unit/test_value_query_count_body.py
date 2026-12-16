# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Value and label reads splice only a segment's triples, never a count body's SELECT ... HAVING."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import rdflib.plugins.sparql
from coa_common.governed_model.bodies import decode_body
from coa_common.governed_model.sparql_text import parse_sparql
from coa_serve.tier1 import graph_values
from coa_serve.tier1.graph import labels

pytestmark = pytest.mark.unit

B = "https://bench.example/ontology#"
TEXT = (
    f"{{ SELECT ?customer WHERE {{ ?customer <{B}city> ?city . ?customer <{B}order> ?order }} "
    "GROUP BY ?customer HAVING (COUNT(DISTINCT ?order) >= ?min_orders) }"
)
BODY = decode_body({"sparql": parse_sparql(TEXT, member_variable="customer", parameters={"min_orders"})})


def _plain_pattern(query: str) -> None:
    rdflib.plugins.sparql.prepareQuery(query)
    assert "HAVING" not in query
    assert "GROUP BY" not in query
    assert f"?customer <{B}order> ?order ." in query


def test_the_graph_values_read_of_a_count_segment_is_its_pattern() -> None:
    assert BODY.count is not None
    _plain_pattern(graph_values.value_query(BODY, "city"))


def test_the_label_read_of_a_count_segment_is_its_pattern() -> None:
    segment = SimpleNamespace(value_name="city", value_class="", body=BODY)
    _plain_pattern(labels.value_query(segment))
