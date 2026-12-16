# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run under COA_AWS_TARGET=local: the lane is hermetic and real AWS is unreachable."""

from __future__ import annotations

import os
from types import SimpleNamespace
from urllib.parse import urlsplit

import boto3
import pytest
from botocore.exceptions import HTTPClientError
from coa_local_aws.guard import ExternalNetworkError
from coa_local_aws.lane import (
    SKIP_BUDGET_ENV,
    LocalAwsError,
    apply_env,
    hermetic_env,
    pytest_sessionfinish,
    require_loopback_url,
    skip_budget_error,
)
from coa_local_aws.pytest_entry import lane_active, lane_requested
from coa_local_aws.resources import NotLocalError, ensure_dynamodb_table, ensure_s3_bucket, resource_name

MOTO_ACCOUNT = "123456789012"

needs_lane = pytest.mark.skipif(not lane_active(), reason="run with COA_AWS_TARGET=local")


@pytest.mark.unit
def test_apply_env_drops_ambient_credentials_and_service_endpoints() -> None:
    ambient = ("AWS_PROFILE", "AWS_ENDPOINT_URL_S3", "AWS_ROLE_ARN", "AWS_SECURITY_TOKEN", "AWS_CREDENTIAL_EXPIRATION")
    proxies = ("HTTPS_PROXY", "http_proxy", "ALL_PROXY")
    environ = {**dict.fromkeys(ambient, "real"), **dict.fromkeys(proxies, "http://127.0.0.1:3128"), "HOME": "/h"}
    apply_env(hermetic_env("http://127.0.0.1:1"), environ)
    assert not set(ambient + proxies) & set(environ)
    assert environ["NO_PROXY"] == environ["no_proxy"] == "127.0.0.1,localhost,::1"
    assert environ["AWS_ENDPOINT_URL"] == "http://127.0.0.1:1" and environ["HOME"] == "/h"
    assert environ["AWS_CONFIG_FILE"] == environ["AWS_SHARED_CREDENTIALS_FILE"] == os.devnull


@pytest.mark.unit
@pytest.mark.parametrize(
    "url",
    [
        "https://dynamodb.us-east-1.amazonaws.com",
        "http://0.0.0.0:4566",
        "127.0.0.1:8000",
        "http://localhost%25.attacker.example:4566",
    ],
)
def test_external_emulator_url_must_be_loopback(url: str) -> None:
    with pytest.raises(LocalAwsError):
        require_loopback_url(url)


@pytest.mark.unit
def test_provisioning_refuses_a_non_loopback_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://dynamodb.us-east-1.amazonaws.com")
    with pytest.raises(NotLocalError):
        ensure_dynamodb_table("never-created", "PK")


@pytest.mark.integ
@needs_lane
def test_lane_environment_is_hermetic() -> None:
    assert lane_requested()
    assert "AWS_PROFILE" not in os.environ and "HTTPS_PROXY" not in os.environ and "HTTP_PROXY" not in os.environ
    assert urlsplit(os.environ["AWS_ENDPOINT_URL"]).hostname == "127.0.0.1"
    assert not [key for key in os.environ if key.startswith("AWS_ENDPOINT_URL_")]
    assert boto3.client("sts").get_caller_identity()["Account"] == MOTO_ACCOUNT


@pytest.mark.integ
@needs_lane
def test_a_real_aws_endpoint_is_unreachable() -> None:
    client = boto3.client("sts", endpoint_url="https://sts.us-east-1.amazonaws.com")
    with pytest.raises(HTTPClientError) as raised:
        client.get_caller_identity()
    assert isinstance(raised.value.kwargs["error"], ExternalNetworkError)


@pytest.mark.integ
@needs_lane
def test_without_the_endpoint_override_boto3_still_cannot_reach_aws(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AWS_ENDPOINT_URL")
    with pytest.raises(HTTPClientError) as raised:
        boto3.client("dynamodb").list_tables()
    assert isinstance(raised.value.kwargs["error"], ExternalNetworkError)


@pytest.mark.integ
@needs_lane
def test_resources_are_namespaced_per_run() -> None:
    table = ensure_dynamodb_table(resource_name("lane-self-test"), "PK", "SK")
    bucket = ensure_s3_bucket(resource_name("lane-self-test"))
    dynamodb, s3 = boto3.client("dynamodb"), boto3.client("s3")
    try:
        assert table in dynamodb.list_tables()["TableNames"]
        assert bucket in [b["Name"] for b in s3.list_buckets()["Buckets"]]
    finally:
        dynamodb.delete_table(TableName=table)
        s3.delete_bucket(Bucket=bucket)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("budget", "skipped", "fails"),
    [("", 9, False), ("6", 6, False), ("6", 7, True), ("0", 1, True), ("0", 0, False)],
)
def test_the_skip_budget_fails_a_run_that_skipped_more_than_allowed(budget: str, skipped: int, fails: bool) -> None:
    message = skip_budget_error(skipped, {SKIP_BUDGET_ENV: budget} if budget else {})
    assert (message is not None) is fails
    if fails:
        assert SKIP_BUDGET_ENV in str(message) and str(skipped) in str(message)


@pytest.mark.unit
def test_a_malformed_skip_budget_is_a_usage_error() -> None:
    with pytest.raises(pytest.UsageError):
        skip_budget_error(0, {SKIP_BUDGET_ENV: "six"})


@pytest.mark.unit
def test_the_session_hook_counts_only_integ_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    lines: list[str] = []
    stats = {"skipped": [SimpleNamespace(keywords={"integ": 1})] * 2 + [SimpleNamespace(keywords={"unit": 1})] * 5}
    reporter = SimpleNamespace(stats=stats, write_line=lambda line, **kwargs: lines.append(line))
    session = SimpleNamespace(config=SimpleNamespace(pluginmanager=SimpleNamespace(get_plugin=lambda name: reporter)))
    session.exitstatus = pytest.ExitCode.OK
    monkeypatch.setenv(SKIP_BUDGET_ENV, "2")
    pytest_sessionfinish(session)  # type: ignore[arg-type]
    assert session.exitstatus == pytest.ExitCode.OK and lines == []
    monkeypatch.setenv(SKIP_BUDGET_ENV, "1")
    pytest_sessionfinish(session)  # type: ignore[arg-type]
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert "2 integ tests skipped" in lines[0]


@pytest.mark.unit
def test_the_session_hook_counts_module_level_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    lines: list[str] = []
    module_skip = pytest.CollectReport(
        "tests/test_mod.py", "skipped", ("tests/test_mod.py", 1, "Skipped: no table"), []
    )
    reporter = SimpleNamespace(stats={"skipped": [module_skip]}, write_line=lambda line, **kwargs: lines.append(line))
    session = SimpleNamespace(config=SimpleNamespace(pluginmanager=SimpleNamespace(get_plugin=lambda name: reporter)))
    session.exitstatus = pytest.ExitCode.OK
    monkeypatch.setenv(SKIP_BUDGET_ENV, "0")
    pytest_sessionfinish(session)  # type: ignore[arg-type]
    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    assert "1 integ tests skipped" in lines[0]
