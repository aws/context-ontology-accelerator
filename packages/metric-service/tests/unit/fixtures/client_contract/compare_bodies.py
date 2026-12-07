# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Compare the frozen client bodies with freshly captured ones.

Usage: compare_bodies.py <fixtures dir> <captured dir>
"""

import json
import sys
from typing import Any

CLIENTS = ("demo_ui.json", "nl_frontend.json")


def _whole(bodies: dict[str, Any]) -> bool:
    return bool(bodies) and all(bodies.values())


def main() -> int:
    fx, new = sys.argv[1:3]
    drift = []
    for name in CLIENTS:
        with open(f"{fx}/{name}") as frozen, open(f"{new}/{name}") as captured:
            old, cur = json.load(frozen), json.load(captured)
        hollow = [side for side, doc in (("fixture", old), ("capture", cur)) if not _whole(doc["bodies"])]
        if hollow:
            drift.append(f"{cur['client']}: the {' and '.join(hollow)} holds no body or an empty one")
            continue
        if old["bodies"] != cur["bodies"]:
            keys = set(old["bodies"]) | set(cur["bodies"])
            changed = sorted(k for k in keys if old["bodies"].get(k) != cur["bodies"].get(k))
            drift.append(f"{cur['client']} {old['head']} -> {cur['head']}: {changed}")
        else:
            same = f"builds the same {len(cur['bodies'])} bodies as head {cur['head']}"
            print(f"ok {cur['client']}: fixture {old['head']} {same}")
    if drift:
        print("client bodies drifted from the fixtures; recapture with capture.sh (beside them):", *drift, sep="\n  ")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
