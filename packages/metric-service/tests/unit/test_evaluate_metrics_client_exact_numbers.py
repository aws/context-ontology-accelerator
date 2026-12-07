# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Counts and numeric results reach every supported client without loss.

A count of 2^53 + 1 and a SUM of 12345678901234567.89 leave the handler as exact strings. The generated Python
model (coa_control_plane_server) reads them back exactly, and so does JavaScript's own JSON.parse, which is what
the TypeScript clients run (node; its numbers are doubles, so a bare 9007199254740993 would round to ...992).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from decimal import Decimal
from typing import Any

import pytest
from coa_control_plane_server.models.evaluate_metrics_response_content import (  # type: ignore[import-untyped]
    EvaluateMetricsResponseContent,
)

from .test_evaluate_metrics_handler import _Executor
from .test_evaluate_metrics_operators_and_numbers import _governed, _handle
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

BIG = 2**53 + 1
SUM = Decimal("12345678901234567.89")
SEGMENT = [{"segment": "credit_at_least", "params": {"floor": 1}}]
READS = {
    "count": (
        {"entity": "customer", "segments": SEGMENT, "read": "count"},
        [{"member_count": BIG}],
        str(BIG),
    ),
    "sum": (
        {"entity": "customer", "segments": SEGMENT, "metrics": ["revenue"]},
        [{"sum_value": SUM, "value_count": 1, "row_count": 1, "fact_count": 1}],
        "12345678901234567.89",
    ),
}


def _text(call: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    _governed()
    response, answer, _ = _handle(call, executor=_Executor(rows))
    assert answer["status"] == "ok", answer
    return str(response["body"])


@pytest.mark.parametrize(("call", "rows", "exact"), READS.values(), ids=READS)
def test_the_generated_python_model_reads_the_value_exactly(call: dict[str, Any], rows: list[Any], exact: str) -> None:
    model = EvaluateMetricsResponseContent.from_json(_text(call, rows))
    assert model.value == exact and Decimal(model.value) == Decimal(exact)


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node, the JavaScript runtime the TS clients run on")
@pytest.mark.parametrize(("call", "rows", "exact"), READS.values(), ids=READS)
def test_javascript_reads_the_value_exactly(call: dict[str, Any], rows: list[Any], exact: str) -> None:
    script = "let s='';process.stdin.on('data',d=>s+=d).on('end',()=>process.stdout.write(String(JSON.parse(s).value)))"
    read = subprocess.run(["node", "-e", script], input=_text(call, rows), capture_output=True, text=True, check=True)
    assert read.stdout == exact
    bare = subprocess.run(
        ["node", "-e", script], input=json.dumps({"value": BIG}), capture_output=True, text=True, check=True
    )
    assert bare.stdout != str(BIG)  # why the count travels as a string: a JSON number would round
