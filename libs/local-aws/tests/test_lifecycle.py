# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Lane start/stop, the entry point and provisioning, driven with a throwaway environ and a real loopback server."""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import boto3
import pytest
from coa_local_aws import pytest_entry
from coa_local_aws.lane import ENDPOINT_ENV, Lane, LocalAwsError, MotoServer
from coa_local_aws.resources import RUN_ID, ensure_dynamodb_table, ensure_s3_bucket, resource_name

pytestmark = pytest.mark.unit

FAKE = {"aws_access_key_id": "fake", "aws_secret_access_key": "fake", "region_name": "us-east-1"}


class FakeConfig:
    def __init__(self) -> None:
        self.cleanups: list[Callable[[], None]] = []

    def add_cleanup(self, func: Callable[[], None]) -> None:
        self.cleanups.append(func)

    def run_cleanups(self) -> None:
        for func in reversed(self.cleanups):
            func()


@pytest.fixture
def config() -> Iterator[FakeConfig]:
    cfg = FakeConfig()
    yield cfg
    cfg.run_cleanups()


@pytest.fixture(scope="module")
def server() -> Iterator[MotoServer]:
    moto = MotoServer()
    moto.start()
    yield moto
    moto.stop()


@pytest.fixture
def lane_env(server: MotoServer, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in [k for k in os.environ if k.startswith("AWS_")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("AWS_ENDPOINT_URL", server.url)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fake")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)


def test_lane_serves_moto_on_loopback_and_stop_undoes_everything(config: FakeConfig) -> None:
    original_connect = socket.socket.connect
    environ = {"AWS_PROFILE": "real", "HOME": "/home/x"}
    lane = Lane()
    lane.start(config, environ)  # type: ignore[arg-type]
    assert urlsplit(lane.endpoint).hostname == "127.0.0.1"
    assert environ["AWS_ENDPOINT_URL"] == lane.endpoint and "AWS_PROFILE" not in environ
    assert socket.socket.connect is not original_connect
    assert boto3.client("sts", endpoint_url=lane.endpoint, **FAKE).get_caller_identity()["Account"] == "123456789012"
    port = urlsplit(lane.endpoint).port
    config.run_cleanups()
    config.cleanups.clear()
    assert socket.socket.connect is original_connect
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=2)


def test_lane_adopts_a_loopback_emulator_without_starting_moto(config: FakeConfig) -> None:
    environ = {ENDPOINT_ENV: "http://127.0.0.1:8000/"}
    lane = Lane()
    lane.start(config, environ)  # type: ignore[arg-type]
    assert lane.endpoint == environ["AWS_ENDPOINT_URL"] == "http://127.0.0.1:8000"


def test_a_nested_session_leaves_the_outer_lane_running(config: FakeConfig) -> None:
    outer = Lane()
    outer.start(config, {})  # type: ignore[arg-type]
    inner = FakeConfig()
    outer.start(inner, {})  # type: ignore[arg-type]
    inner.run_cleanups()
    assert outer.active
    assert boto3.client("sts", endpoint_url=outer.endpoint, **FAKE).get_caller_identity()["Account"] == "123456789012"


def test_stopping_a_server_that_never_started_returns() -> None:
    MotoServer().stop()


def test_a_rejected_endpoint_still_leaves_no_guard_behind() -> None:
    original_connect = socket.socket.connect
    cfg = FakeConfig()
    with pytest.raises(LocalAwsError):
        Lane().start(cfg, {ENDPOINT_ENV: "https://dynamodb.us-east-1.amazonaws.com"})  # type: ignore[arg-type]
    cfg.run_cleanups()
    assert socket.socket.connect is original_connect


@pytest.mark.parametrize(("value", "expected"), [("local", True), (" LOCAL ", True), ("aws", False), ("", False)])
def test_lane_is_requested_only_by_local(monkeypatch: pytest.MonkeyPatch, value: str, expected: bool) -> None:
    monkeypatch.setenv(pytest_entry.TARGET_ENV, value)
    assert pytest_entry.lane_requested() is expected


def test_a_requested_lane_that_never_started_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(pytest_entry.TARGET_ENV, "local")
    monkeypatch.setattr(pytest_entry, "_STARTED", [])
    with pytest.raises(pytest.UsageError):
        pytest_entry.lane_active()
    monkeypatch.delenv(pytest_entry.TARGET_ENV)
    assert pytest_entry.lane_active() is False


def _early_config(lane: Any) -> Any:
    imported: list[str] = []
    manager = SimpleNamespace(import_plugin=imported.append, get_plugin=lambda name: lane if name in imported else None)
    return SimpleNamespace(pluginmanager=manager)


def test_entry_point_does_nothing_unless_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(pytest_entry.TARGET_ENV, raising=False)
    monkeypatch.setattr(pytest_entry, "_STARTED", [])
    started: list[Any] = []
    early = _early_config(SimpleNamespace(start=started.append))
    pytest_entry.pytest_load_initial_conftests(early)
    assert early.pluginmanager.get_plugin(pytest_entry.LANE_PLUGIN) is None
    assert started == []
    assert pytest_entry._STARTED == []


def test_entry_point_loads_and_starts_the_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(pytest_entry.TARGET_ENV, "local")
    monkeypatch.setattr(pytest_entry, "_STARTED", [])
    started: list[Any] = []
    early = _early_config(SimpleNamespace(start=started.append))
    pytest_entry.pytest_load_initial_conftests(early)
    assert started == [early]
    assert pytest_entry.lane_active()


def test_entry_point_fails_loudly_if_the_lane_did_not_register(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(pytest_entry.TARGET_ENV, "local")
    with pytest.raises(pytest.UsageError):
        pytest_entry.pytest_load_initial_conftests(_early_config(None))


@pytest.mark.usefixtures("lane_env")
def test_provisioning_creates_run_scoped_resources() -> None:
    name = resource_name("unit")
    assert RUN_ID in name
    assert ensure_dynamodb_table(name, "PK") == name
    assert ensure_s3_bucket(name) == name
    assert boto3.client("dynamodb").describe_table(TableName=name)["Table"]["KeySchema"] == [
        {"AttributeName": "PK", "KeyType": "HASH"}
    ]


def test_stop_restores_the_environment_it_changed(config: FakeConfig) -> None:
    environ = {"AWS_PROFILE": "real", "AWS_ENDPOINT_URL_STS": "https://sts.example", "HOME": "/home/x"}
    before = dict(environ)
    lane = Lane()
    lane.start(config, environ)  # type: ignore[arg-type]
    assert environ != before
    lane.stop()
    assert environ == before


def test_stop_runs_every_cleanup_even_when_one_fails() -> None:
    original_connect = socket.socket.connect
    lane = Lane()
    lane.start(FakeConfig(), {})  # type: ignore[arg-type]

    def broken() -> None:
        raise OSError("server_close failed")

    lane._cleanups.append(broken)
    with pytest.raises(OSError, match="server_close failed"):
        lane.stop()
    assert socket.socket.connect is original_connect
    assert not lane.active


def test_a_moto_bind_failure_leaves_no_guard_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    original_connect = socket.socket.connect

    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError("address in use")

    monkeypatch.setattr("coa_local_aws.lane.make_server", refuse)
    cfg = FakeConfig()
    with pytest.raises(OSError, match="address in use"):
        Lane().start(cfg, {})  # type: ignore[arg-type]
    cfg.run_cleanups()
    assert socket.socket.connect is original_connect


def test_a_shutdown_that_does_not_finish_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    server = MotoServer()
    server.start()
    monkeypatch.setattr(server._thread, "join", lambda timeout=None: None)
    monkeypatch.setattr(server._thread, "is_alive", lambda: True)
    monkeypatch.setattr(server._server, "shutdown", lambda: None)
    with pytest.warns(RuntimeWarning, match="did not stop"):
        server.stop()
    monkeypatch.undo()
    server._server.shutdown()


@pytest.mark.usefixtures("lane_env")
def test_ensuring_an_existing_resource_is_a_no_op() -> None:
    name = resource_name("twice")
    assert ensure_dynamodb_table(name, "PK", "SK") == ensure_dynamodb_table(name, "PK", "SK") == name
    assert ensure_s3_bucket(name) == ensure_s3_bucket(name) == name
    keys = boto3.client("dynamodb").describe_table(TableName=name)["Table"]["KeySchema"]
    assert keys == [{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}]


def test_the_fail_closed_hint_names_a_flag_that_works(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(pytest_entry.TARGET_ENV, "local")
    monkeypatch.setattr(pytest_entry, "_STARTED", [])
    with pytest.raises(pytest.UsageError) as raised:
        pytest_entry.lane_active()
    assert re.search(r"-p coa_local_aws\b(?!\.)", str(raised.value))
    assert "coa_local_aws.pytest_entry" not in str(raised.value)


@pytest.mark.parametrize("autoload_disabled", [False, True])
def test_the_hinted_flag_loads_the_plugin_with_autoload_on_or_off(tmp_path: Path, autoload_disabled: bool) -> None:
    (tmp_path / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    dropped = ("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "COA_AWS_TARGET")
    env = {key: value for key, value in os.environ.items() if key not in dropped}
    if autoload_disabled:
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    command = [sys.executable, "-m", "pytest", "-p", "coa_local_aws", "--co", "-q", "-p", "no:cacheprovider"]
    command.append(str(tmp_path))
    result = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout[-1500:] + result.stderr[-1500:]


def test_the_entry_point_turns_off_moto_global_cors_before_moto_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(pytest_entry.TARGET_ENV, "local")
    monkeypatch.delenv("MOTO_DISABLE_GLOBAL_CORS", raising=False)
    monkeypatch.setattr(pytest_entry, "_STARTED", [])
    seen: list[str | None] = []
    manager = SimpleNamespace(
        import_plugin=lambda name: seen.append(os.environ.get("MOTO_DISABLE_GLOBAL_CORS")),
        get_plugin=lambda name: SimpleNamespace(start=lambda config: None),
    )
    pytest_entry.pytest_load_initial_conftests(SimpleNamespace(pluginmanager=manager))  # type: ignore[arg-type]
    assert seen == ["true"]
