# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The SQL fragment path on a demo namespace, with its recorded live fragment definitions.

The four fragment metrics are coa-dev's own, read live on 2026-10-23 (``fixtures/c1_sql_affinity``) and
parsed by the same ``fragment_from_json`` serve uses: ``score > :minScore`` (strict, default 0.5) and an
ENUM target parameter whose allowed values are the demo's IRIs. The rows are the graph demo's ``data.json``
laid out by ``affinity_sql.tables``, as coa-dev's Athena tables hold them. The value index is serve's own
``SqlValueIndex``, reading those rows; answers run on sqlite (the composed Trino SQL transpiled).
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import sqlglot
from coa_serve.tier1 import fragment_serve
from coa_serve.tier1.metric_types import MetricDefinition, fragment_from_json
from coa_serve.tier1.value_index import SqlValueIndex, build_resolver

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[4]
_DATA = _REPO / "packages" / "metric-graph" / "tests" / "fixtures" / "affinity" / "data.json"
if not _DATA.exists():
    pytest.skip(f"{_DATA} is not in the public mirror", allow_module_level=True)
_LIVE = Path(__file__).parents[1] / "fixtures" / "c1_sql_affinity" / "bodies-live.json"
_SPEC = importlib.util.spec_from_file_location(
    "affinity_sql", _REPO / "packages" / "metric-service" / "tests" / "unit" / "affinity_sql.py"
)
assert _SPEC is not None and _SPEC.loader is not None
affinity_sql = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(affinity_sql)

_TABLES = affinity_sql.tables(affinity_sql.load_data(_DATA))
_KINDS = affinity_sql.KINDS
_NAMESPACE = "55b0d5f3-72aa-4c02-850f-901ccb2140b0"


def _join(j: dict) -> dict:
    return {"table": j["table"], "alias": j["alias"], "on": j["on"], "relationship": j["relationship"].lower()}


def _storage(wire: dict) -> dict:
    """The stored form of a GET /metrics fragment, as metric-service's fragment_mapping writes it.

    The wire is camelCase with UPPER enums; storage is snake_case with lower-case enums.
    """
    return {
        "member_key": wire["memberKey"],
        "joins": [_join(j) for j in wire.get("joins", [])],
        "filters": [
            {"column": f["column"], "op": f["op"].lower(), "param": f.get("param"), "value": f.get("value")}
            for f in wire.get("filters", [])
        ],
        "parameters": [
            {
                "name": p["name"],
                "type": p["type"].lower(),
                "default": p.get("defaultValue"),
                "minimum": p.get("minimum"),
                "maximum": p.get("maximum"),
                "allowed_values": p.get("allowedValues", []),
                "entity_class": p.get("entityClass", ""),
                "omit_when_negated": bool(p.get("omitWhenNegated")),
            }
            for p in wire.get("parameters", [])
        ],
        "presets": wire.get("presets", {}),
        "dimensions": wire.get("dimensions", {}),
        "dimension_joins": {name: _join(j) for name, j in wire.get("dimensionJoins", {}).items()},
        "subject": wire.get("subject", []),
        "numeric": wire.get("numeric", []),
    }


def _definition(metric: dict) -> MetricDefinition:
    parsed = fragment_from_json(metric["name"], "households", json.dumps(_storage(metric["fragment"])))
    assert parsed is not None, metric["name"]
    space, fragment = parsed
    return MetricDefinition(
        metric_id=metric["name"],
        name=metric["name"],
        namespace=_NAMESPACE,
        data_source_id="affinity_sql",
        source_table="households",
        fragment=fragment,
        member_space=space,
    )


_DEFS = [_definition(m) for m in json.loads(_LIVE.read_text())["metrics"]]

# Each score table's distinct targets, by kind (the stored IRIs).
_VALUES = {kind: {row[1] for row in _TABLES[f"{kind}_scores"][1:]} for kind in _KINDS}

# The questions cover this demo namespace. The Playground's structured flow questions
# samples; the controls are the fallback scenarios that must keep falling through.
S4 = [
    "How many households have a YouTube app affinity above 0.8?",
    "How many households have YouTube above 0.8, a ChatGPT ad affinity above 0, and YouTube TV above 0.8?",
    "How many households have a SportsNet network affinity above 0.7 or a sports genre affinity above 0.9?",
    "How many households have YouTube above 0.8 but not YouTube TV above 0.8?",
    "How many households have a YouTube app affinity above 0.5?",
    "By DMA, how many households have YouTube above 0.5 and a sports genre affinity above 0.5?",
    "How many households match nine YouTube conditions at once? (beyond the engine's composition limit)",
]
C1 = [
    "How many households have YouTube above 0.8?",
    "By DMA, how many households have YouTube above 0.5 and comedy above 0.5 but not news above 0.5?",
    "How many households have YouTube above 0.8 or sports above 0.5 but not news above 0.5?",
]
CONTROLS = [
    "How many households match nine YouTube conditions at once?",
]
BARE_COUNT = "How many households are in each DMA?"
MORE = [
    "How many households have a YouTube app affinity?",
    "How many households have an app affinity for YouTube above 0.8?",
    "How many households have app affinity youtube above 0.8?",
    "How many households have YouTube over 0.8?",
    "How many households have YouTube more than 0.8?",
    "How many households have YouTube greater than 0.8?",
    "How many households have YouTube at least 0.8?",
    "How many households have YouTube below 0.8?",
    "How many households have YouTube above 1.5?",
    "How many households have YouTube TV above 0.8?",
    "How many households have comedy above 0.5?",
    "How many households have a comedy genre affinity above 0.5 but not news?",
    "Which households have YouTube above 0.9?",
    "What is the average app affinity score of YouTube?",
    "How many households have Streamflix and sports?",
]
CORPUS = S4 + C1 + CONTROLS + [BARE_COUNT] + MORE


def _query(sql: str) -> tuple[list[str], list[tuple[object, ...]]]:
    """Run Trino SQL on the demo rows (scores as numbers, as Athena types them): column names and rows."""
    with closing(sqlite3.connect(":memory:")) as connection:
        for table, rows in _TABLES.items():
            header, body = rows[0], rows[1:]
            columns = ", ".join(f"{c} {'REAL' if c == 'score' else 'TEXT'}" for c in header)
            connection.execute(f"CREATE TABLE {table} ({columns})")
            connection.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' * len(header))})", body)
        (local,) = sqlglot.transpile(sql, read="trino", write="sqlite")
        cursor = connection.execute(local)
        return [d[0] for d in cursor.description], cursor.fetchall()


def _rows(sql: str) -> list[tuple[object, ...]]:
    return sorted(_query(sql)[1])


async def _run_sql(sql: str, namespace: str, data_source_id: str, profile: dict) -> list[dict]:
    """The value index's reads, answered from the demo rows."""
    names, rows = _query(sql)
    return [dict(zip(names, row, strict=True)) for row in rows]


async def _answer(
    question: str, definitions: list[MetricDefinition] = _DEFS, **index: int
) -> fragment_serve.FragmentResolution | fragment_serve.FragmentDecline:
    resolver = await SqlValueIndex(_run_sql, **index).resolver_for(_NAMESPACE, definitions, {"userId": "demo"})
    assert resolver is not None
    return await fragment_serve.resolve_or_decline(question, definitions, resolver)


@pytest.mark.parametrize("question", CORPUS)
async def test_corpus_answers(question: str) -> None:
    """Every phrasing gets an answer or a decline (the frozen corpus; outcomes are pinned below)."""
    out = await _answer(question)
    if isinstance(out, fragment_serve.FragmentResolution):
        assert _rows(out.sql) is not None
    else:
        assert isinstance(out, fragment_serve.FragmentDecline)


_ID = affinity_sql.ID


@pytest.mark.parametrize(
    "words,cls,value",
    [
        (["youtube"], "app", f"{_ID}app/youtube"),
        (["youtube", "tv"], "app", f"{_ID}app/youtube_tv"),
        (["streamflix"], "app", f"{_ID}app/streamflix"),
        (["comedy"], "genre", f"{_ID}genre/comedy"),
        (["sportsnet"], "network", f"{_ID}network/sportsnet"),
        (["chatgpt", "ad"], "brand", f"{_ID}brand/chatgpt_ad"),
    ],
)
def test_an_iri_value_is_named_by_its_local_name_and_binds_the_whole_iri(words, cls, value) -> None:
    """A question names an IRI-valued target by its last segment; the bound value is the stored IRI."""
    hit = build_resolver(_VALUES).resolve_as(words, cls)
    assert hit is not None and hit.value == value


async def _composed(question: str) -> str:
    out = await _answer(question)
    assert isinstance(out, fragment_serve.FragmentResolution), out
    return out.sql


@pytest.mark.parametrize(
    "question",
    [
        "How many households have YouTube above 0.8?",
        "How many households have a YouTube app affinity above 0.8?",
        "How many households have YouTube over 0.8?",
        "How many households have YouTube more than 0.8?",
    ],
)
async def test_youtube_above_point_eight_is_nine_households(question: str) -> None:
    """The threshold comes from the question, strict as declared (11 households score 0.80)."""
    sql = await _composed(question)
    assert f"'{_ID}app/youtube'" in sql
    assert _rows(sql) == [(9,)]


async def test_by_dma_youtube_and_comedy_excludes_news() -> None:
    """AND, a thresholded exclusion and a split by DMA."""
    sql = await _composed(
        "By DMA, how many households have YouTube above 0.5 and comedy above 0.5 but not news above 0.5?"
    )
    assert "NOT EXISTS" in sql
    assert _rows(sql) == [("Hill Country", 1), ("Lakeside", 2), ("Metro East", 2), ("Metro West", 1)]


async def test_or_with_not_preserves_grouping() -> None:
    """Grouped alternatives and an exclusion count 15 households on Athena."""
    sql = await _composed("How many households have YouTube above 0.8 or sports above 0.5 but not news above 0.5?")
    assert _rows(sql) == [(15,)]


@pytest.mark.parametrize(
    "question",
    [
        "How many households have YouTube at least 0.8?",  # the parameter is declared strict >, not >=
        "How many households have YouTube below 0.8?",  # the opposite direction
        "How many households have YouTube above 1.5?",  # outside the declared 0..1
    ],
)
async def test_a_threshold_the_parameter_does_not_declare_declines(question: str) -> None:
    out = await _answer(question)
    assert isinstance(out, fragment_serve.FragmentDecline), out


async def test_a_bare_count_by_a_dimension_is_answered() -> None:
    """Was a fall-through control; the merged matcher answers a count with only a grouping."""
    out = await _answer(BARE_COUNT)
    assert isinstance(out, fragment_serve.FragmentResolution), out
    assert "GROUP BY h.dma" in out.sql and "WHERE" not in out.sql


@pytest.mark.parametrize("question", CONTROLS)
async def test_the_fallback_controls_still_fall_through(question: str) -> None:
    assert isinstance(await _answer(question), fragment_serve.FragmentDecline)


async def test_a_stored_value_the_definition_does_not_allow_still_refuses() -> None:
    """The value index reads targets from the data; the definition's allowedValues still decide what may bind."""
    live = json.loads(_LIVE.read_text())["metrics"]
    narrowed = []
    for metric in live:
        if metric["name"] == "appAffinity":
            metric = json.loads(json.dumps(metric))
            app = next(p for p in metric["fragment"]["parameters"] if p["name"] == "app")
            app["allowedValues"] = [v for v in app["allowedValues"] if not v.endswith("/youtube_tv")]
        narrowed.append(_definition(metric))
    out = await _answer("How many households have YouTube TV above 0.8?", narrowed)
    assert isinstance(out, fragment_serve.FragmentDecline)
    assert out.reason == "composer refused: not_in_enum"
    assert isinstance(
        await _answer("How many households have YouTube above 0.8?", narrowed), fragment_serve.FragmentResolution
    )


async def test_the_value_read_is_ordered_so_a_capped_index_holds_the_same_values_every_run() -> None:
    """A capped DISTINCT read keeps the first values in a stable order, not an arbitrary subset."""
    reads: list[str] = []

    async def recording(sql: str, namespace: str, data_source_id: str, profile: dict) -> list[dict]:
        reads.append(sql)
        return await _run_sql(sql, namespace, data_source_id, profile)

    resolver = await SqlValueIndex(recording, max_values=2).resolver_for(_NAMESPACE, _DEFS, {"userId": "demo"})
    assert resolver is not None
    assert "SELECT DISTINCT target AS v FROM app_scores WHERE target IS NOT NULL ORDER BY target LIMIT 2" in reads
    # A partial set of IRIs cannot establish that their local names are unique within this class.
    assert resolver.resolve_as(["streamflix"], "app") is None
    assert resolver.resolve_as(["youtube"], "app") is None
    assert resolver.capped == frozenset({"app", "brand", "genre", "network", "dma"})


async def test_a_value_beyond_a_capped_index_declines_as_too_many_values_not_unrecognised() -> None:
    out = await _answer("How many households have YouTube above 0.8?", max_values=2)
    assert isinstance(out, fragment_serve.FragmentDecline)
    assert out.reason.startswith("too many values to recognise 'youtube'")
    assert out.capped == ("app", "brand", "dma", "genre", "network")


async def test_an_index_under_its_cap_is_not_marked_capped() -> None:
    out = await _answer("How many households have YouTube above 0.8?")
    assert isinstance(out, fragment_serve.FragmentResolution)
    assert out.capped == ()
