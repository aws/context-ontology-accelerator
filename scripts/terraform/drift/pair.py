# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pair generated and hand resources: the reviewed map, then unique natural keys, then content."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from drift.normalize import REF, Resource

NATURAL_KEYS = ("name", "function_name", "bucket", "alarm_name", "role_name")
# Lists whose order is meaning, by attribute or JSON key: CloudFront takes the first ordered_cache_behavior whose
# path matches, Step Functions the first matching Retry or Catch entry, and an ECS command is an argv.
ORDERED = frozenset({"ordered_cache_behavior", "Retry", "Catch", "command"})
_UNPAIRED = re.compile(r"<ref:\?([^#>]+)#([^>]+)>")


class PairingError(ValueError):
    pass


@dataclass
class Pairing:
    pairs: dict[str, str]
    only_generated: list[str]
    only_hand: list[str]
    # The drift-map.json pairs this run applied; a full run reports a pair applied in no case as stale.
    mapped: dict[str, str] = field(default_factory=dict)


def same_resource(gen_type: str, hand_type: str) -> bool:
    """One type, or one AWS resource under the awscc and aws providers (a reviewed cross-provider map pair).

    The two must name one service: awscc_<service>_* against aws_* whose leading words spell it
    (awscc_apigateway_* against aws_api_gateway_*).
    """
    if gen_type == hand_type:
        return True
    by_provider = {t.split("_", 1)[0]: t.split("_")[1:] for t in (gen_type, hand_type)}
    if by_provider.keys() != {"aws", "awscc"}:
        return False
    words = by_provider["aws"]
    service = (by_provider["awscc"] or [""])[0]
    return any("".join(words[:n]) == service for n in range(1, len(words) + 1))


def translate(value: object, pairs: dict[str, str]) -> object:
    if isinstance(value, dict):
        return {k: translate(v, pairs) for k, v in value.items()}
    if isinstance(value, list):
        return [translate(v, pairs) for v in value]
    if isinstance(value, str):

        def _replace_ref(m: re.Match[str]) -> str:
            addr = m.group(1)
            attr = m.group(2)
            if addr in pairs:
                return f"<ref:{pairs[addr]}#{attr}>"
            return f"<ref:?{addr}#{attr}>"

        return REF.sub(_replace_ref, value)
    return value


def canonical(value: object, key: str | None = None) -> object:
    """Dicts by key; a list is a multiset unless its key is in ORDERED. Its elements are canonical either way."""
    if isinstance(value, dict):
        return {k: canonical(v, k) for k, v in sorted(value.items())}
    if isinstance(value, list):
        items = [canonical(v) for v in value]
        return items if key in ORDERED else sorted(items, key=lambda v: json.dumps(v, sort_keys=True))
    return value


def _body(values: dict) -> str:
    return json.dumps(canonical(values), sort_keys=True)


def _natural_key(res: Resource) -> tuple[str, str, str] | None:
    for key in NATURAL_KEYS:
        value = res.values.get(key)
        if isinstance(value, str) and value and "<" not in value:
            return (res.type, key, value)
    return None


def _unique_keys(resources: dict[str, Resource], taken: set[str]) -> dict[tuple[str, str, str], str]:
    keyed = {a: _natural_key(r) for a, r in resources.items() if a not in taken}
    counts = Counter(k for k in keyed.values() if k)
    return {k: a for a, k in keyed.items() if k and counts[k] == 1}


def _content_groups(
    generated: dict[str, Resource], hand: dict[str, Resource], pairs: dict[str, str]
) -> dict[tuple[str, str], tuple[list[str], list[str]]]:
    taken = set(pairs.values())
    groups: dict[tuple[str, str], tuple[list[str], list[str]]] = defaultdict(lambda: ([], []))
    for a, r in generated.items():
        if a not in pairs:
            groups[(r.type, _body(translate(r.values, pairs)))][0].append(a)
    for a, r in hand.items():
        if a not in taken:
            groups[(r.type, _body(r.values))][1].append(a)
    return {k: (sorted(g), sorted(h)) for k, (g, h) in groups.items() if g and h}


def _refs_at(value: object, pattern: re.Pattern[str], path: str = "") -> set[tuple[str, str, str]]:
    """(path, attribute, target) of each reference the pattern matches; list positions are not part of the path."""
    if isinstance(value, dict):
        return {r for k, v in value.items() for r in _refs_at(v, pattern, f"{path}.{k}")}
    if isinstance(value, list):
        return {r for v in value for r in _refs_at(v, pattern, path)}
    if isinstance(value, str):
        return {(path, attr, addr) for addr, attr in pattern.findall(value)}
    return set()


def _mutually_unique(candidates: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The candidate pairs where each side is the other's only candidate."""
    seen: dict[str, set[str]] = defaultdict(set)
    seen_hand: dict[str, set[str]] = defaultdict(set)
    for g, h in candidates:
        seen[g].add(h)
        seen_hand[h].add(g)
    return sorted((g, h) for g, hs in seen.items() if len(hs) == 1 for h in hs if seen_hand[h] == {g})


def _by_reference(generated: dict[str, Resource], hand: dict[str, Resource], pairs: dict[str, str]) -> list[tuple]:
    """Unpaired resources that a pair references at the same path and attribute, one on each side.

    A candidate stands only when no other unique evidence points either side of it at another resource; a
    path that names several unpaired resources is no evidence either way.
    """
    taken = set(pairs.values())
    candidates: list[tuple[str, str]] = []
    for g, h in pairs.items():
        if g not in generated or h not in hand:
            continue
        g_refs = _refs_at(translate(generated[g].values, pairs), _UNPAIRED)
        h_refs = {r for r in _refs_at(hand[h].values, REF) if r[2] not in taken and r[2] in hand}
        for path, attr in {(p, a) for p, a, _ in g_refs} & {(p, a) for p, a, _ in h_refs}:
            gs = {t for p, a, t in g_refs if (p, a) == (path, attr) and t in generated and t not in pairs}
            hs = {t for p, a, t in h_refs if (p, a) == (path, attr)}
            if len(gs) == 1 and len(hs) == 1:
                (gt,), (ht,) = gs, hs
                if generated[gt].type == hand[ht].type:
                    candidates.append((gt, ht))
    return _mutually_unique(candidates)


def _by_parent(generated: dict[str, Resource], hand: dict[str, Resource], pairs: dict[str, str]) -> list[tuple]:
    """Unpaired resources of one type that reference one paired resource at the same path and attribute.

    A candidate stands only when it is the only such resource on each side and no other parent points
    either side of it elsewhere.
    """
    taken = set(pairs.values())
    groups: dict[tuple, tuple[set[str], set[str]]] = defaultdict(lambda: (set(), set()))
    for a, r in generated.items():
        if a not in pairs:
            for path, attr, target in _refs_at(translate(r.values, pairs), REF):
                if target in taken:
                    groups[(r.type, path, attr, target)][0].add(a)
    for a, r in hand.items():
        if a not in taken:
            for path, attr, target in _refs_at(r.values, REF):
                if target in taken:
                    groups[(r.type, path, attr, target)][1].add(a)
    return _mutually_unique([(next(iter(gs)), next(iter(hs))) for gs, hs in groups.values() if len(gs) == len(hs) == 1])


def pair(generated: dict[str, Resource], hand: dict[str, Resource], mapping: dict[str, str]) -> Pairing:
    # A pair with neither side present is one a flag case switches off; one side missing is still an error.
    mapping = {g: h for g, h in mapping.items() if g in generated or h in hand}
    problems = [
        f"address does not exist: {g} -> {h}" for g, h in mapping.items() if g not in generated or h not in hand
    ]
    problems += [
        f"type mismatch: {g} ({generated[g].type}) -> {h} ({hand[h].type})"
        for g, h in mapping.items()
        if g in generated and h in hand and not same_resource(generated[g].type, hand[h].type)
    ]
    hand_sources: dict[str, list[str]] = defaultdict(list)
    for g, h in mapping.items():
        hand_sources[h].append(g)
    problems += [f"same hand target: {g} -> {h}" for h, gens in hand_sources.items() if len(gens) > 1 for g in gens]
    if problems:
        raise PairingError("invalid drift-map.json entries: " + ", ".join(sorted(problems)))

    pairs = dict(mapping)

    gen_keys = _unique_keys(generated, set(pairs))
    hand_keys = _unique_keys(hand, set(pairs.values()))
    for key, g in gen_keys.items():
        if key in hand_keys:
            pairs[g] = hand_keys[key]

    # Each round takes the first rule that pairs anything, and its pairs feed the next round's translation:
    # 1. unique bodies;
    # 2. a resource both sides of one pair reference at the same path and attribute (a function's role);
    # 3. the sole resource of its type that references a paired one there (a bucket's policy);
    # 4. identical bodies in address order, as a last resort.
    while True:
        groups = _content_groups(generated, hand, pairs)
        unique = [(g[0], h[0]) for g, h in groups.values() if len(g) == 1 and len(h) == 1]
        found = unique or _by_reference(generated, hand, pairs) or _by_parent(generated, hand, pairs)
        found = found or [gh for g, h in groups.values() for gh in zip(g, h, strict=False)]
        if not found:
            break
        pairs.update(found)

    taken = set(pairs.values())
    return Pairing(
        pairs=pairs,
        only_generated=sorted(a for a in generated if a not in pairs),
        only_hand=sorted(a for a in hand if a not in taken),
        mapped=mapping,
    )
