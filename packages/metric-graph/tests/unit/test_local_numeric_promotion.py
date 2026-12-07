# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The local engine compares a decimal with a double as SPARQL 1.1 does, and as Neptune does: both as doubles.

A segment's threshold is bound as an xsd:decimal; a graph may store the compared value as an xsd:double. RDFLib
compares the two exactly in Python, so the stored double 0.8 (0.8000000000000000444...) is "greater than" the
decimal 0.8 and equal to nothing. SPARQL 1.1 promotes the decimal to a double first, so 0.8 > 0.8 is false and
0.8 = 0.8 is true, on Neptune and here alike.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coa_metric_graph.measure_operation import real_measure_operation
from coa_metric_graph.runtime import real_query_operation

pytestmark = pytest.mark.unit

_DOUBLE = "http://www.w3.org/2001/XMLSchema#double"
_DECIMAL = "http://www.w3.org/2001/XMLSchema#decimal"


def _graph(tmp_path: Path) -> str:
    path = tmp_path / "graph.trig"
    path.write_text(
        "<http://e/g> {\n"
        f'  <http://e/h1> <http://e/score> "0.8"^^<{_DOUBLE}> .\n'
        f'  <http://e/h2> <http://e/score> "0.9"^^<{_DOUBLE}> .\n'
        "}\n"
    )
    return str(path)


def _query(op: str) -> str:
    return (
        f'SELECT ?h WHERE {{ GRAPH ?g {{ ?h <http://e/score> ?s }} FILTER (?s {op} "0.8"^^<{_DECIMAL}>) }} ORDER BY ?h'
    )


@pytest.mark.parametrize(
    ("op", "expected"), [(">", ["http://e/h2"]), ("=", ["http://e/h1"]), (">=", ["http://e/h1", "http://e/h2"])]
)
def test_a_decimal_threshold_against_stored_doubles_compares_as_doubles(
    tmp_path: Path, op: str, expected: list[str]
) -> None:
    path = _graph(tmp_path)
    rows = real_query_operation(path, _query(op))
    measured = real_measure_operation(path, _query(op))
    assert [row[0].value for row in rows.rows] == expected
    assert [row[0].value for row in measured.rows] == expected


_INTEGER = "http://www.w3.org/2001/XMLSchema#integer"
_FLOAT = "http://www.w3.org/2001/XMLSchema#float"


def _pair(tmp_path: Path, stored: str, datatype: str) -> str:
    path = tmp_path / "pair.trig"
    path.write_text(f'<http://e/g> {{ <http://e/h> <http://e/v> "{stored}"^^<{datatype}> . }}\n')
    return str(path)


@pytest.mark.parametrize(
    ("stored", "stored_type", "op", "literal", "literal_type", "matches"),
    [
        # integer vs double: the integer is promoted to a double, so 2^53 + 1 equals the double 2^53
        ("9007199254740993", _INTEGER, "=", "9007199254740992", _DOUBLE, True),
        ("9007199254740993", _INTEGER, ">", "9007199254740992", _DOUBLE, False),
        # float vs double: the float is promoted to a double, so float 0.1 equals the double of float32(0.1)
        ("0.1", _FLOAT, "=", "0.100000001490116119384765625", _DOUBLE, True),
        # decimal vs float: the decimal is promoted to a float
        ("0.1", _DECIMAL, "=", "0.1", _FLOAT, True),
    ],
)
def test_every_numeric_pair_is_promoted_as_sparql_does(
    tmp_path: Path, stored: str, stored_type: str, op: str, literal: str, literal_type: str, matches: bool
) -> None:
    path = _pair(tmp_path, stored, stored_type)
    query = f'SELECT ?h WHERE {{ GRAPH ?g {{ ?h <http://e/v> ?v }} FILTER (?v {op} "{literal}"^^<{literal_type}>) }}'
    assert bool(real_query_operation(path, query).rows) is matches


@pytest.mark.parametrize(("threshold", "datatype"), [("0.5e0", _DOUBLE), ("0.5", _FLOAT)])
def test_an_integer_beyond_the_double_range_promotes_to_infinity(tmp_path: Path, threshold: str, datatype: str) -> None:
    """SPARQL 1.1 promotes the integer to a double (or float): 10^400 is +INF there, so it compares, never raises."""
    path = tmp_path / "graph.trig"
    path.write_text(
        "<http://e/g> {\n"
        f'  <http://e/big> <http://e/v> "{10**400}"^^<{_INTEGER}> .\n'
        f'  <http://e/neg> <http://e/v> "-{10**400}"^^<{_INTEGER}> .\n'
        f'  <http://e/one> <http://e/v> "1"^^<{_INTEGER}> .\n'
        "}\n"
    )
    query = (
        f'SELECT ?h WHERE {{ GRAPH ?g {{ ?h <http://e/v> ?v }} FILTER (?v > "{threshold}"^^<{datatype}>) }} ORDER BY ?h'
    )
    assert [row[0].value for row in real_query_operation(str(path), query).rows] == ["http://e/big", "http://e/one"]


@pytest.mark.parametrize(
    ("literal", "matches"),
    [
        ("3.4028235E38", True),  # the largest xsd:float (float32 max), finite: the double 1e39 is greater
        ("3.4028236E38", False),  # past float32 max by more than half a step: +INF, which no double exceeds
    ],
)
def test_a_float_rounds_to_float32_at_the_top_of_its_range(tmp_path: Path, literal: str, matches: bool) -> None:
    path = _pair(tmp_path, "1e39", _DOUBLE)
    query = f'SELECT ?h WHERE {{ GRAPH ?g {{ ?h <http://e/v> ?v }} FILTER (?v > "{literal}"^^<{_FLOAT}>) }}'
    assert bool(real_query_operation(path, query).rows) is matches
