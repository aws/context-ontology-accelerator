# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SEG-NEW-1: an excluded segment is NOT EXISTS correlated only on the member, alike on both routes.

On the SQL and SPARQL twins of the affinity catalog, YouTube above 0.5 AND NOT the ChatGPT ad above 0.0 counts what
``data.json`` says on both. The SQL statement's NOT EXISTS subquery refers to the outer row only through the entity
key; the SPARQL query's FILTER NOT EXISTS shares only ``?member`` with the rest. A graph source that declares no
closed member universe (no ``memberClass``) must refuse, typed, with 0 executions, as the graph route requires a member
class.
"""

from __future__ import annotations

import json
import re
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

from .test_evaluate_metrics_boundaries import AFFINITY, DATA
from .test_evaluate_metrics_language_neutral import BODIES, CHATGPT_AD, YOUTUBE, _graph, _sql

pytestmark = [
    pytest.mark.unit,
]

CALL = {**BODIES["count"], "segments": [YOUTUBE, {**CHATGPT_AD, "polarity": "exclude"}], "segmentLogic": "AND"}


def _expected() -> int:
    def score(row: dict[str, object], kind: str, target: str) -> Decimal | None:
        value = row["scores"].get(kind, {}).get(target)  # type: ignore[attr-defined]
        return None if value is None else Decimal(value)

    hits = 0
    for row in DATA.values():
        youtube, ad = score(row, "app", "youtube"), score(row, "brand", "chatgpt_ad")
        hits += youtube is not None and youtube > Decimal("0.5") and not (ad is not None and ad > 0)
    return hits


def test_an_exclusion_counts_the_same_members_on_both_routes(tmp_path: Path) -> None:
    (_, sql), (_, graph) = _sql(json.dumps(CALL)), _graph(tmp_path, json.dumps(CALL))
    assert (sql["status"], sql["value"]) == (graph["status"], graph["value"]) == ("ok", _expected()), (sql, graph)
    assert 0 < _expected() < len(DATA)


def test_the_sql_not_exists_is_correlated_only_on_the_entity_key() -> None:
    query = _sql(json.dumps(CALL))[1]["query"]
    inner = re.search(r"NOT EXISTS \((SELECT 1 FROM \w+ (\w+) WHERE .*?)\)\s*$", query, re.S)
    assert inner is not None, query
    assert re.findall(r"\bf\.(\w+)", inner.group(1)) == ["household_id"], inner.group(1)
    assert f"{inner.group(2)}.household_id = f.household_id" in inner.group(1)


def test_the_sparql_filter_not_exists_shares_only_the_member(tmp_path: Path) -> None:
    query = _graph(tmp_path, json.dumps(CALL))[1]["query"]
    inner = re.search(r"FILTER NOT EXISTS \{(.*?)\}\n", query, re.S)
    assert inner is not None, query
    outer = set(re.findall(r"\?\w+", query.replace(inner.group(1), "")))
    assert set(re.findall(r"\?\w+", inner.group(1))) & outer == {"?member"}


def test_a_graph_source_without_a_closed_member_universe_refuses(tmp_path: Path) -> None:
    folder = tmp_path / "no_member_class"
    shutil.copytree(AFFINITY, folder)
    measures = json.loads((folder / "measures.json").read_text())
    del measures["memberClass"]
    (folder / "measures.json").write_text(json.dumps(measures))
    _, answer = _graph(tmp_path, json.dumps(CALL), folder)
    assert (answer["status"], answer["answerExecutions"]) == ("refused", 0), answer
