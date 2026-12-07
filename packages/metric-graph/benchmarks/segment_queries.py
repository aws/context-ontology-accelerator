# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Compare fixed-base and current compiled SPARQL on a local synthetic store."""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import cast

import pyoxigraph
import structlog
from households import Inputs, cases, write_inputs
from pydantic import BaseModel, Field

from coa_metric_graph import measure_compiler, measure_runtime

LOG = structlog.get_logger()


class Timing(BaseModel):
    """One compiled query's fully consumed, warm wall-clock samples."""

    label: str
    shape: str
    query_sha256: str
    seconds: list[float]
    median_seconds: float
    rows: list[list[str | None]]


class Rung(BaseModel):
    """One scale or density experiment on a fresh store."""

    households: int
    density: int
    triples: int
    load_seconds: float
    timings: list[Timing]
    declared: int
    exercised: int
    passed: int
    failed: int = 0
    skipped: int = 0
    known_mismatch: int = 0


class Report(BaseModel):
    """Reproducible local evidence, explicitly separate from Neptune confirmation."""

    engine: str = "Oxigraph"
    version: str
    base_head: str
    candidate_head: str
    base_tree: str
    candidate_tree: str
    candidate_compiler_file: str
    candidate_runtime_file: str
    candidate_checkout: str
    repeats: int = 5
    complete: bool = False
    plans: str = "The Python Store API does not expose an explain-plan interface."
    scope: str = "Local answer and query-shape evidence only; Neptune confirmation remains owed."
    rungs: list[Rung] = Field(default_factory=list)


def rows(store: pyoxigraph.Store, query: str) -> list[list[str | None]]:
    """Consume SELECT solutions completely, retaining RDF term types and unbound cells."""
    result = store.query(query)
    if not isinstance(result, pyoxigraph.QuerySolutions):
        raise ValueError("Expected SELECT solutions")
    return sorted(
        [[str(term) if term is not None else None for term in solution] for solution in result],
        key=lambda row: json.dumps(row),
    )


def compiled_queries(inputs: Inputs) -> dict[str, str]:
    """Compile every synthetic segment depth and measure through the real front door."""
    return {
        name: measure_runtime.compile_measure(inputs.segments, inputs.sources, inputs.measures, request).query
        for name, request in cases().items()
    }


def base_queries(checkout: Path, inputs: Inputs) -> dict[str, str]:
    """Use the actual fixed-base compiler in an isolated interpreter, never a copied renderer."""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(checkout / "packages/metric-graph/src"),
            str(checkout / "libs/common/src"),
            *env.get("PYTHONPATH", "").split(os.pathsep),
        ]
    )
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "queries", str(inputs.segments.parent)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    payload = json.loads(completed.stdout)
    if not isinstance(payload, dict) or any(not isinstance(value, str) for value in payload.values()):
        raise ValueError("Invalid compiler output")
    return cast(dict[str, str], payload)


def resource_check() -> None:
    """Refuse further work before root reaches 95 percent or memory pressure becomes critical."""
    usage = shutil.disk_usage("/")
    if usage.used / (usage.used + usage.free) >= 0.95:
        raise RuntimeError("Root disk stop: at least 95 percent used")
    memory = Path("/proc/pressure/memory").read_text().splitlines()[0].split()
    avg60 = float(next(item.split("=")[1] for item in memory if item.startswith("avg60=")))
    if avg60 >= 20:
        raise RuntimeError("Memory pressure stop: some avg60 at least 20")
    available = next(
        line for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemAvailable:")
    )
    if int(available.split()[1]) < 4 * 1024 * 1024:
        raise RuntimeError("Memory stop: less than 4 GiB available")


def revision(checkout: Path) -> tuple[str, str]:
    """Bind each clean compiler checkout to its full commit and tree."""
    if subprocess.check_output(["git", "-C", str(checkout), "status", "--porcelain"], text=True):
        raise ValueError(f"Dirty compiler checkout: {checkout}")
    head, tree = subprocess.check_output(
        ["git", "-C", str(checkout), "rev-parse", "HEAD", "HEAD^{tree}"],
        text=True,
    ).splitlines()
    return head, tree


class CompilerRevision(BaseModel):
    """The imported compiler and runtime files bound to their clean Git checkout."""

    compiler_file: Path
    runtime_file: Path
    checkout: Path
    head: str
    tree: str


def compiler_revision() -> CompilerRevision:
    """Identify the modules that compile timed queries independently of the caller's directory."""
    compiler_file = Path(measure_compiler.__file__).resolve()
    runtime_file = Path(measure_runtime.__file__).resolve()
    checkout = Path(
        subprocess.check_output(
            ["git", "-C", str(compiler_file.parent), "rev-parse", "--show-toplevel"],
            text=True,
        ).strip()
    ).resolve()
    if not runtime_file.is_relative_to(checkout):
        raise ValueError("Imported compiler and runtime belong to different checkouts")
    head, tree = revision(checkout)
    return CompilerRevision(
        compiler_file=compiler_file,
        runtime_file=runtime_file,
        checkout=checkout,
        head=head,
        tree=tree,
    )


def time_query(store: pyoxigraph.Store, label: str, shape: str, query: str) -> Timing:
    """Warm once, then consume five measured results, all identical to the warm result."""
    resource_check()
    expected = rows(store, query)
    samples: list[float] = []
    for _ in range(5):
        resource_check()
        start = time.perf_counter()
        observed = rows(store, query)
        samples.append(time.perf_counter() - start)
        if observed != expected:
            raise ValueError(f"Non-repeatable query: {label}/{shape}")
    return Timing(
        label=label,
        shape=shape,
        query_sha256=hashlib.sha256(query.encode()).hexdigest(),
        seconds=samples,
        median_seconds=statistics.median(samples),
        rows=expected,
    )


def run_rung(directory: Path, base: Path, households: int, density: int) -> Rung:
    """Load a fresh disk-backed store, compare all results and remove owned synthetic stores."""
    if directory.exists():
        raise ValueError(f"Refusing an existing rung directory: {directory}")
    resource_check()
    store: pyoxigraph.Store | None = None
    try:
        inputs = write_inputs(directory, households, density)
        old, new = base_queries(base, inputs), compiled_queries(inputs)
        if old.keys() != new.keys() or any(old[name] == new[name] for name in old):
            raise ValueError("Missing cases or unchanged query shapes")
        queries = directory / "queries.json"
        queries.write_text(json.dumps({"base": old, "inline": new}, indent=2) + "\n")
        store = pyoxigraph.Store(str(directory / "store"))
        start = time.perf_counter()
        store.bulk_load(path=str(inputs.data), format=pyoxigraph.RdfFormat.TRIG)
        elapsed = time.perf_counter() - start
        if len(store) != inputs.triples:
            raise ValueError(f"Expected {inputs.triples} triples, loaded {len(store)}")
        timings: list[Timing] = []
        for name in old:
            before = time_query(store, name, "base", old[name])
            after = time_query(store, name, "inline", new[name])
            if before.rows != after.rows:
                raise ValueError(f"Answer differential: {name}")
            timings.extend((before, after))
            LOG.info(
                "benchmark_query",
                households=households,
                density=density,
                query=name,
                base_seconds=before.median_seconds,
                inline_seconds=after.median_seconds,
            )
        return Rung(
            households=households,
            density=density,
            triples=inputs.triples,
            load_seconds=elapsed,
            timings=timings,
            declared=2 * len(old),
            exercised=len(timings),
            passed=len(timings),
        )
    finally:
        del store
        gc.collect()
        store_path = directory / "store"
        if store_path.exists():
            shutil.rmtree(store_path)
        (directory / "households.trig").unlink(missing_ok=True)


def write_report(directory: Path, report: Report) -> None:
    """Persist partial or complete evidence after each successful rung."""
    (directory / "BENCHMARK.json").write_text(report.model_dump_json(indent=2) + "\n")
    table = [
        "# Local segment query growth curve",
        "",
        f"Engine: {report.engine} {report.version}. Base: `{report.base_head}`. Candidate: `{report.candidate_head}`.",
        f"Imported compiler: `{report.candidate_compiler_file}`.",
        f"Imported runtime: `{report.candidate_runtime_file}`.",
        f"Candidate checkout: `{report.candidate_checkout}`. Tree: `{report.candidate_tree}`.",
        "",
        f"Complete: {report.complete}.",
        "",
        report.scope,
        "",
        report.plans,
        "",
        "One warm query precedes five measured, fully consumed queries; medians are wall seconds.",
        "All old/new result cells agree. Synthetic stores are deleted after each rung.",
        "",
        "| Households | Affinities/household | Triples | Query | Base seconds | Inline seconds | Base/inline |",
        "| ---: | ---: | ---: | --- | ---: | ---: | ---: |",
    ]
    for rung in report.rungs:
        for before, after in zip(rung.timings[::2], rung.timings[1::2], strict=True):
            ratio = before.median_seconds / after.median_seconds
            table.append(
                f"| {rung.households:,} | {rung.density} | {rung.triples:,} | {before.label} | "
                f"{before.median_seconds:.6f} | {after.median_seconds:.6f} | {ratio:.2f} |"
            )
    (directory / "BENCHMARK.md").write_text("\n".join(table) + "\n")


def main() -> None:
    """Emit baseline queries or run the benchmark in an explicitly owned output directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    emit = sub.add_parser("queries")
    emit.add_argument("directory", type=Path)
    run = sub.add_parser("run")
    run.add_argument("--base", type=Path, required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--sizes", type=int, nargs="+", default=[10_000, 100_000, 1_000_000])
    run.add_argument("--densities", type=int, nargs="+", default=[1, 4, 16])
    args = parser.parse_args()
    if args.mode == "queries":
        d = args.directory
        inputs = Inputs(d / "households.trig", d / "segments.yaml", d / "sources.json", d / "measures.json", 0)
        sys.stdout.write(json.dumps(compiled_queries(inputs)) + "\n")
        return
    args.output.mkdir(parents=True, exist_ok=True)
    base_head, base_tree = revision(args.base)
    candidate = compiler_revision()
    report = Report(
        version=pyoxigraph.__version__,
        base_head=base_head,
        candidate_head=candidate.head,
        base_tree=base_tree,
        candidate_tree=candidate.tree,
        candidate_compiler_file=str(candidate.compiler_file),
        candidate_runtime_file=str(candidate.runtime_file),
        candidate_checkout=str(candidate.checkout),
    )
    settings = [(size, 1) for size in args.sizes] + [
        (args.sizes[0], density) for density in args.densities if density != 1
    ]
    for households, density in settings:
        report.rungs.append(run_rung(args.output / f"data-{households}-{density}", args.base, households, density))
        write_report(args.output, report)
    if not report.rungs or len(report.rungs) != len(settings):
        raise ValueError("Zero or short benchmark")
    if revision(args.base) != (base_head, base_tree) or compiler_revision() != candidate:
        raise ValueError("Compiler revision changed during benchmark")
    report.complete = True
    write_report(args.output, report)


if __name__ == "__main__":
    main()
