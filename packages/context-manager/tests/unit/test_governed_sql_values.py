# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed Tier 1 over a SQL catalog whose segments take member identifiers (``entity`` parameters).

The values are read from the segment's own SQL source as the caller, as ``graph_values`` reads them from a graph: the
class read takes every key of the lookup dataset the compared column names a member of, with its label; the pattern
read takes the column's distinct values. A question naming a value by its label or local name is sent as the stored
value; a surface two classes share declines unless a class word picks one; a read past the cap binds no value.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from coa_serve.models import InvokeRequest
from coa_serve.tier1.governed_route import GovernedCatalogReader, GovernedTier1
from coa_serve.tier1.matcher.spacy import SpacyMatcher
from coa_serve.tier1.matcher_catalog import CatalogBody, matcher_view
from coa_serve.tier1.sql_values import (
    DEFAULT_VALUE_LIMIT,
    LIMIT_ENV,
    SqlValueRead,
    SqlValueReader,
    ValueReadRefused,
    sql_value_reads,
)
from coa_serve.trace import TraceCollector

from .metric_route_stub import route_client

pytestmark = pytest.mark.unit

NS = "6f0a3c1e-1d2b-4c3d-8e9f-0a1b2c3d4e5f"
API = "https://abc123def4.execute-api.us-east-1.amazonaws.com/prod/"
TOKEN = "Bearer caller-token"
SOURCE = "src-sql"
ID = "https://example.test/id/"
PROFILE = {"userId": "analyst", "roles": ["analyst"]}
ONTOLOGY = "https://example.test/ontology#"


def _field(name: str, datatype: str = "string") -> dict[str, Any]:
    return {"name": name, "datatype": datatype, "expr": {"column": name}}


def _dataset(name: str, table: str, key: str, *fields: tuple[str, str]) -> dict[str, Any]:
    return {
        "name": name,
        "source": {"dataSourceId": SOURCE, "table": table},
        "primaryKey": [key],
        "fields": [_field(key), *(_field(n, t) for n, t in fields)],
    }


def _rel(source: str, target: str, column: str, key: str) -> dict[str, Any]:
    return {
        "name": f"{source}_to_{target}",
        "from": source,
        "to": target,
        "cardinality": "MANY_TO_ONE",
        "fromColumns": [column],
        "toColumns": [key],
    }


def _interest(name: str, dataset: str, cls: str) -> dict[str, Any]:
    return {
        "segmentId": name,
        "name": name,
        "scope": {"dataset": dataset},
        "parameters": [
            {"name": "target", "type": "entity", "entityClass": f"{ONTOLOGY}{cls}", "operator": "="},
            {"name": "minScore", "type": "number", "minimum": "0", "maximum": "1", "default": "0.5", "operator": ">"},
        ],
        "presets": {"love": {"minScore": "0.8"}, "interested in": {"minScore": "0.8"}},
        "body": {
            "sql": {
                "predicate": {
                    "all": [
                        {"field": "target", "op": "EQ", "value": {"param": "target"}},
                        {"field": "affinity_score", "op": "GT", "value": {"param": "minScore"}},
                    ]
                }
            }
        },
        "absence": "no_row_or_edge",
        "matching": {"triggers": [cls.lower()]},  # the class word: "the app netflix"
    }


AFF = (("housemate", "string"), ("target", "string"), ("affinity_score", "decimal"))
CATALOG: dict[str, Any] = {
    "entities": [
        {
            "entityId": "housemate",
            "name": "housemate",
            "dimensions": [],
            "identity": {"kind": "SQL_KEY", "dataset": "housemates", "key": ["housemate"]},
            "matching": {"subject": ["housemate", "housemates"], "numeric": []},
        }
    ],
    "datasets": [
        _dataset("housemates", "db.housemates", "housemate"),
        _dataset("genre_affinities", "db.genre_affinities", "affinity", *AFF),
        _dataset("topic_affinities", "db.topic_affinities", "affinity", *AFF),
        _dataset("app_affinities", "db.app_affinities", "affinity", *AFF),
        _dataset("network_affinities", "db.network_affinities", "affinity", *AFF),
        _dataset("genres", "db.genres", "genre", ("genre_name", "string"), ("rank", "integer")),
    ],
    "relationships": [
        _rel("genre_affinities", "housemates", "housemate", "housemate"),
        _rel("topic_affinities", "housemates", "housemate", "housemate"),
        _rel("app_affinities", "housemates", "housemate", "housemate"),
        _rel("network_affinities", "housemates", "housemate", "housemate"),
        _rel("genre_affinities", "genres", "target", "genre"),
    ],
    "segments": [
        {
            "segmentId": "all_housemates",
            "name": "all_housemates",
            "scope": {"dataset": "housemates"},
            "body": {"sql": {"predicate": {"field": "housemate", "op": "NE", "value": ""}}},
            "absence": "no_row_or_edge",
        },
        _interest("interest_genre", "genre_affinities", "Genre"),
        _interest("interest_topic", "topic_affinities", "Topic"),
        _interest("interest_app", "app_affinities", "App"),
        _interest("interest_network", "network_affinities", "Network"),
    ],
    "metrics": [],
}

# The source: the lookup table holds every genre (some unused), the fact tables the values in use.
GENRES = [(f"{ID}genre/169", "Comedy"), (f"{ID}genre/612", "Reality"), (f"{ID}genre/500", None)]
FACTS = {
    "db.topic_affinities": [f"{ID}topic/pets", f"{ID}topic/events"],
    "db.app_affinities": [f"{ID}app/netflix", f"{ID}app/hulu"],
    "db.network_affinities": [f"{ID}network/espn", f"{ID}network/netflix"],
    "db.genre_affinities": [f"{ID}genre/169"],
}


class _Source:
    """The SQL source: answers each value read from the tables above and records it."""

    def __init__(self, genres: list[tuple[str, str | None]] | None = None, refused: tuple[str, ...] = ()) -> None:
        self.genres = GENRES if genres is None else genres
        self.queries: list[tuple[str, dict[str, Any], int]] = []
        self.error: Exception | None = None
        self.refused = refused  # tables the caller may not read

    async def __call__(
        self, sql: str, namespace: str, data_source_id: str, profile: dict[str, Any], max_rows: int, timeout_s: float
    ) -> list[dict[str, Any]]:
        assert (namespace, data_source_id) == (NS, SOURCE)
        self.queries.append((sql, profile, max_rows))
        if self.error is not None:
            raise self.error
        if any(f" {t} " in sql + " " for t in self.refused):
            raise ValueReadRefused("denied")
        if " FROM db.genres " in sql:
            return [{"v": v, "label": label} for v, label in self.genres][:max_rows]
        table = next(t for t in FACTS if f" FROM {t} " in sql)
        return [{"v": v, "label": None} for v in FACTS[table]][:max_rows]


class _Route:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=CATALOG)
        self.calls.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "ok", "value": 7, "answerExecutions": 1})


def _tier1(route: _Route, source: _Source) -> GovernedTier1:
    client = route_client(route, API)
    return GovernedTier1(client, GovernedCatalogReader(client, sql_values=SqlValueReader(source)), SpacyMatcher())


async def _ask(tier1: GovernedTier1, question: str) -> TraceCollector:
    trace = TraceCollector()
    await tier1.resolve(InvokeRequest(query=question, namespace=NS, profile=PROFILE), TOKEN, trace)
    return trace


def _objects() -> CatalogBody:
    return CatalogBody.decode(CATALOG)


def test_each_sql_entity_segment_is_one_read_and_a_lookup_is_its_class() -> None:
    reads = {r.segment: r for r in sql_value_reads(_objects(), NS, _objects().segments(NS))}
    assert sorted(reads) == ["interest_app", "interest_genre", "interest_network", "interest_topic"]
    genre = reads["interest_genre"]
    assert genre.class_query is not None
    assert genre.class_query == (
        f'SELECT DISTINCT "genre" AS v, "genre_name" AS label FROM db.genres WHERE "genre" IS NOT NULL '
        f"LIMIT {DEFAULT_VALUE_LIMIT + 1}"
    )
    assert 'LEFT JOIN db.genres l ON l."genre" = s."target"' in genre.query  # the column read keeps the label
    assert genre.plain_query is not None and "JOIN" not in genre.plain_query
    topic = reads["interest_topic"]
    assert topic.class_query is None  # no lookup declared: the column's own values
    assert topic.query.startswith('SELECT DISTINCT "target" AS v FROM db.topic_affinities')


def test_fields_are_read_through_their_columns_and_labels_need_a_label_name() -> None:
    catalog = json.loads(json.dumps(CATALOG))
    genres = next(d for d in catalog["datasets"] if d["name"] == "genres")
    genres["fields"] = [
        {"name": "genre", "datatype": "string", "expr": {"column": "genre_iri"}},
        {"name": "filename", "datatype": "string", "expr": {"column": "file_name"}},  # not a label
        {"name": "genre_name", "datatype": "string", "expr": {"column": "gname"}},
    ]
    facts = next(d for d in catalog["datasets"] if d["name"] == "genre_affinities")
    next(f for f in facts["fields"] if f["name"] == "target")["expr"] = {"column": "target_iri"}
    objects = CatalogBody.decode(catalog)
    (genre,) = [r for r in sql_value_reads(objects, NS, objects.segments(NS)) if r.segment == "interest_genre"]
    assert genre.class_query is not None
    assert genre.class_query.startswith('SELECT DISTINCT "genre_iri" AS v, "gname" AS label FROM db.genres')
    assert 'l."genre_iri" = s."target_iri"' in genre.query


def test_two_lookups_for_one_column_name_no_class() -> None:
    catalog = json.loads(json.dumps(CATALOG))
    catalog["datasets"].append(_dataset("genres_v2", "db.genres_v2", "genre", ("genre_name", "string")))
    catalog["relationships"].append({**_rel("genre_affinities", "genres_v2", "target", "genre"), "name": "second"})
    objects = CatalogBody.decode(catalog)
    (genre,) = [r for r in sql_value_reads(objects, NS, objects.segments(NS)) if r.segment == "interest_genre"]
    assert genre.class_query is None and "JOIN" not in genre.query


def test_a_segment_with_declared_values_or_no_equality_on_its_entity_is_not_read() -> None:
    declared = json.loads(json.dumps(CATALOG["segments"][1]))
    declared["segmentId"] = declared["name"] = "declared"
    declared["parameters"][0]["allowedValues"] = [f"{ID}genre/169"]
    compared = json.loads(json.dumps(CATALOG["segments"][2]))
    compared["segmentId"] = compared["name"] = "compared"
    compared["body"]["sql"]["predicate"]["all"][0]["op"] = "NE"
    objects = CatalogBody.decode({**CATALOG, "segments": [declared, compared]})
    assert sql_value_reads(objects, NS, objects.segments(NS)) == []


async def test_values_are_read_once_as_the_caller_and_named_by_label_and_local_name() -> None:
    source = _Source()
    reader = SqlValueReader(source)
    reads = sql_value_reads(_objects(), NS, _objects().segments(NS))
    values, complete = await reader.values(NS, SOURCE, reads, PROFILE)
    assert complete
    assert values["interest_genre"] == (
        (f"{ID}genre/169", "Comedy"),
        (f"{ID}genre/500", None),  # from the class: a genre no fact uses yet is still a value
        (f"{ID}genre/612", "Reality"),
    )
    assert values["interest_topic"] == ((f"{ID}topic/events", None), (f"{ID}topic/pets", None))
    assert all(profile == PROFILE for _, profile, _ in source.queries)
    assert all(max_rows == DEFAULT_VALUE_LIMIT + 1 for _, _, max_rows in source.queries)
    asked = len(source.queries)
    await reader.values(NS, SOURCE, reads, PROFILE)
    assert len(source.queries) == asked  # cached
    await reader.values(NS, SOURCE, reads, {"userId": "other", "roles": ["viewer"]})
    assert len(source.queries) == 2 * asked  # another caller's grants: read again, as that caller


async def test_one_lookup_is_read_once_for_every_segment_and_view_that_names_it() -> None:
    source = _Source()
    reader = SqlValueReader(source)
    reads = [r for r in sql_value_reads(_objects(), NS, _objects().segments(NS)) if r.segment == "interest_genre"]
    await reader.values(NS, SOURCE, reads, PROFILE)
    other = [SqlValueRead("another_genre_segment", "target", reads[0].query, reads[0].class_query, None)]
    values, complete = await reader.values(NS, SOURCE, other, PROFILE)
    assert complete and values["another_genre_segment"][0] == (f"{ID}genre/169", "Comedy")
    assert sum(" FROM db.genres " in sql for sql, _, _ in source.queries) == 1


async def test_an_empty_class_falls_back_to_the_column() -> None:
    source = _Source(genres=[])
    reads = [r for r in sql_value_reads(_objects(), NS, _objects().segments(NS)) if r.segment == "interest_genre"]
    values, complete = await SqlValueReader(source).values(NS, SOURCE, reads, PROFILE)
    assert complete and values["interest_genre"] == ((f"{ID}genre/169", None),)
    assert len(source.queries) == 2


async def test_eight_thousand_values_bind_and_a_lookup_past_the_cap_is_no_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    many = [(f"{ID}genre/g{i}", f"Genre {i}") for i in range(8_000)]
    reads = [r for r in sql_value_reads(_objects(), NS, _objects().segments(NS)) if r.segment == "interest_genre"]
    values, complete = await SqlValueReader(_Source(genres=many)).values(NS, SOURCE, reads, PROFILE)
    assert complete and len(values["interest_genre"]) == 8_000
    monkeypatch.setenv(LIMIT_ENV, "7999")
    reads = [r for r in sql_value_reads(_objects(), NS, _objects().segments(NS)) if r.segment == "interest_genre"]
    source = _Source(genres=many)
    reader = SqlValueReader(source)
    values, complete = await reader.values(NS, SOURCE, reads, PROFILE)
    # The lookup is past the cap, so it is no class: the column's own distinct values (one genre in use) bind.
    assert complete and values["interest_genre"] == ((f"{ID}genre/169", None),)
    asked = len(source.queries)
    await reader.values(NS, SOURCE, reads, PROFILE)
    assert len(source.queries) == asked  # remembered for the value TTL, not asked again every few seconds


async def test_a_column_past_the_cap_binds_none_and_is_not_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LIMIT_ENV, "1")
    reads = [r for r in sql_value_reads(_objects(), NS, _objects().segments(NS)) if r.segment == "interest_topic"]
    source = _Source()
    reader = SqlValueReader(source)
    values, complete = await reader.values(NS, SOURCE, reads, PROFILE)
    assert complete and values["interest_topic"] == ()
    asked = len(source.queries)
    await reader.values(NS, SOURCE, reads, PROFILE)
    assert len(source.queries) == asked


async def test_a_failing_read_under_a_short_deadline_is_remembered_too() -> None:
    source = _Source()
    source.error = RuntimeError("engine down")
    reader = SqlValueReader(source)
    reads = [r for r in sql_value_reads(_objects(), NS, _objects().segments(NS)) if r.segment == "interest_topic"]
    short = MagicMock()
    short.remaining_s.return_value = 5.0
    for _ in range(3):
        values, complete = await reader.values(NS, SOURCE, reads, PROFILE, short)
        assert (values, complete) == ({}, False)
    assert len(source.queries) == 1


async def test_a_refusal_is_asked_again_after_a_minute_not_cached_for_the_value_ttl() -> None:
    now = [0.0]
    source = _Source(refused=("db.topic_affinities",))
    reader = SqlValueReader(source, time_fn=lambda: now[0])
    reads = [r for r in sql_value_reads(_objects(), NS, _objects().segments(NS)) if r.segment == "interest_topic"]
    values, complete = await reader.values(NS, SOURCE, reads, PROFILE)
    assert complete and values["interest_topic"] == ()
    now[0] += 61
    source.refused = ()
    values, complete = await reader.values(NS, SOURCE, reads, PROFILE)
    assert complete and len(values["interest_topic"]) == 2


async def test_a_refused_lookup_reads_the_column_alone_and_a_refused_column_is_no_value_not_a_failure() -> None:
    reads = [r for r in sql_value_reads(_objects(), NS, _objects().segments(NS)) if r.segment == "interest_genre"]
    source = _Source(refused=("db.genres",))
    reader = SqlValueReader(source)
    values, complete = await reader.values(NS, SOURCE, reads, PROFILE)
    assert complete and values["interest_genre"] == ((f"{ID}genre/169", None),)
    assert "JOIN" not in source.queries[-1][0]
    source = _Source(refused=("db.genres", "db.genre_affinities"))
    reader = SqlValueReader(source)
    values, complete = await reader.values(NS, SOURCE, reads, PROFILE)
    assert complete and values["interest_genre"] == ()
    asked = len(source.queries)
    await reader.values(NS, SOURCE, reads, PROFILE)
    assert len(source.queries) == asked  # cached: the caller's grants do not change between questions


async def test_a_failed_read_binds_no_value_and_is_read_again_after_a_short_wait() -> None:
    now = [0.0]
    source = _Source()
    source.error = RuntimeError("engine down")
    reader = SqlValueReader(source, time_fn=lambda: now[0])
    reads = sql_value_reads(_objects(), NS, _objects().segments(NS))
    values, complete = await reader.values(NS, SOURCE, reads, PROFILE)
    assert (values, complete) == ({}, False)
    source.error = None
    asked = len(source.queries)
    await reader.values(NS, SOURCE, reads, PROFILE)
    assert len(source.queries) == asked  # remembered briefly: no second timeout on the next question
    now[0] += 11
    values, complete = await reader.values(NS, SOURCE, reads, PROFILE)
    assert complete and set(values) == {"interest_app", "interest_genre", "interest_network", "interest_topic"}


async def test_the_view_names_sql_values_by_class_as_a_graph_view_does() -> None:
    values, _ = await SqlValueReader(_Source()).values(
        NS, SOURCE, sql_value_reads(_objects(), NS, _objects().segments(NS)), PROFILE
    )
    view = matcher_view(_objects(), NS, "housemate", values)
    assert view is not None
    stored = view.segments["interest_genre"].stored
    # A value id that is only digits is an identifier, not a name: the question's "169" names nothing.
    assert stored["comedy"] == f"{ID}genre/169" and "169" not in stored


async def test_a_question_naming_a_label_is_sent_as_the_stored_value() -> None:
    route = _Route()
    await _ask(_tier1(route, _Source()), "How many housemates love comedy?")
    assert route.calls == [
        {
            "entity": "housemate",
            "segments": [{"segment": "interest_genre", "params": {"target": f"{ID}genre/169", "minScore": 0.8}}],
            "read": "count",
        }
    ]


async def test_a_value_two_classes_share_declines_and_each_class_keeps_it() -> None:
    route = _Route()
    trace = await _ask(_tier1(route, _Source()), "How many housemates love netflix?")
    assert route.calls == []
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert step.status == "ambiguous"  # the term two classes say is a typed ambiguity (value_in_two_classes)
    values, _ = await SqlValueReader(_Source()).values(
        NS, SOURCE, sql_value_reads(_objects(), NS, _objects().segments(NS)), PROFILE
    )
    view = matcher_view(_objects(), NS, "housemate", values)
    assert view is not None
    # Registered under both classes, as a graph view registers a label two classes share: one picks it in context.
    assert view.values.resolve_as(["netflix"], "App").value == "netflix"
    assert view.values.resolve_as(["netflix"], "Network").value == "netflix"
    assert view.values.resolve(["netflix"]) is None
    assert view.segments["interest_app"].stored["netflix"] == f"{ID}app/netflix"
    assert view.segments["interest_network"].stored["netflix"] == f"{ID}network/netflix"


async def test_an_unknown_value_declines() -> None:
    route = _Route()
    trace = await _ask(_tier1(route, _Source()), "How many housemates love opera?")
    assert route.calls == []
    (step,) = [s for s in trace.steps if s.step == "t1.governed_match"]
    assert step.status == "declined"


@pytest.mark.parametrize(
    ("question", "segment", "value"),
    [
        ("How many housemates love the app netflix?", "interest_app", f"{ID}app/netflix"),
        ("How many housemates love the network netflix?", "interest_network", f"{ID}network/netflix"),
    ],
)
async def test_a_class_word_before_a_shared_value_picks_its_class(question: str, segment: str, value: str) -> None:
    route = _Route()
    await _ask(_tier1(route, _Source()), question)
    assert route.calls == [
        {
            "entity": "housemate",
            "segments": [{"segment": segment, "params": {"target": value, "minScore": 0.8}}],
            "read": "count",
        }
    ]


async def test_a_value_that_is_not_an_iri_is_named_by_its_whole_spelling() -> None:
    values = {
        "interest_topic": (("Rock/Pop", None), ("AC/DC", None), ("N/A", None), ("Drama#1", None), ("iPhone", None))
    }
    view = matcher_view(_objects(), NS, "housemate", values)
    assert view is not None
    stored = view.segments["interest_topic"].stored
    assert stored == {
        "rock/pop": "Rock/Pop",
        "ac/dc": "AC/DC",
        "n/a": "N/A",
        "drama#1": "Drama#1",
        "iphone": "iPhone",  # not split at camel case into "i phone"
    }  # never the part after a slash ("pop", "dc", "a")
