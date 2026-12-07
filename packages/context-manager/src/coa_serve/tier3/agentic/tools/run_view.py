# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The request's committed-run view as the Deep Reasoning document tools check it.

Kept out of :mod:`.base`, which stays free of ``coa_common`` (its package import
loads botocore).
"""

from __future__ import annotations

from coa_common.run_visibility import RunVisibility, VisibilityStatus

from ....run_scope import SOURCE_INVENTORY_UNAVAILABLE, SOURCE_INVENTORY_UNAVAILABLE_DETAIL, request_run_visibility
from .base import ToolResult


async def committed_run_view(tool: str, namespace: str) -> RunVisibility | ToolResult | None:
    """The view ``tool`` reads ``namespace`` with, or the result it returns instead of reading.

    ``None`` when no request scope is bound: the tool reads unfiltered. A refusal
    reported as degraded when the source list is unavailable, and an empty answer
    when no document source is visible.
    """
    view = await request_run_visibility(namespace)
    if view is None or view.status is VisibilityStatus.AVAILABLE:
        return view
    if view.status is VisibilityStatus.UNAVAILABLE:
        return ToolResult(
            detail=f"{tool} refused: {SOURCE_INVENTORY_UNAVAILABLE_DETAIL}",
            degraded_reason=SOURCE_INVENTORY_UNAVAILABLE,
        )
    return ToolResult(detail=f"{tool}: no document source of this namespace is visible")
