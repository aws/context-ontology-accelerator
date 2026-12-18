# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Affinity demo: run the four calls and the nine-condition refusal on local RDFLib and assert every answer.

Usage: run_demo.py <prototype src dir>. Expected answers come from EXPECTED.json, which build.py computes in plain
Python from data.json; this script recomputes them from data.json too and checks both agree. Exit 1 on any mismatch.
"""

from __future__ import annotations

import json
import multiprocessing
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, sys.argv[1])
sys.path.insert(1, str(HERE))

import build  # noqa: E402

from coa_metric_graph import measure_runtime  # noqa: E402
from coa_metric_graph.measure_operation import real_measure_operation  # noqa: E402
from coa_metric_graph.runtime import real_query_operation  # noqa: E402

failures: list[str] = []


def check(label: str, observed: object, expected: object) -> None:
    """Record one assertion."""
    ok = observed == expected
    print(f"   {'OK  ' if ok else 'FAIL'} {label}: {json.dumps(observed)[:200]}")
    if not ok:
        failures.append(f"{label}: expected {json.dumps(expected)[:300]}")


def outcome(result: dict) -> dict:
    """A result's outcome as EXPECTED.json writes it."""
    if result["status"] != "ok":
        return {key: result[key] for key in ("status", "stage", "code")}
    if "members" in result:
        return {"status": "ok", "members": [item["value"] for item in result["members"]]}
    return {"status": "ok", **({"groups": result["groups"]} if "groups" in result else {"value": result["value"]})}


def main() -> int:
    """Record one assertion."""
    started = time.monotonic()
    document = json.loads((HERE / "EXPECTED.json").read_text())
    data = json.loads((HERE / "data.json").read_text())
    proto = HERE / "prototype"
    paths = (proto / "segments.yaml", proto / "sources.json", proto / "measures.json")
    calls = multiprocessing.get_context("fork").Value("i", 0)

    def counted(dataset: str, query: str):  # noqa: ANN202
        with calls.get_lock():
            calls.value += 1
        return real_query_operation(dataset, query)

    def counted_measure(dataset: str, query: str):  # noqa: ANN202
        with calls.get_lock():
            calls.value += 1
        return real_measure_operation(dataset, query)

    measure_runtime.real_query_operation = counted  # count answer executions on both paths (refusals must be 0)
    measure_runtime.real_measure_operation = counted_measure
    print(f"== Affinity demo: 40 synthetic housemates, graph {document['graph']}")
    print("   segments: appAffinity, brandAffinity, genreAffinity, networkAffinity (strict >), appAffinityAtLeast (>=)")
    for name, call in document["calls"].items():
        request, expected = call["request"], call["expected"]
        check(f"{name} EXPECTED.json agrees with plain Python over data.json", build.expected(data, request), expected)
        before = calls.value
        result = measure_runtime.execute_measure(*paths, request)
        logic = request.get("segmentLogic", "AND")
        print(f"\n== {name}: {len(request['segments'])} condition(s), {logic}")
        if "query" in result:
            print("   compiled SPARQL:\n" + "\n".join("     " + line for line in str(result["query"]).splitlines()))
        check(f"{name} answer", outcome(result), expected)
        check(f"{name} answer executions", calls.value - before, 1 if expected["status"] == "ok" else 0)
    print(f"\nelapsed {round((time.monotonic() - started) * 1000)} ms")
    if failures:
        print("FAILED:\n  " + "\n  ".join(failures))
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
