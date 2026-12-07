# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve trusts a caller named in the body only in a local run that turns ALLOW_BODY_IDENTITY on.

Off (the default, and always in a deployed runtime), a request without a token identity is refused,
and a deployed runtime with the switch on does not start.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import jwt as pyjwt
import pytest
from coa_serve import identity

pytestmark = pytest.mark.unit

_REFUSED = {
    "error": "Unauthorized",
    "message": "A signed-in identity is required",
    "requestId": ANY,
    "statusCode": 401,
}


@pytest.fixture()
def switch_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLOW_BODY_IDENTITY", raising=False)


def _context(claims: dict) -> MagicMock:
    context = MagicMock()
    context.request_headers = {"authorization": f"Bearer {pyjwt.encode(claims, 's', algorithm='HS256')}"}
    return context


@pytest.fixture()
def no_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AWS_EXECUTION_ENV", *identity._DEPLOYED_RUNTIME_MARKERS):
        monkeypatch.delenv(name, raising=False)


async def _invoke(payload: dict, context=None) -> list:
    from coa_serve import main

    with (
        patch("coa_serve.main._ensure_initialized", new_callable=AsyncMock),
        patch("coa_serve.main._ensure_query_path_initialized", new_callable=AsyncMock),
        patch.object(main, "_orchestrator", MagicMock()),
        # Session stores in place, so a session action would reach its branch were it not refused first.
        patch.object(main, "_session_metadata", AsyncMock()),
        patch.object(main, "_session_manager", AsyncMock()),
    ):
        return [item async for item in main.invoke(payload, context)]


class TestSwitchOff:
    def test_resolve_user_id_ignores_the_body(self, switch_off: None) -> None:
        assert identity.resolve_user_id({"profile": {"userId": "u1"}}, "", "") == ""

    def test_resolve_principal_ignores_the_body(self, switch_off: None) -> None:
        profile = {"userId": "u1", "email": "u1@example.com", "groups": ["Admin"]}
        assert identity.resolve_principal(profile, "", "", []) == ("", [])

    def test_the_token_still_names_the_caller(self, switch_off: None) -> None:
        assert identity.resolve_principal({"userId": "u1", "groups": ["Admin"]}, "jwt-sub", "", ["g"]) == (
            "jwt-sub",
            ["g"],
        )

    @pytest.mark.parametrize("action", [None, "getRecentSession", "createSession", "listSessions", "sparqlQuery"])
    async def test_a_request_without_a_token_is_refused(self, switch_off: None, action: str | None) -> None:
        payload = {"namespace": "ns1", "query": "q", "profile": {"userId": "u1", "groups": ["Admin"]}}
        if action:
            payload["action"] = action
        assert await _invoke(payload) == [_REFUSED]

    async def test_a_streaming_request_gets_a_typed_sse_error(self, switch_off: None) -> None:
        events = await _invoke({"namespace": "ns1", "query": "q", "stream": True, "profile": {"userId": "u1"}})
        assert len(events) == 1
        assert events[0]["type"] == "error"
        assert events[0]["payload"] == {
            "error": "Unauthorized",
            "message": "A signed-in identity is required",
            "statusCode": 401,
        }

    async def test_a_token_without_sub_or_email_is_refused(self, switch_off: None) -> None:
        assert await _invoke({"action": "listSessions", "profile": {"userId": "u1"}}, _context({"aud": "x"})) == [
            _REFUSED
        ]

    async def test_a_request_with_a_token_goes_on(self, switch_off: None) -> None:
        listed = AsyncMock(return_value={"sessions": []})
        with patch("coa_serve.main.handle_list_sessions", listed) as handler:
            result = await _invoke({"action": "listSessions", "profile": {}}, _context({"sub": "jwt-sub"}))
        assert result == [{"sessions": []}]
        assert handler.await_args.args[2] == "jwt-sub"  # the token's caller, not the body's


_DEPLOYED = [
    ("AWS_EXECUTION_ENV", "AWS_BedrockAgentCore_Runtime"),
    ("AWS_EXECUTION_ENV", "AWS_ECS_FARGATE"),
    ("AWS_EXECUTION_ENV", "AWS_ECS_EC2"),
    ("AWS_EXECUTION_ENV", "AWS_Lambda_python3.12"),
    *[(name, "set-by-the-platform") for name in identity._DEPLOYED_RUNTIME_MARKERS],
]
# Developer and CI hosts: CloudShell, aws-vault --server and EKS pods set these, and are not deployed runtimes.
_NOT_DEPLOYED = [
    ("AWS_EXECUTION_ENV", "CloudShell"),
    ("AWS_CONTAINER_CREDENTIALS_FULL_URI", "http://127.0.0.1:9911/"),
    ("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "/v2/credentials/x"),
]


class TestStartup:
    @pytest.mark.parametrize(("name", "value"), _DEPLOYED, ids=[f"{n}={v}" for n, v in _DEPLOYED])
    def test_a_deployed_runtime_with_the_switch_does_not_start(
        self, monkeypatch: pytest.MonkeyPatch, no_platform: None, name: str, value: str
    ) -> None:
        monkeypatch.setenv("ALLOW_BODY_IDENTITY", "true")
        monkeypatch.setenv(name, value)
        with pytest.raises(RuntimeError, match="local development only"):
            identity.refuse_body_identity_when_deployed()

    @pytest.mark.parametrize(("name", "value"), _NOT_DEPLOYED, ids=[n for n, _ in _NOT_DEPLOYED])
    def test_a_developer_host_with_the_switch_starts(
        self, monkeypatch: pytest.MonkeyPatch, no_platform: None, name: str, value: str
    ) -> None:
        monkeypatch.setenv("ALLOW_BODY_IDENTITY", "true")
        monkeypatch.setenv(name, value)
        identity.refuse_body_identity_when_deployed()

    def test_a_local_run_with_the_switch_starts(self, monkeypatch: pytest.MonkeyPatch, no_platform: None) -> None:
        monkeypatch.setenv("ALLOW_BODY_IDENTITY", "true")
        identity.refuse_body_identity_when_deployed()

    def test_a_deployed_runtime_without_the_switch_starts(
        self, monkeypatch: pytest.MonkeyPatch, switch_off: None
    ) -> None:
        monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_ECS_FARGATE")
        identity.refuse_body_identity_when_deployed()

    def test_serve_refuses_to_start_on_import(self) -> None:
        # The check runs where the entrypoint module builds its app, so the process never serves.
        env = {k: v for k, v in os.environ.items() if k not in identity._DEPLOYED_RUNTIME_MARKERS}
        env.update({"ALLOW_BODY_IDENTITY": "true", "AWS_EXECUTION_ENV": "AWS_BedrockAgentCore_Runtime"})
        proc = subprocess.run(
            [sys.executable, "-c", "import coa_serve.main"],
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert proc.returncode != 0
        assert "ALLOW_BODY_IDENTITY=true is for local development only" in proc.stderr


def test_no_deployment_sets_the_switch() -> None:
    """Neither the CDK app, the Terraform roots nor the image both runtimes run may set the local-run switch.

    terraform/ is not in the public mirror, so it is scanned only where it exists.
    """
    repo = Path(__file__).resolve().parents[4]
    assert (repo / "infra" / "lib").is_dir()
    files = [repo / "packages" / "context-manager" / "Dockerfile"]
    for root in (repo / "infra" / "lib", repo / "infra" / "bin", repo / "terraform"):
        if root.is_dir():
            files += [p for p in root.rglob("*") if p.suffix in {".ts", ".tf", ".tfvars"}]
    offenders = [str(p.relative_to(repo)) for p in files if "ALLOW_BODY_IDENTITY" in p.read_text(errors="ignore")]
    assert offenders == []
