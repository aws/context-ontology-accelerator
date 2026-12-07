# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A JSON input is strict: no NaN or Infinity constants, malformed text and unreadable files are typed refusals."""

from __future__ import annotations

from pathlib import Path

import pytest

from coa_metric_graph.admission import decode_json, read_json
from coa_metric_graph.models import AdmissionError


def refusal(error: pytest.ExceptionInfo[AdmissionError]) -> tuple[str, str]:
    return error.value.payload.stage, error.value.payload.code


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_a_nonfinite_json_constant_is_refused(constant: str) -> None:
    """Python's json module accepts these by default; a filter value of NaN would compare false with everything."""
    with pytest.raises(AdmissionError, match=f"Nonfinite JSON value {constant}") as error:
        decode_json(f'{{"value": {constant}}}')
    assert refusal(error) == ("import", "invalid_type")


@pytest.mark.parametrize("text", ['{"value": 1', "{'value': 1}", '{"value": 1} trailing'])
def test_malformed_json_is_a_typed_refusal(tmp_path: Path, text: str) -> None:
    path = tmp_path / "input.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(AdmissionError, match="Malformed JSON input") as error:
        read_json(path)
    assert refusal(error) == ("import", "malformed_json")


@pytest.mark.parametrize("data", [b'{"value": "\xff"}', b"\xfe\xff\x00{"])
def test_a_file_that_is_not_utf8_is_a_typed_refusal(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "input.json"
    path.write_bytes(data)
    with pytest.raises(AdmissionError, match="not a readable local UTF-8 file") as error:
        read_json(path)
    assert refusal(error) == ("import", "invalid_file")
