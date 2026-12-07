# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A metric's own typed row filter compares by value with its declared datatype: amount =
"50.00"^^xsd:decimal answers on clean data, and an ill-typed stored value still refuses QD-2."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from measure_support import AMOUNT, MEASURES, POLICY, UNITS, XSD, write_fixture

from coa_metric_graph.measure_filters import fixed_term
from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.models import AdmissionError

BUYERS = {"segment": "buyers"}
QD2 = ("refused", "execution", "invalid_measure_value", None)


def catalog() -> dict[str, object]:
    value = copy.deepcopy(MEASURES)
    measures = value["measures"]
    assert isinstance(measures, dict)
    measures["sum_amt50"] = {**measures["sum_amount"], "filters": [{"predicate": AMOUNT, "literal": "50.00",
                                                                    "datatype": XSD + "decimal"}]}  # fmt: skip
    measures["cnt_amt50"] = {**measures["order_count"], "filters": [{"predicate": AMOUNT, "literal": "50.0",
                                                                    "datatype": XSD + "decimal"}]}  # fmt: skip
    measures["sum_units3"] = {**measures["sum_amount"], "filters": [{"predicate": UNITS, "literal": "3",
                                                                     "datatype": XSD + "integer"}]}  # fmt: skip
    return value


def answer(tmp_path: Path, variant: str, metric: str) -> object:
    policy = {**POLICY, UNITS: {"functional": True, "datatypes": [XSD + "integer"]}}
    result = execute_measure(*write_fixture(tmp_path, variant, measures=catalog(), policy=policy),
                             {"segments": [BUYERS], "metrics": [metric]})  # fmt: skip
    if result["status"] != "ok":
        return (result["status"], result["stage"], result["code"], result.get("pending"))
    return result["value"]


@pytest.mark.parametrize(
    ("variant", "metric", "expected"),
    [
        ("FM", "sum_amt50", "50.00"),  # O2
        ("FM", "cnt_amt50", 1),  # 50.0 matches 50.00 by value
        ("UNITS_CLEAN", "sum_units3", "100.00"),  # O1 has 3 units
        ("UNITS", "sum_units3", QD2),  # O3's "1.5"^^xsd:integer is ill-typed: refused, not dropped
        ("ILL_TYPED", "cnt_amt50", QD2),  # an ill-typed amount is never matched or dropped silently
    ],
)
def test_a_typed_row_filter_compares_by_value(tmp_path: Path, variant: str, metric: str, expected: object) -> None:
    assert answer(tmp_path, variant, metric) == expected


@pytest.mark.parametrize(
    ("predicate", "literal", "datatype"), [(AMOUNT, "fifty", "decimal"), (UNITS, "1.5", "integer")]
)
def test_a_row_filter_literal_that_is_not_of_its_datatype_is_refused_at_load(
    tmp_path: Path, predicate: str, literal: str, datatype: str
) -> None:
    """'fifty'^^xsd:decimal used to load and answer 0; a literal outside its datatype is a definition refusal."""
    value = catalog()
    measures = value["measures"]
    assert isinstance(measures, dict)
    measures["sum_bad"] = {**measures["sum_amount"], "filters": [{"predicate": predicate, "literal": literal,
                                                                  "datatype": XSD + datatype}]}  # fmt: skip
    policy = {**POLICY, UNITS: {"functional": True, "datatypes": [XSD + "integer"]}}
    result = execute_measure(*write_fixture(tmp_path, "FM", measures=value, policy=policy),
                             {"segments": [BUYERS], "metrics": ["sum_bad"]})  # fmt: skip
    assert (result["status"], result.get("stage"), result.get("code")) == ("refused", "definition", "bad_definition")


@pytest.mark.parametrize(
    ("literal", "datatype"),
    [
        ("\u0665\u0660", "integer"),  # Arabic-Indic 50
        ("\uff15\uff10", "integer"),  # fullwidth 50
        ("\u0661.\u0665", "decimal"),  # Arabic-Indic 1.5
        ("\u0661e3", "double"),
        ("\u0967\u0966", "float"),  # Devanagari 10
    ],
)
def test_a_numeric_row_filter_literal_in_non_ascii_digits_is_refused(literal: str, datatype: str) -> None:
    """rdflib reads '\u0665\u0660'^^xsd:integer as 50 while Neptune treats it as ill-typed; XSD digits are 0-9."""
    with pytest.raises(AdmissionError, match="is not of its datatype"):
        fixed_term({"literal": literal, "datatype": XSD + datatype})


@pytest.mark.parametrize(("literal", "datatype"), [("50", "integer"), ("-1.5", "decimal"), ("1E3", "double")])
def test_a_numeric_row_filter_literal_in_ascii_digits_loads(literal: str, datatype: str) -> None:
    assert fixed_term({"literal": literal, "datatype": XSD + datatype}).literal == literal


@pytest.mark.parametrize(
    ("literal", "datatype"),
    [
        ("maybe", "boolean"),
        ("TRUE", "boolean"),
        ("2026-13-45", "date"),
        ("2026-02-29", "date"),  # 2026 is not a leap year
        ("not-a-date", "date"),
        ("2026-1-05", "date"),
        ("yesterday", "dateTime"),
        ("2026-10-31", "dateTime"),  # a date, not a dateTime
        ("2026-10-31T25:00:00", "dateTime"),
        ("2026-10-31T12:60:00Z", "dateTime"),
        ("2026-10-31T12:00:00+15:00", "dateTime"),
    ],
)
def test_a_date_or_boolean_row_filter_literal_outside_its_datatype_is_refused(literal: str, datatype: str) -> None:
    """'maybe'^^xsd:boolean used to load, and rdflib reads it as false."""
    with pytest.raises(AdmissionError, match="is not of its datatype"):
        fixed_term({"literal": literal, "datatype": XSD + datatype})


@pytest.mark.parametrize(
    ("literal", "datatype"),
    [
        ("true", "boolean"),
        ("0", "boolean"),
        ("2024-02-29", "date"),
        ("2026-10-31Z", "date"),
        ("-0044-03-15", "date"),
        ("2026-10-31T23:59:59.5", "dateTime"),
        ("2026-10-31T24:00:00", "dateTime"),
        ("2026-10-31T12:00:00-05:00", "dateTime"),
    ],
)
def test_a_date_or_boolean_row_filter_literal_of_its_datatype_loads(literal: str, datatype: str) -> None:
    assert fixed_term({"literal": literal, "datatype": XSD + datatype}).literal == literal
