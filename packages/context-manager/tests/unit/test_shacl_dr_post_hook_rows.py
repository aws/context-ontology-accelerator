# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deep Reasoning: every way rows enter the context sees only rows that passed blocking.

The loop's tool path and the late-SQL fold share ``_apply_shacl_hook``; the
prefetch and the result-check rewrite are covered in
``test_tier3_agentic_sql_result_check.py``. A fork for a sub-question runs the
same loop, and ``merge`` folds only what that loop accumulated.
"""

from __future__ import annotations

import asyncio

import pytest
from coa_serve.tier3.agentic.context import AccumulatedContext
from coa_serve.tier3.agentic.controller import PendingSql, _apply_shacl_hook, take_pending_sql
from coa_serve.tier3.agentic.tools.base import ToolResult
from coa_serve.trace import TraceCollector

pytestmark = pytest.mark.unit


async def _hook(rows, columns, ontology_version, trace):
    return [r for r in rows if not str(r.get("id", "")).startswith("WITHHELD")]


def _result() -> ToolResult:
    rows = ({"id": "ok-1"}, {"id": "WITHHELD-1"}, {"id": "WITHHELD-2"})
    return ToolResult(
        rows=rows, columns=("id",), items=tuple({"type": "row", **r} for r in rows), detail="nl_to_sql: 3 rows"
    )


@pytest.mark.asyncio
async def test_the_loop_path_filters_rows_items_detail_and_the_recorded_sql_rows():
    ctx = AccumulatedContext()
    ctx.last_sql = {
        "sql": "SELECT id",
        "rows": str([{"id": "ok-1"}, {"id": "WITHHELD-1"}, {"id": "WITHHELD-2"}]),
        "row_count": 3,
    }
    out = await _apply_shacl_hook(_result(), _hook, TraceCollector(), tool="nl_to_sql", ctx=ctx)
    ctx.add(out)
    text = str(ctx.rows) + str(out.items) + out.detail + str(ctx.last_sql)
    assert "WITHHELD" not in text
    assert out.detail == "nl_to_sql: 1 rows"
    assert ctx.last_sql["row_count"] == 1


@pytest.mark.asyncio
async def test_the_late_sql_fold_filters_the_same_way():
    ctx = AccumulatedContext()
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    fut.set_result(_result())
    ctx.pending_sql = PendingSql(fut, "q", 0.0)
    assert await take_pending_sql(ctx, TraceCollector(), shacl_hook=_hook)
    assert "WITHHELD" not in str(ctx.rows)


@pytest.mark.asyncio
async def test_a_merged_sub_question_context_carries_only_its_kept_rows():
    parent = AccumulatedContext()
    child = parent.fork()
    child.add(await _apply_shacl_hook(_result(), _hook, TraceCollector(), tool="nl_to_sql", ctx=child))
    parent.merge(child)
    assert parent.rows == [{"id": "ok-1"}]
