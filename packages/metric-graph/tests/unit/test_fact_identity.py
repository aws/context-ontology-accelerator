# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""On graph, measure reads need the source's one-IRI-per-fact record.

A source policy may declare fact_identity, the fact predicates whose objects are each one real fact with exactly one
IRI. When it does, a SUM, AVG, MIN, MAX, fact-count or distinct-count read over a fact predicate it does not list
refuses missing_declaration at composition, with 0 executions. A member count reads no facts. A source that declares
no fact_identity at all reads as before, until every client sends one (clients first): the strict default is a
later, separate change.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from measure_support import PLACED, SKU, request, write_fixture

from coa_metric_graph import measure_runtime
from coa_metric_graph.admission import load_sources

MEASURES = ["sum_amount", "avg_amount", "min_amount", "max_amount", "order_count", "product_count"]


def declared(tmp_path: Path, value: object) -> tuple[Path, Path, Path]:
    paths = write_fixture(tmp_path)
    policy = json.loads(paths[1].read_text())
    policy["sources"]["fm"]["fact_identity"] = value
    paths[1].write_text(json.dumps(policy))
    return paths


def run(paths: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, metric: str) -> tuple[dict, list]:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", lambda *args: calls.append(args))
    return measure_runtime.execute_measure(*paths, request(metric)), calls


@pytest.mark.parametrize("metric", MEASURES)
@pytest.mark.parametrize("record", [[], [SKU]], ids=["empty", "other-predicate"])
def test_d_r08_a_measure_read_without_the_fact_record_is_missing_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metric: str, record: list[str]
) -> None:
    result, calls = run(declared(tmp_path, record), monkeypatch, metric)
    assert (result["status"], result.get("stage"), result.get("code"), calls) == (
        "refused", "composition", "missing_declaration", [])  # fmt: skip


def test_a_declared_fact_record_answers(tmp_path: Path) -> None:
    result = measure_runtime.execute_measure(*declared(tmp_path, [PLACED]), request("sum_amount"))
    assert (result["status"], result["value"]) == ("ok", "180.00"), result


def test_a_member_count_reads_no_facts(tmp_path: Path) -> None:
    result = measure_runtime.execute_measure(*declared(tmp_path, []), request("member_count"))
    assert (result["status"], result["value"]) == ("ok", 2), result


def test_a_source_without_the_record_reads_as_before(tmp_path: Path) -> None:
    result = measure_runtime.execute_measure(*write_fixture(tmp_path), request("sum_amount"))
    assert (result["status"], result["value"]) == ("ok", "180.00"), result


@pytest.mark.parametrize(
    ("value", "code"),
    [("not a list", "invalid_shape"), (["relative"], "invalid_iri"),
     (["https://example.test/untrusted"], "predicate_scope")],
    ids=["not-a-list", "relative-iri", "untrusted"],
)  # fmt: skip
def test_the_fact_record_is_admitted_as_trusted_predicates(tmp_path: Path, value: object, code: str) -> None:
    paths = declared(tmp_path, value)
    result = measure_runtime.execute_measure(*paths, request("sum_amount"))
    assert (result["status"], result.get("stage"), result.get("code")) == ("refused", "configuration", code), result


def test_the_record_is_kept_on_the_source(tmp_path: Path) -> None:
    paths = declared(tmp_path, [PLACED])
    assert load_sources(paths[1])["fm"].fact_identity == (PLACED,)
