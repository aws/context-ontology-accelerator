# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A graph source declares its significant digits (15 for Neptune, which keeps about 15-17).

A stored exact value (xsd:decimal or xsd:integer) with more significant digits than declared refuses
invalid_measure_value instead of being summed after silent rounding; request numbers (segment
parameters and filter values) beyond it refuse binding/out_of_bounds. Significant digits ignore sign, point, exponent
and leading and trailing zeros. A source that declares nothing keeps today's behaviour and query texts.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from measure_support import AFFINITY, JAZZ, SCORE, XSD, request, write_fixture
from test_measure_filter_validity import SKU_FUNCTIONAL, catalog

from coa_metric_graph.measure_catalog import significant_digits
from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.models import AdmissionError


def stored(tmp_path: Path, amount: str, digits: object = 15) -> dict[str, object]:
    paths = write_fixture(tmp_path)
    trig = tmp_path / "fm.trig"
    trig.write_text(trig.read_text().replace('"100.00"^^xsd:decimal', f'"{amount}"^^xsd:decimal', 1))
    raw = json.loads(paths[1].read_text())
    if digits is not None:
        raw["sources"]["fm"]["significant_digits"] = digits
    paths[1].write_text(json.dumps(raw))
    return execute_measure(*paths, request("sum_amount", {"segment": "buyers"}))


def declared(paths: tuple[Path, Path, Path], digits: int = 15) -> tuple[Path, Path, Path]:
    raw = json.loads(paths[1].read_text())
    raw["sources"]["fm"]["significant_digits"] = digits
    paths[1].write_text(json.dumps(raw))
    return paths


def outcome(result: dict[str, object]) -> object:
    return result["value"] if result["status"] == "ok" else (result["status"], result["stage"], result["code"])


@pytest.mark.parametrize(
    ("amount", "digits", "expected"),
    [
        ("12345678901234567.89", 15, ("refused", "execution", "invalid_measure_value")),  # 19 digits
        ("1234567890123.45", 15, "1234567890223.45"),  # 15 digits: + O2 50 + O3 30 + O4 20
        ("1234567890123.456", 15, ("refused", "execution", "invalid_measure_value")),  # 16 digits
        ("12345678901234500000", 15, "12345678901234500100.00"),  # 15 digits; trailing zeros do not count
        ("0.000000000000000123", 15, "100.000000000000000123"),  # 3 digits; leading zeros do not count
        ("12345678901234567.89", 20, "12345678901234667.89"),  # a source may declare more
        ("12345678901234567.89", None, "12345678901234667.89"),  # no declaration: summed as before
    ],
)
def test_a_stored_value_beyond_the_declared_digits_refuses(
    tmp_path: Path, amount: str, digits: object, expected: object
) -> None:
    assert outcome(stored(tmp_path, amount, digits)) == expected


@pytest.mark.parametrize("digits", [0, 39, True, "15", 1.5])
def test_the_declaration_is_range_checked(tmp_path: Path, digits: object) -> None:
    assert outcome(stored(tmp_path, "100.00", digits)) == ("refused", "configuration", "invalid_type")


@pytest.mark.parametrize(
    ("threshold", "expected"),
    [
        (Decimal("0.123456789012345"), "180.00"),
        (Decimal("0.1234567890123456"), ("refused", "binding", "out_of_bounds")),
    ],
)
def test_a_parameter_beyond_the_declared_digits_refuses(tmp_path: Path, threshold: Decimal, expected: object) -> None:
    segment = {"segment": "interested_in", "params": {"topic": JAZZ, "threshold": threshold}}
    assert outcome(execute_measure(*declared(write_fixture(tmp_path)), request("sum_amount", segment))) == expected


def test_a_filter_value_beyond_the_declared_digits_refuses(tmp_path: Path) -> None:
    filters = [{"field": "amount", "op": "GT", "value": Decimal("30.00000000000001")}]  # 16 digits
    paths = declared(write_fixture(tmp_path, measures=catalog(), policy=SKU_FUNCTIONAL))
    result = execute_measure(
        *paths, {"segments": [{"segment": "buyers"}], "metrics": ["order_count"], "filters": filters}
    )
    assert outcome(result) == ("refused", "binding", "out_of_bounds")


UNBOUNDED = {  # a number parameter with no declared bounds, so only the digit check sees its size on a members read
    "queryBackend": "SPARQL",
    "dataSourceId": "fm",
    "memberKey": "?member",
    "name": "scored_above",
    "body": f"?member <{AFFINITY}> ?helper .\n?helper <{SCORE}> ?score .\nFILTER (?score >= ?threshold)",
    "parameters": {"threshold": {"type": "number", "binding": {"kind": "literal", "datatype": XSD + "decimal"}}},
}


def test_a_number_past_the_decimal_exponent_range_refuses_resource_limit() -> None:
    with pytest.raises(AdmissionError) as refused:
        significant_digits(Decimal("1E+99999999999"))  # JSON 1e99999999999
    assert (refused.value.payload.stage, refused.value.payload.code) == ("binding", "resource_limit")


def test_a_members_read_with_a_number_past_the_exponent_range_refuses_resource_limit(tmp_path: Path) -> None:
    paths = declared(write_fixture(tmp_path, extra_segments=(UNBOUNDED,)))
    segment = {"segment": "scored_above", "params": {"threshold": Decimal("1E+99999999999")}}
    result = execute_measure(*paths, {"read": "members", "maxMembers": 10, "segments": [segment]})
    assert outcome(result) == ("refused", "binding", "resource_limit")
