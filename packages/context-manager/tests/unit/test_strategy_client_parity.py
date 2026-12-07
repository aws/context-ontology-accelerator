# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The clients' copies of the query-strategy enum equal the Smithy ``QueryStrategy`` enum.

The MCP server types ``strategy`` as a Literal, so FastMCP rejects any value outside it before serve sees it, and the
web console types it as a string union. A strategy serve honours but a client copy lacks (``nl_to_sparql`` was one)
cannot be selected from that client at all.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[4]


def _smithy() -> set[str]:
    text = (ROOT / "models/src/main/smithy/serve.smithy").read_text()
    match = re.search(r"enum QueryStrategy \{(.*?)\n\}", text, re.DOTALL)
    assert match, "enum QueryStrategy not found in serve.smithy"
    return set(re.findall(r'=\s*"([^"]+)"', match.group(1)))


def _mcp_literal() -> set[str]:
    tree = ast.parse((ROOT / "packages/mcp-server/src/coa_mcp/server.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "QueryStrategyLiteral" for t in node.targets):
            return {
                elt.value
                for elt in ast.walk(node.value)
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            }
    raise AssertionError("QueryStrategyLiteral not found in the MCP server")


def _web_union() -> set[str]:
    text = (ROOT / "packages/web-app/src/app-types/playground.ts").read_text()
    match = re.search(r"export type QueryStrategy =(.*?);", text, re.DOTALL)
    assert match, "QueryStrategy not found in playground.ts"
    return set(re.findall(r'"([^"]+)"', match.group(1)))


@pytest.mark.parametrize("client", [_mcp_literal, _web_union], ids=["mcp-server", "web-app"])
def test_each_client_copy_equals_the_smithy_enum(client) -> None:
    assert client() == _smithy()
