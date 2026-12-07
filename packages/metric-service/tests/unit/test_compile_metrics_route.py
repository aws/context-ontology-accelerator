# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""CompileMetrics answers through its handler and through the metric Lambda's router, which MCP invokes directly."""

from __future__ import annotations

import pytest

from .test_compile_metrics import _compile
from .test_evaluate_metrics_handler import CALL, _governed
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


@pytest.mark.parametrize("route", [False, True], ids=["handler", "lambda-event"])
def test_a_compile_answers_its_statement_and_runs_nothing(route: bool) -> None:
    _governed()
    response, compiled, executor = _compile(CALL, route=route)
    assert (response["statusCode"], compiled["status"], compiled["language"]) == (200, "ok", "SQL"), compiled
    assert executor.calls == []
