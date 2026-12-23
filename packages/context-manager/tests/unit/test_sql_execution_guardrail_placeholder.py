# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The shared SQL execution chokepoint never runs a statement filtering on a masked value.

`SqlExecutionService.execute` is the single execute-with-authz primitive the
writer-first SQL agent (and any future caller) runs every statement through. A
statement that filters on a guardrail placeholder (`{NAME}` etc.) is refused here,
before the firewall and the executor, so it cannot run even when an agent loop
self-corrects around it — the agent then cannot drop the masked filter and return
an unfiltered, wrong answer.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.sql_execution import SqlExecutionService, SqlExecutionStatus
from coa_serve.tier2.sql_firewall import UnsafeSQLError

pytestmark = pytest.mark.unit

_MASKED = "SELECT SUM(amount) AS total FROM royalty WHERE title = '{NAME}'"
_CLEAN = "SELECT SUM(amount) AS total FROM royalty WHERE code = 'LA-450'"


def _service() -> tuple[SqlExecutionService, MagicMock, AsyncMock]:
    firewall = MagicMock()
    # If the gate let a statement through, it reaches the firewall — made observable
    # by having the firewall reject, so a clean statement yields UNSAFE, not MASKED.
    firewall.evaluate.side_effect = UnsafeSQLError("firewall reached")
    query_executor = MagicMock()
    query_executor.execute = AsyncMock()
    return SqlExecutionService(firewall, query_executor), firewall, query_executor


async def test_masked_literal_is_refused_before_firewall_and_executor():
    service, firewall, query_executor = _service()

    outcome = await service.execute(_MASKED, namespace="ns1", profile={"userId": "u"})

    assert outcome.status is SqlExecutionStatus.MASKED
    assert outcome.reason == "guardrail_masked_literal"
    assert not outcome.ok
    firewall.evaluate.assert_not_called()
    query_executor.execute.assert_not_awaited()


async def test_a_clean_statement_passes_the_gate_to_the_firewall():
    service, firewall, _ = _service()

    outcome = await service.execute(_CLEAN, namespace="ns1", profile={"userId": "u"})

    # The gate let it through: it reached the (stub-rejecting) firewall, so UNSAFE, not MASKED.
    assert outcome.status is SqlExecutionStatus.UNSAFE
    firewall.evaluate.assert_called_once()
