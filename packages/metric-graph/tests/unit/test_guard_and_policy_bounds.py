# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coa_metric_graph.admission import load_sources
from coa_metric_graph.compiler import compile_request
from coa_metric_graph.guard import guard_query
from coa_metric_graph.models import AdmissionError

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
METRICS = EXAMPLES / "metrics.yaml"
SOURCES = EXAMPLES / "source-policy.json"
GENDER = "<https://example.test/schema/gender>"
REQUEST = {"conditions": [{"metric": "interest", "preset": "jazz_direct"}], "read": "members"}


def policy(tmp_path: Path, max_rows: int) -> Path:
    value = json.loads(SOURCES.read_text())
    value["sources"]["local-demo"].update(dataset_path=str(EXAMPLES / "dataset.trig"), max_rows=max_rows)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(value))
    return path


def test_load_sources_admits_max_rows_at_the_documented_maximum(tmp_path: Path) -> None:
    assert load_sources(policy(tmp_path, 100000))["local-demo"].max_rows == 100000


def test_load_sources_refuses_max_rows_one_past_the_documented_maximum(tmp_path: Path) -> None:
    with pytest.raises(AdmissionError) as caught:
        load_sources(policy(tmp_path, 100001))
    assert (caught.value.payload.stage, caught.value.payload.code) == ("configuration", "invalid_type")


@pytest.mark.parametrize("link", ["unconnected", "through_parameter"])
def test_guard_query_refuses_a_triple_not_connected_to_the_member(link: str) -> None:
    compiled = compile_request(METRICS, SOURCES, REQUEST)
    # A bound parameter is rendered in place, so a triple "through" it hangs off the constant itself.
    subject = "?unrelated" if link == "unconnected" else "<https://example.test/entity/jazz>"
    injected = compiled.query.replace(
        "\n  }\n}\nORDER BY", f"\n    {subject} {GENDER} ?elsewhere .\n  }}\n}}\nORDER BY"
    )
    assert injected != compiled.query
    with pytest.raises(AdmissionError) as caught:
        guard_query(injected, compiled.source, "members")
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "unsupported_query")
