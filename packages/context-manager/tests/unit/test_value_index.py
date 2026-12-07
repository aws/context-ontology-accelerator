# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the SQL distinct-values index behind the fragment path."""

from __future__ import annotations

import dataclasses
import threading

import pytest
from coa_serve.tier1 import value_index
from coa_serve.tier1.metric_types import (
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricDefinition,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
)
from coa_serve.tier1.value_index import (
    SqlValueIndex,
    ValueColumn,
    build_resolver,
    typed_rows,
    value_columns,
)
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

_SPACE = MemberSpace(
    source_table="members",
    member_key="m.id",
    dimensions={"country": "m.country", "age": "m.age", "studio_city": "w.studio_city"},
    dimension_joins={"studio_city": Join("workouts", "w", (JoinOn("w.member_id", "m.id"),), Relationship.ONE_TO_MANY)},
    numeric=("age",),
)
_DOES = FragmentMetric(
    name="does_activity",
    joins=(Join("workouts", "wa", (JoinOn("wa.member_id", "m.id"),), Relationship.ONE_TO_MANY),),
    filters=(Filter("wa.activity", Op.EQ, param="activity"),),
    parameters={"activity": MetricParameter("activity", ParamType.ENTITY, entity_class="activity")},
)
_DEFS = [
    MetricDefinition(
        metric_id="ns:does_activity",
        name="does_activity",
        namespace="ns",
        data_source_id="ds-1",
        source_table="members",
        fragment=_DOES,
        member_space=_SPACE,
    )
]


def test_a_column_or_value_with_a_trailing_newline_is_not_an_identifier_or_an_iri() -> None:
    """Each name must be the whole match: ``^...$`` with ``match`` would let one trailing newline through."""
    space = dataclasses.replace(_SPACE, dimensions={**_SPACE.dimensions, "region": "m.region\n"})
    definitions = [dataclasses.replace(_DEFS[0], member_space=space)]
    assert not any(c.cls == "region" for c in value_columns(definitions))
    assert value_index.spoken_name("https://example.test/affinity/id/app/youtube_tv") == "youtube_tv"
    assert value_index.spoken_name("https://example.test/app/youtube_tv\n") == "https://example.test/app/youtube_tv\n"


def test_value_columns_cover_dimensions_and_entity_params_not_numeric() -> None:
    cols = set(value_columns(_DEFS))
    assert ValueColumn("country", "members", "country") in cols
    assert ValueColumn("studio_city", "workouts", "studio_city") in cols  # via dimension join
    assert ValueColumn("activity", "workouts", "activity") in cols  # via the metric's own join
    assert not any(c.cls == "age" for c in cols)  # numeric dims bind via ranges, not the index


@pytest.mark.parametrize("table", ["data_dumps.genres", "metadata.data_dumps.genres"])
def test_value_columns_accept_a_schema_or_catalog_qualified_table(table: str) -> None:
    # A Databricks or federated source names its tables schema.table: their values are indexed too.
    space = MemberSpace(source_table=table, member_key="g.genre_id", dimensions={"genre name": "g.name"})
    definition = MetricDefinition(
        metric_id="ns:genres",
        name="genres",
        namespace="ns",
        data_source_id="ds-1",
        source_table=table,
        fragment=FragmentMetric(name="genres"),
        member_space=space,
    )
    assert value_columns([definition]) == [ValueColumn("genre name", table, "name")]


@pytest.mark.parametrize(
    "table", ["a.b.c.d", "data_dumps.", ".genres", "data dumps.genres", "g;drop", 'data_dumps."x"']
)
def test_value_columns_skip_a_table_that_is_not_plain_identifiers(table: str) -> None:
    # The table is interpolated into the SELECT DISTINCT, so anything but dotted identifiers is skipped.
    space = MemberSpace(source_table=table, member_key="g.genre_id", dimensions={"genre name": "g.name"})
    definition = MetricDefinition(
        metric_id="ns:genres",
        name="genres",
        namespace="ns",
        data_source_id="ds-1",
        source_table=table,
        fragment=FragmentMetric(name="genres"),
        member_space=space,
    )
    assert value_columns([definition]) == []


def test_ambiguous_label_is_dropped() -> None:
    r = build_resolver({"genre": {"country", "jazz"}, "country": {"country", "us"}})
    assert r.resolve(["jazz"]).cls == "genre"
    assert r.resolve(["us"]).cls == "country"
    assert r.resolve(["country"]) is None  # claimed by two classes → decline, don't guess


@pytest.mark.asyncio
async def test_index_builds_from_distinct_values_and_caches() -> None:
    calls: list[str] = []

    async def run_sql(sql: str, namespace: str, data_source_id: str, profile: dict) -> list[dict]:
        calls.append(sql)
        assert namespace == "ns" and data_source_id == "ds-1"
        if "FROM members" in sql:
            return [{"v": "US"}, {"v": "UK"}, {"v": None}]
        if "SELECT DISTINCT activity" in sql:
            return [{"v": "Yoga"}]
        return [{"v": "London"}]

    index = SqlValueIndex(run_sql)
    resolver = await index.resolver_for("ns", _DEFS, {"userId": "alice"})
    us = resolver.resolve(["us"])
    assert us.cls == "country"
    assert us.value == "US"  # matched case-insensitively, bound exactly as stored
    assert resolver.resolve(["yoga"]).cls == "activity"
    assert resolver.resolve(["london"]).cls == "studio_city"
    n = len(calls)
    await index.resolver_for("ns", _DEFS, {"userId": "alice"})
    assert len(calls) == n  # second call served from cache


def test_build_derives_each_values_surfaces_once(monkeypatch) -> None:
    # One pass: re-deriving every value's surfaces per ambiguous surface made the build
    # quadratic (minutes for a few thousand values on a cold index).
    calls: list[str] = []
    real = value_index.value_surfaces

    def counting(literal, cls, parse=None):
        calls.append(literal)
        return real(literal, cls, parse)

    monkeypatch.setattr(value_index, "value_surfaces", counting)
    values = {"genre": {f"genre {k}" for k in range(50)} | {"history"}, "network": {"history", "cbs"}}
    r = build_resolver(values)
    assert len(calls) == sum(len(v) for v in values.values())
    assert r.resolve(["history"]) is None  # still ambiguous across classes
    assert r.resolve_as(["history"], "network") is not None


def test_build_parses_all_names_in_one_batch(monkeypatch) -> None:
    batches: list[int] = []
    real = value_index._parse_names
    monkeypatch.setattr(
        value_index, "_parse_names", lambda names, lang: batches.append(len(names)) or real(names, lang)
    )
    build_resolver({"genre": {"jazz", "rock", "thriller & suspense"}, "country": {"us"}})
    assert batches == [4]


@pytest.mark.asyncio
async def test_resolver_is_built_off_the_event_loop(monkeypatch) -> None:
    threads: list[str] = []
    real = value_index.build_resolver

    def recording(labels, language=None):
        threads.append(threading.current_thread().name)
        return real(labels, language)

    monkeypatch.setattr(value_index, "build_resolver", recording)

    async def run_sql(sql: str, namespace: str, data_source_id: str, profile: dict) -> list[dict]:
        return [{"v": "yoga"}]

    await SqlValueIndex(run_sql).resolver_for("ns", _DEFS, {"userId": "alice"})
    assert threads and threads[0] != threading.main_thread().name


@pytest.mark.asyncio
async def test_failing_column_is_skipped_not_fatal() -> None:
    async def run_sql(sql: str, namespace: str, data_source_id: str, profile: dict) -> list[dict]:
        if "FROM members" in sql:
            raise RuntimeError("source down")
        return [{"v": "yoga"}] if "DISTINCT activity" in sql else [{"v": "london"}]

    resolver = await SqlValueIndex(run_sql).resolver_for("ns", _DEFS, {"userId": "alice"})
    assert resolver.resolve(["yoga"]) is None
    assert resolver.resolve_as(["yoga"], "activity") is not None
    assert resolver.resolve(["us"]) is None


@pytest.mark.asyncio
async def test_a_failing_column_is_logged_by_name_and_where_it_raised_not_its_message() -> None:
    async def run_sql(sql: str, namespace: str, data_source_id: str, profile: dict) -> list[dict]:
        if "FROM members" in sql:
            raise RuntimeError("value 'london' is bad")
        return [{"v": "yoga"}]

    with capture_logs() as logs:
        await SqlValueIndex(run_sql).resolver_for("ns", _DEFS, {"userId": "alice"})
    (entry,) = [e for e in logs if e["event"] == "value_index_column_failed"]
    assert (entry["table"], entry["error"]) == ("members", "RuntimeError")
    assert entry["column"] and entry["raised_at"].startswith("test_value_index:")
    assert "london" not in str(entry)


@pytest.mark.asyncio
async def test_no_fragment_definitions_returns_none() -> None:
    async def run_sql(*_a, **_k) -> list[dict]:
        raise AssertionError("should not query")

    assert await SqlValueIndex(run_sql).resolver_for("ns", [], {}) is None


def test_case_only_duplicates_are_ambiguous() -> None:
    # "USA" and "usa" both stored: binding either would silently drop the other's rows.
    assert build_resolver({"country": {"USA", "usa"}}).resolve(["usa"]) is None


async def test_stored_value_binds_into_composed_sql() -> None:
    # End to end through the matcher + composer: SQL must carry the stored casing.
    from coa_serve.tier1 import fragment_serve

    resolver = build_resolver({"activity": {"Yoga"}, "country": {"US"}})
    r = await fragment_serve.resolve_or_decline("how many members do yoga", _DEFS, resolver)
    assert isinstance(r, fragment_serve.FragmentResolution), r
    assert "'Yoga'" in r.sql and "'yoga'" not in r.sql


@pytest.mark.asyncio
async def test_index_is_built_as_the_caller_and_cached_per_profile() -> None:
    seen: list[dict] = []

    async def run_sql(sql: str, namespace: str, data_source_id: str, profile: dict) -> list[dict]:
        seen.append(profile)
        # alice may read US rows, bob may not (simulates the caller's firewall/grants).
        if "FROM members" in sql:
            return [{"v": "US"}] if profile.get("userId") == "alice" else []
        return []

    index = SqlValueIndex(run_sql)
    alice = await index.resolver_for("ns", _DEFS, {"userId": "alice"})
    reads_before_preview = len(seen)
    assert await index.preview_resolver_for("ns", _DEFS, {"userId": "alice"}) is alice
    other_profile = await index.preview_resolver_for("ns", _DEFS, {"userId": "bob"})
    assert other_profile.resolve(["us"]) is None
    assert len(seen) == reads_before_preview
    bob = await index.resolver_for("ns", _DEFS, {"userId": "bob"})
    assert alice.resolve(["us"]) is not None
    assert bob.resolve(["us"]) is None  # bob never binds a value he cannot read
    assert {p["userId"] for p in seen} == {"alice", "bob"}  # each built with its own profile


@pytest.mark.asyncio
async def test_column_lookups_run_concurrently_and_bounded() -> None:
    import asyncio

    in_flight = peak = 0

    async def run_sql(sql: str, namespace: str, data_source_id: str, profile: dict) -> list[dict]:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return [{"v": "x"}]

    await SqlValueIndex(run_sql).resolver_for("ns", _DEFS, {})
    # every value column's lookup in flight at once
    assert peak == len(value_columns(_DEFS))

    in_flight = peak = 0
    await SqlValueIndex(run_sql, max_concurrency=1).resolver_for("ns2", _DEFS, {})
    assert peak == 1  # the bound is honoured


def test_integer_value_keeps_its_type() -> None:
    # An integer category must bind as `= 3`, not `= '3'` (which the engine rejects).
    r = build_resolver({"store": {3}}).resolve(["3"])
    assert r is not None and r.value == 3 and r.cls == "store"


@pytest.mark.asyncio
async def test_cache_keys_on_authorization_fields_only() -> None:
    calls = 0

    async def run_sql(*_a, **_k) -> list[dict]:
        nonlocal calls
        calls += 1
        return [{"v": "x"}]

    index = SqlValueIndex(run_sql)
    await index.resolver_for("ns", _DEFS, {"userId": "alice", "groups": ["g"]})
    n = calls
    # A caller-invented / irrelevant profile field must not force a rebuild.
    await index.resolver_for("ns", _DEFS, {"userId": "alice", "groups": ["g"], "noise": "123"})
    assert calls == n
    # A different authorization context gets its own index.
    await index.resolver_for("ns", _DEFS, {"userId": "alice", "groups": ["other"]})
    assert calls > n


@pytest.mark.asyncio
async def test_current_metric_names_partition_the_value_cache() -> None:
    async def run_sql(_sql: str, _ns: str, _source: str, profile: dict) -> list[dict]:
        return [{"v": "private"}] if profile["_coa_metric_names"] == ["old_name"] else []

    index = SqlValueIndex(run_sql)
    profile = {"userId": "alice", "allowedMetrics": ["01J11111111111111111111111"]}
    before = await index.resolver_for("ns", _DEFS, {**profile, "_coa_metric_names": ["old_name"]})
    after = await index.resolver_for("ns", _DEFS, {**profile, "_coa_metric_names": ["current_name"]})
    assert before.resolve_as(["private"], "country") is not None
    assert after.resolve_as(["private"], "country") is None


@pytest.mark.asyncio
async def test_cache_is_bounded_lru() -> None:
    async def run_sql(*_a, **_k) -> list[dict]:
        return [{"v": "x"}]

    index = SqlValueIndex(run_sql, max_entries=2)
    for user in ("a", "b", "c"):
        await index.resolver_for("ns", _DEFS, {"userId": user})
    assert len(index._cache) == 2


@pytest.mark.asyncio
async def test_partial_build_expires_quickly(monkeypatch) -> None:
    import coa_serve.tier1.value_index as vi

    async def run_sql(sql: str, *_a, **_k) -> list[dict]:
        if "FROM members" in sql:
            raise RuntimeError("transient")
        return [{"v": "x"}]

    now = [1000.0]
    monkeypatch.setattr(vi.time, "monotonic", lambda: now[0])
    index = SqlValueIndex(run_sql, ttl_s=300, partial_ttl_s=30)
    await index.resolver_for("ns", _DEFS, {})
    ((expires, _r),) = index._cache.values()
    assert expires == 1030.0  # partial → short TTL, not the full 300s


def test_build_resolver_folds_word_separators() -> None:
    r = build_resolver({"payment_type": {"credit_card", "boleto"}})
    for words in (["credit", "card"], ["credit_card"], ["credit-card"]):
        hit = r.resolve(words)
        assert hit is not None and hit.value == "credit_card", words  # binds the stored value


def test_build_resolver_separator_collision_is_ambiguous() -> None:
    # Both spellings stored: "credit card" could be either — the folded surface is dropped.
    r = build_resolver({"payment_type": {"credit_card", "credit card"}})
    assert r.resolve(["credit_card"]).value == "credit_card"  # exact literal still binds
    assert r.resolve(["credit", "card"]) is None


def test_typed_rows_restores_engine_types_for_string_only_engines() -> None:
    from decimal import Decimal

    rows = [{"score": "1", "price": "9.50", "ratio": "0.5", "flag": "true", "zip": "01234", "bad": "x"}]
    types = {"score": "bigint", "price": "decimal(10,2)", "ratio": "double", "flag": "boolean", "zip": "varchar"}
    (row,) = typed_rows(rows, {**types, "bad": "integer"})
    assert row == {"score": 1, "price": Decimal("9.50"), "ratio": 0.5, "flag": True, "zip": "01234", "bad": "x"}


def test_typed_rows_leaves_natively_typed_rows_alone() -> None:
    rows = [{"score": 1}]
    assert typed_rows(rows, {}) is rows


def test_athena_numeric_entity_binds_unquoted() -> None:
    # The live bug: Athena's "1" bound as '1' against a bigint column → TYPE_MISMATCH.
    (row,) = typed_rows([{"review_score": "1"}], {"review_score": "bigint"})
    hit = build_resolver({"review_score": {row["review_score"]}}).resolve(["1"])
    assert hit is not None and hit.value == 1 and isinstance(hit.value, int)


@pytest.mark.asyncio
async def test_each_language_gets_its_own_index(monkeypatch) -> None:
    # Names are folded per language, so an index built for one must never serve another.
    built: list[str | None] = []
    real = value_index.build_resolver

    def spy(values, language=None):
        built.append(language)
        return real(values, "en")  # only an English lexicon ships; the key is what's under test

    monkeypatch.setattr(value_index, "build_resolver", spy)

    async def run_sql(sql, namespace, data_source_id, profile):
        return [{"v": "US"}]

    index = SqlValueIndex(run_sql)
    await index.resolver_for("ns", _DEFS, {"userId": "alice"}, "en")
    await index.resolver_for("ns", _DEFS, {"userId": "alice"}, "en")
    await index.resolver_for("ns", _DEFS, {"userId": "alice"}, "nb")
    assert built == ["en", "nb"]
