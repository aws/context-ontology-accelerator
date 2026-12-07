# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A dotted caller name is refused at its own step, and the handler never sends a seam spelling.

The adapter files the measure catalog's undotted fields under a nameless dataset, so a caller name ".region"
matched "region" on the validator's copy and moved a refusal to a later step. A caller name that starts with "." is
no declared field: it is refused at its own step, undeclared_filter or undeclared_dimension.

Graph keeps its explicit seam reading of the legacy op. The handler never sends an
upper-case op: its legacy form sends tier1's Op values, which are the Smithy EvaluateFilterOp values. So graph's seam
spellings are unreachable from the API. The pin reads the sources.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from tier1_support import typed_paths

from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.request_admission import SEAM_SPELLINGS

CHECKOUT = Path(__file__).resolve().parents[4]
BUYERS = {"segment": "buyers"}
DOTTED = {"dimension": ".region", "operator": "equals", "values": ["West"]}
UNDECLARED = {"dimension": "nosuch", "operator": "equals", "values": ["x"]}


@pytest.mark.parametrize(
    ("request_", "code"),
    [({"metrics": ["sum_amount"], "filters": [DOTTED, {"dimension": "region", "operator": "equals", "values": [5]}]},
      "undeclared_filter"),
     ({"metrics": ["sum_amount"],
       "filters": [DOTTED, {"dimension": "region", "operator": "equals", "values": ["Mars"]}]}, "undeclared_filter"),
     ({"metrics": ["sum_amount"], "groupBy": [{"field": ".region"}], "filters": [UNDECLARED]}, "undeclared_dimension")],
    ids=["then-invalid-type", "then-not-in-enum", "group-by"],
)  # fmt: skip
def test_a_dotted_caller_name_is_refused_at_its_own_step(tmp_path: Path, request_: dict, code: str) -> None:
    result = execute_measure(*typed_paths(tmp_path, allowed_region=True), {"segments": [BUYERS], **request_})
    assert (result["status"], result.get("code")) == ("refused", code), result


def test_the_undotted_name_still_answers(tmp_path: Path) -> None:
    filters = [{"dimension": "region", "operator": "equals", "values": ["West"]}]
    request = {"segments": [BUYERS], "metrics": ["sum_amount"], "filters": filters}
    result = execute_measure(*typed_paths(tmp_path), request)
    assert result["status"] == "ok", result


def enum_values(source: str, name: str) -> set[str]:
    body = re.search(rf"enum {name} \{{(.*?)\n\}}", source, re.S)
    assert body is not None, name
    return set(re.findall(r'=\s*"([^"]+)"', body.group(1)))


def test_the_handler_never_sends_a_seam_spelling() -> None:
    smithy = (CHECKOUT / "models/src/main/smithy/metric-service.smithy").read_text()
    handler = (CHECKOUT / "packages/metric-service/src/coa_metrics/api/filters.py").read_text()
    tier1 = (CHECKOUT / "packages/context-manager/src/coa_serve/tier1/metric_types.py").read_text()
    op = re.search(r"class Op\(StrEnum\):\n((?:[ \t]+.*\n|\n)*)", tier1)  # the indented class body
    assert op is not None
    assert '"op": _TO_OP[read.operator].value' in handler  # the legacy form sends tier1's Op values
    assert set(re.findall(r'=\s*"([^"]+)"', op.group(1))) == enum_values(smithy, "EvaluateFilterOp")
    assert not enum_values(smithy, "EvaluateFilterOp") & SEAM_SPELLINGS
