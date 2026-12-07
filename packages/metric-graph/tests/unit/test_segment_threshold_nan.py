# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A library NaN segment threshold is invalid_type at binding, with no execution.

The reference request spells the value {"$library_float": "NaN"}, a float NaN once decoded. Undecoded, that object is a
container, which the shared request validator refuses first as invalid_shape.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from measure_support import write_fixture

from coa_metric_graph.measure_runtime import execute_measure

TOPIC = "https://example.test/fm/id/jazz"
READS = [{"metrics": ["sum_amount"]}, {"metrics": ["member_count"]}]


def request(threshold: object, read: dict[str, object]) -> dict[str, object]:
    return {"segments": [{"segment": "interested_in", "params": {"topic": TOPIC, "threshold": threshold}}], **read}


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize("nan", [float("nan"), Decimal("NaN")], ids=["float", "decimal"])
def test_a_nan_threshold_is_invalid_type_at_binding(tmp_path: Path, nan: object, read: dict[str, object]) -> None:
    result = execute_measure(*write_fixture(tmp_path), request(nan, read))
    assert (result["status"], result.get("stage"), result.get("code")) == ("refused", "binding", "invalid_type"), result
    assert result.get("answer_executions", 0) == 0, result


@pytest.mark.parametrize("read", READS)
def test_an_undecoded_wire_token_is_a_container(tmp_path: Path, read: dict[str, object]) -> None:
    result = execute_measure(*write_fixture(tmp_path), request({"$library_float": "NaN"}, read))
    assert (result["status"], result.get("stage"), result.get("code")) == ("refused", "request_shape", "invalid_shape")
