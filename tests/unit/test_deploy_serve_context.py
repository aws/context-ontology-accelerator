# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``deploy-serve.sh`` deploys only the serve stack, with the same ``SCL_*`` context as ``deploy.sh``.

Without ``--exclusively`` CDK also deploys the stacks serve depends on (network, storage,
auth, authnz, namespace), and with only a few context keys those stacks synthesize from
defaults. The script runs from a copy with fake ``aws`` and ``pnpm`` first on ``PATH``
and ``SKIP_BUILD=1``; nothing here reaches AWS or builds an image.

A serve-only deploy (deploy-serve.sh) passes every serve setting a full deploy (deploy.sh) passes.

Each setting is a CDK context value the serve stack reads, and a context value a deploy leaves out falls back to
the stack's default. A serve-only deploy that forwards fewer settings than a full one silently changes the
deployment, for example deleting the runtime's cross-VPC JDBC egress rules (``jdbc_peer_cidrs``). The keys are
read as the code reads them: every ``tryGetContext`` and ``parseCidrs`` key in serve-stack.ts, and every
``--context "key=`` a script passes, in its one-line mappings, its multi-line blocks and the ``scripts/lib``
helpers it sources.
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

_ROOT = Path(__file__).resolve().parents[2]

_FAKE_PNPM = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_PNPM_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
"""

# Answers the aws calls the script relies on (account lookup and the optional
# test-databases stack before the deploy, runtime ARN and status after it) so it runs
# to the end; every other call exits 0. The test-databases stack exists only when
# FAKE_TEST_DB_STACK=1, and then reports a peer VPC id and CIDR.
_FAKE_AWS = """#!/usr/bin/env bash
case "$1 $2" in
  "sts get-caller-identity") echo 123456789012 ;;
  "cloudformation describe-stacks")
    case "$*" in
      *-integ-test-databases*)
        [ "${FAKE_TEST_DB_STACK:-}" = 1 ] || { echo "Stack does not exist" >&2; exit 254; }
        case "$*" in
          *VpcCidr*) echo 10.99.0.0/16 ;;
          *) echo vpc-0peer ;;
        esac ;;
      *) echo arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/rt-1 ;;
    esac ;;
  "bedrock-agentcore-control get-agent-runtime") echo READY ;;
  *) exit 0 ;;
esac
"""


def _deploy_serve(tmp_path: Path, **env_overrides: str) -> list[str]:
    """Run deploy-serve.sh; return the argv of its ``cdk deploy`` call."""
    scripts = tmp_path / "repo" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(_ROOT / "scripts" / "deploy-serve.sh", scripts / "deploy-serve.sh")
    shutil.copytree(_ROOT / "scripts" / "lib", scripts / "lib")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for path, body in ((bin_dir / "pnpm", _FAKE_PNPM), (bin_dir / "aws", _FAKE_AWS)):
        path.write_text(body)
        path.chmod(0o755)

    pnpm_log = tmp_path / "pnpm.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_PNPM_LOG": str(pnpm_log),
            "SKIP_BUILD": "1",
            **env_overrides,
        }
    )
    result = subprocess.run(
        ["bash", str(scripts / "deploy-serve.sh"), "dev"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    calls = [json.loads(line) for line in pnpm_log.read_text().splitlines()]
    deploys = [argv for argv in calls if "deploy" in argv and "cdk" in argv]
    assert len(deploys) == 1, calls
    return deploys[0]


def _context(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, arg in enumerate(argv) if arg == "--context"]


def test_deploys_only_the_serve_stack(tmp_path: Path) -> None:
    argv = _deploy_serve(tmp_path)
    assert argv[argv.index("deploy") + 1] == "coa-dev-serve"
    assert "--exclusively" in argv


def test_scl_settings_reach_the_serve_deploy(tmp_path: Path) -> None:
    argv = _deploy_serve(
        tmp_path,
        SCL_PREFIX="acme",
        SCL_VPC_ID="vpc-0abc",
        SCL_VPC_CIDR="10.40.0.0/16",
        SCL_SMUS_ADMIN_ARNS="arn:aws:iam::123456789012:role/Ops",
        SCL_RESOLVE_TIMEOUT_SECONDS="120",
        SCL_DEEP_REASONING_STABILITY_STEPS="3",
        SCL_DEEP_REASONING_ONTOLOGY_TIMEOUT_SECONDS="20",
        SCL_NEPTUNE_TIMEOUT_SECONDS="25",
        SCL_NL2SQL_GRAPH_EXPAND="false",
        SCL_DEEP_REASONING_DEFAULT_OPTIONS="off",
    )
    assert argv[argv.index("deploy") + 1] == "acme-dev-serve"
    assert "--exclusively" in argv
    context = _context(argv)
    assert "resource_prefix=acme" in context
    assert "vpc_id=vpc-0abc" in context
    assert "vpc_cidr=10.40.0.0/16" in context
    assert "smus_admin_principal_arns=arn:aws:iam::123456789012:role/Ops" in context
    assert "resolve_timeout_s=120" in context
    assert "deep_reasoning_stability_steps=3" in context
    assert "deep_reasoning_ontology_timeout_s=20" in context
    assert "neptune_timeout_s=25" in context
    assert "serve_nl2sql_graph_expand=false" in context
    assert "serve_deep_reasoning_default_options=off" in context


def test_unset_settings_add_no_context_beyond_env_and_image(tmp_path: Path) -> None:
    context = _context(_deploy_serve(tmp_path))
    assert [c.split("=", 1)[0] for c in context] == ["env", "context_manager_image_uri"]


def test_peering_context_from_the_test_databases_stack_reaches_the_serve_deploy(tmp_path: Path) -> None:
    # serve-stack builds cross-VPC JDBC egress rules from jdbc_peer_cidrs, so a serve
    # deploy without it would delete the rules an earlier `make deploy-dev` created.
    context = _context(_deploy_serve(tmp_path, FAKE_TEST_DB_STACK="1"))
    assert "jdbc_peer_vpc_id=vpc-0peer" in context
    assert "jdbc_peer_cidrs=10.99.0.0/16" in context


def test_explicit_peering_variables_win_over_the_stack_lookup(tmp_path: Path) -> None:
    context = _context(_deploy_serve(tmp_path, SCL_JDBC_PEER_VPC_ID="vpc-0mine", SCL_JDBC_PEER_CIDRS="10.50.0.0/16"))
    assert "jdbc_peer_vpc_id=vpc-0mine" in context
    assert "jdbc_peer_cidrs=10.50.0.0/16" in context


ROOT = Path(__file__).resolve().parents[2]
SERVE_STACK = ROOT / "infra" / "lib" / "stacks" / "services" / "serve-stack.ts"
_READ = re.compile(r'(?:tryGetContext|parseCidrs)\(\s*"([a-z0-9_]+)"')
_PASSED = re.compile(r'--context "([a-z0-9_]+)=')
_SOURCED = re.compile(r'source "\$\{REPO_ROOT\}/scripts/lib/([a-z0-9-]+\.sh)"')


def _serve_keys() -> set[str]:
    """Every context key serve-stack.ts reads."""
    text = SERVE_STACK.read_text(encoding="utf-8")
    return set(_READ.findall(text))


def _code(text: str) -> str:
    """``text`` without its comments: whole comment lines, and a `` #`` comment after code."""
    lines = (line for line in text.splitlines() if not line.lstrip().startswith("#"))
    return "\n".join(re.sub(r"\s+#\s.*$", "", line) for line in lines)


def _passed(script: str) -> set[str]:
    """Every context key ``scripts/<script>``'s code passes, the helpers it sources included; comments never count."""
    text = _code((ROOT / "scripts" / script).read_text(encoding="utf-8"))
    helpers = [_code((ROOT / "scripts" / "lib" / name).read_text(encoding="utf-8")) for name in _SOURCED.findall(text)]
    return {key for body in (text, *helpers) for key in _PASSED.findall(body)}


def test_a_commented_out_context_key_is_not_passed() -> None:
    body = '# CONTEXT+=(--context "commented_key=$X")\nCONTEXT+=(--context "real_key=$Y")  # not "other_key=$Z"'
    assert set(_PASSED.findall(_code(body))) == {"real_key"}


def test_the_serve_stack_keys_are_read_as_the_stack_reads_them() -> None:
    keys = _serve_keys()
    # One of each form: a one-line read, a read split across lines and a CIDR list.
    assert {"serve_graph_tier1", "serve_nl2sql_graph_expand_max_tables", "jdbc_peer_cidrs"} <= keys


def test_deploy_serve_passes_every_serve_setting_deploy_passes() -> None:
    serve_settings = _passed("deploy.sh") & _serve_keys()
    assert {"serve_nl2sql_graph_expand", "jdbc_peer_cidrs"} <= serve_settings
    assert sorted(serve_settings - _passed("deploy-serve.sh")) == []


def test_deploy_serve_passes_every_key_deploy_passes() -> None:
    """``cdk deploy <serve stack>`` synthesizes the whole app, and the serve stack's base reads keys of its own
    (project_tag tags every resource; vpc_id decides the network it imports), so a serve-only deploy passes every
    key a full deploy passes, and leaves none out."""
    assert {"project_tag", "vpc_id", "env", "resource_prefix"} <= _passed("deploy.sh")
    assert sorted(_passed("deploy.sh") - _passed("deploy-serve.sh")) == []


_HELPER = ROOT / "scripts" / "lib" / "jdbc-peering.sh"


_NO_STACK = (
    "An error occurred (ValidationError) when calling the DescribeStacks operation: "
    "Stack with id coa-integ-test-databases does not exist"
)


def _peering(
    tmp_path: Path, outputs: dict[str, str], env: dict[str, str] | None = None, error: str = _NO_STACK
) -> tuple[int, str]:
    """Run coa_jdbc_peering with a fake ``aws`` that answers the test stack's outputs, and otherwise fails as the CLI
    does, printing ``error``; nothing reaches AWS."""
    fake = tmp_path / "bin"
    fake.mkdir()
    cases = "".join(f'  *"{key}"*) echo "{value}" ;;\n' for key, value in outputs.items())
    (fake / "aws").write_text(
        f'#!/bin/bash\ncase "$*" in\n{cases}  *) echo "{error}" >&2; exit 254 ;;\nesac\n', encoding="utf-8"
    )
    (fake / "aws").chmod(0o755)
    script = (
        f'source "{_HELPER}"; coa_jdbc_peering; rc=$?; '
        'echo "rc=$rc vpc=$SCL_JDBC_PEER_VPC_ID cidrs=$SCL_JDBC_PEER_CIDRS"'
    )
    run = subprocess.run(
        ["bash", "-c", script],
        stderr=subprocess.STDOUT,
        stdout=subprocess.PIPE,
        text=True,
        env={"PATH": f"{fake}:/usr/bin:/bin", **(env or {})},
        check=False,
    )
    return run.returncode, run.stdout


def test_the_peering_context_comes_from_the_test_stack_outputs(tmp_path: Path) -> None:
    _, out = _peering(tmp_path, {"VpcId": "vpc-0abc", "VpcCidr": "10.9.0.0/16"})
    assert "Peering into test VPC vpc-0abc (10.9.0.0/16)" in out
    assert out.splitlines()[-1] == "rc=0 vpc=vpc-0abc cidrs=10.9.0.0/16"


def test_set_values_win_over_the_test_stack(tmp_path: Path) -> None:
    env = {"SCL_JDBC_PEER_VPC_ID": "vpc-0set", "SCL_JDBC_PEER_CIDRS": "10.1.0.0/16,10.2.0.0/16"}
    _, out = _peering(tmp_path, {"VpcId": "vpc-0abc", "VpcCidr": "10.9.0.0/16"}, env)
    assert out.splitlines()[-1] == "rc=0 vpc=vpc-0set cidrs=10.1.0.0/16,10.2.0.0/16"


def test_without_the_test_stack_it_skips_and_warns_that_the_rules_go(tmp_path: Path) -> None:
    _, out = _peering(tmp_path, {})
    assert "No JDBC peering context (stack coa-integ-test-databases not found or has no VPC outputs)" in out
    assert "REMOVES any cross-VPC JDBC egress rules" in out
    assert out.splitlines()[-1].startswith("rc=1 ")


@pytest.mark.parametrize("script", ["deploy.sh", "deploy-serve.sh"])
def test_query_timeout_and_endpoint_settings_reach_both_deploys(script: str) -> None:
    assert {"query_integration_timeout_s", "api_endpoint_type"} <= _passed(script)


def test_deploy_serve_passes_the_keys_a_whole_app_synth_requires() -> None:
    """``cdk deploy <serve stack>`` synthesizes the whole app, so a serve-only deploy also passes each key another
    stack refuses to synth without: the metric API's report mode needs metric_grant_report_until."""
    assert "metric_grant_report_until" in _passed("deploy.sh")
    assert "metric_grant_report_until" in _passed("deploy-serve.sh")


@pytest.mark.parametrize(
    "error",
    [
        "An error occurred (ExpiredToken) when calling the DescribeStacks operation: The security token included in "
        "the request is expired",
        "An error occurred (Throttling) when calling the DescribeStacks operation: Rate exceeded",
        "Could not connect to the endpoint URL",
    ],
)
def test_a_describe_stacks_failure_other_than_a_missing_stack_stops_the_deploy(tmp_path: Path, error: str) -> None:
    """Only 'does not exist' means no test stack; any other failure would drop the egress rules, so it stops."""
    rc, out = _peering(tmp_path, {}, error=error)
    assert rc != 0
    assert "rc=" not in out, "the deploy went on past the failed lookup"
    assert "skipping" not in out
    assert error.split(":")[0] in out
