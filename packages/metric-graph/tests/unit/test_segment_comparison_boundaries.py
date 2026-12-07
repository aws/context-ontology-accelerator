# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A segment's declared comparison is honoured exactly at its boundaries.

The affinity template's strict > excludes a score exactly at the threshold and a stored 0 under minScore 0; absence
means no score edge, so a household with no score never qualifies; the >= segment includes the threshold itself.
Fixture (measure_support FM): jazz scores C1 0.9 (i1) and 0.6 (i2), C2 0.8 (i3); added here: C3 jazz 0, C4 a jazz
affinity with no score.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import AFFINITY, CUSTOMER, ID, JAZZ, RDF_TYPE, SCORE, TARGET, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

STRICT = {
    "queryBackend": "SPARQL",
    "dataSourceId": "fm",
    "memberKey": "?member",
    "name": "jazz_above",
    "body": f"?member <{AFFINITY}> ?h .\n?h <{TARGET}> ?topic .\n?h <{SCORE}> ?s .\nFILTER (?s > ?minScore)",
    "parameters": {
        "topic": {"type": "entity", "binding": {"kind": "iri"}},
        "minScore": {"type": "number", "minimum": 0, "maximum": 1,
                     "binding": {"kind": "literal", "datatype": "http://www.w3.org/2001/XMLSchema#decimal"}},
    },
}  # fmt: skip
DECIMAL = "http://www.w3.org/2001/XMLSchema#decimal"
EXTRA = (
    f'<{ID}C3> <{AFFINITY}> <{ID}i5> . <{ID}i5> <{TARGET}> <{JAZZ}> ; <{SCORE}> "0"^^<{DECIMAL}> .\n'
    f"<{ID}C4> <{AFFINITY}> <{ID}i6> . <{ID}i6> <{TARGET}> <{JAZZ}> .\n"
    f"<{ID}C4> <{RDF_TYPE}> <{CUSTOMER}> .\n"  # a member of the fixture's class
)


def members(tmp_path: Path, segment: dict[str, object]) -> list[str]:
    paths = write_fixture(tmp_path, extra_segments=(STRICT,))
    trig = tmp_path / "fm.trig"
    trig.write_text(trig.read_text().replace("\n}\n", "\n" + EXTRA + "}\n"))
    result = execute_measure(*paths, {"segments": [segment], "read": "members", "maxMembers": 10})
    assert result["status"] == "ok", result
    return [item["value"].rsplit("/", 1)[1] for item in result["members"]]  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("segment", "expected"),
    [
        ({"segment": "jazz_above", "params": {"topic": JAZZ, "minScore": 0.8}}, ["C1"]),  # C2's 0.8 is not > 0.8
        ({"segment": "jazz_above", "params": {"topic": JAZZ, "minScore": 0.79}}, ["C1", "C2"]),
        ({"segment": "jazz_above", "params": {"topic": JAZZ, "minScore": 0}}, ["C1", "C2"]),  # C3's 0 is not > 0
        ({"segment": "interested_in", "params": {"topic": JAZZ, "threshold": 0.8}}, ["C1", "C2"]),  # >= includes 0.8
        ({"segment": "interested_in", "params": {"topic": JAZZ, "threshold": 0}}, ["C1", "C2", "C3"]),  # 0 >= 0
    ],
)
def test_the_declared_comparison_holds_at_its_boundaries(
    tmp_path: Path, segment: dict[str, object], expected: list[str]
) -> None:
    assert members(tmp_path, segment) == expected  # C4 (no score edge) never qualifies


def test_a_missing_score_is_absence_not_zero(tmp_path: Path) -> None:
    assert "C4" in members(tmp_path, {"segment": "interest", "params": {"topic": JAZZ}})  # the affinity alone counts
    (tmp_path / "strict").mkdir()
    assert "C4" not in members(tmp_path / "strict", {"segment": "jazz_above", "params": {"topic": JAZZ, "minScore": 0}})
