# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The aggregate table: every Trino aggregate as one row of properties, read instead of a rule per function.

The six served aggregates and their graph names are exactly today's; the other rows are listed, not served. A bad
row names its line and is refused at load.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from coa_common.governed_model import aggregates
from coa_common.governed_model.aggregates import AggregateTableError, load_table
from coa_common.governed_model.graph_measures import GRAPH_AGGREGATES
from coa_common.governed_model.metrics import AGGREGATES, NUMERIC_ONLY, AggMeasure, parse_measure_text

pytestmark = pytest.mark.unit

HEADER = "name\ttrino\targs\tinput\tresult\texact\tcombine\tgraph\tserved\n"
ROW = "SUM\tsum\t1\tnumeric\tinput\tyes\tadditive\tSUM\tyes\n"


def test_the_served_rows_are_the_six_aggregates_with_their_graph_names() -> None:
    table = aggregates.TABLE
    assert aggregates.served() == AGGREGATES == {"COUNT", "COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX"}
    assert {name for name in aggregates.served() if table[name].input == "numeric"} == NUMERIC_ONLY
    assert (
        {name: table[name].graph for name in aggregates.served()}
        == GRAPH_AGGREGATES
        == {
            "COUNT": "COUNT_FACTS",
            "COUNT_DISTINCT": "COUNT_DISTINCT",
            "SUM": "SUM",
            "AVG": "AVG",
            "MIN": "MIN",
            "MAX": "MAX",
        }
    )
    assert {"SUM", "AVG"} == NUMERIC_ONLY


@pytest.mark.parametrize(
    "name", ["APPROX_DISTINCT", "APPROX_PERCENTILE", "STDDEV_SAMP", "VAR_POP", "CORR", "COUNT_IF", "MAX_BY"]
)
def test_trino_aggregates_beyond_the_six_are_listed_and_not_served(name: str) -> None:
    row = aggregates.TABLE[name]
    assert not row.served and row.graph is None


def test_approximate_aggregates_are_the_inexact_rows_and_float_statistics_are_exact() -> None:
    inexact = {name for name, row in aggregates.TABLE.items() if not row.exact}
    assert inexact == {name for name in aggregates.TABLE if name.startswith("APPROX_")} | {"NUMERIC_HISTOGRAM"}
    for name in ("STDDEV", "STDDEV_SAMP", "VARIANCE", "CORR", "REGR_SLOPE"):
        assert aggregates.TABLE[name].exact and aggregates.TABLE[name].result == "double"


@pytest.mark.parametrize("name", sorted(AGGREGATES))
def test_every_served_aggregate_parses_as_measure_text(name: str) -> None:
    assert parse_measure_text(f"{name}(orders.amount)") == AggMeasure(name, "orders.amount")


def test_the_trino_spelling_is_the_lower_case_name_except_count_distinct() -> None:
    for name, row in aggregates.TABLE.items():
        assert row.trino == ("count(distinct)" if name == "COUNT_DISTINCT" else name.lower()), name


@pytest.mark.parametrize(
    ("text", "said"),
    [
        (HEADER + ROW + ROW, "line 3: SUM is listed twice"),
        (HEADER + ROW.replace("additive", "magic"), "line 2: combine 'magic'"),
        (HEADER + ROW.replace("\tyes\n", "\n"), "line 2: 8 columns, expected 9"),
        (HEADER + ROW.replace("SUM\tsum", "\tsum"), "line 2: empty name"),
        (HEADER + ROW.replace("\t1\t", "\tone\t"), "line 2: args 'one'"),
        (HEADER + ROW.replace("SUM\tyes\n", "MEDIAN\tyes\n"), "line 2: graph 'MEDIAN'"),
        ("name\ttrino\n" + ROW, "line 1: header"),
        (HEADER + ROW.replace("\t1\t", "\t0\t"), "line 2: args '0'"),
        (HEADER + ROW.replace("\tyes\n", "\tmaybe\n"), "line 2: served 'maybe'"),
        (HEADER + ROW.replace("input\tyes", "input\tsure"), "line 2: exact 'sure'"),
        (HEADER + ROW.replace("numeric", "text"), "line 2: input 'text'"),
        (HEADER + ROW.replace("\tinput\t", "\tfloat\t"), "line 2: result 'float'"),
        ("", "aggregates.tsv: the table is empty"),
        (HEADER + ROW, "aggregates.tsv: exactly one served row must count distinct values"),
    ],
)
def test_a_bad_row_is_refused_naming_its_line(tmp_path: Path, text: str, said: str) -> None:
    path = tmp_path / "aggregates.tsv"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(AggregateTableError, match=said):
        load_table(path)
