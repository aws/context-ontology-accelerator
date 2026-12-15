# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""m-1 and m-3 (probes T03, T05, T06, T07): every child outcome is typed.

An engine child that exits without a status (os._exit, SystemExit, an OOM kill) is a typed execution refusal
(engine_error); a result that fails validation is malformed (malformed_result); the engine_error message does not echo
engine text or the
child's temp paths."""

from __future__ import annotations

import os
from pathlib import Path
from typing import NoReturn

import pytest
from measure_support import request, write_fixture

from coa_metric_graph.measure_models import MeasureCell, MeasureRows
from coa_metric_graph.measure_runtime import MeasureOperation, execute_measure

PD_B6 = ("refused", "execution", "engine_error")


def run(tmp_path: Path, operation: MeasureOperation) -> dict:
    metrics, sources, catalog = write_fixture(tmp_path)
    return execute_measure(metrics, sources, catalog, request("sum_amount"), operation=operation)


def exits(path: str, query: str) -> NoReturn:
    os._exit(3)


def raises_system_exit(path: str, query: str) -> NoReturn:
    raise SystemExit(2)


@pytest.mark.parametrize("operation", [exits, raises_system_exit])
def test_a_child_without_a_status_is_a_typed_refusal(tmp_path: Path, operation: MeasureOperation) -> None:
    result = run(tmp_path, operation)
    assert (result["status"], result["stage"], result["code"]) == PD_B6


def test_a_result_that_fails_validation_is_malformed(tmp_path: Path) -> None:
    def invalid(path: str, query: str) -> MeasureRows:
        cell = MeasureCell.model_construct(kind="weird", value="1")
        return MeasureRows.model_construct(columns=("sum",), rows=((cell,),))

    result = run(tmp_path, invalid)
    assert (result["status"], result["code"]) == ("malformed", "malformed_result")


def test_the_engine_failure_message_does_not_echo_engine_text(tmp_path: Path) -> None:
    def leaking(path: str, query: str) -> MeasureRows:
        raise RuntimeError(f"cannot open {path}")

    result = run(tmp_path, leaking)
    assert (result["status"], result["stage"], result["code"]) == PD_B6
    assert "cannot open" not in result["message"] and "coa-sparql-measure-" not in result["message"]
