# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A compound count shares only the member across positive segment conditions.

Behaviour only: each condition keeps its own observations, and a non-IRI member is refused. The registered text is
the planner's (the anchored or EXISTS form), so the guard tests pin that text, not a particular cell layout.
"""

from pathlib import Path

import pytest
from measure_support import GRAPH, ID, JAZZ, interest, request, write_fixture

from coa_metric_graph.measure_compiler import SIMPLE_SETTING
from coa_metric_graph.measure_guard import guard_measure_query
from coa_metric_graph.measure_models import MeasureCompiled
from coa_metric_graph.measure_runtime import compiled_query, execute_measure
from coa_metric_graph.models import AdmissionError


def test_compound_count_keeps_independent_witnesses_and_refuses_an_invalid_member(tmp_path: Path) -> None:
    files = write_fixture(tmp_path)
    soccer = ID + "soccer"
    read = request("member_count", interest(), interest(soccer))
    item = compiled_query(*files, read, anchor=True)
    assert isinstance(item, MeasureCompiled)
    # C1 has two jazz observations and a separate soccer observation. A shared helper would drop it.
    assert execute_measure(*files, read)["value"] == 1
    data = tmp_path / "fm.trig"
    with data.open("a") as stream:
        stream.write(f"\n<{GRAPH}> {{ _:x a ex:Customer ; ex:affinity id:i1, id:i2, id:i4 . }}\n")
    assert execute_measure(*files, read)["code"] == "invalid_member"
    empty = request("member_count", interest(ID + "blues"), interest(soccer))
    assert execute_measure(*files, empty)["value"] == 0


@pytest.mark.parametrize(
    ("before", "after"),
    [("?c1_", "?c0_"), (JAZZ, ID + "opera"), ("LIMIT 1", "LIMIT 2")],
)
def test_guard_pins_the_compound_count_to_its_registered_conditions_and_cells(
    tmp_path: Path, before: str, after: str
) -> None:
    item = compiled_query(*write_fixture(tmp_path), request("member_count", interest(), interest(ID + "soccer")))
    assert isinstance(item, MeasureCompiled) and before in item.query
    with pytest.raises(AdmissionError) as refused:
        guard_measure_query(item.query.replace(before, after), item.spec, item.source)
    assert refused.value.payload.stage == "guard"


def test_compound_count_keeps_thresholds_on_their_own_observations(tmp_path: Path) -> None:
    files = write_fixture(tmp_path)
    jazz = {"segment": "interested_in", "params": {"topic": JAZZ, "threshold": 0.8}}
    soccer = {"segment": "interested_in", "params": {"topic": ID + "soccer", "threshold": 0.5}}
    read = request("member_count", jazz, soccer)
    assert execute_measure(*files, read)["value"] == 1
    strict_soccer = {**soccer, "params": {"topic": ID + "soccer", "threshold": 0.8}}
    assert execute_measure(*files, request("member_count", jazz, strict_soccer))["value"] == 0


def test_single_count_refuses_an_invalid_member_with_simple_reads_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The simple form does not check member identity (a documented gap); the setting off restores the checked text.
    monkeypatch.setenv(SIMPLE_SETTING, "false")
    files = write_fixture(tmp_path)
    read = request("member_count", interest())
    assert isinstance(compiled_query(*files, read, anchor=True), MeasureCompiled)
    data = tmp_path / "fm.trig"
    with data.open("a") as stream:
        stream.write(f"\n<{GRAPH}> {{ _:x a ex:Customer ; ex:affinity id:i1, id:i2 . }}\n")
    assert execute_measure(*files, read, anchor=True)["code"] == "invalid_member"


@pytest.mark.parametrize(
    ("before", "after"),
    [(JAZZ, ID + "opera"), ("LIMIT 1", "LIMIT 2")],
)
def test_guard_pins_the_single_count_to_its_registered_condition_and_cells(
    tmp_path: Path, before: str, after: str
) -> None:
    item = compiled_query(*write_fixture(tmp_path), request("member_count", interest()), anchor=True)
    assert isinstance(item, MeasureCompiled) and before in item.query
    with pytest.raises(AdmissionError) as refused:
        guard_measure_query(item.query.replace(before, after), item.spec, item.source)
    assert (refused.value.payload.stage, refused.value.payload.code) == ("guard", "final_query_shape")
