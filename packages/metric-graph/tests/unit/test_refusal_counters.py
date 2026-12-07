# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""On graph, every configuration- and composition-stage refusal has 0 answer executions and
0 fallbacks, and its registry lookups are counted apart from executions.

The real runtime runs; only its seams record:
- executions: the engine operations (real_measure_operation, real_query_operation), counted through a file because
  the worker is forked;
- lookups: the catalog, source and measure-catalog loads;
- fallbacks: calls into another public entry point (runtime.execute, execute_measure), the only other routes.
ambiguous_join_path cannot arise on graph: its request catalog declares at most one relationship, fact to member.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from measure_support import (
    AFFINITY,
    AMOUNT,
    GRAPH,
    MEASURES,
    PLACED,
    PRODUCT,
    REGION,
    SCORE,
    TARGET,
    WEIGHT,
    XSD,
    interest,
    request,
    write_fixture,
)

from coa_metric_graph import measure_members, measure_runtime, runtime
from coa_metric_graph.admission import load_catalog
from coa_metric_graph.measure_catalog import load_measure_catalog
from coa_metric_graph.measure_registration import Registration
from coa_metric_graph.request_admission import request_catalog

Paths = tuple[Path, Path, Path]
LOADERS = ("load_catalog", "load_sources", "load_measure_catalog")
SUM = request("sum_amount")
OTHER = {"queryBackend": "SPARQL", "dataSourceId": "fm", "memberKey": "?person", "name": "other_member",
         "body": f"?person <{AFFINITY}> ?x .", "parameters": {}}  # fmt: skip
MIXED = {"segments": [interest(), {"segment": "other_member"}], "segmentLogic": "AND"}


@dataclass
class Case:
    """A fixture change, the request, and the refusal it must give."""

    stage: str
    code: str
    request: dict[str, object] = field(default_factory=lambda: SUM)
    change: Callable[[Paths], None] = lambda paths: None
    fixture: dict[str, object] = field(default_factory=dict)
    registration: Registration | None = None


def sources(change: Callable[[dict[str, object]], None]) -> Callable[[Paths], None]:
    def apply(paths: Paths) -> None:
        value = json.loads(paths[1].read_text())
        change(value["sources"]["fm"])
        paths[1].write_text(json.dumps(value))

    return apply


def untrusted(*predicates: str) -> Callable[[Paths], None]:
    def drop(source: dict[str, object]) -> None:
        source["allowed_predicates"] = [p for p in source["allowed_predicates"] if p not in predicates]  # type: ignore
        source["predicate_policy"] = {k: v for k, v in source["predicate_policy"].items() if k not in predicates}  # type: ignore

    return sources(drop)


def surrogate_dataset(paths: Paths) -> None:
    dataset = Path(json.loads(paths[1].read_text())["sources"]["fm"]["dataset_path"])
    dataset.write_text(f"<{GRAPH}> {{ <urn:a\\uD800> <{PLACED}> <urn:b> . }}")


def oversized_sources(paths: Paths) -> None:
    value = json.loads(paths[1].read_text())
    value["sources"]["fm"]["padding_note"] = "x" * (129 * 1024)  # the size bound is checked before the keys
    paths[1].write_text(json.dumps(value))


def unknown_source(paths: Paths) -> None:
    value = json.loads(paths[1].read_text())
    value["sources"]["other"] = value["sources"].pop("fm")
    paths[1].write_text(json.dumps(value))


def measures(**extra: object) -> dict[str, object]:
    value = copy.deepcopy(MEASURES)
    value["measures"]["probe"] = {"aggregate": "SUM", "fact": PLACED, "value": AMOUNT, "valueScale": 2}  # type: ignore
    value["dimensions"] = {"region": {"predicate": REGION}, "topic": {"predicate": TARGET, "through": AFFINITY},
                           "product_region": {"predicate": REGION, "subject": "fact", "through": PRODUCT}}  # type: ignore  # fmt: skip
    value.update(extra)
    return value


def grouped(dimension: str) -> dict[str, object]:
    return {"segments": [{"segment": "buyers"}], "metrics": ["sum_amount"], "groupBy": [{"field": dimension}]}


def probe(metric: dict[str, object]) -> dict[str, object]:
    value = measures()
    value["measures"]["probe"] = metric  # type: ignore[index]
    return value


ROW = [{"predicate": AMOUNT, "literal": "50", "datatype": XSD + "string"}]
LONG_TIMEOUT = int("1" * 1101)  # past the decimal rendering limit (values.py)
CASES = {
    "missing-sources": Case("configuration", "invalid_file", change=lambda paths: paths[1].unlink()),
    "missing-dataset": Case("configuration", "invalid_file",
                            change=sources(lambda s: s.update(dataset_path="/no/x.trig"))),
    "sources-not-object": Case("configuration", "invalid_shape", change=lambda paths: paths[1].write_text("[]")),
    "timeout-text": Case("configuration", "invalid_type", change=sources(lambda s: s.update(timeout_seconds="x"))),
    "max-rows-boolean": Case("configuration", "invalid_type", change=sources(lambda s: s.update(max_rows=True))),
    "extra-source-field": Case("configuration", "undeclared_field", change=sources(lambda s: s.update(extra=1))),
    "relative-graph": Case("configuration", "invalid_iri", change=sources(lambda s: s.update(graph="relative"))),
    "untrusted-declaration": Case("configuration", "predicate_scope",
                                  change=sources(lambda s: s["predicate_policy"].update({"urn:x": {}}))),  # type: ignore
    "surrogate-dataset": Case("configuration", "invalid_dataset", change=surrogate_dataset),
    "oversized-sources": Case("configuration", "resource_limit", change=oversized_sources),  # over 128 KiB
    "long-timeout": Case("configuration", "resource_limit",
                         change=sources(lambda s: s.update(timeout_seconds=LONG_TIMEOUT))),  # 1101 digits
    "stale-registration": Case("configuration", "stale_registration", registration=Registration(source_id="elsewhere",
                                                                                                warnings=())),
    "unknown-source": Case("composition", "unknown_source", change=unknown_source),
    "other-graph": Case("composition", "graph_scope",
                        change=sources(lambda s: s.update(graph="https://example.test/other"))),
    "untrusted-segment-predicate": Case("composition", "predicate_scope", change=untrusted(SCORE)),
    "untrusted-hop": Case("composition", "predicate_scope", request=grouped("topic"),
                          fixture={"measures": measures(dimensions={"topic": {"predicate": TARGET,
                                                                             "through": "urn:untrusted"}})}),
    "mixed-member-sum": Case("composition", "incompatible_member", request={**MIXED, "metrics": ["sum_amount"]},
                             fixture={"extra_segments": (OTHER,)}),
    "mixed-member-count": Case("composition", "incompatible_member", request={**MIXED, "metrics": ["member_count"]},
                               fixture={"extra_segments": (OTHER,)}),
    "mixed-member-members": Case("composition", "incompatible_member",
                                 request={**MIXED, "read": "members", "maxMembers": 10},
                                 fixture={"extra_segments": (OTHER,)}),
    "inexact-sum": Case("composition", "inexact_measure_type", request=request("probe"),
                        fixture={"measures": probe({"aggregate": "SUM", "fact": PLACED, "value": WEIGHT,
                                                    "valueScale": 2})}),
    "undeclared-datatype": Case("composition", "missing_declaration",
                                change=sources(lambda s: s["predicate_policy"][AMOUNT].pop("datatypes"))),  # type: ignore
    "one-to-many-hop": Case("composition", "fan_out_refused", request=grouped("topic"),
                            fixture={"measures": measures()}),
    "functional-hop": Case("composition", "unsupported_feature", request=grouped("product_region"),
                           fixture={"measures": measures()}),
    "undeclared-relationship": Case("composition", "unreachable_dimension",
                                    fixture={"measures": measures(relationships=[])}),
    "row-filter-type": Case("composition", "invalid_type", request=request("probe"),
                            fixture={"measures": probe({**MEASURES["measures"]["order_count"], "filters": ROW})}),  # type: ignore  # fmt: skip
}  # fmt: skip


@dataclass
class Seams:
    """What one call recorded at each seam."""

    executions: Path
    lookups: list[str] = field(default_factory=list)
    fallbacks: list[str] = field(default_factory=list)

    def executed(self) -> int:
        return len(self.executions.read_text()) if self.executions.exists() else 0


def recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Seams, Callable[..., dict[str, object]]]:
    seams = Seams(executions=tmp_path / "executions")
    for name in ("real_measure_operation", "real_query_operation"):
        engine = getattr(measure_runtime, name)

        def counted(dataset: str, query: str, engine: Callable[[str, str], object] = engine) -> object:
            with seams.executions.open("a") as marker:
                marker.write("x")
            return engine(dataset, query)

        monkeypatch.setattr(measure_runtime, name, counted)
    for module in (measure_runtime, measure_members):
        for name in LOADERS:
            loader = getattr(module, name)

            def lookup(*args: object, name: str = name, loader: Callable[..., object] = loader) -> object:
                seams.lookups.append(name)
                return loader(*args)

            monkeypatch.setattr(module, name, lookup)
    entry = measure_runtime.execute_measure
    for module, name in ((runtime, "execute"), (measure_runtime, "execute_measure")):
        monkeypatch.setattr(module, name, lambda *args, name=name, **kwargs: seams.fallbacks.append(name))
    return seams, entry


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_refusal_has_no_execution_and_no_fallback_and_counts_its_lookups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    item = CASES[case]
    paths = write_fixture(tmp_path, **item.fixture)  # type: ignore[arg-type]
    item.change(paths)
    seams, entry = recorded(tmp_path, monkeypatch)
    result = entry(*paths, item.request, registration=item.registration)
    assert (result["status"], result.get("stage"), result.get("code")) == ("refused", item.stage, item.code), result
    assert (seams.executed(), seams.fallbacks) == (0, [])
    assert len(seams.lookups) >= 1


def test_every_configuration_and_composition_code_on_graph_is_covered() -> None:
    codes = {(case.stage, case.code) for case in CASES.values()}
    assert {code for stage, code in codes if stage == "configuration"} == {
        "invalid_file", "invalid_shape", "invalid_type", "undeclared_field", "invalid_iri", "predicate_scope",
        "invalid_dataset", "stale_registration", "resource_limit"}  # fmt: skip
    assert {code for stage, code in codes if stage == "composition"} == {
        "unknown_source", "graph_scope", "predicate_scope", "incompatible_member", "inexact_measure_type",
        "missing_declaration", "fan_out_refused", "unsupported_feature", "unreachable_dimension",
        "invalid_type"}  # fmt: skip


def test_ambiguous_join_path_cannot_arise_on_graph(tmp_path: Path) -> None:
    metrics, _, catalog = write_fixture(tmp_path, measures=measures())
    adapted = request_catalog(load_catalog(metrics), load_measure_catalog(catalog), 8)
    assert len(adapted.relationships) <= 1


@pytest.mark.parametrize("read", [SUM, {"segments": [interest()], "metrics": ["member_count"]},
                                  {"segments": [interest()], "read": "members", "maxMembers": 10}])  # fmt: skip
def test_control_a_served_read_executes_once_with_its_lookups_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: dict[str, object]
) -> None:
    paths = write_fixture(tmp_path)
    seams, entry = recorded(tmp_path, monkeypatch)
    result = entry(*paths, read)
    assert result["status"] == "ok", result
    assert (seams.executed(), seams.fallbacks) == (1, [])
    assert len(seams.lookups) >= 3 and len(seams.lookups) != seams.executed()
