# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local metric tools refuse before contacting a backend when no identity can establish a grant."""

from unittest.mock import Mock

import pytest
from coa_mcp import server

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "tool",
    [
        "list_metrics",
        "describe_schema",
        "get_metric",
        "create_metric",
        "update_metric",
        "validate_metric",
        "compile_metrics",
    ],
)
async def test_local_metric_tools_fail_closed_before_backend(tool: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.config, "auth_enabled", False)
    backend = Mock(side_effect=RuntimeError("backend must not be contacted"))
    monkeypatch.setattr(server, "_get_lambda_client", backend)
    if tool in {"list_metrics", "describe_schema"}:
        result = await getattr(server, tool)(None, "NS")
        assert result.isError is True
        assert result.structuredContent["result"]["code"] == "NAMESPACE_UNAVAILABLE"
    else:
        with pytest.raises(ValueError, match="403: Access denied"):
            await server._metric_tool(None, tool, "NS", Mock())
    backend.assert_not_called()
