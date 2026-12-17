# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit coverage for deployed MCP runtime response assertions."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from coa_mcp.contracts import semantic_error_result

# The helpers under test live in the integ suite, which the public mirror does not publish
# (.npmignore drops every tests/integ/), so the module is skipped there rather than failing to import.
if (
    os.environ.get("COA_PUBLIC_MIRROR") == "1"
    and not (Path(__file__).resolve().parents[1] / "integ" / "test_mcp_runtime.py").is_file()
):
    pytest.skip("tests/integ/ is not published to the public mirror (.npmignore)", allow_module_level=True)

from ..integ.test_mcp_runtime import _assert_tool_denied, _assert_tool_reached  # noqa: E402


@pytest.mark.unit
def test_denial_assertion_accepts_structured_namespace_unavailable():
    tool_result = semantic_error_result("NAMESPACE_UNAVAILABLE").model_dump(by_alias=True, exclude_none=True)
    _assert_tool_denied({"result": tool_result})


@pytest.mark.unit
def test_denial_assertion_rejects_other_sanitized_failures():
    tool_result = semantic_error_result("SERVICE_UNAVAILABLE").model_dump(by_alias=True, exclude_none=True)
    with pytest.raises(AssertionError, match="Expected a permission denial"):
        _assert_tool_denied({"result": tool_result})


@pytest.mark.unit
def test_reached_assertion_reads_a_string_structured_result():
    # The metric tools return a JSON string, which FastMCP wraps as
    # structuredContent={"result": <str>}. The pre-fix helper called .get("code")
    # on that string and raised AttributeError on a reached, successful backend.
    reached = {
        "result": {
            "content": [{"type": "text", "text": '{"metrics": []}'}],
            "structuredContent": {"result": '{"metrics": []}'},
        }
    }
    _assert_tool_reached(reached)

    # The execution-tool rejected-codes path is untouched by the fix: a dict
    # envelope carrying a rejected code still fails.
    rejected = {
        "result": {
            "content": [{"type": "text", "text": "unused"}],
            "structuredContent": {"result": {"code": "SERVICE_UNAVAILABLE"}},
        }
    }
    with pytest.raises(AssertionError, match="did not reach a working backend"):
        _assert_tool_reached(rejected)


@pytest.mark.unit
def test_denial_assertion_reads_a_string_structured_result():
    # An isError reply whose structuredContent.result is a string and whose text
    # carries a denial marker is accepted without an AttributeError.
    denied = {
        "result": {
            "isError": True,
            "content": [{"type": "text", "text": "Cedar policy denied"}],
            "structuredContent": {"result": "Cedar policy denied"},
        }
    }
    _assert_tool_denied(denied)


@pytest.mark.unit
def test_denial_assertion_rejects_a_string_result_without_a_marker():
    # Same string shape, but no denial marker: this must be an AssertionError,
    # not the AttributeError the pre-fix helper raised.
    not_a_denial = {
        "result": {
            "isError": True,
            "content": [{"type": "text", "text": "backend blew up"}],
            "structuredContent": {"result": "backend blew up"},
        }
    }
    with pytest.raises(AssertionError, match="Expected a permission denial"):
        _assert_tool_denied(not_a_denial)
