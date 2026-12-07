# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Graph calls the one shared request validator, coa_common.request_validation.validate_request, first.

The cases are the shared coa_common.request_conformance (every level's violation alone and with each later level's
violation added, and the controls), run through the graph's own entry point, execute_measure, on a graph catalog
equivalent to the matrix's CATALOG: the entity customer; customers.region (a filterable member dimension) and
customers.credit (a member field, no dimension); orders.amount (a filterable fact decimal) and orders.secret; the
segment credit_at_least (a required number floor, presets low and high); the metric revenue (SUM of orders.amount,
groupBy customers.region, filters on orders.amount). A refusal must have the matrix's code; "ok" must answer.
Also: a segment parameter beats a later filter, at stage binding; and NaN in an
undeclared filter is that filter's undeclared_filter, not an early import refusal).
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from measure_support import AMOUNT, CREDIT, PLACED, POLICY, REGION, SCHEMA, SKU, XSD, write_fixture

from coa_metric_graph import shared_options
from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.request_admission import RequestCatalog

CONFORMANCE = shared_options.load(shared_options.CHECKOUT, "request_conformance")
CUSTOMER = SCHEMA + "Customer"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
CREDIT_AT_LEAST = {
    "queryBackend": "SPARQL",
    "dataSourceId": "fm",
    "memberKey": "?member",
    "name": "credit_at_least",
    "body": f"?member <{CREDIT}> ?credit .\nFILTER (?credit >= ?floor)",
    "parameters": {"floor": {"type": "number", "binding": {"kind": "literal", "datatype": XSD + "decimal"}}},
    "presets": {"low": {"floor": 1}, "high": {"floor": 9}},
}
MEASURES = {
    "entity": "customer",
    "memberClass": CUSTOMER,
    "measures": {
        "revenue": {"aggregate": "SUM", "fact": PLACED, "value": AMOUNT, "valueScale": 2,
                    "allowedDimensions": ["customers.region"], "allowedFilters": ["orders.amount"]},
    },
    "dimensions": {"customers.region": {"predicate": REGION}},
    "filterable": {
        "customers.region": {"predicate": REGION, "subject": "member", "datatype": XSD + "string"},
        "orders.amount": {"predicate": AMOUNT, "subject": "fact", "datatype": XSD + "decimal"},
    },
    "fields": {
        "customers.credit": {"predicate": CREDIT, "subject": "member", "datatype": XSD + "decimal"},
        "orders.secret": {"predicate": SKU, "subject": "fact", "datatype": XSD + "string"},
    },
}  # fmt: skip
SERVES_GROUPS = RequestCatalog.__dataclass_fields__["serves_segment_groups"].default  # the graph layer's flag
# The graph profile supports complete member reads. Sampling is available on the SQL route.
CASES = {
    case: (call, "unsupported_feature" if case == "members-sample" else expected)
    for case, call, expected in CONFORMANCE.all_cases(serves_groups=SERVES_GROUPS)
}


def files(tmp_path: Path, measures: dict[str, object] = MEASURES) -> tuple[Path, Path, Path]:
    policy = {**POLICY, CREDIT: {"functional": True, "datatypes": [XSD + "decimal"]}}
    paths = write_fixture(tmp_path, "CREDIT", policy=policy, measures=measures,
                          extra_predicates=(CREDIT, RDF_TYPE), extra_segments=(CREDIT_AT_LEAST,))  # fmt: skip
    trig = Path(json.loads(paths[1].read_text())["sources"]["fm"]["dataset_path"])
    typed = "".join(f"id:{member} a <{CUSTOMER}> . " for member in ("C1", "C2", "C3"))
    trig.write_text(trig.read_text().replace("\n}\n", f"\n{typed}\n}}\n"))
    return paths


@pytest.mark.parametrize("case", sorted(CASES))
def test_the_request_matrix_through_execute_measure(tmp_path: Path, case: str) -> None:
    call, expected = CASES[case]
    result = execute_measure(*files(tmp_path), call)
    if expected == "ok":
        assert result["status"] == "ok", (case, result)
    else:
        assert (result["status"], result.get("code")) == ("refused", expected), (case, result)


STAGES = {
    "unknown-segment": "references",
    "parameter-missing": "binding",
    "parameter-text": "binding",
    "preset-conflict": "binding",
    "unknown-metric": "references",
    "group-not-a-dimension": "query_semantics",
    "undeclared-filter": "query_semantics",
    "members-bound-zero": "request_shape",
    "order-by": "request_shape",
    "two-group-by": "request_shape",
}


@pytest.mark.parametrize("case", sorted(STAGES))
@pytest.mark.parametrize("later", ["", "+filter"])
def test_a_refusal_keeps_the_graph_stage_of_its_step(tmp_path: Path, case: str, later: str) -> None:
    call, expected = CASES[case + later] if case + later in CASES else CASES[case]
    result = execute_measure(*files(tmp_path), call)
    assert (result.get("code"), result.get("stage")) == (expected, STAGES[case]), result


THRESHOLD = {"segment": "interested_in", "params": {"topic": "https://example.test/fm/id/jazz", "threshold": 5}}
UNDECLARED = {"dimension": "nosuch", "operator": "equals", "values": ["x"]}


@pytest.mark.parametrize("read", [{"metrics": ["sum_amount"]}, {"metrics": ["member_count"]},
                                  {"read": "members", "maxMembers": 10}])  # fmt: skip
def test_a_segment_parameter_beats_a_later_filter(tmp_path: Path, read: dict[str, object]) -> None:
    result = execute_measure(*write_fixture(tmp_path), {"segments": [THRESHOLD], **read, "filters": [UNDECLARED]})
    assert (result["status"], result.get("stage"), result.get("code")) == ("refused", "binding", "out_of_bounds")


def test_nan_in_an_undeclared_filter_is_that_filters_refusal(tmp_path: Path) -> None:
    bad = {"dimension": "nosuch", "operator": "equals", "values": [Decimal("NaN")]}
    request = {"segments": [{"segment": "buyers"}], "metrics": ["sum_amount"], "filters": [bad]}
    result = execute_measure(*write_fixture(tmp_path), request)
    assert (result["status"], result.get("code")) == ("refused", "undeclared_filter"), result


def test_the_validator_is_integrations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = shared_options.request_validation
    assert module.validate_request.__module__ == "coa_common.request_validation"
    refusal = shared_options.filter_options.Refusal("wrong_kind", "the shared validator answered")
    monkeypatch.setattr(module, "validate_request", lambda *args, **kwargs: refusal)
    call, _ = CASES["sum"]
    result = execute_measure(*files(tmp_path), call)
    assert (result["status"], result.get("code")) == ("refused", "wrong_kind"), result
