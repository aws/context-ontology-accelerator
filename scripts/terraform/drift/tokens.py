# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tokens that make a mocked computed value traceable to the address and attribute it stands for."""

from __future__ import annotations

import hashlib
import re

ACCOUNT = "111122223333"
REGION = "us-east-1"
TOKEN = re.compile(r"dft[0-9a-f]{12}")
# An ARN-shaped string around a minted token (optionally region-less or with a resource-type prefix); it stands
# for the token only when the token is itself an ARN attribute (see normalize._tokens_to_refs).
MINTED_ARN = re.compile(rf"arn:aws:[a-z0-9-]+:(?:{REGION})?:{ACCOUNT}:(?:[a-z-]+/)?(dft[0-9a-f]{{12}})")


# Ids a consuming attribute checks against a pattern (`^sg-...`); the prefix survives normalization on both sides.
ID_PREFIXES = {
    ("aws_security_group", "id"): "sg-",
    ("awscc_datazone_domain", "id"): "dzd-",
    ("awscc_datazone_domain", "domain_id"): "dzd-",
    ("aws_cognito_user_pool", "id"): f"{REGION}_",
}


# Attributes the provider sets to another's value (a role's name is its id): they share that token.
SAME_AS = {
    ("aws_iam_role", "name"): "id",
    # A state machine's id is its ARN; a DataZone domain's Cloud Control id is its domain id.
    ("aws_sfn_state_machine", "id"): "arn",
    ("awscc_datazone_domain", "domain_id"): "id",
    # A Lambda version's Cloud Control id is its version ARN.
    ("awscc_lambda_version", "id"): "function_arn",
}


# Attributes the provider builds from the id: they carry the id's token in that shape.
DERIVED = {("aws_api_gateway_rest_api", "execution_arn"): f"arn:aws:execute-api:{REGION}:{ACCOUNT}:{{id}}"}


# ARNs whose consumers split out the resource's name (an execution ARN from a state machine's): built from the
# configured fields when they are known, so the split finds them.
_TASK_DEFINITION = f"arn:aws:ecs:{REGION}:{ACCOUNT}:task-definition/{{family}}:1"
NAMED_ARNS = {
    ("aws_sfn_state_machine", "arn"): f"arn:aws:states:{REGION}:{ACCOUNT}:stateMachine:{{name}}",
    # The CDK's revision-less task definition ARN splits the ARN at ":" and "/".
    ("aws_ecs_task_definition", "arn"): _TASK_DEFINITION,
    ("awscc_ecs_task_definition", "id"): _TASK_DEFINITION,
    ("awscc_ecs_task_definition", "task_definition_arn"): _TASK_DEFINITION,
}


def same_as(resource_type: str, attribute: str) -> str:
    return SAME_AS.get((resource_type, attribute), attribute)


def token(address: str, attribute: str) -> str:
    return "dft" + hashlib.sha1(f"{address}#{attribute}".encode()).hexdigest()[:12]


def token_value(resource_type: str, address: str, attribute: str, configured: dict | None = None) -> str:
    """The value an override gives a computed string attribute: ARN-shaped for ARN attributes."""
    if (resource_type, attribute) in DERIVED:
        return DERIVED[(resource_type, attribute)].format(id=token(address, "id"))
    attribute = same_as(resource_type, attribute)
    if template := NAMED_ARNS.get((resource_type, attribute)):
        fields = {f: (configured or {}).get(f) for f in re.findall(r"\{(\w+)\}", template)}
        if all(isinstance(v, str) and v and "<" not in v for v in fields.values()):
            return template.format(**fields)
    tok = token(address, attribute)
    if attribute == "arn" or attribute.endswith("_arn"):
        service = resource_type.split("_")[1] if "_" in resource_type else "mock"
        if service == "iam" and attribute == "arn":
            # Global, and typed: a role ARN reads arn:aws:iam::ACCOUNT:role/NAME, which consumers check.
            kind = resource_type.split("_iam_", 1)[1].replace("_", "-")
            return f"arn:aws:iam::{ACCOUNT}:{kind}/{tok}"
        return f"arn:aws:{service}:{REGION}:{ACCOUNT}:{tok}"
    return ID_PREFIXES.get((resource_type, attribute), "") + tok
