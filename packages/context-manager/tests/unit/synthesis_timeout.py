# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise cancellation by the retriever's synthesis deadline."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from coa_serve.tier3.agentic import AgenticBudgetConfig
from coa_serve.tier3.agentic import retriever as retriever_module
from coa_serve.tier3.synthesizer import SynthesisResult


class PendingSynthesizer:
    def __init__(self) -> None:
        self.response: asyncio.Future[SynthesisResult] = asyncio.get_running_loop().create_future()

    async def synthesize(self, *args: object, **kwargs: object) -> SynthesisResult:
        try:
            async with asyncio.timeout(2):
                return await self.response
        except TimeoutError:
            pytest.fail("retriever left synthesis running past its deadline")


@contextmanager
def synthesis_timeout() -> Iterator[tuple[AgenticBudgetConfig, PendingSynthesizer]]:
    budget = AgenticBudgetConfig(time_budget_s=0.05, synthesis_reserve_s=0)
    synth = PendingSynthesizer()
    with patch.object(retriever_module, "_MIN_SYNTHESIS_TIMEOUT_S", budget.time_budget_s):
        yield budget, synth
    assert synth.response.cancelled(), "retriever must cancel the in-flight synthesis"
