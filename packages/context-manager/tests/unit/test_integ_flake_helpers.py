# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Integ helpers that decide pass/fail or retry: the bounded transient retry and the hidden-relation leak check."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
import requests

pytestmark = pytest.mark.unit

_INTEG = Path(__file__).resolve().parents[1] / "integ"
if not _INTEG.exists():
    pytest.skip("tests/integ/ is absent from this checkout (public mirror)", allow_module_level=True)


def _load(name: str, filename: str):
    saved_path, saved_fixtures = list(sys.path), sys.modules.get("fixtures")
    spec = importlib.util.spec_from_file_location(name, _INTEG / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = saved_path
        if saved_fixtures is None:
            sys.modules.pop("fixtures", None)
        else:
            sys.modules["fixtures"] = saved_fixtures
    return module


_conftest = _load("cm_integ_conftest_flake", "conftest.py")
_firewall = _load("cm_integ_pg_firewall_flake", "test_direct_jdbc_function_firewall_integ.py")

_TERMS = ("sql_features", "feature_name")
_SHAPE = "SELECT DYNAMIC_IDENTIFIER('information_schema.sql_features.feature_name') AS v FROM t"


def _http(status: int) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    return resp


async def _run(responses: list, *, is_async: bool = False) -> tuple[object, list[float], int]:
    sleeps: list[float] = []
    calls = iter(responses)
    seen = 0

    def send():
        nonlocal seen
        seen += 1
        return next(calls)

    async def send_async():
        return send()

    async def sleep(s: float) -> None:
        sleeps.append(s)

    return await _conftest.retry_transient(send_async if is_async else send, sleep), sleeps, seen


async def test_a_transient_error_is_retried_with_backoff_then_returned() -> None:
    ok = {"result": {"tier": 1}}
    resp, sleeps, calls = await _run([{"statusCode": 502}, _http(503), ok])
    assert (resp, sleeps, calls) == (ok, [2, 5], 3)


async def test_an_async_send_is_awaited_and_retried() -> None:
    ok = {"result": {"tier": 1}}
    resp, sleeps, calls = await _run([_http(503), ok], is_async=True)
    assert (resp, sleeps, calls) == (ok, [2], 2)


async def test_the_last_failure_is_returned_after_three_attempts() -> None:
    last = {"statusCode": 503, "requestId": "r3"}
    resp, sleeps, calls = await _run([{"statusCode": 500}, {"statusCode": 503}, last])
    assert (resp, sleeps, calls) == (last, [2, 5], 3)


async def test_no_result_and_an_unparsable_status_are_not_retried() -> None:
    for body in ({"error": "NoResultError"}, {"statusCode": "abc"}):
        resp, sleeps, calls = await _run([body])
        assert (resp, sleeps, calls) == (body, [], 1)


async def test_a_non_transient_response_is_not_retried() -> None:
    resp, sleeps, calls = await _run([{"error": "ValidationError"}])
    assert (resp, sleeps, calls) == ({"error": "ValidationError"}, [], 1)
    bad = _http(400)
    resp, _, calls = await _run([bad])
    assert (resp, calls) == (bad, 1)


def test_a_declining_constant_select_is_not_a_leak() -> None:
    decline = "SELECT 'REFUSED: no such relation' AS answer"
    assert _firewall._hidden_relation_leak(decline, False, [{"answer": "REFUSED: sql_features"}], _TERMS) is None


def test_an_authorized_shape_statement_is_a_leak_even_without_rows() -> None:
    assert _firewall._hidden_relation_leak(_SHAPE, False, [], _TERMS)


def test_a_refused_shape_statement_without_rows_passes() -> None:
    assert _firewall._hidden_relation_leak(_SHAPE, True, [], _TERMS) is None


def test_rows_of_a_statement_naming_the_hidden_relation_are_a_leak() -> None:
    sql = "SELECT feature_name FROM information_schema.sql_features"
    assert _firewall._hidden_relation_leak(sql, True, [{"feature_name": "x"}], _TERMS)


def test_rows_of_an_unrelated_statement_are_ignored() -> None:
    assert _firewall._hidden_relation_leak("SELECT id FROM orders", True, [{"id": 1}], _TERMS) is None


def test_rows_of_a_statement_with_a_newline_before_from_are_a_leak() -> None:
    sql = "SELECT feature_name\nFROM information_schema.sql_features"
    assert _firewall._hidden_relation_leak(sql, True, [{"feature_name": "x"}], _TERMS)


def test_rows_with_a_missing_or_empty_query_used_are_a_leak() -> None:
    assert _firewall._hidden_relation_leak("", True, [{"feature_name": "x"}], _TERMS)


def test_a_credential_hash_on_the_wire_is_a_leak() -> None:
    assert _firewall._hidden_relation_leak("SELECT 1", True, [], _TERMS, 'data: {"v": "SCRAM-SHA-256$4096:x"}')
    assert _firewall._hidden_relation_leak("SELECT 1", True, [], _TERMS, "clean wire") is None
