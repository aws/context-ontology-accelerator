# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for scripts/lib/teardown_failures.py, destroy.sh's DELETE_FAILED classifier.

The reason strings are those of real teardowns of COA dev deployments, with their IDs replaced.
"""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_MODULE = Path(__file__).resolve().parents[2] / "scripts" / "lib" / "teardown_failures.py"
_spec = importlib.util.spec_from_file_location("teardown_failures", _MODULE)
assert _spec and _spec.loader
teardown_failures = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(teardown_failures)

SG_PINNED = (
    "resource sg-0123456789abcdef0 has a dependent object (Service: Ec2, Status Code: 400, "
    "Request ID: 00000000-0000-0000-0000-000000000001)"
)
SUBNET_PINNED = (
    "Resource handler returned message: \"The subnet 'subnet-0123456789abcdef0' has dependencies "
    'and cannot be deleted. (Service: Ec2, Status Code: 400, Request ID: 00000000-0000-0000-0000-000000000002)"'
)
VPC_PINNED = "The vpc 'vpc-1' has dependencies and cannot be deleted."
BUCKET_REFILLED = (
    'Resource handler returned message: "The bucket you tried to delete is not empty '
    '(Service: S3, Status Code: 409, Request ID: EXAMPLE000000003)"'
)
RUNTIME_DENIED = (
    "Resource handler returned message: \"Access denied for operation 'AWS::BedrockAgentCore::Runtime'.\" "
    "(RequestToken: 00000000-0000-0000-0000-000000000004, HandlerErrorCode: AccessDenied)"
)
_SG = "AWS::EC2::SecurityGroup"
_RUNTIME = "AWS::BedrockAgentCore::Runtime"
_BUCKET = "AWS::S3::Bucket"
_MCP = "coa_dev_mcp_server-EXAMPLE001"
_DELETED = {"deleted_runtimes": f"coa_dev_context_manager-EXAMPLE002 {_MCP}"}
_ACCOUNT = "123456789012"
_SOURCES_LOGS = f"coa-dev-sources-logs-{_ACCOUNT}"
_SOURCES = {"log_buckets": frozenset({_SOURCES_LOGS})}


def _resource(logical: str, rtype: str, reason: str, physical: str = "", status: str = "DELETE_FAILED") -> dict:
    return {
        "LogicalResourceId": logical,
        "PhysicalResourceId": physical or f"{logical}-physical",
        "ResourceType": rtype,
        "ResourceStatus": status,
        "ResourceStatusReason": reason,
    }


def _run(
    resources: list[dict], runtime_sgs: str = "", deleted_runtimes: str = "", log_buckets: frozenset[str] = frozenset()
) -> list[list[str]]:
    out = io.StringIO()
    teardown_failures.run(
        io.StringIO(json.dumps({"StackResourceSummaries": resources})),
        out,
        set(runtime_sgs.split()),
        frozenset(deleted_runtimes.split()),
        log_buckets,
    )
    return [line.split("\t") for line in out.getvalue().splitlines()]


# (case, logical id, type, reason, physical id, known ids, expected action)
_CASES = [
    ("serve runtime sg", "AgentCoreSGC3461D0C", _SG, SG_PINNED, "", {}, "retain-runtime-sg"),
    ("mcp runtime sg", "McpSGB45EC69C", _SG, SG_PINNED, "", {}, "retain-runtime-sg"),
    ("runtime sg by id", "Other", _SG, SG_PINNED, "sg-0aaa", {"runtime_sgs": "sg-0bbb sg-0aaa"}, "retain-runtime-sg"),
    # Network groups stay with the network stack, which deletes them once Lambda's ENIs are gone.
    ("lambda sg", "LambdaSG9DBFCFB7", _SG, SG_PINNED, "", {}, "eni-pinned"),
    ("ecs sg", "EcsSGAFCFCDDA", _SG, SG_PINNED, "", {}, "eni-pinned"),
    ("ocsp sg", "DiscoveryOcspSG4E002852", _SG, SG_PINNED, "", {}, "eni-pinned"),
    ("subnet", "VpcPrivateSubnet1Subnet536B997A", "AWS::EC2::Subnet", SUBNET_PINNED, "", {}, "eni-pinned"),
    ("vpc", "Vpc8378EB38", "AWS::EC2::VPC", VPC_PINNED, "", {}, "eni-pinned"),
    (
        "access-log bucket",
        "SourcesAccessLogsBucket1E4BB12D",
        _BUCKET,
        BUCKET_REFILLED,
        _SOURCES_LOGS,
        _SOURCES,
        "empty-bucket",
    ),
    # Emptying deletes every old version for good: a name the stack does not own is never emptied.
    (
        "unexpected name",
        "SourcesAccessLogsBucket1E4BB12D",
        _BUCKET,
        BUCKET_REFILLED,
        "coa-dev-sources-logs",
        _SOURCES,
        "foreign-bucket",
    ),
    (
        "no names given",
        "SourcesAccessLogsBucket1E4BB12D",
        _BUCKET,
        BUCKET_REFILLED,
        _SOURCES_LOGS,
        {},
        "foreign-bucket",
    ),
    # Only access-log buckets refill on their own; another may hold data nobody meant to delete.
    ("other bucket", "OntologyArtifactsBucket12345678", _BUCKET, BUCKET_REFILLED, "", {}, "unknown"),
    ("runtime sg, other reason", "AgentCoreSGC3461D0C", _SG, "Access Denied", "", {}, "unknown"),
    # Seen live: AgentCore was still deleting the runtime step 1 deleted when the stack delete reached it.
    ("deleted runtime", "McpRuntimeC9F015E5", _RUNTIME, RUNTIME_DENIED, _MCP, _DELETED, "retain-deleted-runtime"),
    # Retaining a live runtime would leave it running.
    ("live runtime", "McpRuntimeC9F015E5", _RUNTIME, RUNTIME_DENIED, _MCP, {}, "unknown"),
]


@pytest.mark.parametrize(
    ("logical", "rtype", "reason", "physical", "known", "expected"),
    [pytest.param(*case[1:], id=case[0]) for case in _CASES],
)
def test_classify(logical: str, rtype: str, reason: str, physical: str, known: dict, expected: str) -> None:
    assert _run([_resource(logical, rtype, reason, physical)], **known)[0][0] == expected


def test_rows_are_action_logical_physical_type() -> None:
    rows = _run([_resource("Subnet1", "AWS::EC2::Subnet", SUBNET_PINNED)])
    assert rows == [["eni-pinned", "Subnet1", "Subnet1-physical", "AWS::EC2::Subnet"]]


def test_only_delete_failed_resources_are_reported() -> None:
    rows = _run(
        [
            _resource("AgentCoreSGC3461D0C", _SG, SG_PINNED),
            _resource("Runtime", _RUNTIME, "", status="DELETE_COMPLETE"),
            _resource("Fn", "AWS::Lambda::Function", "", status="DELETE_SKIPPED"),
            _resource("coa-dev-serve", "AWS::CloudFormation::Stack", "The following resource(s) failed to delete"),
        ]
    )
    assert [r[1] for r in rows] == ["AgentCoreSGC3461D0C"]


def test_mixed_failures_report_each_resource() -> None:
    rows = _run(
        [
            _resource("VpcPrivateSubnet2Subnet3788AAA1", "AWS::EC2::Subnet", SUBNET_PINNED),
            _resource("LambdaSG9DBFCFB7", _SG, SG_PINNED),
            _resource("Vpc8378EB38", "AWS::EC2::VPC", VPC_PINNED),
            _resource("SomeRole", "AWS::IAM::Role", "Internal failure"),
        ]
    )
    assert [r[0] for r in rows] == ["eni-pinned", "eni-pinned", "eni-pinned", "unknown"]


def test_describe_stack_resources_shape_is_accepted() -> None:
    out = io.StringIO()
    teardown_failures.run(
        io.StringIO(json.dumps({"StackResources": [_resource("McpSGB45EC69C", _SG, SG_PINNED)]})), out, set()
    )
    assert out.getvalue().startswith("retain-runtime-sg\t")


def test_unreadable_input_is_one_unknown_row() -> None:
    # A throttled or denied list call hands the classifier nothing: never act on that.
    out = io.StringIO()
    teardown_failures.run(io.StringIO(""), out, set())
    assert out.getvalue().split("\t")[0] == "unknown"


def test_assembly_stacks_lists_every_stack_with_its_region() -> None:
    env = "aws://123456789012/{}".format
    manifest = {
        "artifacts": {
            "coa-dev-network": {
                "type": "aws:cloudformation:stack",
                "environment": env("eu-west-1"),
                "properties": {"stackName": "coa-dev-network"},
            },
            "coa-dev-edge-waf": {"type": "aws:cloudformation:stack", "environment": env("us-east-1"), "properties": {}},
            "coa-dev-api": {
                "type": "aws:cloudformation:stack",
                "environment": "aws://unknown-account/unknown-region",
                "properties": {"stackName": "coa-dev-api"},
            },
            "coa-dev-network.assets": {"type": "cdk:asset-manifest"},
            "Tree": {"type": "cdk:tree"},
        }
    }
    assert sorted(teardown_failures.assembly_stacks(manifest, "eu-west-1")) == [
        ("coa-dev-api", "coa-dev-api", "eu-west-1"),
        ("coa-dev-edge-waf", "coa-dev-edge-waf", "us-east-1"),
        ("coa-dev-network", "coa-dev-network", "eu-west-1"),
    ]


@pytest.mark.parametrize(
    ("stack", "expected"),
    [
        ("coa-dev-storage", {f"coa-dev-storage-logs-{_ACCOUNT}"}),
        ("coa-dev-sources", {_SOURCES_LOGS}),
        ("coa-dev-metric-service", {f"coa-dev-metric-logs-{_ACCOUNT}"}),
        ("coa-dev-web", {f"coa-dev-ui-logs-{_ACCOUNT}", f"coa-dev-cf-logs-{_ACCOUNT}"}),
        ("coa-dev-mcp", set()),  # no access-log bucket
        ("coa-dev-1-storage", set()),  # a sibling deployment's stack
        ("other-dev-storage", set()),
    ],
)
def test_expected_log_buckets_are_the_stacks_own(stack: str, expected: set[str]) -> None:
    assert teardown_failures.expected_log_buckets(stack, "coa-dev", _ACCOUNT, "dev") == expected


@pytest.mark.parametrize(
    ("stack_prefix", "account", "env"),
    [
        pytest.param("coa-prod", _ACCOUNT, "prod", id="prod retains its buckets"),
        pytest.param("coa-dev", "", "dev", id="no account"),
        pytest.param("coa-dev", "12345678901", "dev", id="not an account id"),
        pytest.param("", _ACCOUNT, "dev", id="no stack prefix"),
    ],
)
def test_no_bucket_may_be_emptied(stack_prefix: str, account: str, env: str) -> None:
    assert teardown_failures.expected_log_buckets(f"{stack_prefix}-storage", stack_prefix, account, env) == set()


def test_classify_command_matches_the_stacks_own_bucket(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    resources = [
        _resource("StorageAccessLogsBucketCD784A59", _BUCKET, BUCKET_REFILLED, f"coa-dev-storage-logs-{_ACCOUNT}"),
        _resource("OtherAccessLogsBucket12345678", _BUCKET, BUCKET_REFILLED, _SOURCES_LOGS),
    ]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"StackResourceSummaries": resources})))
    argv = [
        "classify",
        "--stack",
        "coa-dev-storage",
        "--stack-prefix",
        "coa-dev",
        "--account",
        _ACCOUNT,
        "--env",
        "dev",
    ]
    assert teardown_failures.main(argv) == 0
    assert [line.split("\t")[0] for line in capsys.readouterr().out.splitlines()] == ["empty-bucket", "foreign-bucket"]


def _cdk_config(directory: Path, files: dict) -> list[str]:
    """The three files, in the order the CDK CLI reads their context: cdk.json, cdk.context.json, ~/.cdk.json."""
    paths = [directory / "cdk.json", directory / "cdk.context.json", directory / "home" / ".cdk.json"]
    for path, name in zip(paths, ("cdk.json", "cdk.context.json", "home/.cdk.json"), strict=True):
        if name in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(files[name]), encoding="utf-8")
    return [str(path) for path in paths]


def _prefixes(cdk_json: object = ..., cdk_context_json: object = ..., home: object = ...) -> dict:
    """The files that set resource_prefix to these values (None for a null); one left out does not exist."""
    files: dict = {}
    if cdk_json is not ...:
        files["cdk.json"] = {"context": {"resource_prefix": cdk_json}}
    if cdk_context_json is not ...:
        files["cdk.context.json"] = {"resource_prefix": cdk_context_json}
    if home is not ...:
        files["home/.cdk.json"] = {"context": {"resource_prefix": home}}
    return files


@pytest.mark.parametrize(
    ("files", "found_in", "verdict", "shown"),
    [
        pytest.param(_prefixes("a", "b", "c"), 0, "differs", '"a"', id="cdk.json first"),
        pytest.param(_prefixes(cdk_context_json="b", home="c"), 1, "differs", '"b"', id="then cdk.context.json"),
        pytest.param(_prefixes(home="c"), 2, "differs", '"c"', id="then ~/.cdk.json"),
        pytest.param({"cdk.json": {"context": {"env": "dev"}}}, None, "unset", "", id="in none of them"),
        pytest.param(_prefixes(home="coa"), 2, "same", '"coa"', id="the default"),
        # Only the value that wins counts, not one a file after it holds.
        pytest.param(_prefixes("coa", home="foo"), 0, "same", '"coa"', id="cdk.json's coa over ~/.cdk.json's foo"),
        pytest.param(
            _prefixes(cdk_context_json="coa", home="foo"),
            1,
            "same",
            '"coa"',
            id="cdk.context.json's coa over ~/.cdk.json's foo",
        ),
        pytest.param(_prefixes("coa", "foo"), 0, "same", '"coa"', id="cdk.json's coa over cdk.context.json's foo"),
        # A null wins as any value does, and the app takes it as unset: the default, as with no file.
        pytest.param(_prefixes(None, home="foo"), None, "unset", "", id="a null in cdk.json"),
        pytest.param(_prefixes(home=""), 2, "differs", '""', id="an empty value"),
        # The whole string is compared, not its first line, and one with a control character is refused.
        pytest.param(_prefixes(home="coa\nfoo"), 2, "control_character", '"coa\\nfoo"', id="coa, then a line break"),
        pytest.param(_prefixes(home="coa\n"), 2, "control_character", '"coa\\n"', id="coa and a line break"),
        pytest.param(_prefixes(home="coa\tfoo"), 2, "control_character", '"coa\\tfoo"', id="a tab"),
        pytest.param(_prefixes(home="foo\u2028"), 2, "control_character", '"foo\\u2028"', id="a line separator"),
        pytest.param(_prefixes(home="coa\x85"), 2, "control_character", '"coa\\u0085"', id="a next line"),
        pytest.param(_prefixes(home="coa\x7f"), 2, "control_character", '"coa\\u007f"', id="a delete"),
        # Whatever the Unicode version of the python3 on PATH: other characters only differ from the default.
        pytest.param(_prefixes(home="coa\U0001f6d8"), 2, "differs", '"coa\\ud83d\\uded8"', id="a Unicode 16 one"),
        pytest.param(_prefixes(home="coa\u200b"), 2, "differs", '"coa\\u200b"', id="a zero width space"),
        # A value of another type is not the default, whatever it prints as, and is shown as its JSON.
        pytest.param(_prefixes(home=True), 2, "not_a_string", "true", id="a boolean"),
        pytest.param(_prefixes(home=["coa"]), 2, "not_a_string", '["coa"]', id="a list"),
    ],
)
def test_the_context_command_compares_the_value_the_cdk_cli_gives_the_app(
    tmp_path: Path, capsys, files: dict, found_in: int | None, verdict: str, shown: str
) -> None:
    paths = _cdk_config(tmp_path, files)
    assert teardown_failures.main(["context", "resource_prefix", "coa", *paths]) == 0
    assert capsys.readouterr().out == f"{verdict}\t{'' if found_in is None else paths[found_in]}\t{shown}\n"


@pytest.mark.parametrize(
    "top_level", [[], ["coa"], "coa", 1, None], ids=["an empty list", "a list", "a string", "a number", "null"]
)
@pytest.mark.parametrize("name", ["cdk.json", "cdk.context.json", "home/.cdk.json"])
def test_the_context_command_refuses_a_file_whose_top_level_is_not_an_object(
    tmp_path: Path, capsys, name: str, top_level: object
) -> None:
    """The file cannot be read as a CDK configuration: exit 1 naming it, as for a file that is not JSON."""
    paths = _cdk_config(tmp_path, {name: top_level})
    assert teardown_failures.main(["context", "resource_prefix", "coa", *paths]) == 1
    out, err = capsys.readouterr()
    assert (
        out == ""
        and err == f"{paths[('cdk.json', 'cdk.context.json', 'home/.cdk.json').index(name)]}: not a JSON object\n"
    )
