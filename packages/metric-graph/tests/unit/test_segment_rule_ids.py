# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""On graph, every segment grammar and admission rule, and the catalog-level
refusals, name their own rule and the offending element; none falls back to the catch-all rule "segment".

A body that parses but breaks a grammar rule is located at /metrics/<i>/body. A bad parameter is located at
/metrics/<i>/parameters/<name>, a bad preset at /metrics/<i>/presets/<name>, and a foreign source at
/metrics/<i>/dataSourceId. A repeated segment name is located at the repeat, and a bad memberClass at /memberClass.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from measure_support import FLAG, MEASURES, PLACED, SCORE, SEGMENTS, TARGET, write_fixture

from coa_metric_graph.admission import load_catalog
from coa_metric_graph.measure_catalog import load_measure_catalog
from coa_metric_graph.models import AdmissionError

INDEX = len(SEGMENTS)
AT = f"/metrics/{INDEX}"
NUMBER = {"type": "number", "binding": {"kind": "literal", "datatype": "http://www.w3.org/2001/XMLSchema#decimal"}}
ENTITY = {"type": "entity", "binding": {"kind": "iri"}}
CHAIN = " ".join(f"?v{i} <{PLACED}> ?v{i + 1} ." for i in range(17)).replace("?v0", "?member", 1)
SCORED = f"?member <{SCORE}> ?s . FILTER (?s >= ?t)"


def payload_edit(change: Callable[[dict[str, object]], None]) -> Callable[[Path], None]:
    def apply(metrics: Path) -> None:
        envelope = yaml.safe_load(metrics.read_text())
        payload = json.loads(envelope["custom_extensions"][0]["data"])
        change(payload)
        envelope["custom_extensions"][0]["data"] = json.dumps(payload)
        metrics.write_text(yaml.safe_dump(envelope, sort_keys=False))

    return apply


def untrusted(payload: dict[str, object]) -> None:
    payload["source"]["allowedPredicates"].remove(FLAG)  # type: ignore[index, union-attr]


CASES = {
    "positive-triple": ({"body": "FILTER (?member >= 1)"}, None, "bad_definition", "/body",
                        "segment.body.positive-triple"),
    "triple-limit": ({"body": CHAIN}, None, "unsupported_syntax", "/body", "segment.body.triple-limit"),
    "member-bound": ({"body": f"?x <{PLACED}> ?y ."}, None, "bad_definition", "/body", "segment.body.member-bound"),
    "parameters-consumed": ({"body": f"?member <{PLACED}> ?x .", "parameters": {"t": ENTITY}}, None, "bad_definition",
                            "/body", "segment.body.parameters-consumed"),
    "predicate-scope": ({"body": f"?member <{FLAG}> ?x ."}, payload_edit(untrusted), "predicate_scope", "/body",
                        "segment.body.predicate-scope"),
    "parameter-subject": ({"body": f"?member <{PLACED}> ?x . ?t <{PLACED}> ?member .", "parameters": {"t": ENTITY}},
                          None, "unsupported_syntax", "/body", "segment.body.parameter-subject"),
    "filter-bound": ({"body": f"?member <{PLACED}> ?x . FILTER (?z >= 1)"}, None, "unbound_variable", "/body",
                     "segment.body.filter-bound"),
    "connected": ({"body": f"?member <{PLACED}> ?x . ?a <{TARGET}> ?b ."}, None, "disconnected_body", "/body",
                  "segment.body.connected"),
    "source": ({"dataSourceId": "elsewhere"}, None, "incompatible_source", "/dataSourceId", "segment.source"),
    "bounds": ({"body": SCORED, "parameters": {"t": {**NUMBER, "minimum": 2, "maximum": 1}}}, None, "bad_definition",
               "/parameters/t", "parameter.bounds"),
    "default": ({"body": SCORED, "parameters": {"t": {**NUMBER, "minimum": 0, "maximum": 1, "default": 5}}}, None,
                "out_of_bounds", "/parameters/t", "parameter.default"),
    "preset": ({"presets": {"p": {"nosuch": 1}}}, None, "bad_definition", "/presets/p", "segment.preset"),
}  # fmt: skip


def refusal(call: Callable[[], object]) -> tuple[object, ...]:
    with pytest.raises(AdmissionError) as caught:
        call()
    payload = caught.value.payload.model_dump()
    return payload["stage"], payload["code"], payload.get("path"), payload.get("rule")


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_segment_rule_names_itself_and_its_element(tmp_path: Path, case: str) -> None:
    changes, edit, code, path, rule = CASES[case]
    segment = copy.deepcopy(SEGMENTS[2])
    segment.update(name="broken", **changes)  # type: ignore[arg-type]
    metrics, _, _ = write_fixture(tmp_path, extra_segments=(segment,))
    if edit is not None:
        edit(metrics)
    assert refusal(lambda: load_catalog(metrics)) == ("definition", code, AT + path, rule)


def test_a_repeated_segment_name_is_located_at_the_repeat(tmp_path: Path) -> None:
    metrics, _, _ = write_fixture(tmp_path, extra_segments=(copy.deepcopy(SEGMENTS[2]),))
    assert refusal(lambda: load_catalog(metrics)) == ("definition", "duplicate_metric", AT, "catalog.unique-names")


def test_a_bad_member_class_is_located(tmp_path: Path) -> None:
    _, _, catalog = write_fixture(tmp_path, measures={**MEASURES, "memberClass": "not an iri"})
    assert refusal(lambda: load_measure_catalog(catalog)) == (
        "definition", "invalid_iri", "/memberClass", "catalog.member-class")  # fmt: skip
