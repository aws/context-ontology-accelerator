# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Trusted predicates declare cardinality and datatype in the source policy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coa_metric_graph.admission import load_sources
from coa_metric_graph.models import AdmissionError

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
SOURCES = EXAMPLES / "source-policy.json"
AFFINITY = "https://example.test/schema/affinity"
STRENGTH = "https://example.test/schema/strength"
XSD_DECIMAL = "http://www.w3.org/2001/XMLSchema#decimal"


def policy(tmp_path: Path, **extra: object) -> Path:
    value = json.loads(SOURCES.read_text())
    value["sources"]["local-demo"].update(dataset_path=str(EXAMPLES / "dataset.trig"), **extra)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(value))
    return path


def refusal(tmp_path: Path, **extra: object) -> tuple[str, str]:
    with pytest.raises(AdmissionError) as caught:
        load_sources(policy(tmp_path, **extra))
    return caught.value.payload.stage, caught.value.payload.code


def test_existing_policy_without_declarations_has_no_predicate_policy_and_default_group_limit(tmp_path: Path) -> None:
    source = load_sources(policy(tmp_path))["local-demo"]
    assert source.predicate_policy == ()
    assert source.max_groups == 1000


def test_declarations_are_admitted_per_trusted_predicate(tmp_path: Path) -> None:
    declared = {
        AFFINITY: {"inverseFunctional": True},
        STRENGTH: {"functional": True, "datatypes": [XSD_DECIMAL]},
    }
    source = load_sources(policy(tmp_path, predicate_policy=declared, max_groups=5))["local-demo"]
    by_iri = {item.predicate: item for item in source.predicate_policy}
    assert by_iri[AFFINITY].inverse_functional and not by_iri[AFFINITY].functional
    assert by_iri[STRENGTH].functional and by_iri[STRENGTH].datatypes == (XSD_DECIMAL,)
    assert not by_iri[STRENGTH].iri_valued
    assert source.max_groups == 5


def test_a_declaration_for_an_untrusted_predicate_is_refused(tmp_path: Path) -> None:
    declared = {"https://example.test/schema/untrusted": {"functional": True}}
    assert refusal(tmp_path, predicate_policy=declared) == ("configuration", "predicate_scope")


@pytest.mark.parametrize(
    "declaration",
    [{"functional": "yes"}, {"cardinality": "one"}, {"datatypes": "decimal"}, {"datatypes": ["not an iri"]}, []],
)
def test_malformed_declarations_are_refused(tmp_path: Path, declaration: object) -> None:
    assert refusal(tmp_path, predicate_policy={STRENGTH: declaration})[0] == "configuration"


@pytest.mark.parametrize("value", [0, 10001, True, "5"])
def test_max_groups_must_be_an_integer_from_1_to_10000(tmp_path: Path, value: object) -> None:
    assert refusal(tmp_path, max_groups=value) == ("configuration", "invalid_type")
