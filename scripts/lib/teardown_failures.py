#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Classify why a stack is in DELETE_FAILED, for scripts/destroy.sh.

`classify` reads `aws cloudformation list-stack-resources --output json` on stdin and
prints `<action> <logical id> <physical id> <type>` per DELETE_FAILED resource. Actions:
retain-runtime-sg, retain-deleted-runtime, empty-bucket, foreign-bucket, eni-pinned, unknown.
`stacks <manifest.json>` prints `<artifact id> <stack name> <region>` per stack.
`context <key> <default> <file>...` prints `<verdict> <file> <value as JSON>` for a key with a scalar value,
such as resource_prefix, as the CDK CLI gives it to the app from these files' context, compared whole, type
and all, with the app's default for it: unset, same, differs, not_a_string or control_character (see
context_verdict).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Iterable
from typing import TextIO

RUNTIME_SG_LOGICAL_PREFIXES = ("AgentCoreSG", "McpSG")

_DEPENDENCY_MARKERS = ("dependent object", "dependencyviolation", "has dependencies")
_NOT_EMPTY_MARKERS = ("not empty", "bucketnotempty")

# The access-log buckets each stack owns: AccessLogsBucket (infra/lib/constructs/access-logs-bucket.ts)
# names them <prefix>-<env>-<suffix>-<account>, and the stacks are <prefix>-<env>-<stack>.
_LOG_BUCKET_SUFFIXES = {
    "storage": ("storage-logs",),
    "sources": ("sources-logs",),
    "metric-service": ("metric-logs",),
    "web": ("ui-logs", "cf-logs"),
}


def expected_log_buckets(stack: str, stack_prefix: str, account: str, env: str) -> frozenset[str]:
    """The access-log buckets `stack` owns: the only buckets destroy.sh may empty.

    None in prod, which retains them, and none without a stack prefix or a 12-digit account.
    """
    if env == "prod" or not stack_prefix or not stack.startswith(f"{stack_prefix}-"):
        return frozenset()
    if not re.fullmatch(r"[0-9]{12}", account):
        return frozenset()
    # Sliced rather than str.removeprefix: destroy.sh runs this with the host's python3, which may predate 3.9.
    suffixes = _LOG_BUCKET_SUFFIXES.get(stack[len(stack_prefix) + 1 :], ())
    return frozenset(f"{stack_prefix}-{suffix}-{account}" for suffix in suffixes)


def _has_marker(reason: str, markers: Iterable[str]) -> bool:
    text = reason.lower()
    return any(marker in text for marker in markers)


def classify(
    resource: dict,
    runtime_sgs: set[str],
    deleted_runtimes: frozenset[str] = frozenset(),
    log_buckets: frozenset[str] = frozenset(),
) -> str:
    """Return the action for one DELETE_FAILED resource; `log_buckets` are the ones it may empty."""
    rtype = resource.get("ResourceType", "")
    logical = resource.get("LogicalResourceId", "")
    physical = resource.get("PhysicalResourceId", "")
    reason = resource.get("ResourceStatusReason", "") or ""

    if rtype == "AWS::BedrockAgentCore::Runtime" and physical in deleted_runtimes:
        return "retain-deleted-runtime"
    if rtype == "AWS::EC2::SecurityGroup" and _has_marker(reason, _DEPENDENCY_MARKERS):
        if physical in runtime_sgs or logical.startswith(RUNTIME_SG_LOGICAL_PREFIXES):
            return "retain-runtime-sg"
        return "eni-pinned"
    if rtype in ("AWS::EC2::Subnet", "AWS::EC2::VPC") and _has_marker(reason, _DEPENDENCY_MARKERS):
        return "eni-pinned"
    if rtype == "AWS::S3::Bucket" and "AccessLogs" in logical and _has_marker(reason, _NOT_EMPTY_MARKERS):
        # Emptying deletes every old version for good: only a bucket the stack itself names.
        return "empty-bucket" if physical in log_buckets else "foreign-bucket"
    return "unknown"


def failed_resources(document: dict) -> list[dict]:
    resources = document.get("StackResourceSummaries") or document.get("StackResources") or []
    return [
        r
        for r in resources
        if r.get("ResourceStatus") == "DELETE_FAILED" and r.get("ResourceType") != "AWS::CloudFormation::Stack"
    ]


def run(
    stdin: TextIO,
    stdout: TextIO,
    runtime_sgs: set[str],
    deleted_runtimes: frozenset[str] = frozenset(),
    log_buckets: frozenset[str] = frozenset(),
) -> int:
    try:
        document = json.load(stdin)
    except json.JSONDecodeError:
        # The list call failed (throttling, credentials): nothing to act on safely.
        stdout.write("unknown\t-\t-\tunreadable stack resources\n")
        return 0
    for resource in failed_resources(document):
        ids = [resource.get(key, "") for key in ("LogicalResourceId", "PhysicalResourceId", "ResourceType")]
        stdout.write("\t".join([classify(resource, runtime_sgs, deleted_runtimes, log_buckets), *ids]) + "\n")
    return 0


def assembly_stacks(manifest: dict, default_region: str = "") -> list[tuple[str, str, str]]:
    """(artifact id, stack name, region) per stack; env-agnostic stacks get `default_region`."""
    stacks = []
    for artifact_id, artifact in manifest.get("artifacts", {}).items():
        if artifact.get("type") != "aws:cloudformation:stack":
            continue
        name = artifact.get("properties", {}).get("stackName") or artifact_id
        region = artifact.get("environment", "").rsplit("/", 1)[-1]
        if region in ("", "unknown-region"):
            region = default_region
        stacks.append((artifact_id, name, region))
    return stacks


def context_value(key: str, files: list[str]) -> tuple[object, str] | None:
    """`key` and the file it is in, as the CDK CLI gives the app a scalar value: the first file that has it
    wins. (An object value it would merge with those of the files after it.)

    Give the files in the CLI's order, cdk.json, cdk.context.json, ~/.cdk.json; a cdk.context.json is
    the context itself, the others hold it under "context". A file that is missing is skipped, and one
    that cannot be read, or whose top level is not a JSON object, raises ValueError naming it.
    """
    for path in files:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8-sig") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as error:  # ValueError: not JSON, or not UTF-8
            raise ValueError(f"{path}: {error}") from error
        if not isinstance(data, dict):
            raise ValueError(f"{path}: not a JSON object")
        context = data if os.path.basename(path) == "cdk.context.json" else data.get("context", {})
        if isinstance(context, dict) and key in context:
            return context[key], path
    return None


# Control characters (C0, DEL, C1) and the line and paragraph separators: a fixed set, whatever the Unicode
# version of the python3 that runs this, and the characters a shell reading the value would split it at.
_CONTROL_CHARACTERS = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def context_verdict(key: str, default: str, files: list[str]) -> tuple[str, str, str]:
    """How the value the CDK CLI gives the app for `key` compares with the app's `default` for it.

    Returns (verdict, the file it is in, the value as JSON), the verdict one of: unset (no file has it, or it
    is null, which infra/lib/context.ts takes as unset and so the default), same (the very string), differs
    (another string), not_a_string, or control_character (a string with a tab, line break or other control
    character). The whole value is compared, so a shell reading one line of it cannot take a first line that
    is the default for the value; the JSON of it is one line of ASCII.
    """
    found = context_value(key, files)
    if found is None or found[0] is None:
        return "unset", "", ""
    value, path = found
    shown = json.dumps(value)
    if not isinstance(value, str):
        return "not_a_string", path, shown
    if _CONTROL_CHARACTERS.search(value):
        return "control_character", path, shown
    return ("same" if value == default else "differs"), path, shown


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Classify DELETE_FAILED stack resources for scripts/destroy.sh.")
    sub = parser.add_subparsers(dest="command", required=True)
    classify_cmd = sub.add_parser("classify")
    classify_cmd.add_argument("--runtime-sgs", default="", help="space-separated runtime security group ids")
    classify_cmd.add_argument("--deleted-runtimes", default="", help="space-separated ids of runtimes it deleted")
    classify_cmd.add_argument("--stack", default="", help="the stack the resources are from")
    classify_cmd.add_argument("--stack-prefix", default="", help="<prefix>-<env> of this deployment")
    classify_cmd.add_argument("--account", default="", help="the account approved for the teardown")
    classify_cmd.add_argument("--env", default="", help="the deployment env (prod empties no bucket)")
    stacks_cmd = sub.add_parser("stacks")
    stacks_cmd.add_argument("manifest", help="cdk.out/manifest.json")
    stacks_cmd.add_argument("--default-region", default="", help="region of environment-agnostic stacks")
    context_cmd = sub.add_parser("context")
    context_cmd.add_argument("key", help="the context key")
    context_cmd.add_argument("default", help="the app's default for it")
    context_cmd.add_argument("files", nargs="+", help="cdk.json, cdk.context.json, ~/.cdk.json, in that order")
    args = parser.parse_args(argv)
    if args.command == "context":
        try:
            verdict, path, shown = context_verdict(args.key, args.default, args.files)
        except ValueError as error:
            sys.stderr.write(f"{error}\n")
            return 1
        sys.stdout.write(f"{verdict}\t{path}\t{shown}\n")
        return 0
    if args.command == "stacks":
        with open(args.manifest, encoding="utf-8") as handle:
            for artifact_id, name, region in assembly_stacks(json.load(handle), args.default_region):
                sys.stdout.write(f"{artifact_id}\t{name}\t{region}\n")
        return 0
    log_buckets = expected_log_buckets(args.stack, args.stack_prefix, args.account, args.env)
    return run(
        sys.stdin, sys.stdout, set(args.runtime_sgs.split()), frozenset(args.deleted_runtimes.split()), log_buckets
    )


if __name__ == "__main__":
    sys.exit(main())
