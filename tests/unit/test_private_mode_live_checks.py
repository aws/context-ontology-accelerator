# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The private-mode outside checks (tests/integ/private_mode) must not pass when they never reach COA.

A failed lookup in ci/private-dev.yml gives the string ``None`` or a stale name. Connecting to such a
name fails, and the checks used to read that failure as "refused". These tests run the checks with the
network faked, or with a real refused connect to a closed local port: an unknown name and any error that
is not a refusal must fail them, and only a refusal from a real name may pass.
"""

from __future__ import annotations

import errno
import re
import socket
from pathlib import Path
from typing import Any

import botocore.exceptions
import pytest
import requests

REPO = Path(__file__).resolve().parents[2]
_LIVE = REPO / "tests" / "integ" / "private_mode" / "test_private_mode_live.py"
_CI_DIR = REPO / "ci"
# The public mirror ships neither tests/integ nor ci/.
if not (_LIVE.exists() and _CI_DIR.is_dir()):
    pytest.skip("the public mirror ships neither tests/integ nor ci/", allow_module_level=True)

from tests.integ.private_mode import test_private_mode_live as live  # noqa: E402

_ENV = {
    "AWS_REGION": "us-west-2",
    "PRIVATE_API_ID": "abc123",
    "PRIVATE_API_STAGE": "prod",
    "PRIVATE_ALB_DNS": "internal-coa-dev-alb-1.us-west-2.elb.amazonaws.com",
}


class _ApiGateway:
    """A stand-in for the apigateway client: the API is PRIVATE unless told otherwise."""

    def __init__(self, types: tuple[str, ...] = ("PRIVATE",), error_code: str = "") -> None:
        self.types, self.error_code = types, error_code

    def get_rest_api(self, restApiId: str) -> dict:  # noqa: N803 - boto3's own argument name
        if self.error_code:
            error: Any = {"Error": {"Code": self.error_code, "Message": "test"}}
            raise botocore.exceptions.ClientError(error, "GetRestApi")
        return {"id": restApiId, "endpointConfiguration": {"types": list(self.types)}}


def _api(monkeypatch: pytest.MonkeyPatch, types: tuple[str, ...] = ("PRIVATE",), error_code: str = "") -> None:
    monkeypatch.setattr(live.boto3, "client", lambda service, **k: _ApiGateway(types, error_code))


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in _ENV.items():
        monkeypatch.setenv(k, v)
    _api(monkeypatch)


@pytest.fixture
def closed_port() -> int:
    """A local port nothing listens on, so a connect to it is really refused."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_FAKE_HOSTS = {f"{_ENV['PRIVATE_API_ID']}.execute-api.{_ENV['AWS_REGION']}.amazonaws.com", _ENV["PRIVATE_ALB_DNS"]}


def _resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test's names resolve; every other name (127.0.0.1 included) resolves as it really does."""
    real = socket.getaddrinfo
    addr = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", 443))]  # TEST-NET-1, never dialed

    def fake(host: str, *a: Any, **k: Any) -> Any:
        return addr if host in _FAKE_HOSTS else real(host, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", fake)


def _does_not_resolve(monkeypatch: pytest.MonkeyPatch, code: int = socket.EAI_NONAME) -> None:
    """getaddrinfo fails with ``code``: by default "no such name", what NXDOMAIN gives on every platform."""

    def fail(*a: object, **k: object) -> None:
        raise socket.gaierror(code, "lookup failed")

    monkeypatch.setattr(socket, "getaddrinfo", fail)


def _raise(exc: BaseException):  # noqa: ANN202 - a stand-in for requests.get / socket.create_connection
    def f(*a: object, **k: object) -> None:
        raise exc

    return f


class _Resp:
    def __init__(self, status: int, error_type: str, text: str) -> None:
        self.status_code = status
        self.headers = {"x-amzn-ErrorType": error_type}
        self.text = text


def test_env_none_from_a_failed_lookup_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIVATE_API_ID", "None")
    with pytest.raises(pytest.fail.Exception, match="PRIVATE_API_ID must be set"):
        live._env("PRIVATE_API_ID")


# ── public API check ──


def test_api_check_private_api_without_public_name_passes(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    # What AWS does: a PRIVATE API's execute-api name is NXDOMAIN outside its VPC endpoints.
    _does_not_resolve(monkeypatch)
    monkeypatch.setattr(requests, "get", _raise(AssertionError("no name, so nothing to call")))
    live.test_public_api_url_refuses_outside_callers()


def test_api_check_unknown_api_id_fails(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _api(monkeypatch, error_code="NotFoundException")
    _does_not_resolve(monkeypatch)
    with pytest.raises(pytest.fail.Exception, match="not found"):
        live.test_public_api_url_refuses_outside_callers()


def test_api_check_unreadable_api_fails_naming_the_error(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _api(monkeypatch, error_code="AccessDeniedException")
    _does_not_resolve(monkeypatch)
    with pytest.raises(pytest.fail.Exception, match=r"could not read .*\(AccessDeniedException\)"):
        live.test_public_api_url_refuses_outside_callers()


@pytest.mark.parametrize("code", [socket.EAI_AGAIN, socket.EAI_FAIL], ids=["temporary", "failed"])
def test_api_check_broken_dns_fails(env: None, monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    _does_not_resolve(monkeypatch, code)
    with pytest.raises(pytest.fail.Exception, match="says nothing about the name"):
        live.test_public_api_url_refuses_outside_callers()


def test_api_check_api_that_is_not_private_fails(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _api(monkeypatch, types=("REGIONAL",))
    _does_not_resolve(monkeypatch)
    with pytest.raises(pytest.fail.Exception, match="not PRIVATE"):
        live.test_public_api_url_refuses_outside_callers()


def test_api_check_real_refused_connect_passes(env: None, monkeypatch: pytest.MonkeyPatch, closed_port: int) -> None:
    real_get = requests.Session.get

    def refused(url: str, **kwargs: object) -> object:
        session = requests.Session()
        session.trust_env = False  # no proxy from the environment: a direct, refused connect
        return real_get(session, f"https://127.0.0.1:{closed_port}/", timeout=5)

    _resolves(monkeypatch)
    monkeypatch.setattr(requests, "get", refused)
    live.test_public_api_url_refuses_outside_callers()


def test_api_check_connect_timeout_passes(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _resolves(monkeypatch)
    monkeypatch.setattr(requests, "get", _raise(requests.exceptions.ConnectTimeout("connect timed out")))
    live.test_public_api_url_refuses_outside_callers()


@pytest.mark.parametrize(
    "exc",
    [
        requests.exceptions.SSLError("certificate verify failed"),
        requests.exceptions.ProxyError("proxy refused CONNECT"),
        requests.exceptions.ReadTimeout("read timed out"),
        requests.ConnectionError(ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")),
    ],
    ids=["tls", "proxy", "read-timeout", "reset"],
)
def test_api_check_error_that_is_not_a_refusal_fails(
    env: None, monkeypatch: pytest.MonkeyPatch, exc: requests.RequestException
) -> None:
    _resolves(monkeypatch)
    monkeypatch.setattr(requests, "get", _raise(exc))
    with pytest.raises(pytest.fail.Exception, match="not a refusal"):
        live.test_public_api_url_refuses_outside_callers()


def test_api_check_resource_policy_403_passes(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _resolves(monkeypatch)
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(403, "ForbiddenException", '{"message":"Forbidden"}'))
    live.test_public_api_url_refuses_outside_callers()


def test_api_check_other_403_fails(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _resolves(monkeypatch)
    resp = _Resp(403, "MissingAuthenticationTokenException", '{"message":"Missing Authentication Token"}')
    monkeypatch.setattr(requests, "get", lambda *a, **k: resp)
    with pytest.raises(AssertionError, match="not from the resource policy"):
        live.test_public_api_url_refuses_outside_callers()


# ── ALB check ──


def test_alb_check_unresolvable_name_fails(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _does_not_resolve(monkeypatch)
    monkeypatch.setattr(socket, "create_connection", _raise(socket.gaierror(8, "not known")))
    with pytest.raises(pytest.fail.Exception, match="does not resolve"):
        live.test_alb_is_not_reachable_from_outside()


def test_alb_check_real_refused_connect_passes(env: None, monkeypatch: pytest.MonkeyPatch, closed_port: int) -> None:
    real_connect = socket.create_connection
    _resolves(monkeypatch)
    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout: real_connect(("127.0.0.1", closed_port), 5))
    live.test_alb_is_not_reachable_from_outside()


@pytest.mark.parametrize(
    "exc",
    [TimeoutError(), OSError(errno.ENETUNREACH, "Network is unreachable"), OSError(errno.EHOSTUNREACH, "No route")],
    ids=["timeout", "net-unreachable", "host-unreachable"],
)
def test_alb_check_no_route_passes(env: None, monkeypatch: pytest.MonkeyPatch, exc: OSError) -> None:
    _resolves(monkeypatch)
    monkeypatch.setattr(socket, "create_connection", _raise(exc))
    live.test_alb_is_not_reachable_from_outside()


@pytest.mark.parametrize(
    "exc",
    [OSError(errno.ECONNRESET, "Connection reset by peer"), OSError(errno.EACCES, "Permission denied")],
    ids=["reset", "permission"],
)
def test_alb_check_error_that_is_not_a_refusal_fails(env: None, monkeypatch: pytest.MonkeyPatch, exc: OSError) -> None:
    _resolves(monkeypatch)
    monkeypatch.setattr(socket, "create_connection", _raise(exc))
    with pytest.raises(pytest.fail.Exception, match="not a refusal"):
        live.test_alb_is_not_reachable_from_outside()


def test_alb_check_accepted_connection_fails(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Conn:
        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *a: object) -> None:
            return None

    _resolves(monkeypatch)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: _Conn())
    with pytest.raises(pytest.fail.Exception, match="accepted a connection"):
        live.test_alb_is_not_reachable_from_outside()


# ── CI script ──

# An export of a command substitution returns 0 even when the command fails, so set -e would not stop
# the job. Catches quoted, unquoted, single-quoted and multi-variable forms.
_EXPORT_SUBST = re.compile(r"""export\s+(?:\w+=\S*\s+)*\w+=["']?\$\(""")


@pytest.mark.parametrize(
    "line", ['export X="$(aws x)"', "export X=$(aws x)", "export X='$(aws x)'", 'export A=1 B="$(aws x)"']
)
def test_export_guard_catches_every_form(line: str) -> None:
    assert _EXPORT_SUBST.search(line)


def test_ci_never_exports_a_command_substitution() -> None:
    assert _CI_DIR.is_dir()
    text = (_CI_DIR / "private-dev.yml").read_text()
    assert not _EXPORT_SUBST.search(text)
