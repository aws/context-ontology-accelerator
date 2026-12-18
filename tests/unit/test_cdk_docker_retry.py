# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``cdk-docker-retry.sh`` retries the container engine's ``login`` and ``push``, and passes everything else through.

A fake engine fails its first N calls and records each call's argv and stdin, so the tests see how many attempts
ran and that ``login --password-stdin`` got the token on every attempt. A fake ``sleep`` on ``PATH`` skips the waits.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_WRAPPER = Path(__file__).resolve().parents[2] / "scripts" / "cdk-docker-retry.sh"

_FAKE_ENGINE = """#!/usr/bin/env python3
import json, os, sys
state = os.environ["FAKE_ENGINE_STATE"]
calls = json.load(open(state)) if os.path.exists(state) else []
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
calls.append({"argv": sys.argv[1:], "stdin": stdin})
json.dump(calls, open(state, "w"))
if len(calls) <= int(os.environ.get("FAKE_ENGINE_FAILURES", "0")):
    print(os.environ.get("FAKE_ENGINE_ERROR", "write: broken pipe"), file=sys.stderr)
    sys.exit(int(os.environ.get("FAKE_ENGINE_EXIT", "1")))
print("ok " + " ".join(sys.argv[1:]))
"""


def _run(tmp_path: Path, args: list[str], failures: int = 0, stdin: str | None = None, **env_extra: str):
    engine = tmp_path / "engine"
    engine.write_text(_FAKE_ENGINE)
    engine.chmod(0o755)
    state = tmp_path / "calls.json"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sleep").write_text(f'#!/bin/sh\necho "$1" >> "{tmp_path / "sleeps"}"\n')
    (bin_dir / "sleep").chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "SCL_CDK_DOCKER_REAL": str(engine),
        "FAKE_ENGINE_STATE": str(state),
        "FAKE_ENGINE_FAILURES": str(failures),
        **env_extra,
    }
    result = subprocess.run(
        ["bash", str(_WRAPPER), *args], input=stdin or "", env=env, capture_output=True, text=True, timeout=60
    )
    calls = json.loads(state.read_text()) if state.exists() else []
    return result, calls


@pytest.mark.parametrize(("failures", "code"), [(0, 0), (1, 7)])
def test_other_commands_run_once_with_their_output_and_exit_code(tmp_path: Path, failures: int, code: int) -> None:
    result, calls = _run(tmp_path, ["build", "-t", "img", "."], failures=failures, FAKE_ENGINE_EXIT="7")
    assert result.returncode == code
    assert result.stdout == ("" if failures else "ok build -t img .\n")
    assert [c["argv"] for c in calls] == [["build", "-t", "img", "."]]


def test_push_is_retried_until_it_succeeds(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, ["push", "repo:tag"], failures=1)
    assert result.returncode == 0
    assert [c["argv"] for c in calls] == [["push", "repo:tag"], ["push", "repo:tag"]]
    assert "push failed (exit 1), attempt 1 of 5" in result.stderr
    assert result.stdout == "ok push repo:tag\n"  # not swallowed by the retry loop
    [wait] = (tmp_path / "sleeps").read_text().split()
    assert re.fullmatch(r"\d+\.\d{3}", wait) and 0.5 <= float(wait) < 2  # seconds, for attempt 1


@pytest.mark.parametrize("prefix", [["--config", "/tmp/cdk-docker"], ["--config=/tmp/cdk-docker"]])
def test_push_after_cdks_config_option_is_retried(tmp_path: Path, prefix: list[str]) -> None:
    result, calls = _run(tmp_path, [*prefix, "push", "repo:tag"], failures=1)
    assert result.returncode == 0
    assert [c["argv"] for c in calls] == [[*prefix, "push", "repo:tag"]] * 2


def test_login_after_cdks_config_option_is_retried_after_a_keychain_collision(tmp_path: Path) -> None:
    args = ["--config", "/tmp/cdk-docker", "login", "--username", "AWS", "--password-stdin", "registry.example"]
    error = "error storing credentials: The specified item already exists in the keychain. (-25299)"
    result, calls = _run(tmp_path, args, failures=1, stdin="token-123", FAKE_ENGINE_ERROR=error)
    assert result.returncode == 0
    assert [c["stdin"] for c in calls] == ["token-123", "token-123"]


@pytest.mark.parametrize("code", ["126", "127"])
def test_a_missing_or_unrunnable_engine_is_not_retried(tmp_path: Path, code: str) -> None:
    result, calls = _run(tmp_path, ["push", "repo:tag"], failures=99, FAKE_ENGINE_EXIT=code)
    assert result.returncode == int(code)
    assert len(calls) == 1
    assert "not retrying" in result.stderr


@pytest.mark.parametrize("code", ["130", "143"])
def test_an_engine_stopped_by_a_signal_is_not_retried(tmp_path: Path, code: str) -> None:
    result, calls = _run(tmp_path, ["push", "repo:tag"], failures=99, FAKE_ENGINE_EXIT=code)
    assert result.returncode == int(code)
    assert len(calls) == 1
    assert "retrying" not in result.stderr


@pytest.mark.parametrize("flag", ["--password-stdin", "--password-stdin=true"])
def test_login_replays_the_password_on_each_attempt(tmp_path: Path, flag: str) -> None:
    args = ["login", "--username", "AWS", flag, "registry.example"]
    result, calls = _run(tmp_path, args, failures=1, stdin="token-123")
    assert result.returncode == 0
    assert [c["stdin"] for c in calls] == ["token-123", "token-123"]


def test_refuses_to_run_itself_as_the_engine(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, ["build", "."], SCL_CDK_DOCKER_REAL=str(_WRAPPER))
    assert result.returncode == 2
    assert "names this wrapper" in result.stderr
    assert calls == []


def test_gives_up_after_the_attempt_limit_with_the_engine_exit_code(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, ["push", "repo:tag"], failures=99, FAKE_ENGINE_EXIT="3", SCL_CDK_DOCKER_ATTEMPTS="2")
    assert result.returncode == 3
    assert len(calls) == 2
    assert "push failed after 2 attempts (exit 3)" in result.stderr


def test_one_attempt_means_no_retry(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, ["push", "repo:tag"], failures=1, SCL_CDK_DOCKER_ATTEMPTS="1")
    assert result.returncode == 1
    assert len(calls) == 1


@pytest.mark.parametrize("value", ["0", "-1", "two"])
def test_invalid_attempt_count_is_refused_before_running(tmp_path: Path, value: str) -> None:
    result, calls = _run(tmp_path, ["push", "repo:tag"], SCL_CDK_DOCKER_ATTEMPTS=value)
    assert result.returncode == 2
    assert "must be a positive integer" in result.stderr
    assert calls == []


# deploy.sh wiring: cdk must be given the wrapper as CDK_DOCKER, and the wrapper the engine deploy.sh picked.
_FAKE_PNPM = """#!/usr/bin/env python3
import os, sys
if "deploy" in sys.argv:
    print("ENGINE", os.environ.get("CDK_DOCKER"), os.environ.get("SCL_CDK_DOCKER_REAL"))
"""

_FAKE_AWS = """#!/usr/bin/env bash
echo "An error occurred (ValidationError): Stack does not exist" >&2
exit 254
"""


@pytest.mark.parametrize(
    ("cdk_docker", "real_env", "expected"),
    [
        ("finch", None, "finch"),
        # No CDK_DOCKER and Finch's daemon down: deploy.sh leaves the engine to cdk's default, docker.
        (None, None, "docker"),
        # Already the wrapper (exported by an earlier run): keep the engine instead of wrapping the wrapper.
        (str(_WRAPPER), "podman", "podman"),
    ],
)
def test_deploy_runs_cdk_with_the_retry_wrapper(
    tmp_path: Path, cdk_docker: str | None, real_env: str | None, expected: str
) -> None:
    root = _WRAPPER.parents[1]
    scripts = tmp_path / "repo" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(root / "scripts" / "deploy.sh", scripts / "deploy.sh")
    shutil.copytree(root / "scripts" / "lib", scripts / "lib")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for path, body in (
        (scripts / "check-smus-admin-principal.sh", "#!/usr/bin/env bash\nexit 0\n"),
        (scripts / "preflight-deploy.sh", "#!/usr/bin/env bash\nexit 0\n"),
        (bin_dir / "pnpm", _FAKE_PNPM),
        (bin_dir / "aws", _FAKE_AWS),
        (bin_dir / "finch", "#!/usr/bin/env bash\nexit 1\n"),
    ):
        path.write_text(body)
        path.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_"))}
    env["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
    if cdk_docker:
        env["CDK_DOCKER"] = cdk_docker
    if real_env:
        env["SCL_CDK_DOCKER_REAL"] = real_env
    result = subprocess.run(
        ["bash", str(scripts / "deploy.sh"), "dev"], env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
    line = next(line for line in result.stdout.splitlines() if "ENGINE " in line)
    wrapper, real = line.split("ENGINE ", 1)[1].split(" ")
    assert wrapper.endswith("scripts/cdk-docker-retry.sh")
    assert real == expected
