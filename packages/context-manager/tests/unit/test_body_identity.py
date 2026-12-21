# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve trusts a caller named in the body only in a local run that turns ALLOW_BODY_IDENTITY on.

Off (the default, and always in a deployed runtime), a request without a token identity is refused,
and a deployed runtime with the switch on does not start.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import jwt as pyjwt
import pytest
import structlog.testing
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
    for name in ("AWS_EXECUTION_ENV", identity.IMAGE_MARKER, *identity._DEPLOYED_RUNTIME_MARKERS):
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

    @pytest.mark.parametrize("body", [pytest.param([], id="an array"), pytest.param(None, id="null"), "text", 7])
    async def test_a_body_that_is_not_an_object_gets_only_the_401(self, switch_off: None, body) -> None:
        assert await _invoke(body) == [_REFUSED]

    async def test_a_body_that_is_not_an_object_with_a_token_is_a_400(self, switch_off: None) -> None:
        events = await _invoke([], _context({"sub": "jwt-sub"}))
        assert len(events) == 1
        assert events[0]["error"] == "ValidationError" and events[0]["statusCode"] == 400

    async def test_a_token_without_sub_or_email_is_refused(self, switch_off: None) -> None:
        assert await _invoke({"action": "listSessions", "profile": {"userId": "u1"}}, _context({"aud": "x"})) == [
            _REFUSED
        ]

    async def test_a_token_with_an_email_but_no_sub_is_refused(self, switch_off: None) -> None:
        # TokenClaims reads no identity from a token without sub (auth.py), whatever else it holds.
        context = _context({"email": "u1@example.com"})
        assert await _invoke({"action": "listSessions", "profile": {"userId": "u1"}}, context) == [_REFUSED]

    async def test_a_request_with_a_token_goes_on(self, switch_off: None) -> None:
        listed = AsyncMock(return_value={"sessions": []})
        with patch("coa_serve.main.handle_list_sessions", listed) as handler:
            result = await _invoke({"action": "listSessions", "profile": {}}, _context({"sub": "jwt-sub"}))
        assert result == [{"sessions": []}]
        assert handler.await_args.args[2] == "jwt-sub"  # the token's caller, not the body's


async def _invoke_while(payload: dict, context=None, *, init_error: Exception | None = None, ready: bool = True):
    """Invoke with initialization raising ``init_error``, or leaving the service not ready."""
    from coa_serve import main

    init = AsyncMock(side_effect=init_error)
    with (
        patch("coa_serve.main._ensure_initialized", init),
        patch("coa_serve.main._ensure_query_path_initialized", new_callable=AsyncMock),
        patch.object(main, "_orchestrator", MagicMock() if ready else None),
    ):
        return [item async for item in main.invoke(payload, context)], init


_SERVICE_STATES = [
    pytest.param({"init_error": RuntimeError("SSM unreachable")}, id="initialization fails"),
    pytest.param({"ready": False}, id="service not ready"),
]
_STREAMED = {"namespace": "ns1", "query": "q", "stream": True, "requestId": "r1", "profile": {"userId": "u1"}}


class TestRefusedBeforeInitialization:
    """A caller without a token gets the 401 whatever state the service is in, and nothing more."""

    @pytest.mark.parametrize("state", _SERVICE_STATES)
    async def test_a_request_without_a_token_gets_only_the_401(self, switch_off: None, state: dict) -> None:
        events, init = await _invoke_while({"action": "listSessions", "profile": {"userId": "u1"}}, **state)
        assert events == [_REFUSED]
        init.assert_not_awaited()

    @pytest.mark.parametrize("state", _SERVICE_STATES)
    async def test_a_streaming_request_without_a_token_gets_only_the_typed_401(
        self, switch_off: None, state: dict
    ) -> None:
        events, init = await _invoke_while(dict(_STREAMED), **state)
        ready = await _invoke(dict(_STREAMED))  # the 401 a ready service gives
        assert len(events) == 1
        assert {k: v for k, v in events[0].items() if k != "timestamp"} == {
            k: v for k, v in ready[0].items() if k != "timestamp"
        }
        assert events[0]["payload"]["statusCode"] == 401
        init.assert_not_awaited()

    @pytest.mark.parametrize(
        ("state", "message", "status"),
        [
            pytest.param({"init_error": RuntimeError("SSM")}, "Initialization failed", 500, id="initialization fails"),
            pytest.param({"ready": False}, "Service not ready", 503, id="service not ready"),
        ],
    )
    async def test_a_streaming_request_with_a_token_gets_a_typed_error_when_not_served(
        self, switch_off: None, state: dict, message: str, status: int
    ) -> None:
        events, _ = await _invoke_while(dict(_STREAMED), _context({"sub": "jwt-sub"}), **state)
        assert len(events) == 1
        assert events[0]["type"] == "error" and events[0]["requestId"] == "r1"
        assert events[0]["payload"] == {"error": "InternalError", "message": message, "statusCode": status}

    async def test_a_request_with_a_token_still_waits_for_initialization(self, switch_off: None) -> None:
        events, init = await _invoke_while(
            {"action": "listSessions", "profile": {}}, _context({"sub": "jwt-sub"}), init_error=RuntimeError("SSM")
        )
        assert events == [
            {"error": "InternalError", "message": "Initialization failed", "requestId": ANY, "statusCode": 500}
        ]
        init.assert_awaited_once()

    @pytest.mark.parametrize(
        ("state", "message", "status"),
        [
            pytest.param({"init_error": RuntimeError("SSM")}, "Initialization failed", 500, id="initialization fails"),
            pytest.param({"ready": False}, "Service not ready", 503, id="service not ready"),
        ],
    )
    async def test_a_request_with_a_token_gets_its_request_id_back_when_not_served(
        self, switch_off: None, state: dict, message: str, status: int
    ) -> None:
        payload = {"action": "listSessions", "profile": {}, "requestId": "r1"}
        events, _ = await _invoke_while(payload, _context({"sub": "jwt-sub"}), **state)
        assert events == [{"error": "InternalError", "message": message, "requestId": "r1", "statusCode": status}]

    @pytest.mark.parametrize("state", _SERVICE_STATES)
    async def test_the_request_id_of_a_request_not_served_is_in_its_log_line(
        self, switch_off: None, state: dict
    ) -> None:
        payload = {"action": "listSessions", "profile": {}, "requestId": "r1"}
        with structlog.testing.capture_logs() as logs:
            await _invoke_while(payload, _context({"sub": "jwt-sub"}), **state)
        logged = [entry for entry in logs if entry["event"] in ("invoke_init_failed", "invoke_not_ready")]
        assert [entry.get("request_id") for entry in logged] == ["r1"], logs

    async def test_a_failed_initialization_logs_its_error_without_the_text(self, switch_off: None) -> None:
        """invoke_init_failed says what failed and where; the error's text (a role ARN) stays out."""
        from botocore.exceptions import ClientError

        marker = "arn:aws:iam::111122223333:role/coa-dev-serve-marker"
        error = ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": f"not authorized: {marker}"}}, "GetParameter"
        )
        payload = {"action": "listSessions", "profile": {}, "requestId": "r1"}
        with structlog.testing.capture_logs() as logs:
            events, _ = await _invoke_while(payload, _context({"sub": "jwt-sub"}), init_error=error)
        assert events == [
            {"error": "InternalError", "message": "Initialization failed", "requestId": "r1", "statusCode": 500}
        ]
        [entry] = [entry for entry in logs if entry["event"] == "invoke_init_failed"]
        assert (entry["error_type"], entry["error_code"]) == ("ClientError", "AccessDeniedException")
        assert re.fullmatch(r"[\w.]+\.py:\w+:\d+", entry["error_at"]), entry
        assert "error" not in entry and marker not in repr(logs)

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(b'{"action": "listSessions", "profile": {"userId": "u1"}}', id="an object"),
            pytest.param(b"[]", id="an array"),
            pytest.param(b"null", id="null"),
        ],
    )
    def test_over_http_the_401_is_the_only_event_of_a_200_stream(self, switch_off: None, body: bytes) -> None:
        """bedrock-agentcore streams an async-generator entrypoint as HTTP 200; README says so."""
        from coa_serve import main
        from starlette.testclient import TestClient

        init = AsyncMock(side_effect=RuntimeError("SSM unreachable"))
        with patch("coa_serve.main._ensure_initialized", init):
            response = TestClient(main.app).post(
                "/invocations", content=body, headers={"Content-Type": "application/json"}
            )

        assert response.status_code == 200
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert events == [_REFUSED]
        init.assert_not_awaited()

    @pytest.mark.parametrize(
        ("body", "status", "error"),
        [
            pytest.param(b"", 400, "Invalid JSON", id="an empty body"),
            pytest.param(b"{", 400, "Invalid JSON", id="not JSON"),
            pytest.param(b'{"query": "\xff"}', 400, "Invalid encoding", id="bytes that cannot be decoded"),
            pytest.param(b"[" * 100_000 + b"]" * 100_000, 500, None, id="nested too deeply"),
            pytest.param(b'{"n": ' + b"1" * 4301 + b"}", 500, None, id="an integer of 4,301 digits"),
        ],
    )
    def test_over_http_a_body_the_sdk_cannot_parse_never_reaches_serve(
        self, switch_off: None, body: bytes, status: int, error: str | None
    ) -> None:
        """bedrock-agentcore 1.18.1 answers these itself, before serve and its 401; README says so."""
        from coa_serve import main
        from starlette.testclient import TestClient

        init = AsyncMock(side_effect=RuntimeError("SSM unreachable"))
        with patch("coa_serve.main._ensure_initialized", init):
            response = TestClient(main.app, raise_server_exceptions=False).post(
                "/invocations", content=body, headers={"Content-Type": "application/json"}
            )

        assert response.status_code == status
        if error:
            assert response.json()["error"] == error
        else:
            assert response.headers["content-type"].startswith("text/plain")
        assert "Unauthorized" not in response.text
        init.assert_not_awaited()

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param('{"query": "q"}'.encode("utf-16"), id="UTF-16"),
            pytest.param('{"query": "q"}'.encode("utf-32"), id="UTF-32"),
            pytest.param(b'{"query": "\xed\xa0\x80"}', id="a surrogate written in UTF-8"),
            pytest.param(b'{"query": NaN}', id="NaN"),
            pytest.param(b'{"query": Infinity}', id="Infinity"),
        ],
    )
    def test_over_http_some_bodies_that_are_not_plain_utf8_json_reach_serve(
        self, switch_off: None, body: bytes
    ) -> None:
        """json.loads reads these, so the SDK passes them on and serve refuses them; README says so."""
        from coa_serve import main
        from starlette.testclient import TestClient

        init = AsyncMock(side_effect=RuntimeError("SSM unreachable"))
        with patch("coa_serve.main._ensure_initialized", init):
            response = TestClient(main.app).post(
                "/invocations", content=body, headers={"Content-Type": "application/json"}
            )

        assert response.status_code == 200
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert events == [_REFUSED]
        init.assert_not_awaited()


class TestStreamedNamespaceErrors:
    """A streaming caller with a token gets each namespace error as a typed SSE error event.

    The Playground drops an event without a type and a requestId, and its answer keeps loading.
    """

    @staticmethod
    async def _stream(registry, namespace: str = "ns1"):
        from coa_serve import main

        payload = {"query": "q", "namespace": namespace, "stream": True, "requestId": "r1"}
        with patch.object(main, "_sources_registry", registry):
            return await _invoke(payload, _context({"sub": "jwt-sub"}))

    @staticmethod
    def _registry(exists):
        registry = MagicMock()
        registry.namespace_exists = AsyncMock(return_value=exists)
        registry.namespaces_configured = True
        registry.available = False
        return registry

    @staticmethod
    def _typed(events: list, error: str, status: int) -> dict:
        assert len(events) == 1
        assert events[0]["type"] == "error" and events[0]["requestId"] == "r1"
        assert events[0]["payload"]["error"] == error and events[0]["payload"]["statusCode"] == status
        return events[0]["payload"]

    async def test_an_invalid_namespace(self, switch_off: None) -> None:
        payload = self._typed(await self._stream(self._registry(True), "bad ns"), "ValidationError", 400)
        assert payload["details"] == [{"field": "namespace", "type": "pattern_mismatch"}]

    async def test_a_namespace_that_does_not_exist(self, switch_off: None) -> None:
        payload = self._typed(await self._stream(self._registry(False)), "NamespaceNotFoundError", 404)
        assert payload["rejectionCode"] == "UNKNOWN_NAMESPACE"

    async def test_a_namespace_that_cannot_be_checked(self, switch_off: None) -> None:
        self._typed(await self._stream(self._registry(None)), "DataSourceUnavailableError", 502)

    async def test_a_namespace_language_that_cannot_be_read(self, switch_off: None) -> None:
        from coa_serve.exceptions import DataSourceUnavailableError

        error = DataSourceUnavailableError("Unable to read namespace language").to_dict("r1")
        with patch("coa_serve.main._bind_namespace_label_preference", AsyncMock(return_value=error)):
            self._typed(await self._stream(self._registry(True)), "DataSourceUnavailableError", 502)


_MALFORMED_REQUEST_IDS = [
    pytest.param(7, id="a number"),
    pytest.param({"id": "r1"}, id="an object"),
    pytest.param(["r1"], id="an array"),
    pytest.param(True, id="a boolean"),
    pytest.param("\ud800", id="a lone surrogate"),
    pytest.param("r" * 129, id="too long"),
    pytest.param("r1\nforged=1", id="a line break"),
    pytest.param("", id="empty"),
    pytest.param("ré", id="not ASCII"),
    pytest.param("r1\n", id="a trailing line break"),
    *(pytest.param(f"{mark}abc", id=f"starting with {mark!r}") for mark in "-._:"),
    *(pytest.param(f"a{mark}b", id=f"with {mark!r}") for mark in ("/", " ", "+", "=")),
]


class TestCallerRequestId:
    """The body's requestId goes into the response, its SSE events and the logs: only a short ASCII id is kept.

    The Playground drops an event whose requestId is not a string, and a string UTF-8 cannot encode
    makes the SDK send its own stream error in place of the 401. invoke's own log lines of the body,
    written before the identity check, hold none of its key names and no action but a known one: the
    key count, and whether the query and namespace are there. Their requestId is the caller's when it
    has the form of one.
    """

    @pytest.mark.parametrize(
        "request_id", ["r1", "req-gt1", "a.b_c:d-e", "5f0b1c2d-3e4f-4a5b-8c6d-7e8f9a0b1c2d", "r" * 128]
    )
    async def test_an_id_of_the_expected_form_is_kept(self, switch_off: None, request_id: str) -> None:
        assert await _invoke({"query": "q", "requestId": request_id}) == [{**_REFUSED, "requestId": request_id}]

    @pytest.mark.parametrize(
        ("action", "logged"),
        [
            ("listSessions", "listSessions"),
            (None, None),
            pytest.param("fooBar", "unknown", id="a token that is no action"),
            pytest.param([["x"]], "unknown", id="an array"),
            pytest.param({"a": 1}, "unknown", id="an object"),
            pytest.param("a\nb", "unknown", id="a line break"),
            pytest.param("\ud800", "unknown", id="a lone surrogate"),
        ],
    )
    async def test_the_refusal_logs_only_a_known_action(
        self, switch_off: None, action: object, logged: str | None
    ) -> None:
        with structlog.testing.capture_logs() as logs:
            await _invoke({"query": "q", "action": action})
        assert [entry["action"] for entry in logs if entry["event"] == "invoke_no_identity"] == [logged]

    async def test_the_logs_before_the_identity_check_hold_no_key_names(self, switch_off: None) -> None:
        with structlog.testing.capture_logs() as logs:
            await _invoke({"query": "q", "token=abc123": 1})
        early = [entry for entry in logs if entry["event"] in ("invoke_entry", "invoke_no_context")]
        assert len(early) == 2, logs
        assert all(entry["key_count"] == 2 and entry["has_query"] and not entry["has_namespace"] for entry in early)
        assert "token=abc123" not in repr(logs)

    def test_every_action_serve_branches_on_is_known_to_the_log(self) -> None:
        from coa_serve import main

        branched = set(re.findall(r'action == "([A-Za-z]+)"', Path(main.__file__).read_text(encoding="utf-8")))
        assert branched and branched <= main._KNOWN_ACTIONS, branched - main._KNOWN_ACTIONS

    @pytest.mark.parametrize("stream", [False, True])
    @pytest.mark.parametrize("request_id", _MALFORMED_REQUEST_IDS)
    async def test_any_other_value_gets_a_server_uuid(self, switch_off: None, request_id: object, stream: bool) -> None:
        events = await _invoke({"query": "q", "stream": stream, "requestId": request_id})
        assert len(events) == 1
        assert isinstance(events[0]["requestId"], str) and events[0]["requestId"] != request_id
        uuid.UUID(events[0]["requestId"])

    @pytest.mark.parametrize("stream", [False, True])
    def test_over_http_a_lone_surrogate_still_gets_the_401(self, switch_off: None, stream: bool) -> None:
        from coa_serve import main
        from starlette.testclient import TestClient

        body = json.dumps({"query": "q", "stream": stream, "requestId": "\ud800"}).encode()  # "\\ud800" on the wire
        with patch("coa_serve.main._ensure_initialized", AsyncMock(side_effect=RuntimeError("not reached"))):
            response = TestClient(main.app).post(
                "/invocations", content=body, headers={"Content-Type": "application/json"}
            )

        assert response.status_code == 200
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert len(events) == 1, events
        refusal = events[0]["payload"] if stream else events[0]
        assert refusal["statusCode"] == 401 and refusal["error"] == "Unauthorized", events
        uuid.UUID(events[0]["requestId"])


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


_IMAGE_MARKER = "COA_SERVE_LISTEN_ALL"
_SERVE_MAIN = (
    "import runpy\n"
    "from unittest import mock\n"
    "from bedrock_agentcore.runtime.app import BedrockAgentCoreApp\n"
    "with mock.patch.object(BedrockAgentCoreApp, 'run', lambda self, **kw: print('LISTEN', kw['host'])):\n"
    "    runpy.run_module('coa_serve.main', run_name='__main__')\n"
)


def _serve_env(**extra: str) -> dict[str, str]:
    """This process's environment with no switch, image marker or platform marker, plus ``extra``."""
    drop = {"ALLOW_BODY_IDENTITY", _IMAGE_MARKER, "AWS_EXECUTION_ENV", *identity._DEPLOYED_RUNTIME_MARKERS}
    return {**{k: v for k, v in os.environ.items() if k not in drop}, **extra}


class TestDeployedImage:
    """``python -m coa_serve.main`` listens on 127.0.0.1 unless the serve image asks for every interface.

    The image's COA_SERVE_LISTEN_ALL=1 is also what marks a deployed run, so the switch is refused with it.
    """

    def test_the_image_listens_on_every_interface(self) -> None:
        dockerfile = Path(__file__).resolve().parents[2] / "Dockerfile"
        assert re.search(rf"^ENV {_IMAGE_MARKER}=1$", dockerfile.read_text(), re.MULTILINE)

    @pytest.mark.parametrize(
        ("extra", "host"),
        [
            pytest.param({}, "127.0.0.1", id="a local run"),
            pytest.param({"ALLOW_BODY_IDENTITY": "true"}, "127.0.0.1", id="a local run with the switch"),
            pytest.param({_IMAGE_MARKER: "1"}, "0.0.0.0", id="the image"),
        ],
    )
    def test_python_m_coa_serve_main_listens_on(self, extra: dict[str, str], host: str) -> None:
        proc = subprocess.run(
            [sys.executable, "-c", _SERVE_MAIN],
            env=_serve_env(**extra),
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert f"LISTEN {host}" in proc.stdout.splitlines()

    def test_the_marker_with_the_switch_does_not_start(self, monkeypatch: pytest.MonkeyPatch, no_platform) -> None:
        monkeypatch.setenv("ALLOW_BODY_IDENTITY", "true")
        monkeypatch.setenv(_IMAGE_MARKER, "1")
        with pytest.raises(RuntimeError, match="local development only"):
            identity.refuse_body_identity_when_deployed()

    def test_the_image_with_the_switch_refuses_to_start_on_import(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-c", "import coa_serve.main"],
            env=_serve_env(ALLOW_BODY_IDENTITY="true", **{_IMAGE_MARKER: "1"}),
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
