# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Compare paired resources attribute by attribute; report what has no partner."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from drift.normalize import REF, REF_ADDRESS, Resource, resolve_configured
from drift.pair import Pairing, canonical, translate


@dataclass(frozen=True)
class Difference:
    kind: str
    generated: str | None
    hand: str | None
    attribute: str | None = None
    generated_value: object = None
    hand_value: object = None


def compare(generated: dict[str, Resource], hand: dict[str, Resource], pairing: Pairing) -> list[Difference]:
    diffs = [Difference("only-generated", g, None) for g in pairing.only_generated]
    diffs += [Difference("only-hand", None, h) for h in pairing.only_hand]
    # For each cross-provider pair's hand address, the type a reference to it names, per side.
    cross_gen = {h: generated[g].type for g, h in pairing.pairs.items() if generated[g].type != hand[h].type}
    cross_hand = {h: hand[h].type for h in cross_gen}
    for g, h in sorted(pairing.pairs.items()):
        gt, ht = generated[g].type, hand[h].type
        if gt != ht and not (gt in CROSS_ATTRIBUTES and ht in CROSS_ATTRIBUTES):
            # A cross-provider pair with no rename table: only the pairing itself is reported.
            diffs.append(Difference("type", g, h, "type", gt, ht))
            continue
        # Translated into hand addresses, a reference to a hand name reads as the name, as on the hand side.
        gv = translate(generated[g].values, pairing.pairs)
        gv = canonical(_cross_arns(_identity(resolve_configured(_function_name(gv, hand), hand), hand), cross_gen))
        hv = canonical(
            _cross_arns(_identity(resolve_configured(_function_name(hand[h].values, hand), hand), hand), cross_hand)
        )
        if gt != ht:
            gv, hv = _renamed(gv, gt), _renamed(hv, ht)
        for attr in sorted(set(gv) | set(hv)):
            if gv.get(attr) != hv.get(attr):
                diffs += [
                    Difference("attribute", g, h, p, a, b) for p, a, b in _leaves(gv.get(attr), hv.get(attr), attr)
                ]
    return _drop_moved_statements(diffs, generated, hand, pairing.pairs)


# Cross-provider pairs compared through a shared name per attribute: each type's own attribute -> that name.
CROSS_ATTRIBUTES = {
    "awscc_wafv2_web_acl_association": {"resource_arn": "resource_arn", "web_acl_arn": "web_acl_arn"},
    "aws_wafv2_web_acl_association": {"resource_arn": "resource_arn", "web_acl_arn": "web_acl_arn"},
    "awscc_apigateway_base_path_mapping": {
        "domain_name": "domain_name",
        "rest_api_id": "rest_api_id",
        "stage": "stage",
        "base_path": "base_path",
    },
    "aws_api_gateway_base_path_mapping": {
        "domain_name": "domain_name",
        "api_id": "rest_api_id",
        "stage_name": "stage",
        "base_path": "base_path",
    },
}


# Identity attributes a service takes interchangeably, per type: a whole reference to any of them reads as the
# first one's configured value. ECS takes a cluster's name or its ARN (aws_ecs_cluster's id) wherever it names one.
IDENTITY_ATTRIBUTES = {"aws_ecs_cluster": ("name", "arn", "id")}


def _identity(value: object, hand: dict[str, Resource]) -> object:
    """A whole reference to an identity attribute (IDENTITY_ATTRIBUTES) as the resource's configured value."""
    if isinstance(value, dict):
        return {k: _identity(v, hand) for k, v in value.items()}
    if isinstance(value, list):
        return [_identity(v, hand) for v in value]
    m = REF.fullmatch(value) if isinstance(value, str) else None
    target = hand.get(m.group(1)) if m else None
    attrs = IDENTITY_ATTRIBUTES.get(target.type, ()) if target else ()
    configured = target.values.get(attrs[0]) if m and m.group(2) in attrs else None
    return configured if isinstance(configured, str) and "<" not in configured else value


def _renamed(values: dict, rtype: str) -> dict:
    """Listed attributes under their shared names; any other set attribute keeps its own name, so a side setting
    one the table does not list is a difference rather than dropped."""
    names = CROSS_ATTRIBUTES[rtype]
    return {names.get(own, own): v for own, v in values.items() if v is not None}


def _policy_role(address: str, hand: dict[str, Resource]) -> str | None:
    """The role a policy belongs to: an inline policy's role, or the one role a managed policy is attached to when
    nothing else (a group, a user, a permissions boundary) uses it."""
    res = hand[address]
    if res.type == "aws_iam_role_policy":
        role = str(res.values.get("role"))
        m = re.fullmatch(rf"<ref:({REF_ADDRESS})#id>", role)
        names = [a for a, r in hand.items() if r.type == "aws_iam_role" and r.values.get("name") == role]
        return m.group(1) if m else (names[0] if len(names) == 1 else None)
    if res.type == "aws_iam_policy":
        ref = f"<ref:{address}#arn>"
        users = [a for a, r in hand.items() if a != address and ref in json.dumps(r.values)]
        role = hand[users[0]] if len(users) == 1 else None
        only_attached = (
            role is not None
            and role.type == "aws_iam_role"
            and ref in (role.values.get("managed_policy_arns") or [])
            and ref not in json.dumps(role.values.get("permissions_boundary"))
        )
        return users[0] if only_attached else None
    return None


def _drop_moved_statements(
    diffs: list[Difference], generated: dict[str, Resource], hand: dict[str, Resource], pairs: dict[str, str]
) -> list[Difference]:
    """Statements that only moved between the policies of one role (the CDK's default/overflow split can move a
    statement between synths) are no difference; any statement the role gained or lost still is. Both sides'
    policies must belong to one role each, and those roles must be paired."""
    groups: dict[str, list[Difference]] = {}
    for d in diffs:
        lists = isinstance(d.generated_value, list) and isinstance(d.hand_value, list)
        if d.kind != "attribute" or d.attribute != "policy.Statement" or not lists:
            continue
        role = _policy_role(d.hand, hand)
        if not role:
            continue
        gen_role = _policy_role(d.generated, generated)
        if gen_role and pairs.get(gen_role) == role:
            groups.setdefault(role, []).append(d)
    # A managed policy only one side has (the CDK's overflow policy, kept inline by a hand root) joins its role's
    # group with its statements, when the role's managed_policy_arns differ by that policy alone; a balanced group
    # then drops the policy and that difference too.
    along: dict[int, list[Difference]] = {}
    for d in diffs:
        if d.kind not in ("only-generated", "only-hand"):
            continue
        gen_side = d.kind == "only-generated"
        side, address = (generated, d.generated) if gen_side else (hand, d.hand)
        if side[address].type != "aws_iam_policy":
            continue
        own_role = _policy_role(address, side)
        gen_role = own_role if gen_side else next((g for g, h in pairs.items() if h == own_role), None)
        role = pairs.get(own_role) if gen_side else own_role
        if not (role and gen_role):
            continue
        statements = (side[address].values.get("policy") or {}).get("Statement")
        ref = re.compile(rf"<ref:\??{re.escape(address)}#arn>")
        arns = [
            a
            for a in diffs
            if a.kind == "attribute"
            and a.attribute == "managed_policy_arns"
            and (a.generated, a.hand) == (gen_role, role)
        ]
        if not (isinstance(statements, list) and len(arns) == 1):
            continue
        # The side with the policy lists only its ARN; the other side lists nothing the first lacks.
        extra, missing = (
            (arns[0].generated_value, arns[0].hand_value) if gen_side else (arns[0].hand_value, arns[0].generated_value)
        )
        if missing != [] or not (isinstance(extra, list) and len(extra) == 1 and ref.fullmatch(str(extra[0]))):
            continue
        values = canonical(translate(statements, pairs) if gen_side else statements)
        stand_in = Difference(
            "attribute", gen_role, role, "policy.Statement", *((values, []) if gen_side else ([], values))
        )
        groups.setdefault(role, []).append(stand_in)
        along[id(stand_in)] = [d, arns[0]]

    def counted(items: list) -> list[str]:
        return sorted(json.dumps(v, sort_keys=True) for v in items)

    moved = {
        id(x)
        for group in groups.values()
        if len(group) > 1
        and counted([v for d in group for v in d.generated_value]) == counted([v for d in group for v in d.hand_value])
        for d in group
        for x in (d, *along.get(id(d), []))
    }
    return [d for d in diffs if id(d) not in moved]


def _leaves(gv: object, hv: object, path: str) -> list[tuple[str, object, object]]:
    """Where two unequal values differ: into maps, and into lists only when each holds one map (a block).

    A longer list is a multiset, with no position to name: it is reported at its own path, with only the
    elements each side lacks.
    """
    if isinstance(gv, dict) and isinstance(hv, dict):
        return [
            d
            for k in sorted(set(gv) | set(hv))
            if gv.get(k) != hv.get(k)
            for d in _leaves(gv.get(k), hv.get(k), f"{path}.{k}")
        ]
    if isinstance(gv, list) and isinstance(hv, list):
        if len(gv) == len(hv) == 1 and isinstance(gv[0], dict):
            return _leaves(gv[0], hv[0], f"{path}[0]")
        only_g, only_h = [], list(hv)
        for v in gv:
            if v in only_h:
                only_h.remove(v)
            else:
                only_g.append(v)
        # Unequal with nothing lacking is an ORDERED list that differs only in order: report both whole lists.
        return [(path, only_g, only_h) if only_g or only_h else (path, gv, hv)]
    return [(path, gv, hv)]


_FUNCTION_ARN = re.compile(rf"<ref:({REF_ADDRESS})#arn>")


def _function_name(values: dict, resources: dict[str, Resource]) -> dict:
    """A function_name holding a Lambda function's ARN names the function, as its name does."""
    m = _FUNCTION_ARN.fullmatch(str(values.get("function_name")))
    target = resources.get(m.group(1)) if m else None
    name = target.values.get("function_name") if target is not None and target.type == "aws_lambda_function" else None
    return {**values, "function_name": name} if isinstance(name, str) and "<" not in name else values


# Each type's own ARN attribute, where the awscc and aws schemas of one resource name it differently.
IDENTITY_ARN = {
    "awscc_bedrockagentcore_memory": "memory_arn",
    "aws_bedrockagentcore_memory": "arn",
    "awscc_bedrockagentcore_runtime": "agent_runtime_arn",
    "aws_bedrockagentcore_agent_runtime": "agent_runtime_arn",
}


def _cross_arns(value: object, cross: dict[str, str]) -> object:
    """A reference to a cross-provider pair's own ARN, under the side's type's name for it (cross maps each
    paired hand address to that side's type), reads as #identity_arn; any other attribute stays."""
    if isinstance(value, dict):
        return {k: _cross_arns(v, cross) for k, v in value.items()}
    if isinstance(value, list):
        return [_cross_arns(v, cross) for v in value]
    if isinstance(value, str) and cross:

        def sub(m: re.Match[str]) -> str:
            own = IDENTITY_ARN.get(cross.get(m.group(1), ""))
            return f"<ref:{m.group(1)}#identity_arn>" if own and m.group(2) == own else m.group(0)

        return REF.sub(sub, value)
    return value
