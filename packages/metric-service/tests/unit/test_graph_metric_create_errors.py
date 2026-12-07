# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""What the real validate route says for each mistake the graph metric form can make.

Each case is the console's own create body (tests/unit/fixtures/graph-segment-create-body.json) with one mistake,
made as the form would make it. The route's ``{code, message}`` and the form field the message belongs to are pinned
in tests/unit/fixtures/graph-metric-create-errors.json; packages/web-app/src/pages/graph-metric-errors.test.ts pins
the console to show each one under that field in plain English. The fixture is recorded by the route it pins:
REGENERATE_GRAPH_METRIC_ERRORS=1 rewrites it and fails the test, so the review of its diff is the check.
"""

from __future__ import annotations

import copy
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.sparql_text import ACCEPTED_EXAMPLE
from coa_common.testing import dumps_records
from coa_metrics.api import evaluate_metrics

from .interchange_fixtures import dispatch
from .test_evaluate_metrics_handler import _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

REPO = Path(__file__).resolve().parents[4]
FIXTURES = REPO / "tests" / "unit" / "fixtures"
CREATE = json.loads((FIXTURES / "graph-segment-create-body.json").read_text())
FIXTURE = FIXTURES / "graph-metric-create-errors.json"
SOURCE = json.loads((REPO / "packages/metric-graph/tests/fixtures/affinity/demo_catalog.json").read_text())["source"]
VALIDATE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents&dryRun=true"
S = "https://example.test/affinity/schema/"
_COMMENT = (
    "The real ImportMetrics dry-run validation answer for each graph metric form mistake, and the form field it"
    " belongs to; generated and pinned by packages/metric-service/tests/unit/test_graph_metric_create_errors.py,"
    " shown by packages/web-app/src/pages/graph-metric-errors.ts."
)
Body = dict[str, Any]


def _doc(body: Body, kind: str) -> dict[str, Any]:
    return next(d for d in body["documents"] if d["kind"] == kind)["document"]


def _segment(body: Body) -> dict[str, Any]:
    return _doc(body, "segment")


def _text(text: str) -> Callable[[Body], None]:
    return lambda b: _segment(b)["body"]["sparql"].update(text=text)


def _class(iri: str) -> Callable[[Body], None]:
    def change(body: Body) -> None:
        _doc(body, "dataset")["source"]["graphClass"] = iri
        _doc(body, "entity")["identity"]["class"] = iri

    return change


def _member_variable(name: str) -> Callable[[Body], None]:
    def change(body: Body) -> None:
        _doc(body, "entity")["identity"]["memberVariable"] = name
        _segment(body)["body"]["sparql"]["memberVariable"] = name

    return change


def _entity_name(name: str) -> Callable[[Body], None]:
    """As graph-metric-documents.ts names the new entity's dataset, key and field after it."""

    def change(body: Body) -> None:
        dataset, entity = _doc(body, "dataset"), _doc(body, "entity")
        dataset.update(name=f"{name}_members", primaryKey=[name])
        dataset["fields"][0]["name"] = name
        entity["name"] = name
        _segment(body)["scope"]["entityId"] = name
        for item in body["documents"]:
            item["key"] = {"dataset": f"{name}_members", "entity": name}.get(item["kind"], item["key"])

    return change


def _parameter(**change: Any) -> Callable[[Body], None]:
    return lambda b: _segment(b)["parameters"][0].update(change)


def _add_parameter(parameter: dict[str, Any]) -> Callable[[Body], None]:
    return lambda b: _segment(b)["parameters"].append(parameter)


def _name(name: str) -> Callable[[Body], None]:
    def change(body: Body) -> None:
        _segment(body)["name"] = name
        body["documents"][-1]["key"] = name

    return change


BASE_TEXT = CREATE["form"]["text"]
CASES: dict[str, tuple[Callable[[Body], None], str]] = {
    "sparql_optional": (_text(BASE_TEXT.replace("FILTER", f"OPTIONAL {{ ?a <{S}x> ?x }}\nFILTER")), "text"),
    "sparql_or": (_text(BASE_TEXT.replace("?minScore)", "?minScore || ?score < 0.1)")), "text"),
    "sparql_undeclared_prefix": (_text(BASE_TEXT.replace(f"<{S}target>", "s:target")), "text"),
    "sparql_missing_dot": (_text(BASE_TEXT.replace("?a .\n", "?a\n", 1)), "text"),
    "sparql_empty": (_text(""), "text"),
    "sparql_literal_comparison": (_text(BASE_TEXT.replace("?minScore)", "?minScore && ?score <= 1)")), "text"),
    "sparql_deep_parentheses": (
        _text(BASE_TEXT.replace("(?score > ?minScore)", "(" * 5000 + "?score > ?minScore" + ")" * 5000)),
        "text",
    ),
    "sparql_unbound_parameter": (lambda b: _segment(b).update(parameters=[]), "text"),
    "class_not_an_iri": (_class("Household"), "classIri"),
    "class_empty": (_class(""), "classIri"),
    "member_variable_unbound": (_member_variable("hh"), "memberVariable"),
    "member_variable_not_a_name": (_member_variable("my var"), "memberVariable"),
    "entity_name_empty": (_entity_name(""), "entityName"),
    "entity_name_with_space": (_entity_name("my household"), "entityName"),
    "name_with_space": (_name("streamflix fan"), "name"),
    "parameter_minimum_above_maximum": (_parameter(minimum="2", maximum="1"), "parameter:minScore"),
    "parameter_default_not_a_number": (_parameter(default="high"), "parameter:minScore"),
    "parameter_default_out_of_range": (_parameter(default="5"), "parameter:minScore"),
    "parameter_operator_unknown": (_parameter(operator="~"), "parameter:minScore"),
    "parameter_name_empty": (_parameter(name=""), "parameters"),
    "parameter_entity_without_class": (_add_parameter({"name": "app", "type": "entity"}), "parameter:app"),
    "parameter_enum_without_values": (_add_parameter({"name": "tier", "type": "enum"}), "parameter:tier"),
}


def _validate(body: Body) -> dict[str, Any]:
    event = {
        "httpMethod": "POST",
        "resource": VALIDATE,
        "pathParameters": {"namespaceId": "N1"},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "console-user"}},
    }
    with patch.object(
        evaluate_metrics,
        "_sources_registry",
        return_value=_Sources({SOURCE["sourceId"]: {**SOURCE, "status": "APPROVED"}}),
    ):
        response = dispatch(event, None)
    assert response["statusCode"] == 200, response
    answer: dict[str, Any] = json.loads(response["body"])
    return answer


def _answers() -> list[dict[str, Any]]:
    out = []
    for case, (mistake, field) in CASES.items():
        body = copy.deepcopy(CREATE["body"])
        mistake(body)
        answer = _validate(body)
        out.append({"case": case, "field": field, "code": answer.get("code"), "message": answer.get("message")})
    return out


def test_the_console_body_without_a_mistake_is_valid() -> None:
    assert _validate(copy.deepcopy(CREATE["body"])) == {"valid": True}


def test_the_committed_fixture_is_what_the_route_answers_today() -> None:
    answers = _answers()
    if os.environ.get("REGENERATE_GRAPH_METRIC_ERRORS") == "1":
        FIXTURE.write_text(dumps_records({"_comment": _COMMENT, "cases": answers}, ensure_ascii=False))
        pytest.fail(f"rewrote {FIXTURE.name}: review the diff, then run again without REGENERATE_GRAPH_METRIC_ERRORS")
    assert json.loads(FIXTURE.read_text())["cases"] == answers


def test_every_mistake_is_refused_in_words_that_name_the_rule() -> None:
    for answer in _answers():
        assert answer["code"] and answer["message"], answer
        assert "valid non-empty string" not in answer["message"], answer
        assert "at offset" not in answer["message"], answer


def test_a_sparql_construct_outside_the_grammar_shows_an_accepted_example() -> None:
    by_case = {a["case"]: a for a in _answers()}
    cases = (
        "sparql_optional",
        "sparql_or",
        "sparql_undeclared_prefix",
        "sparql_missing_dot",
        "sparql_literal_comparison",
    )
    for case in cases:
        assert by_case[case]["code"] == "unsupported_syntax", by_case[case]
        assert ACCEPTED_EXAMPLE in by_case[case]["message"], by_case[case]


def test_a_literal_comparison_says_to_use_a_parameter_and_deep_parentheses_are_named_not_a_503() -> None:
    """Both used to be accepted or crash; each is now a refusal the form can show."""
    by_case = {a["case"]: a for a in _answers()}
    assert "use a parameter instead, such as ?score > ?minScore" in by_case["sparql_literal_comparison"]["message"]
    assert by_case["sparql_deep_parentheses"]["code"] == "unsupported_syntax"
    assert "parentheses nested more than 32 deep" in by_case["sparql_deep_parentheses"]["message"]
