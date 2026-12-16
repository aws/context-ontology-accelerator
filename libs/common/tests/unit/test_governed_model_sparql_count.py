# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A count threshold: ``SELECT ?m WHERE { path } GROUP BY ?m HAVING (COUNT(DISTINCT ?f) op ?k)``.

The one nested-SELECT form a graph body admits. It parses to the pattern plus a ``count`` node (the counted variable,
the operator and the parameter), renders back to text that parses to the same tree, and every other aggregate,
grouping or test inside it is refused by name.
"""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.bodies import UNBOUND_VARIABLE, decode_body, encode_body, parameter_operators
from coa_common.governed_model.segments import decode_segment
from coa_common.governed_model.sparql_text import parse_sparql, render_sparql

pytestmark = pytest.mark.unit

B = "https://bench.example/ontology#"
PATH = f"?ret <{B}orderItem> ?item . ?item <{B}order> ?order . ?order <{B}customer> ?customer"
BENCH = "{ SELECT ?customer WHERE { " + PATH + " } GROUP BY ?customer HAVING (COUNT(DISTINCT ?ret) >= ?min_returns) }"


def _tree(text: str) -> dict:
    return parse_sparql(text, member_variable="customer", parameters={"min_returns"})


def test_the_benchmark_form_parses_to_the_path_and_its_count() -> None:
    tree = _tree(BENCH)
    assert tree["count"] == {"var": "ret", "op": "GTE", "param": "min_returns"}
    assert [t["p"] for t in tree["pattern"]] == [B + "orderItem", B + "order", B + "customer"]
    assert "filters" not in tree


def test_the_unbraced_form_and_the_rendered_text_parse_to_the_same_tree() -> None:
    tree = _tree(BENCH)
    assert _tree(BENCH[2:-2]) == tree
    body = decode_body({"sparql": tree})
    assert body.count is not None and body.count.op == "GTE"
    assert _tree(render_sparql(body)) == tree
    assert decode_body(encode_body(body)) == body
    assert parameter_operators(body) == {"min_returns": {">="}}


def test_a_segment_declaring_the_counted_operator_loads() -> None:
    doc = {
        "name": "returners",
        "scope": {"entityId": "customer"},
        "body": {"sparql": {"languageVersion": "1.1", "memberVariable": "customer", "text": BENCH}},
        "parameters": [{"name": "min_returns", "type": "number", "operator": ">=", "operatorOverride": True}],
    }
    assert decode_segment(doc, "returners").body.count.param == "min_returns"


@pytest.mark.parametrize(
    "text, words, code",
    [
        (BENCH.replace("COUNT(DISTINCT ?ret)", "COUNT(?ret)"), "COUNT(DISTINCT", refusals.UNSUPPORTED_SYNTAX),
        (BENCH.replace("COUNT(DISTINCT ?ret)", "SUM(?ret)"), "COUNT(DISTINCT", refusals.UNSUPPORTED_SYNTAX),
        (BENCH.replace("?min_returns", "3"), "parameter", refusals.UNSUPPORTED_SYNTAX),
        (BENCH.replace("DISTINCT ?ret", "DISTINCT ?customer"), "counted", UNBOUND_VARIABLE),
        (BENCH.replace("DISTINCT ?ret", "DISTINCT ?nowhere"), "counted", UNBOUND_VARIABLE),
        (BENCH.replace("GROUP BY ?customer", "GROUP BY ?order"), "GROUP", refusals.UNSUPPORTED_SYNTAX),
        (BENCH.replace(" } GROUP", f" FILTER (?ret != <{B}x>) }} GROUP"), "FILTER", refusals.UNSUPPORTED_SYNTAX),
        (
            BENCH.replace(">= ?min_returns)", ">= ?min_returns && COUNT(DISTINCT ?ret) < ?min_returns)"),
            "')'",
            refusals.UNSUPPORTED_SYNTAX,
        ),
        ("{ SELECT ?customer WHERE { " + PATH + " } }", "a nested SELECT", refusals.UNSUPPORTED_SYNTAX),
        (BENCH + f" . ?customer <{B}x> ?y", "end of the body", refusals.UNSUPPORTED_SYNTAX),
    ],
)
def test_any_other_aggregate_or_grouping_is_refused_by_name(text: str, words: str, code: str) -> None:
    with pytest.raises(refusals.ModelError) as caught:
        decode_body({"sparql": _tree(text)})
    assert caught.value.code == code, caught.value.message
    assert words in caught.value.message, caught.value.message


def test_a_stored_count_must_count_a_pattern_variable_other_than_the_member() -> None:
    tree = _tree(BENCH)
    for var in ("customer", "nowhere"):
        with pytest.raises(refusals.ModelError) as caught:
            decode_body({"sparql": {**tree, "count": {**tree["count"], "var": var}}})
        assert caught.value.code == UNBOUND_VARIABLE
        assert f"the counted ?{var} must be a pattern variable" in caught.value.message
    with pytest.raises(refusals.ModelError) as caught:
        decode_body({"sparql": {**tree, "filters": [{"var": "ret", "op": "NE", "value": {"iri": B + "x"}}]}})
    assert caught.value.code == refusals.UNSUPPORTED_SYNTAX
    assert "a counted pattern has no FILTER" in caught.value.message


@pytest.mark.parametrize(
    "text",
    ["{ " + PATH + " }", "SELECT ?customer WHERE { " + PATH + " }", "SELECT ?customer { " + PATH + " }"],
)
def test_a_braced_or_selected_body_without_a_count_parses_to_the_plain_tree(text: str) -> None:
    assert _tree(text) == _tree(PATH)
    assert "count" not in _tree(text)


def test_an_unclosed_nested_select_names_its_brace() -> None:
    with pytest.raises(refusals.ModelError) as caught:
        _tree(BENCH[:-2])
    assert "'}' to close the nested SELECT" in caught.value.message


def test_a_group_by_with_no_having_names_the_missing_threshold() -> None:
    with pytest.raises(refusals.ModelError) as caught:
        _tree("SELECT ?customer WHERE { " + PATH + " } GROUP BY ?customer")
    assert caught.value.code == refusals.UNSUPPORTED_SYNTAX
    message = caught.value.message
    assert message.startswith("expected HAVING (COUNT(DISTINCT ?variable) op ?parameter) after GROUP BY ?customer")
    assert "but found the end of the text" in message
