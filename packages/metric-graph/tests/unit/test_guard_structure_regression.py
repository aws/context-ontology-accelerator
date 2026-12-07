# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path

import pytest

from coa_metric_graph.compiler import compile_request
from coa_metric_graph.guard import guard_query
from coa_metric_graph.models import AdmissionError

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
METRICS = EXAMPLES / "metrics.yaml"
SOURCES = EXAMPLES / "source-policy.json"
GRAPH = "<https://example.test/graph/primary>"
GENDER = "<https://example.test/schema/gender>"
ZED = "<https://example.test/member/zed>"
MEMBERS_TAIL = "}\nORDER BY ASC(isIRI(?member)) ?member\nLIMIT 21"
REQUEST = {"conditions": [{"metric": "interest", "preset": "jazz_direct"}], "read": "members"}
ROBUSTNESS = {
    "member_only_from_bind": (
        "members",
        f"SELECT DISTINCT ?member WHERE {{\n  GRAPH {GRAPH} {{\n    BIND({ZED} AS ?member)\n  }}\n{MEMBERS_TAIL}",
    ),
    "member_only_from_values": (
        "members",
        f"SELECT DISTINCT ?member WHERE {{\n  GRAPH {GRAPH} {{\n    VALUES ?member {{ {ZED} }}\n  }}\n{MEMBERS_TAIL}",
    ),
    "nested_select": (
        "members",
        f"SELECT DISTINCT ?member WHERE {{\n  GRAPH {GRAPH} {{\n"
        f"    {{ SELECT ?member WHERE {{ ?member {GENDER} ?g . }} }}\n  }}\n{MEMBERS_TAIL}",
    ),
}


def compiled(read: str) -> tuple[str, object]:
    result = compile_request(METRICS, SOURCES, {**REQUEST, "read": read})
    return result.query, result.source


def refused(query: str, source: object, read: str) -> tuple[str, str]:
    with pytest.raises(AdmissionError) as caught:
        guard_query(query, source, read)
    return caught.value.payload.stage, caught.value.payload.code


@pytest.mark.parametrize("shape", sorted(ROBUSTNESS))
def test_guard_query_refuses_a_member_not_bound_by_qualifying_graph_triples(shape: str) -> None:
    read, query = ROBUSTNESS[shape]
    _, source = compiled(read)
    assert refused(query, source, read) == ("guard", "unsupported_query")


def test_guard_query_refuses_having_on_an_unchanged_count_query() -> None:
    query, source = compiled("count")
    having = query.replace("\nLIMIT 1", "\nHAVING (0 = 1)\nLIMIT 1")
    assert having != query
    assert refused(having, source, "count") == ("guard", "unsupported_query")


@pytest.mark.parametrize("extra", ["bind", "values"])
def test_guard_query_refuses_a_member_binding_beside_the_compiled_triples(extra: str) -> None:
    query, source = compiled("members")
    binding = f"BIND({ZED} AS ?member)" if extra == "bind" else f"VALUES ?member {{ {ZED} }}"
    injected = query.replace("\n  }\n}\nORDER BY", f"\n    {binding}\n  }}\n}}\nORDER BY")
    assert injected != query
    assert refused(injected, source, "members") == ("guard", "unsupported_query")
