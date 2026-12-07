# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Mock state to comparable values: tokens become references, mock randomness is masked."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Literal

from drift.tokens import ACCOUNT, ID_PREFIXES, MINTED_ARN, REGION, TOKEN

EXTERNAL = "<external>"
# An attribute the provider builds from configured ones (a bucket's id is its name): a reference to it reads as
# that value when they are known, so a side writing the value and a side writing the reference compare.
CONFIGURED_AS = {
    ("aws_s3_bucket", "id"): "{bucket}",
    ("aws_iam_role", "id"): "{name}",
    ("aws_ssm_parameter", "id"): "{name}",
    # Holds for a public domain; a private domain's id is domain_name + domain_name_id.
    ("aws_api_gateway_domain_name", "id"): "{domain_name}",
    ("aws_cloudwatch_log_group", "arn"): f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{{name}}",
}
# The same, where a field may itself be a whole reference (a stage's API): the ARN keeps it, as a side that
# builds the ARN with a join does.
CONFIGURED_FROM_REFS = {
    ("aws_api_gateway_stage", "arn"): f"arn:aws:apigateway:{REGION}::/restapis/{{rest_api_id}}/stages/{{stage_name}}",
}
# What an unset nested attribute deploys, per side: on the generated side the template leaves it to the service, on
# the hand side the aws provider sends its own value. A mocked provider leaves both null. CloudFront caches an error
# response 10 seconds where the provider sends 0; CloudFrontDefaultCertificate is false either way.
SERVICE_DEFAULTS = {
    ("aws_cloudfront_distribution", "custom_error_response", "error_caching_min_ttl"): {"generated": 10, "hand": 0},
    ("aws_cloudfront_distribution", "viewer_certificate", "cloudfront_default_certificate"): {
        "generated": False,
        "hand": False,
    },
}
# A reference `<ref:ADDRESS#ATTRIBUTE>`; an unpaired one (`<ref:?ADDRESS#...>`) does not match.
REF_ADDRESS = r"[^#>?][^#>]*"
REF = re.compile(rf"<ref:({REF_ADDRESS})#([^>]+)>")
COMPUTED = "<computed>"
IAM_LISTS = frozenset({"Action", "NotAction", "Resource", "NotResource"})
_MISSING = object()


@dataclass(frozen=True)
class TokenRef:
    mode: str
    address: str
    attribute: str


@dataclass
class Resource:
    address: str
    type: str
    values: dict


def _document(text: str) -> dict | list | None:
    if not text.lstrip().startswith(("{", "[")):
        return None
    try:
        doc = json.loads(text)
    except ValueError:
        return None
    return doc if isinstance(doc, (dict, list)) else None


def _tokens_to_refs(text: str, owner: str, refs: dict[str, TokenRef]) -> str:
    def sub(tok: str) -> str:
        ref = refs.get(tok)
        if ref is None:
            return tok
        if ref.mode == "data":
            return EXTERNAL
        if ref.address == owner:
            return f"<self#{ref.attribute}>"
        return f"<ref:{ref.address}#{ref.attribute}>"

    def arn(m: re.Match[str]) -> str:
        # The whole ARN stands for a minted ARN token; around another token (an execution ARN built from an
        # API id) the prefix is part of the value.
        ref = refs.get(m.group(1))
        whole = ref is not None and (ref.attribute == "arn" or ref.attribute.endswith("_arn"))
        return sub(m.group(1)) if whole else m.group(0)

    text = MINTED_ARN.sub(arn, text)
    return TOKEN.sub(lambda m: sub(m.group(0)), text)


def _pair(value: list, repeat: list) -> list:
    """Each element's counterpart in the repeat run: an equal unused element first, then the most alike leftover."""
    pool = list(repeat)
    pairs: list = []
    for v in value:
        pairs.append(pool.pop(pool.index(v)) if v in pool else _MISSING)
    out = []
    for v, p in zip(value, pairs, strict=True):
        if p is _MISSING:
            p = pool.pop(max(range(len(pool)), key=lambda j: _alike(v, pool[j])))
        out.append(p)
    return out


def _alike(a: object, b: object) -> int:
    """Number of equal leaves; nested lists compare by position, enough to rank candidates."""
    if isinstance(a, dict) and isinstance(b, dict):
        return sum(_alike(a[k], b[k]) for k in a.keys() & b.keys())
    if isinstance(a, list) and isinstance(b, list):
        return sum(_alike(x, y) for x, y in zip(a, b, strict=False))
    return int(a == b)


def _norm(value: object, repeat: object, owner: str, refs: dict[str, TokenRef], path: str) -> object:
    if isinstance(value, dict):
        out = {}
        for key in sorted(value):
            again = repeat.get(key, _MISSING) if isinstance(repeat, dict) else _MISSING
            item = _norm(value[key], again, owner, refs, f"{path}.{key}" if path else key)
            if key in IAM_LISTS and isinstance(item, str):
                item = [item]
            if key == "Statement" and isinstance(item, dict):
                item = [item]
            if key == "Principal" and isinstance(item, dict):
                item = {k: [v] if isinstance(v, str) else v for k, v in item.items()}
            out[key] = item
        return out
    if isinstance(value, list):
        # A length mismatch between runs raises. A list against a non-list is left unmasked: both runs
        # share one config, so that shape difference is not mock randomness.
        if not isinstance(repeat, list):
            repeat = [_MISSING] * len(value)
        elif len(repeat) != len(value):
            raise ValueError(f"{owner} {path}: list length differs between runs ({len(value)} vs {len(repeat)})")
        else:
            repeat = _pair(value, repeat)
        return [_norm(v, r, owner, refs, f"{path}[{i}]") for i, (v, r) in enumerate(zip(value, repeat, strict=True))]
    doc = _document(value) if isinstance(value, str) else None
    if doc is not None:
        if repeat is not _MISSING:
            repeat = _document(repeat) if isinstance(repeat, str) else None
        if repeat is None:
            return COMPUTED
        return _norm(doc, repeat, owner, refs, path)
    if repeat is not _MISSING and repeat != value:
        return COMPUTED
    return _tokens_to_refs(value, owner, refs) if isinstance(value, str) else value


def normalize(
    resources: list[dict], repeat: list[dict], token_refs: dict[str, TokenRef], side: Literal["generated", "hand"]
) -> dict[str, Resource]:
    again = {r["address"]: r.get("values") or {} for r in repeat}
    out: dict[str, Resource] = {}
    for r in resources:
        if r["mode"] != "managed":
            continue
        if r["address"] not in again:
            raise ValueError(f"{r['address']}: managed resource missing from the repeat run")
        values = _norm(r.get("values") or {}, again[r["address"]], r["address"], token_refs, "")
        # Null, empty, or only its own token (computed and unset, with any id prefix): none says what a side
        # configured.
        unset = {f"{p}<self#{k}>" for k in values for p in ("", *ID_PREFIXES.values())}
        values = {
            k: v for k, v in values.items() if v not in (None, [], {}) and not (isinstance(v, str) and v in unset)
        }
        if isinstance(values.get("tags"), dict):
            # aws-cdk:* tags mark resources for the CDK's own custom-resource frameworks (auto-delete-objects).
            values["tags"] = {k: v for k, v in values["tags"].items() if not k.startswith("aws-cdk:")}
        out[r["address"]] = Resource(r["address"], r["type"], values)
    _resolve_configured(out)
    for res in out.values():
        if res.type == "aws_dynamodb_table" and isinstance(res.values.get("global_secondary_index"), list):
            res.values["global_secondary_index"] = [_index_keys(i) for i in res.values["global_secondary_index"]]
        if res.type == "aws_wafv2_web_acl":
            _waf_rules(res.values)
        for (rtype, block, attr), defaults in SERVICE_DEFAULTS.items():
            default = defaults[side]
            if res.type == rtype and isinstance(res.values.get(block), list):
                res.values[block] = [{**b, attr: default} if b.get(attr) is None else b for b in res.values[block]]
    return _canonical_sg(_canonical_iam(out))


# Inline rule peer fields as the awscc rule resources name them, by direction.
_SG_PEERS = {
    "egress": {"security_groups": "destination_security_group_id", "prefix_list_ids": "destination_prefix_list_id"},
    "ingress": {"security_groups": "source_security_group_id", "prefix_list_ids": "source_prefix_list_id"},
}


def _canonical_sg(resources: dict[str, Resource]) -> dict[str, Resource]:
    """A security group's inline egress/ingress blocks as awscc rule resources, one per peer.

    A side that writes rules inline and a side that writes each as awscc_ec2_security_group_egress or
    _ingress (so other roots can add rules to the group) then pair rule by rule.
    """
    out = dict(resources)
    for address, res in resources.items():
        if res.type != "aws_security_group":
            continue
        group = f"{ID_PREFIXES[('aws_security_group', 'id')]}<ref:{address}#id>"
        for direction, peers in _SG_PEERS.items():
            rules = res.values.get(direction)
            if not isinstance(rules, list) or not all(isinstance(r, dict) and "protocol" in r for r in rules):
                continue
            for rule in res.values.pop(direction):
                base = {"group_id": group, "ip_protocol": rule.get("protocol")}
                base |= {k: rule.get(k) for k in ("description", "from_port", "to_port")}
                targets = [("cidr_ip", c) for c in rule.get("cidr_blocks") or []]
                targets += [("cidr_ipv_6", c) for c in rule.get("ipv6_cidr_blocks") or []]
                targets += [(field, p) for key, field in peers.items() for p in rule.get(key) or []]
                if rule.get("self"):
                    targets.append((peers["security_groups"], group))
                for field, peer in targets:
                    values = {k: v for k, v in {**base, field: peer}.items() if v not in (None, "")}
                    ports = f"{base['from_port']}-{base['to_port']}"
                    label = f"{base['ip_protocol']} {ports} {field}={peer} {base['description']}"
                    split = f"{address}.{direction}[{json.dumps(label)}]"
                    out[split] = Resource(split, f"awscc_ec2_security_group_{direction}", values)
    return out


def _waf_rules(values: dict) -> None:
    """A WebACL's rules in one shape under rule_json, whether a side writes rule blocks or rule_json.

    Both spell the WAF API's structure: keys compare without case, underscores or a plural s (excluded_rule
    against ExcludedRules), a one-block list reads as its block, and an absent block (null, []) is dropped.
    """
    rules = values.pop("rule", None)
    if rules is not None and values.get("rule_json") is not None:
        raise ValueError("aws_wafv2_web_acl sets both rule blocks and rule_json")
    if rules is None:
        rules = values.get("rule_json")
    if isinstance(rules, list):
        values["rule_json"] = _waf_shape(rules)


def _waf_key(key: str) -> str:
    key = key.replace("_", "").lower()
    return key[:-1] if key.endswith("s") else key


def _waf_shape(value: object) -> object:
    if isinstance(value, dict):
        out: dict = {}
        for k, v in value.items():
            if v is None or v == []:
                continue
            if _waf_key(k) in out:
                raise ValueError(f"WAF keys fold together: {k} ({sorted(value)})")
            out[_waf_key(k)] = _waf_shape(v)
        if "excludedrule" in out:
            # ExcludedRules is the older spelling of RuleActionOverrides with ActionToUse Count.
            def listed(v: object) -> list:
                return v if isinstance(v, list) else [v]

            counted = [{"actiontouse": {"count": {}}, "name": e.get("name")} for e in listed(out.pop("excludedrule"))]
            overrides = [*listed(out.pop("ruleactionoverride", [])), *counted]
            out["ruleactionoverride"] = overrides[0] if len(overrides) == 1 else overrides
        return out
    if isinstance(value, list):
        if len(value) == 1 and isinstance(value[0], dict):
            return _waf_shape(value[0])
        return [_waf_shape(v) for v in value]
    return value


def _index_keys(index: dict) -> dict:
    """A secondary index's keys as key_schema, whether a side writes hash_key/range_key or key_schema."""
    out = {k: v for k, v in index.items() if k not in ("hash_key", "range_key", "key_schema")}
    keys = index.get("key_schema") or [
        {"attribute_name": index[k], "key_type": t}
        for k, t in (("hash_key", "HASH"), ("range_key", "RANGE"))
        if index.get(k)
    ]
    return {**out, "key_schema": keys}


def resolve_configured(value: object, resources: dict[str, Resource]) -> object:
    """Each reference to an attribute the provider builds from configured fields (CONFIGURED_AS, or
    CONFIGURED_FROM_REFS where a field may be a whole reference), as that value when every field is known."""

    def known(m: re.Match[str]) -> str:
        target = resources.get(m.group(1))
        if target is None:
            return m.group(0)
        key = (target.type, m.group(2))
        refs_allowed = key in CONFIGURED_FROM_REFS
        template = CONFIGURED_FROM_REFS.get(key) or CONFIGURED_AS.get(key)
        if template is None:
            return m.group(0)
        fields = re.findall(r"\{(\w+)\}", template)
        found = [target.values.get(f) for f in fields]

        def usable(v: object) -> bool:
            return isinstance(v, str) and ("<" not in v or (refs_allowed and REF.fullmatch(v) is not None))

        if not found or not all(usable(v) for v in found):
            return m.group(0)
        return template.format(**dict(zip(fields, found, strict=True)))

    if isinstance(value, dict):
        return {k: resolve_configured(v, resources) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_configured(v, resources) for v in value]
    return REF.sub(known, value) if isinstance(value, str) else value


def _resolve_configured(resources: dict[str, Resource]) -> None:
    for res in resources.values():
        res.values = resolve_configured(res.values, resources)


def _canonical_iam(resources: dict[str, Resource]) -> dict[str, Resource]:
    """One form for a role's policies, whichever way a side writes them.

    A role's inline_policy entries become aws_iam_role_policy resources, so each policy pairs and reports on
    its own; aws_iam_role_policy_attachment resources fold into their role's managed_policy_arns.
    """
    out = dict(resources)
    # An attachment names its role by reference, or by the configured name a reference resolved to.
    by_name = {r.values["name"]: a for a, r in resources.items() if r.type == "aws_iam_role" and "name" in r.values}
    for address, res in resources.items():
        if res.type == "aws_iam_role_policy_attachment":
            role = re.fullmatch(r"<ref:([^#>]+)#id>", str(res.values.get("role")))
            target = out.get(role.group(1) if role else by_name.get(res.values.get("role"), ""))
            if target is not None and target.type == "aws_iam_role":
                target.values["managed_policy_arns"] = [
                    *(target.values.get("managed_policy_arns") or []),
                    res.values.get("policy_arn"),
                ]
                del out[address]
        if res.type == "aws_iam_role" and res.values.get("inline_policy"):
            for entry in res.values["inline_policy"]:
                name = entry.get("name")
                values = {"name": name, "role": f"<ref:{address}#id>", "policy": entry.get("policy")}
                split = f"{address}.inline_policy[{json.dumps(name)}]"
                out[split] = Resource(split, "aws_iam_role_policy", values)
            del res.values["inline_policy"]
    return out
