# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Declared-comparison boundary tests through the handler on both backends: exactly at the threshold, 0, and absent.

Each affinity segment declares strict ``>`` and ``absence: no_row_or_edge`` (the SQL catalog here, and the
affinity fixture's demo_catalog.json for the graph route). The oracle is computed in plain
Python from the affinity demo's ``data.json``: a household counts only when it has a score for the target and
that score is strictly above the threshold. The data holds every boundary: YouTube scores of exactly 0.80,
a ChatGPT-ad score of exactly 0.00, and households with no score at all. The graph route answers on the
demo's RDF data with the graph runtime; the SQL route answers on the same
data in an in-memory SQL engine.
"""

from __future__ import annotations

import json
import re
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics import governed_store
from coa_metrics.api import evaluate_metrics
from coa_metrics.demo_catalog import LocalSources, load_demo_catalog
from coa_serve.clients.base import QueryResult
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_evaluate_metrics_handler import PG_ITEM, ROUTE, _Sources
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

AFFINITY = Path(__file__).resolve().parent / "fixtures" / "affinity_demo"
DATA_JSON = Path(__file__).resolve().parents[4] / "packages/metric-graph/tests/fixtures/affinity/data.json"
if not DATA_JSON.exists():
    pytest.skip(f"{DATA_JSON} is not in the public mirror", allow_module_level=True)
DATA: dict[str, Any] = json.loads(DATA_JSON.read_text())
ID = "https://example.test/affinity/id/"
CASES = [
    ("app", "youtube", "0.8"),
    ("app", "youtube", "0"),
    ("brand", "chatgpt_ad", "0.0"),
    ("brand", "chatgpt_ad", "0.35"),
]


def _expected(kind: str, target: str, threshold: str) -> int:
    """Households with a score for the target strictly above the threshold; no score is not a member."""
    scores = [h["scores"].get(kind, {}).get(target) for h in DATA.values()]
    return sum(1 for s in scores if s is not None and Decimal(s) > Decimal(threshold))


def test_the_data_holds_every_boundary() -> None:
    youtube = [h["scores"]["app"].get("youtube") for h in DATA.values()]
    ad = [h["scores"]["brand"].get("chatgpt_ad") for h in DATA.values()]
    assert "0.80" in youtube and None in youtube
    assert any(s is not None and Decimal(s) == 0 for s in ad) and None in ad


def _call(kind: str, target: str, threshold: str) -> dict[str, Any]:
    params = {kind: f"{ID}{kind}/{target}", "minScore": Decimal(threshold)}
    return {"entity": "household", "segments": [{"segment": f"{kind}Affinity", "params": params}], "read": "count"}


def _body(call: dict[str, Any]) -> str:
    def number(value: Any) -> Any:
        if isinstance(value, Decimal):
            return float(value)
        raise TypeError(value)

    text = json.dumps(call, default=number)
    for _kind, _target, threshold in CASES:  # keep the threshold's exact decimal spelling on the wire
        text = text.replace(f'"minScore": {float(Decimal(threshold))}', f'"minScore": {threshold}')
    return text


def _event(call: dict[str, Any]) -> dict[str, Any]:
    return {"httpMethod": "POST", "resource": ROUTE, "pathParameters": {"namespaceId": "N1"}, "body": _body(call)}


@pytest.mark.parametrize(("kind", "target", "threshold"), CASES)
def test_the_graph_route_counts_strictly_above_and_never_the_absent(
    tmp_path: Path, kind: str, target: str, threshold: str
) -> None:
    load_demo_catalog("N1", AFFINITY / "demo_catalog.json", LocalSources())
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    manifest = tmp_path / "demo.json"
    manifest.write_text(json.dumps({"namespaces": {"N1": {k: str(AFFINITY / v) for k, v in files.items()}}}))
    graph_item = {"sourceId": "affinity_graph", "sourceSubType": "RDF_SPARQL"}
    with (
        patch.dict("os.environ", {"COA_DEMO_GRAPH_CATALOG": str(manifest), "COA_LOCAL_DEMO": "1"}, clear=False),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"affinity_graph": graph_item})),
    ):
        body = json.loads(evaluate_metrics.handler(_event(_call(kind, target, threshold)), None)["body"])
    assert (body.get("status"), body.get("value")) == ("ok", _expected(kind, target, threshold)), body


class _SqliteExecutor:
    """The affinity data as SQL rows; runs the one compiled statement the seam submits."""

    def __init__(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE households (household_id TEXT PRIMARY KEY, dma TEXT)")
        self.db.execute("CREATE TABLE scores (household_id TEXT, kind TEXT, target TEXT, score NUMERIC)")
        for household, row in DATA.items():
            self.db.execute("INSERT INTO households VALUES (?, ?)", (f"{ID}hh/{household}", row["dma"]))
            for kind, targets in row["scores"].items():
                for target, score in targets.items():
                    values = (f"{ID}hh/{household}", kind, f"{ID}{kind}/{target}", score)
                    self.db.execute("INSERT INTO scores VALUES (?, ?, ?, ?)", values)
        self.statements: list[str] = []

    async def execute(self, sql: str, **_: Any) -> QueryResult:
        self.statements.append(sql)
        cursor = self.db.execute(re.sub(r"\bTRUE\b", "1", sql))
        columns = [c[0] for c in cursor.description]
        rows = [dict(zip(columns, r, strict=True)) for r in cursor.fetchall()]
        return QueryResult(rows=rows, columns=columns, row_count=len(rows), truncated=False)


def _sql_catalog(*, dma_filterable: bool = False) -> None:
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=True)
    dma = {"name": "dma", "datatype": "string"} | ({"filterable": True} if dma_filterable else {})
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "households",
            "source": {"dataSourceId": "S1", "table": "households"},
            "primaryKey": ["household_id"],
            "fields": [{"name": "household_id", "datatype": "string"}, dma],
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "scores",
            "source": {"dataSourceId": "S1", "table": "scores"},
            "primaryKey": ["household_id", "kind", "target"],
            "fields": [
                {"name": "household_id", "datatype": "string"},
                {"name": "kind", "datatype": "string"},
                {"name": "target", "datatype": "string"},
                {"name": "score", "datatype": "decimal"},
            ],
        },
    )
    catalog.create_relationship(
        "N1",
        {
            "name": "scores_to_households",
            "from": "scores",
            "to": "households",
            "cardinality": "MANY_TO_ONE",
            "fromColumns": ["household_id"],
            "toColumns": ["household_id"],
        },
    )
    catalog.create_entity(
        "N1",
        {"name": "household", "identity": {"kind": "SQL_KEY", "dataset": "households", "key": ["household_id"]}},
    )
    for kind in ("app", "brand"):
        catalog.create_segment(
            "N1",
            {
                "name": f"{kind}Affinity",
                "scope": {"dataset": "scores"},
                "parameters": [
                    {
                        "name": kind,
                        "type": "string" if False else "enum",
                        "allowedValues": _targets(kind),
                        "operator": "=",
                    },
                    {"name": "minScore", "type": "number", "minimum": "0", "maximum": "1", "operator": ">"},
                    {"name": "kind", "type": "enum", "allowedValues": [kind], "default": kind, "operator": "="},
                ],
                "absence": "no_row_or_edge",
                "body": {"sqlText": f"kind = :kind AND target = :{kind} AND score > :minScore"},
            },
        )


def _targets(kind: str) -> list[str]:
    return sorted({f"{ID}{kind}/{t}" for h in DATA.values() for t in h["scores"].get(kind, {})})


@pytest.mark.parametrize(("kind", "target", "threshold"), CASES)
def test_the_sql_route_counts_strictly_above_and_never_the_absent(kind: str, target: str, threshold: str) -> None:
    _sql_catalog()
    executor = _SqliteExecutor()
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        body = json.loads(evaluate_metrics.handler(_event(_call(kind, target, threshold)), None)["body"])
    assert (body["status"], body.get("value"), len(executor.statements)) == (
        "ok",
        _expected(kind, target, threshold),
        1,
    ), (
        body,
        executor.statements,
    )


BELOW = [("app", "youtube", "0.9"), ("brand", "chatgpt_ad", "0.35")]


def _expected_below(kind: str, target: str, threshold: str) -> int:
    """Households with a score strictly below the threshold. Absent-as-0 would wrongly count the absent too."""
    scores = [h["scores"].get(kind, {}).get(target) for h in DATA.values()]
    assert None in scores  # the case can observe absence
    return sum(1 for s in scores if s is not None and Decimal(s) < Decimal(threshold))


def _below_call(kind: str, target: str, threshold: str) -> dict[str, Any]:
    params = {kind: f"{ID}{kind}/{target}", "maxScore": Decimal(threshold)}
    return {"entity": "household", "segments": [{"segment": f"{kind}Below", "params": params}], "read": "count"}


def _below_body(call: dict[str, Any]) -> str:
    text = json.dumps(call, default=lambda v: float(v))
    for _kind, _target, threshold in BELOW:
        text = text.replace(f'"maxScore": {float(Decimal(threshold))}', f'"maxScore": {threshold}')
    return text


def _below_fixture(tmp_path: Path) -> Path:
    """The affinity fixture plus a strict-< segment per kind, in the prototype catalog and the governed one."""
    folder = tmp_path / "affinity_below"
    folder.mkdir()
    for name in ("graph.trig", "measures.json", "sources.json"):
        (folder / name).write_bytes((AFFINITY / name).read_bytes())
    prototype = yaml.safe_load((AFFINITY / "segments.yaml").read_text())
    extension = json.loads(prototype["custom_extensions"][0]["data"])
    catalog = json.loads((AFFINITY / "demo_catalog.json").read_text())
    for kind in ("app", "brand"):
        above = next(m for m in extension["metrics"] if m["name"] == f"{kind}Affinity")
        below = json.loads(
            json.dumps(above).replace("?score > ?minScore", "?score < ?maxScore").replace("minScore", "maxScore")
        )
        extension["metrics"].append({**below, "name": f"{kind}Below"})
        stored = next(d for d in catalog["documents"] if d["key"] == f"{kind}Affinity")
        doc = json.loads(
            json.dumps(stored["document"])
            .replace("?score > ?minScore", "?score < ?maxScore")
            .replace("minScore", "maxScore")
        )
        for p in doc["parameters"]:
            if p["name"] == "maxScore":
                p.update(operator="<", operatorOverride=True)
        catalog["documents"].append(
            {"kind": "segment", "key": f"{kind}Below", "document": {**doc, "name": f"{kind}Below"}}
        )
    prototype["custom_extensions"][0]["data"] = json.dumps(extension)
    (folder / "segments.yaml").write_text(yaml.safe_dump(prototype, sort_keys=False))
    (folder / "demo_catalog.json").write_text(json.dumps(catalog))
    return folder


@pytest.mark.parametrize(("kind", "target", "threshold"), BELOW)
def test_the_graph_route_never_counts_the_absent_below_a_threshold(
    tmp_path: Path, kind: str, target: str, threshold: str
) -> None:
    """Under <, a backend reading absence as 0 would count every absent household."""
    folder = _below_fixture(tmp_path)
    load_demo_catalog("N1", folder / "demo_catalog.json", LocalSources())
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    manifest = tmp_path / "demo.json"
    manifest.write_text(json.dumps({"namespaces": {"N1": {k: str(folder / v) for k, v in files.items()}}}))
    graph_item = {"sourceId": "affinity_graph", "sourceSubType": "RDF_SPARQL"}
    event = {**_event(_call(kind, target, threshold)), "body": _below_body(_below_call(kind, target, threshold))}
    with (
        patch.dict("os.environ", {"COA_DEMO_GRAPH_CATALOG": str(manifest), "COA_LOCAL_DEMO": "1"}, clear=False),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"affinity_graph": graph_item})),
    ):
        body = json.loads(evaluate_metrics.handler(event, None)["body"])
    assert (body.get("status"), body.get("value")) == ("ok", _expected_below(kind, target, threshold)), body


@pytest.mark.parametrize(("kind", "target", "threshold"), BELOW)
def test_the_sql_route_never_counts_the_absent_below_a_threshold(kind: str, target: str, threshold: str) -> None:
    """The same absent households, on the SQL route."""
    _sql_catalog()
    catalog = Catalog(store=governed_store.NeptuneEnvelopeStore(["N1"]), require_segment_semantics=True)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_segment(
        "N1",
        {
            "name": f"{kind}Below",
            "scope": {"dataset": "scores"},
            "parameters": [
                {"name": kind, "type": "enum", "allowedValues": _targets(kind), "operator": "="},
                {"name": "maxScore", "type": "number", "operator": "<", "operatorOverride": True},
                {"name": "kind", "type": "enum", "allowedValues": [kind], "default": kind, "operator": "="},
            ],
            "absence": "no_row_or_edge",
            "body": {"sqlText": f"kind = :kind AND target = :{kind} AND score < :maxScore"},
        },
    )
    executor = _SqliteExecutor()
    event = {**_event(_call(kind, target, threshold)), "body": _below_body(_below_call(kind, target, threshold))}
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources({"S1": PG_ITEM})),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        body = json.loads(evaluate_metrics.handler(event, None)["body"])
    assert (body.get("status"), body.get("value")) == ("ok", _expected_below(kind, target, threshold)), body
