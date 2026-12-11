# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The served app without authentication: Host and Origin checks on, and no start on another loopback address.

Each case runs in a subprocess: coa_mcp.server builds its config and its FastMCP from the environment at import, and
the session manager can run only once per process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

pytestmark = pytest.mark.unit

_PROBE = """
import json
from starlette.testclient import TestClient
from coa_mcp.server import mcp

init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
out = {}
with TestClient(mcp.streamable_http_app()) as client:
    for name, host, origin in [
        ("loopback", "127.0.0.1:8000", None),
        ("localhost", "localhost:8000", None),
        ("ipv6", "[::1]:8000", None),
        ("loopback_page", "127.0.0.1:8000", "http://localhost:3000"),
        ("rebound", "evil.example.com", None),
        ("other_loopback_address", "127.0.0.2:8000", None),
        ("foreign_origin", "127.0.0.1:8000", "http://evil.example.com"),
    ]:
        h = {**headers, "Host": host, **({"Origin": origin} if origin else {})}
        out[name] = client.post("/mcp", headers=h, json=init).status_code
print(json.dumps(out))
"""


def _run(code: str, **env: str) -> subprocess.CompletedProcess[str]:
    child_env = {k: v for k, v in os.environ.items() if k not in ("SCL_MCP_MODE", "SCL_MCP_HOST", "SCL_AUTH_ENABLED")}
    child_env.update(env)
    return subprocess.run(
        [sys.executable, "-c", code], env=child_env, capture_output=True, text=True, timeout=60, check=False
    )


def test_without_authentication_the_server_checks_host_and_origin():
    proc = _run(_PROBE, SCL_AUTH_ENABLED="false")
    assert proc.returncode == 0, proc.stderr[-2000:]
    statuses = json.loads(proc.stdout.strip().splitlines()[-1])
    assert statuses == {
        "loopback": 200,
        "localhost": 200,
        "ipv6": 200,
        "loopback_page": 200,
        "rebound": 421,
        "other_loopback_address": 421,
        "foreign_origin": 403,
    }, statuses


@pytest.mark.parametrize("host", ["127.0.0.2", "0:0:0:0:0:0:0:1"])
def test_without_authentication_the_server_does_not_start_on_another_loopback_address(host):
    proc = _run("import coa_mcp.server", SCL_AUTH_ENABLED="false", SCL_MCP_HOST=host)
    assert proc.returncode != 0
    assert "SCL_MCP_HOST must be 127.0.0.1, localhost or ::1" in proc.stderr, proc.stderr[-2000:]
