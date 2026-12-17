# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Query parses and translations are cached by text and shared, so no caller may change one it was handed."""

from __future__ import annotations

from pathlib import Path

import pytest
from local_graph_fix import local_graph_fix  # noqa: F401 - the fixture
from measure_support import interest, request, write_fixture
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.parser import parseQuery

from coa_metric_graph.measure_runtime import execute_measure
from coa_metric_graph.sparql_parsing import parse_query, translated_query

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("local_graph_fix")]

BUYERS = {"segment": "buyers"}


@pytest.mark.parametrize("group_by", [None, "region"])
def test_a_measure_read_leaves_its_cached_parse_and_translation_as_a_fresh_parse_gives(
    tmp_path: Path, group_by: str | None
) -> None:
    files = write_fixture(tmp_path)
    read = request("sum_amount", interest(), BUYERS, group_by=group_by)
    first = execute_measure(*files, read, anchor=True)
    again = execute_measure(*files, read, anchor=True)
    assert again == first
    query = str(first["query"])
    assert repr(parse_query(query)) == repr(parseQuery(query))
    assert str(translated_query(query).algebra) == str(translateQuery(parseQuery(query)).algebra)
