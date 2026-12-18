# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Expected answers for the deployed console's 8-step affinity flow (step 4).

Computed from the synthetic data.json alone: scores compare strictly as decimals, a housemate is counted once, and
nothing from the prototype is imported (standard library only), so the engine under test cannot shape its own
expectations. Step 8 (the compiled SPARQL the app shows) is a property of every answered step, not a value.

Usage: python3 -I deployed_flow_expected.py <data.json> <out.json>
"""

import json
import sys
from decimal import Decimal
from typing import Any

Data = dict[str, Any]
Answer = dict[str, Any]

ID = "https://example.test/affinity/id"
MAX_SEGMENTS = 8


def selected(data: Data, kind: str, target: str, min_score: str) -> set[str]:
    """Housemates whose score for the target is strictly above min_score (decimals)."""
    return {h for h, d in data.items() if Decimal(d["scores"].get(kind, {}).get(target, "-1")) > Decimal(min_score)}


def segment(kind: str, target: str, min_score: str, exclude: bool = False) -> Answer:
    """One segment entry of the request, excluded when asked."""
    entry = {"segment": f"{kind}Affinity", "params": {kind: f"{ID}/{kind}/{target}", "minScore": float(min_score)}}
    return {**entry, "polarity": "exclude"} if exclude else entry


def members(housemates: set[str]) -> Answer:
    """The members answer: housemate IRIs, sorted."""
    return {"status": "ok", "members": sorted(f"{ID}/hh/{h}" for h in housemates)}


def by_dma(data: Data, housemates: set[str]) -> Answer:
    """The grouped count answer: housemates per DMA, sorted by DMA."""
    counts: dict[str, int] = {}
    for h in housemates:
        counts[data[h]["dma"]] = counts.get(data[h]["dma"], 0) + 1
    return {"status": "ok", "groups": [{"key": key, "value": counts[key]} for key in sorted(counts)]}


def calls(data: Data) -> dict[str, Answer]:
    """The seven answered or refused steps, each with its request and expected answer."""
    youstream_08 = selected(data, "app", "youstream", "0.8")
    youstream_05 = selected(data, "app", "youstream", "0.5")
    chatgpt = selected(data, "brand", "chatgpt_ad", "0.0")
    yttv_08 = selected(data, "app", "youstream_tv", "0.8")
    yttv_05 = selected(data, "app", "youstream_tv", "0.5")
    sportsnet = selected(data, "network", "sportsnet", "0.7")
    sports_09 = selected(data, "genre", "sports", "0.9")
    sports_05 = selected(data, "genre", "sports", "0.5")
    three = [segment("app", "youstream", "0.8"), segment("brand", "chatgpt_ad", "0.0")]
    nine = [segment("app", "youstream", "0.1")] * (MAX_SEGMENTS + 1)
    return {
        "1_single": {
            "request": {"segments": [segment("app", "youstream", "0.8")], "read": "members", "maxMembers": 40},
            "expected": members(youstream_08),
        },
        "2_and": {
            "request": {
                "segments": [*three, segment("app", "youstream_tv", "0.8")],
                "segmentLogic": "AND",
                "read": "members",
                "maxMembers": 40,
            },
            "expected": members(youstream_08 & chatgpt & yttv_08),
        },
        "3_or": {
            "request": {
                "segments": [segment("network", "sportsnet", "0.7"), segment("genre", "sports", "0.9")],
                "segmentLogic": "OR",
                "metrics": ["member_count"],
            },
            "expected": {"status": "ok", "value": len(sportsnet | sports_09)},
        },
        "4_not": {
            "request": {
                "segments": [segment("app", "youstream", "0.8"), segment("app", "youstream_tv", "0.5", True)],
                "segmentLogic": "AND",
                "metrics": ["member_count"],
            },
            "expected": {"status": "ok", "value": len(youstream_08 - yttv_05)},
        },
        "5_threshold": {
            "request": {
                "segments": [*three, segment("app", "youstream_tv", "0.5")],
                "segmentLogic": "AND",
                "read": "members",
                "maxMembers": 40,
            },
            "expected": members(youstream_08 & chatgpt & yttv_05),
        },
        "6_by_dma": {
            "request": {
                "segments": [segment("app", "youstream", "0.5"), segment("genre", "sports", "0.5")],
                "segmentLogic": "AND",
                "metrics": ["member_count"],
                "groupBy": [{"field": "housemates.dma"}],
            },
            "expected": by_dma(data, youstream_05 & sports_05),
        },
        "7_refusal": {
            "request": {"segments": nine, "segmentLogic": "AND", "metrics": ["member_count"]},
            "expected": {"status": "refused", "stage": "request_shape", "code": "unsupported_composition"},
        },
    }


def main() -> None:
    """Write the expected answers for data.json."""
    data_path, out_path = sys.argv[1:3]
    with open(data_path) as handle:
        data = json.load(handle)
    document = {
        "graph": "https://example.test/affinity/graph",
        "calls": calls(data),
        "8_compiled_sparql": "every answered step returns the compiled SPARQL it executed, byte-identical to the "
        "query text the executor sent; a refused step executes nothing",
    }
    with open(out_path, "w") as handle:
        handle.write(json.dumps(document, indent=1) + "\n")


if __name__ == "__main__":
    main()
