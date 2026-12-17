# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import re
from pathlib import Path

import pytest

from coa_metric_graph.compiler import compile_request
from coa_metric_graph.guard import guard_query
from coa_metric_graph.models import AdmissionError

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
METRICS = EXAMPLES / "metrics.yaml"
SOURCES = EXAMPLES / "source-policy.json"
AFFINITY = "<https://example.test/schema/affinity>"
TARGET = "<https://example.test/schema/target>"
ZED = "<https://example.test/member/zed>"
JAZZ = "<https://example.test/entity/jazz>"
REQUEST = {"conditions": [{"metric": "interest", "preset": "jazz_direct"}], "read": "members"}


def values_bound(query: str) -> str:
    """Rebind the in-place target to one VALUES row, a shape the authoring profile also admits."""
    rebound = query.replace(f"{TARGET} {JAZZ} .", f"{TARGET} ?c0_v4 .", 1).replace(
        f"    ?member {AFFINITY}", f"    VALUES (?c0_v4) {{ ({JAZZ}) }}\n    ?member {AFFINITY}", 1
    )
    assert rebound != query
    return rebound


def tampered(shape: str, read: str) -> tuple[str, object]:
    compiled = compile_request(METRICS, SOURCES, {**REQUEST, "read": read})
    query, close = values_bound(compiled.query), ("\n  }\n}\nORDER BY" if read == "members" else "\n  }\n}\nLIMIT")
    if shape == "multi_row_values":
        row = re.search(r"VALUES \(([^)]*)\) \{ (\([^}]*\)) \}", query)
        assert row is not None
        query = query.replace(row[0], f"VALUES ({row[1]}) {{ {row[2]} {row[2]} }}")
    else:
        parameter = re.search(r"VALUES \((\?\w+)", query)
        assert parameter is not None
        helper = re.search(rf"\?member {re.escape(AFFINITY)} (\?\w+) \.", query)
        assert helper is not None
        triple = (
            f"?referrer {AFFINITY} ?member ."
            if shape == "member_in_object_position"
            else f"{parameter[1]} {TARGET} {helper[1]} ."
        )
        query = query.replace(close, f"\n    {triple}{close}", 1)
    assert query != compiled.query
    return query, compiled.source


@pytest.mark.parametrize("read", ["members", "count"])
def test_guard_query_admits_the_member_as_the_object_of_a_triple(read: str) -> None:
    """A relationship read from its one side: the member is the object of a triple (?order <customer> ?member)."""
    query, source = tampered("member_in_object_position", read)
    guard_query(query, source, read)


@pytest.mark.parametrize("shape", ["multi_row_values", "values_bound_subject"])
@pytest.mark.parametrize("read", ["members", "count"])
def test_guard_query_refuses_shapes_outside_the_authoring_profile(shape: str, read: str) -> None:
    """The authoring profile binds each parameter to one VALUES row and never uses a parameter as a triple subject;
    the compiler never emits these shapes, so the guard refuses them."""
    query, source = tampered(shape, read)
    with pytest.raises(AdmissionError) as caught:
        guard_query(query, source, read)
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "unsupported_query")


@pytest.mark.parametrize(
    "triple, message",
    [
        (f"?stranger {AFFINITY} ?nobody .", "Every triple must connect to the member"),
        (f"?stranger {AFFINITY} ?c0_v4 .", "Every triple must connect to the member"),
        (f"?c0_v4 {AFFINITY} ?member .", "A parameter must not be a triple subject"),
    ],
    ids=["disconnected-from-the-member", "bridged-only-by-a-parameter", "member-bound-by-a-parameter"],
)
@pytest.mark.parametrize("read", ["members", "count"])
def test_a_member_object_triple_still_needs_a_triple_bound_member_and_connected_triples(
    read: str, triple: str, message: str
) -> None:
    """A triple connects to ?member only through non-parameter variables (member_bound_by_triples), and a
    parameter is never a subject (profile_roles), so a parameter can neither bind the member nor bridge to it."""
    compiled = compile_request(METRICS, SOURCES, {**REQUEST, "read": read})
    query, close = values_bound(compiled.query), ("\n  }\n}\nORDER BY" if read == "members" else "\n  }\n}\nLIMIT")
    with pytest.raises(AdmissionError) as caught:
        guard_query(query.replace(close, f"\n    {triple}{close}", 1), compiled.source, read)
    assert (caught.value.payload.stage, caught.value.payload.code) == ("guard", "unsupported_query")
    assert caught.value.payload.message == message
