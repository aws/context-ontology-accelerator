# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The SQL affinity demo answers the console flow with what ``data.json`` says.

``affinity_sql.py`` (beside this test) turns the affinity fixture's synthetic rows into SQL tables and a governed
catalog for a Glue source on Athena. Here the catalog goes through the governed importer and the handler, and the tables
sit in an in-memory SQL engine. Each expected value is computed in plain Python from ``data.json``; these are the values
the deployed smoke test checks.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
from collections import Counter
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import import_namespace
from coa_common.governed_model.sources import source_from_record
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_handler import ROUTE, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

REPO = Path(__file__).resolve().parents[4]
DATA_JSON = REPO / "packages" / "metric-graph" / "tests" / "fixtures" / "affinity" / "data.json"
if not DATA_JSON.exists():
    pytest.skip(f"{DATA_JSON} is not in the public mirror", allow_module_level=True)
MODULE = Path(__file__).resolve().parent / "affinity_sql.py"
NAMESPACE = "N1"  # the namespace _Sources serves
SOURCE = {"sourceId": "affinity_sql", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}
ID = "https://example.test/affinity/id/"


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("affinity_sql", MODULE)
    assert spec is not None and spec.loader is not None, MODULE
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DATA: dict[str, Any] = json.loads(DATA_JSON.read_text())


def _score(row: dict[str, Any], kind: str, target: str) -> Decimal | None:
    value = row["scores"].get(kind, {}).get(target)
    return None if value is None else Decimal(value)


def _above(kind: str, target: str, threshold: str) -> set[str]:
    return {h for h, row in DATA.items() if (s := _score(row, kind, target)) is not None and s > Decimal(threshold)}


def _condition(kind: str, target: str, threshold: str, *, exclude: bool = False) -> dict[str, Any]:
    params = {kind: f"{ID}{kind}/{target}", "minScore": float(Decimal(threshold))}
    segment = {"segment": f"{kind}Affinity", "params": params}
    return {**segment, "polarity": "exclude"} if exclude else segment


YOUTUBE_08 = _condition("app", "youtube", "0.8")
FLOW: dict[str, tuple[dict[str, Any], Any]] = {
    "single": ({"segments": [YOUTUBE_08]}, len(_above("app", "youtube", "0.8"))),
    "and": (
        {
            "segments": [YOUTUBE_08, _condition("brand", "chatgpt_ad", "0.0"), _condition("app", "youtube_tv", "0.8")],
            "segmentLogic": "AND",
        },
        len(
            _above("app", "youtube", "0.8") & _above("brand", "chatgpt_ad", "0.0") & _above("app", "youtube_tv", "0.8")
        ),
    ),
    "or": (
        {
            "segments": [_condition("network", "sportsnet", "0.7"), _condition("genre", "sports", "0.9")],
            "segmentLogic": "OR",
        },
        len(_above("network", "sportsnet", "0.7") | _above("genre", "sports", "0.9")),
    ),
    "not": (
        {"segments": [YOUTUBE_08, _condition("app", "youtube_tv", "0.8", exclude=True)], "segmentLogic": "AND"},
        len(_above("app", "youtube", "0.8") - _above("app", "youtube_tv", "0.8")),
    ),
    "threshold": ({"segments": [_condition("app", "youtube", "0.5")]}, len(_above("app", "youtube", "0.5"))),
}
BY_DMA = {
    "segments": [_condition("app", "youtube", "0.5"), _condition("genre", "sports", "0.5")],
    "segmentLogic": "AND",
    "groupBy": [{"field": "households.dma"}],
}


def _expected_by_dma() -> dict[str, int]:
    members = _above("app", "youtube", "0.5") & _above("genre", "sports", "0.5")
    return dict(Counter(DATA[h]["dma"] for h in members))


class _SqliteAthena:
    """The demo tables in an in-memory SQL engine; reports string cells with Athena's column types."""

    def __init__(self, tables: dict[str, list[list[str]]]) -> None:
        self.db = sqlite3.connect(":memory:")
        for name, rows in tables.items():
            header, *body = rows
            columns = ", ".join(f"{c} NUMERIC" if c == "score" else f"{c} TEXT" for c in header)
            self.db.execute(f"CREATE TABLE {name} ({columns})")
            self.db.executemany(f"INSERT INTO {name} VALUES ({', '.join('?' * len(header))})", body)
        self.statements: list[str] = []

    async def execute(self, sql: str, **_: Any) -> QueryResult:
        self.statements.append(sql)
        runnable = re.sub(r"CAST\(([^()]+) AS DECIMAL\(\d+, ?\d+\)\)", r"CAST(\1 AS REAL)", sql)
        cursor = self.db.execute(_without_grouping_sets(re.sub(r"\bTRUE\b", "1", runnable)))
        columns = [c[0] for c in cursor.description]
        rows = [{c: None if v is None else str(v) for c, v in zip(columns, r, strict=True)} for r in cursor.fetchall()]
        types = {c: "bigint" if c.endswith("count") or c == "is_total" else "varchar" for c in columns}
        return QueryResult(rows=rows, columns=columns, row_count=len(rows), truncated=False, column_types=types)


GROUPED = re.compile(
    r"SELECT GROUPING\((?P<key>[\w.]+)\) AS is_total, (?P=key) AS group_key, (?P<cells>.*?)\n(?P<body>FROM .*?)\n"
    r"GROUP BY GROUPING SETS \(\((?P=key)\), \(\)\)\n(?P<tail>ORDER BY .*)",
    re.S,
)


def _without_grouping_sets(sql: str) -> str:
    """The engine here has no GROUPING SETS: the per-key groups and the total as one UNION ALL, same columns."""
    found = GROUPED.fullmatch(sql)
    if found is None:
        return sql
    key, cells, body, tail = found["key"], found["cells"], found["body"], found["tail"]
    groups = f"SELECT 0 AS is_total, {key} AS group_key, {cells} {body} GROUP BY {key}"
    return f"SELECT * FROM ({groups} UNION ALL SELECT 1, NULL, {cells} {body}) {tail}"


def _answer(call: dict[str, Any], *, compile_only: bool = False) -> tuple[dict[str, Any], _SqliteAthena]:
    module = _module()
    data = module.load_data(DATA_JSON)
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore([NAMESPACE]), require_segment_semantics=True)
    catalog.register_source(NAMESPACE, source_from_record(SOURCE))
    report = import_namespace(catalog, NAMESPACE, module.catalog(data, SOURCE["sourceId"]), principal="test")
    assert not report.get("refused"), report
    engine = _SqliteAthena(module.tables(data))
    request = {"entity": "household", **call}
    if "read" not in request:
        request.setdefault("metrics", ["member_count"])  # the Evaluate panel's shape
    body = json.dumps(request)
    event = {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": NAMESPACE}, "body": body}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({SOURCE["sourceId"]: SOURCE})),
        patch.object(evaluate_metrics, "_query_executor", return_value=engine),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        handle = evaluate_metrics.compile_handler if compile_only else evaluate_metrics.handler
        response = handle(event, None)
    assert response["statusCode"] == 200, response
    return json.loads(response["body"]), engine


def test_the_tables_hold_every_row_of_the_declared_data() -> None:
    tables = _module().tables(_module().load_data(DATA_JSON))
    assert len(tables["households"]) - 1 == len(DATA) == 40
    for kind in ("app", "brand", "genre", "network"):
        expected = sum(len(row["scores"].get(kind, {})) for row in DATA.values())
        assert len(tables[f"{kind}_scores"]) - 1 == expected


def test_a_changed_data_file_is_refused(tmp_path: Path) -> None:
    changed = tmp_path / "data.json"
    changed.write_bytes(DATA_JSON.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="not the reviewed"):
        _module().load_data(changed)


@pytest.mark.parametrize("name", sorted(FLOW))
def test_each_flow_question_counts_what_the_data_says(name: str) -> None:
    call, expected = FLOW[name]
    answer, engine = _answer(call)
    assert (answer["status"], answer["value"], len(engine.statements)) == ("ok", expected, 1), answer
    assert answer["query"] == engine.statements[0] and answer["query"].lstrip().upper().startswith(("SELECT", "WITH"))


def test_grouping_by_dma_counts_each_dma() -> None:
    answer, _ = _answer(BY_DMA)
    assert answer["status"] == "ok", answer
    assert {g["key"]: int(g["value"]) for g in answer["groups"]} == _expected_by_dma()


def test_nine_conditions_are_refused_typed_before_any_query() -> None:
    answer, engine = _answer({"segments": [YOUTUBE_08] * 9})
    assert (answer["status"], answer["code"], answer["answerExecutions"], engine.statements) == (
        "refused",
        "unsupported_composition",
        0,
        [],
    )


def test_the_expected_values_match_the_published_demo() -> None:
    """The graph demo's numbers for the calls the two demos share: the SQL demo gives the same answers."""
    assert FLOW["single"][1] == 9 and FLOW["and"][1] == 4 and FLOW["or"][1] == 15
    assert _expected_by_dma() == {"Hill Country": 1, "Lakeside": 2, "Metro East": 1, "Metro West": 2}
