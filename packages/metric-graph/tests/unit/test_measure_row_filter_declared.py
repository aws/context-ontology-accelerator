# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Row filters are validated against the predicate's declared datatypes and every supported form (
A cross-typed numeric literal compares by value against the declared field; ill-typed
stored dates and booleans refuse QD-2 instead of dropping; an unsupported literal datatype is refused at load."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import AMOUNT, FLAG, MEASURES, ORDER_DATE, ORDER_TS, POLICY, UNITS, XSD, write_fixture

from coa_metric_graph.measure_runtime import execute_measure

BUYERS = {"segment": "buyers"}
QD2 = ("refused", "execution", "invalid_measure_value", None)


def row(predicate: str, literal: str, datatype: str) -> list[dict[str, str]]:
    return [{"predicate": predicate, "literal": literal, "datatype": XSD + datatype}]


def answer(tmp_path: Path, variant: str, metric: dict[str, object], policy: dict[str, object] | None = None) -> object:
    catalog = copy.deepcopy(MEASURES)
    catalog["measures"]["probe"] = metric  # type: ignore[index]
    declared = {**POLICY, UNITS: {"functional": True, "datatypes": [XSD + "integer"]},
                ORDER_DATE: {"functional": True, "datatypes": [XSD + "date"]},
                ORDER_TS: {"functional": True, "datatypes": [XSD + "dateTime"]},
                FLAG: {"functional": True, "datatypes": [XSD + "boolean"]}, **(policy or {})}  # fmt: skip
    paths = write_fixture(
        tmp_path, variant, measures=catalog, policy=declared, extra_predicates=(ORDER_DATE, ORDER_TS, FLAG)
    )
    result = execute_measure(*paths, {"segments": [BUYERS], "metrics": ["probe"]})
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"], result.get("pending"))
    return result["value"]


SUM = MEASURES["measures"]["sum_amount"]  # type: ignore[index]
COUNT = MEASURES["measures"]["order_count"]  # type: ignore[index]


@pytest.mark.parametrize(
    ("variant", "metric", "policy", "expected"),
    [
        ("FM", {**SUM, "filters": row(AMOUNT, "50", "integer")}, None, "50.00"),  # declared decimal: by value
        ("UNITS_CLEAN", {**SUM, "filters": row(UNITS, "3.0", "decimal")}, None, "100.00"),  # declared integer
        ("FM", {**COUNT, "filters": row(AMOUNT, "5.0E1", "double")}, None, 1),
        ("AMOUNT_INT50", {**SUM, "filters": row(AMOUNT, "50.00", "decimal")},
         {AMOUNT: {"functional": True, "datatypes": [XSD + "decimal", XSD + "integer"]}}, "100.00"),  # O2 + O9
    ],
)  # fmt: skip
def test_e1_a_row_filter_is_checked_against_the_declared_datatypes(
    tmp_path: Path, variant: str, metric: dict[str, object], policy: dict[str, object] | None, expected: object
) -> None:
    assert answer(tmp_path, variant, metric, policy) == expected


@pytest.mark.parametrize(
    ("variant", "metric", "expected"),
    [
        ("TIMES", {**SUM, "filters": row(ORDER_DATE, "2026-04-01", "date")}, "50.00"),  # O2
        ("TIMES_BAD_DATE_FACT", {**SUM, "filters": row(ORDER_DATE, "2026-04-01", "date")}, QD2),  # 2026-13-45
        ("FLAGS_CLEAN", {**SUM, "filters": row(FLAG, "true", "boolean")}, "100.00"),  # O1
        ("FLAGS", {**SUM, "filters": row(FLAG, "true", "boolean")}, QD2),  # O3 "maybe"
    ],
)
def test_e2_ill_typed_dates_and_booleans_refuse_instead_of_dropping(
    tmp_path: Path, variant: str, metric: dict[str, object], expected: object
) -> None:
    assert answer(tmp_path, variant, metric) == expected


def test_e2_an_unsupported_row_filter_datatype_is_refused_at_load(tmp_path: Path) -> None:
    result = answer(tmp_path, "FM", {**SUM, "filters": row(AMOUNT, "2026", "gYear")})
    assert result == ("refused", "definition", "bad_definition", None)


@pytest.mark.parametrize(
    "metric",
    [
        {**COUNT, "filters": row(AMOUNT, "50", "string")},  # a fixed-object triple that can never match a decimal
        {**COUNT, "filters": row(AMOUNT, "2026-04-01", "date")},  # a comparison that errors on every decimal
        {**SUM, "filters": row(ORDER_DATE, "5", "decimal")},
        {**SUM, "filters": row(FLAG, "1", "integer")},
    ],
)
def test_e1_a_literal_outside_the_declared_datatypes_is_refused(tmp_path: Path, metric: dict[str, object]) -> None:
    assert answer(tmp_path, "TIMES", metric) == ("refused", "composition", "invalid_type", None)


O1_TS = row(ORDER_TS, "2026-03-31T23:30:00Z", "dateTime")


@pytest.mark.parametrize(
    ("variant", "expected"),
    [("TIMES", "100.00"), ("TIMES_TS_DAY30", QD2), ("TIMES_TS_HOUR25", QD2), ("TIMES_TS_MONTH13", QD2)],
)
def test_ep3_g2_an_impossible_stored_datetime_refuses_under_a_datetime_row_filter(
    tmp_path: Path, variant: str, expected: object
) -> None:
    assert answer(tmp_path, variant, {**SUM, "filters": O1_TS}) == expected  # O3 holds the impossible value


@pytest.mark.parametrize("extra", ["dateTimeStamp", "gYear", "time"])
def test_ep3_g1_a_compared_field_declaring_an_unchecked_datatype_is_refused(tmp_path: Path, extra: str) -> None:
    declared = {ORDER_TS: {"functional": True, "datatypes": [XSD + "dateTime", XSD + extra]}}
    expected = ("refused", "composition", "unsupported_feature", None)
    assert answer(tmp_path, "TIMES", {**SUM, "filters": O1_TS}, declared) == expected
