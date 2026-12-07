# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""At the handler, an exhausted deadline is final; Tier 2 and 3 never run.

With a fake monotonic clock and a 1 s budget, a measure read whose budget is spent before the handler hands it to
tier1 (in the catalog projection), or inside tier1 (in its compilation), is ``deadline_exhausted`` with 0 answer
executions, nothing submitted, and no Tier 2 or Tier 3 entry point invoked. tier1 reads its own monotonic clock,
so both clocks are the fake one.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import patch

import pytest
from coa_metrics.api import evaluate_metrics
from coa_serve.tier1 import metric_evaluate

from .test_evaluate_metrics_handler import CALL, CELLS, _Executor, _governed
from .test_evaluate_metrics_no_fallback import _handle, _refused, tier23  # noqa: F401  (the Tier 2/3 spy fixture)
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]


class _Clock:
    """Starts at the real monotonic time: Deadline's start is read with the real clock (its default_factory)."""

    def __init__(self) -> None:
        self.now = time.monotonic()

    def __call__(self) -> float:
        return self.now


@pytest.mark.parametrize(
    ("module", "name"),
    [(evaluate_metrics, "_projected"), (metric_evaluate, "compile_read")],
)
def test_an_exhausted_deadline_is_final(tier23: list[str], module: Any, name: str) -> None:  # noqa: F811
    _governed()
    clock, original = _Clock(), getattr(module, name)

    def slow(*args: Any, **kwargs: Any) -> Any:
        clock.now += 2.0
        return original(*args, **kwargs)

    executor = _Executor([CELLS])
    with (
        patch("coa_serve.deadline.time.monotonic", clock),
        patch.object(metric_evaluate, "_clock", clock),  # tier1 reads its own monotonic clock
        patch.object(module, name, slow),
    ):
        status, body = _handle(executor, call={**CALL, "timeoutMs": 1000})
    _refused(status, body, "deadline_exhausted", 0)
    assert (executor.calls, tier23) == ([], [])
