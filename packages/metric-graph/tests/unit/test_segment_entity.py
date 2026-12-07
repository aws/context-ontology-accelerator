# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A segment may declare its entity; it must be the read's entity .

The reference patient segment normal_rheumatoid_factor uses ?member like every other body, so the member variable alone
cannot tell the entities apart. A segment's optional entity names it. On a measure catalog that names its entity, a
segment of another entity, alone or beside the entity's own segments, is refused incompatible_member at composition
with 0 executions, on every read. A segment without an entity is the catalog's (unchanged), and the legacy
members/count text does not change.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
import yaml
from measure_support import AFFINITY, MEASURES, interest, write_fixture

from coa_metric_graph import measure_runtime, runtime
from coa_metric_graph.admission import load_catalog
from coa_metric_graph.compiler import compile_request
from coa_metric_graph.models import AdmissionError

CUSTOMER_MEASURES = {**copy.deepcopy(MEASURES), "entity": "customer"}
PATIENT = {"queryBackend": "SPARQL", "dataSourceId": "fm", "memberKey": "?member", "name": "patients",
           "entity": "patient", "body": f"?member <{AFFINITY}> ?x .", "parameters": {}}  # fmt: skip
CUSTOMERS = {**PATIENT, "name": "customers_too", "entity": "customer"}
READS = [{"metrics": ["sum_amount"]}, {"metrics": ["sum_amount"], "groupBy": [{"field": "region"}]},
         {"metrics": ["member_count"]}, {"read": "members", "maxMembers": 10}]  # fmt: skip
READ_IDS = ["sum", "grouped-sum", "member-count", "members"]


def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: dict[str, object]) -> tuple[dict[str, object], list]:
    calls: list[object] = []
    monkeypatch.setattr(measure_runtime, "deadline_measure_rows", lambda *args: calls.append(args))
    monkeypatch.setattr(measure_runtime, "deadline_rows", lambda *args: calls.append(args))
    paths = write_fixture(tmp_path, measures=CUSTOMER_MEASURES, extra_segments=(PATIENT, CUSTOMERS))
    return measure_runtime.execute_measure(*paths, request), calls


@pytest.mark.parametrize("read", READS, ids=READ_IDS)
def test_d_s06_b_a_segment_of_another_entity_is_incompatible_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: dict[str, object]
) -> None:
    result, calls = run(tmp_path, monkeypatch, {"segments": [{"segment": "patients"}], **read})
    assert (result["status"], result.get("stage"), result.get("code"), calls) == (
        "refused", "composition", "incompatible_member", [])  # fmt: skip


@pytest.mark.parametrize("logic", ["AND", "OR"])
@pytest.mark.parametrize("read", READS, ids=READ_IDS)
def test_d_s06_c_two_entities_are_incompatible_member(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: dict[str, object], logic: str
) -> None:
    request = {"segments": [interest(), {"segment": "patients"}], "segmentLogic": logic, **read}
    result, calls = run(tmp_path, monkeypatch, request)
    assert (result["status"], result.get("stage"), result.get("code"), calls) == (
        "refused", "composition", "incompatible_member", [])  # fmt: skip


@pytest.mark.parametrize("segments", [[{"segment": "customers_too"}], [interest(), {"segment": "customers_too"}]])
def test_d_s06_a_a_segment_of_the_read_entity_is_answered(tmp_path: Path, segments: list[dict[str, object]]) -> None:
    paths = write_fixture(tmp_path, measures=CUSTOMER_MEASURES, extra_segments=(PATIENT, CUSTOMERS))
    result = measure_runtime.execute_measure(*paths, {"segments": segments, "metrics": ["sum_amount"]})
    assert result["status"] == "ok", result


def test_a_segment_without_an_entity_is_the_catalogs(tmp_path: Path) -> None:
    paths = write_fixture(tmp_path, measures=CUSTOMER_MEASURES, extra_segments=(PATIENT, CUSTOMERS))
    result = measure_runtime.execute_measure(*paths, {"segments": [interest()], "metrics": ["sum_amount"]})
    assert (result["status"], result["value"]) == ("ok", "180.00"), result  # C1 100.00 + 50.00, C2 30.00


@pytest.mark.parametrize("entity", [1, "", "two words", None])
def test_an_entity_must_be_a_name(tmp_path: Path, entity: object) -> None:
    metrics, _, _ = write_fixture(tmp_path, extra_segments=({**PATIENT, "entity": entity},))
    with pytest.raises(AdmissionError) as caught:
        load_catalog(metrics)
    assert caught.value.payload.stage == "definition"


def test_the_members_count_text_ignores_the_entity(tmp_path: Path) -> None:
    metrics, sources, _ = write_fixture(tmp_path, extra_segments=(CUSTOMERS,))
    request = {"conditions": [{"metric": "customers_too"}], "read": "count"}
    with_entity = compile_request(metrics, sources, request).query
    envelope = yaml.safe_load(metrics.read_text())
    payload = json.loads(envelope["custom_extensions"][0]["data"])
    payload["metrics"][-1].pop("entity")
    envelope["custom_extensions"][0]["data"] = json.dumps(payload)
    metrics.write_text(yaml.safe_dump(envelope, sort_keys=False))
    assert compile_request(metrics, sources, request).query == with_entity


LATER = {
    "undeclared-filter": {"filters": [{"dimension": "nosuch", "operator": "equals", "values": ["x"]}]},
    "undeclared-group-by": {"groupBy": [{"field": "nosuch"}]},
    "time-range": {"timeRange": {"start": "2026-04-01", "end": "2026-05-01"}},
    "relative-topic": {"segments": [{"segment": "patients"}, {"segment": "interest", "params": {"topic": "jazz"}}]},
    "unknown-parameter": {"segments": [{"segment": "patients", "params": {"nosuch": 1}}]},
}


SUM, MEMBERS = {"metrics": ["sum_amount"]}, {"read": "members", "maxMembers": 10}
PAIRS = [(read, later) for later in sorted(LATER) for read in ("sum", "members")  # members take no groupBy, timeRange
         if read == "sum" or later not in {"undeclared-group-by", "time-range"}]  # fmt: skip


@pytest.mark.parametrize(("read", "later"), PAIRS)
def test_the_entity_refusal_wins_over_later_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str, later: str
) -> None:
    request = {"segments": [{"segment": "patients"}], **(SUM if read == "sum" else MEMBERS), **LATER[later]}
    result, calls = run(tmp_path, monkeypatch, request)
    assert (result["status"], result.get("code"), calls) == ("refused", "incompatible_member", []), result


@pytest.mark.parametrize("read", ["members", "count"])
def test_the_legacy_api_refuses_two_entities(tmp_path: Path, read: str) -> None:
    """The members/count API has no read entity, so one entity is unchecked; two declared entities are refused."""
    metrics, sources, _ = write_fixture(tmp_path, extra_segments=(PATIENT, CUSTOMERS))
    request = {"conditions": [{"metric": "customers_too"}, {"metric": "patients"}], "read": read}
    result = runtime.execute(metrics, sources, request)
    assert (result["status"], result.get("stage"), result.get("code")) == (
        "refused",
        "composition",
        "incompatible_member",
    )


def test_one_entity_on_the_legacy_api_still_answers(tmp_path: Path) -> None:
    metrics, sources, _ = write_fixture(tmp_path, extra_segments=(PATIENT, CUSTOMERS))
    result = runtime.execute(metrics, sources, {"conditions": [{"metric": "customers_too"}], "read": "count"})
    assert result["status"] == "ok", result
