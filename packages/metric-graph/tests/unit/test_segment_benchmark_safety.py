# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Local benchmarks preserve existing stores and reject unsafe or unbound evidence."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from pytest import MonkeyPatch

from coa_metric_graph import measure_compiler, measure_runtime

pytest.importorskip("pyoxigraph", exc_type=ModuleNotFoundError)

import segment_queries


def test_benchmark_refuses_existing_rung_without_deleting_its_store(tmp_path: Path) -> None:
    store = tmp_path / "store"
    store.mkdir()
    marker = store / "existing-data"
    marker.write_text("keep")
    with pytest.raises(ValueError, match="existing rung"):
        segment_queries.run_rung(tmp_path, tmp_path, 100, 1)
    assert marker.read_text() == "keep"


def test_root_disk_stop_counts_reserved_blocks_as_unavailable(monkeypatch: MonkeyPatch) -> None:
    usage = SimpleNamespace(total=100, used=94, free=4)
    monkeypatch.setattr(segment_queries.shutil, "disk_usage", lambda _: usage)
    with pytest.raises(RuntimeError, match="Root disk stop"):
        segment_queries.resource_check()


def test_benchmark_refuses_dirty_compiler_revision(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(segment_queries.subprocess, "check_output", lambda *args, **kwargs: "?? changed.py\n")
    with pytest.raises(ValueError, match="Dirty compiler"):
        segment_queries.revision(tmp_path)


def test_benchmark_removes_data_when_compilation_fails(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    def fail_compile(_checkout: Path, _inputs: segment_queries.Inputs) -> dict[str, str]:
        raise RuntimeError("compiler failed")

    monkeypatch.setattr(segment_queries, "resource_check", lambda: None)
    monkeypatch.setattr(segment_queries, "base_queries", fail_compile)
    rung = tmp_path / "rung"
    with pytest.raises(RuntimeError, match="compiler failed"):
        segment_queries.run_rung(rung, tmp_path, 4, 1)
    assert not (rung / "households.trig").exists()
    assert not (rung / "store").exists()


def test_benchmark_removes_partial_data_when_generation_fails(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    def fail_generate(directory: Path, _households: int, _density: int) -> segment_queries.Inputs:
        directory.mkdir()
        (directory / "households.trig").write_text("partial data")
        raise RuntimeError("generator failed")

    monkeypatch.setattr(segment_queries, "resource_check", lambda: None)
    monkeypatch.setattr(segment_queries, "write_inputs", fail_generate)
    rung = tmp_path / "rung"
    with pytest.raises(RuntimeError, match="generator failed"):
        segment_queries.run_rung(rung, tmp_path, 4, 1)
    assert not (rung / "households.trig").exists()
    assert not (rung / "store").exists()


def test_benchmark_records_the_imported_compiler_instead_of_an_unrelated_cwd(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    base = tmp_path / "base"
    checkout = tmp_path / "compiler"
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    compiler_file = checkout / "packages/metric-graph/src/coa_metric_graph/measure_compiler.py"
    runtime_file = compiler_file.with_name("measure_runtime.py")
    monkeypatch.setattr(measure_compiler, "__file__", str(compiler_file))
    monkeypatch.setattr(measure_runtime, "__file__", str(runtime_file))
    monkeypatch.chdir(unrelated)
    identities = {base: ("a" * 40, "b" * 40), checkout: ("c" * 40, "d" * 40), unrelated: ("e" * 40, "f" * 40)}
    monkeypatch.setattr(segment_queries, "revision", lambda path: identities[path])
    monkeypatch.setattr(segment_queries.subprocess, "check_output", lambda *args, **kwargs: str(checkout))
    rung = segment_queries.Rung(
        households=1, density=1, triples=1, load_seconds=0, timings=[], declared=6, exercised=6, passed=6
    )
    monkeypatch.setattr(segment_queries, "run_rung", lambda *args: rung)
    reports: list[segment_queries.Report] = []
    monkeypatch.setattr(segment_queries, "write_report", lambda _directory, report: reports.append(report))
    monkeypatch.setattr(
        segment_queries.sys,
        "argv",
        ["segment_queries", "run", "--base", str(base), "--output", str(tmp_path / "out"), "--sizes", "1"],
    )
    segment_queries.main()
    report = reports[-1]
    assert report.complete
    assert report.candidate_head == "c" * 40
    assert report.candidate_tree == "d" * 40
    assert report.candidate_compiler_file == str(compiler_file)
    assert report.candidate_runtime_file == str(runtime_file)
    assert report.candidate_checkout == str(checkout)
