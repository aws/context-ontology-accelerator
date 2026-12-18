# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A governed SQL catalog and the same catalog over a graph give the Tier 1 matcher the same input.

Only dataset sources and segment bodies differ between the two; the matcher view (definitions, member space, values,
the segment each condition stands for) must not.
"""

from __future__ import annotations

import asyncio
import json
import sys

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import source_from_record
from coa_serve.tier1.matcher.spacy import build_registry
from coa_serve.tier1.matcher_catalog import Constraint, MatcherView, SegmentRef, matcher_view
from coa_serve.tier1.metric_types import Op

pytestmark = pytest.mark.unit

NS = "N1"
CH = "https://example.test/music#"
GENRES = ["Hip Hop/Rap", "Jazz", "Rock"]
COUNTRIES = ["Canada", "USA"]
MATCHING = {"triggers": ["bought", "listens to"], "synonyms": ["genre buyers"]}


def _docs(sql: bool) -> list[tuple[str, dict]]:
    src = "music_sql" if sql else "music_graph"

    def dataset(name: str, table: str, cls: str, key: str, fields: list[tuple[str, str, str]]) -> dict:
        out = [{"name": key, "datatype": "string" if sql else "iri"}]
        for f, dt, pred in fields:
            entry: dict = {"name": f, "datatype": dt, "dimension": f == "country"}
            if not sql:
                entry["expr"] = {"predicate": CH + pred}
            out.append(entry)
        source = {"dataSourceId": src, **({"table": table} if sql else {"graphClass": CH + cls})}
        return {"name": name, "source": source, "primaryKey": [key], "fields": out}

    customers = dataset("customers", "customers", "Customer", "customer_id", [("country", "string", "country")])
    lines = dataset("lines", "lines", "Line", "line_id", [("genre", "string", "genreName")])
    if sql:
        lines["fields"].append({"name": "customer_id", "datatype": "string"})
    identity = (
        {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}
        if sql
        else {"kind": "RDF_IRI", "class": CH + "Customer", "memberVariable": "member"}
    )
    rel = {"name": "line_of_customer", "from": "lines", "to": "customers", "cardinality": "MANY_TO_ONE"}
    rel |= (
        {"fromColumns": ["customer_id"], "toColumns": ["customer_id"]}
        if sql
        else {"graph": {"predicate": CH + "purchased", "direction": "OBJECT_TO_SUBJECT"}}
    )
    genre = {"name": "genre", "type": "enum", "allowedValues": GENRES, "valueSynonyms": {"rap": "Hip Hop/Rap"}}
    country = {"name": "country", "type": "enum", "allowedValues": COUNTRIES, "valueSynonyms": {"us": "USA"}}
    if sql:
        genre["operator"] = country["operator"] = "="
        bought = {"scope": {"dataset": "lines"}, "body": {"sqlText": "genre = :genre"}}
        lives = {"scope": {"dataset": "customers"}, "body": {"sqlText": "country = :country"}}
    else:
        sparql = lambda text: {"sparql": {"languageVersion": "1.1", "memberVariable": "member", "text": text}}  # noqa: E731
        bought = {
            "scope": {"entityId": "customer"},
            "body": sparql(f"?member <{CH}purchased> ?l . ?l <{CH}genreName> ?genre"),
        }
        lives = {"scope": {"entityId": "customer"}, "body": sparql(f"?member <{CH}country> ?country")}
    return [
        ("dataset", customers),
        ("dataset", lines),
        (
            "entity",
            {
                "name": "customer",
                "identity": identity,
                "dimensions": ["customers.country"],
                "matching": {"subject": ["buyers"]},
            },
        ),
        ("relationship", rel),
        (
            "segment",
            {"name": "boughtGenre", "parameters": [genre], "absence": "no_row_or_edge", "matching": MATCHING, **bought},
        ),
        ("segment", {"name": "livesIn", "parameters": [country], "absence": "no_row_or_edge", **lives}),
    ]


def _view(sql: bool) -> MatcherView:
    cat = Catalog()
    record = (
        {"sourceId": "music_sql", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}
        if sql
        else {"sourceId": "music_graph", "sourceSubType": "RDF_SPARQL"}
    )
    cat.register_source(NS, source_from_record(record))
    for kind, doc in _docs(sql):
        if kind == "entity":
            cat.create_entity(NS, doc, entity_id="customer")
        else:
            getattr(cat, f"create_{kind}")(NS, doc)
    view = matcher_view(cat, NS, "customer")
    assert view is not None
    return view


def _shape(view: MatcherView) -> tuple:
    (d,) = view.definitions
    return (
        d.name,
        tuple(d.synonyms),
        tuple(d.triggers),
        d.fragment.joins[0].table,
        tuple((f.column, f.op, f.param) for f in d.fragment.filters),
        d.member_space.source_table,
        dict(d.member_space.dimensions),
        tuple(d.member_space.subject),
        dict(view.segments),
        dict(view.dimension_segments),
        dict(view.values.known),
        dict(view.values.synonyms),
    )


def test_a_sql_and_a_graph_catalog_give_the_matcher_the_same_input() -> None:
    sql, graph = _view(sql=True), _view(sql=False)
    assert (sql.backend, graph.backend) == ("sql", "graph")
    assert _shape(sql) == _shape(graph)


def test_a_fact_segment_is_one_hop_named_after_its_dataset_with_no_join_condition() -> None:
    (d,) = _view(sql=False).definitions
    (join,) = d.fragment.joins
    assert (join.table, join.on) == ("lines", ())
    assert [(f.column, f.param) for f in d.fragment.filters] == [(f"{join.alias}.genre", "genre")]
    assert (tuple(d.triggers), tuple(d.synonyms)) == (("bought", "listens to"), ("genre buyers",))


def test_a_member_field_segment_is_a_dimension_the_call_names_by_its_segment() -> None:
    view = _view(sql=True)
    assert [d.name for d in view.definitions] == ["boughtGenre"]
    assert view.definitions[0].member_space.dimensions == {"country": "m.country"}
    assert view.dimension_segments["country"] == SegmentRef(
        "livesIn", "country", {"canada": "Canada", "usa": "USA", "us": "USA"}
    )


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
def test_an_entity_with_only_member_field_segments_still_gives_the_matcher_its_member_space(sql: bool) -> None:
    """No condition to register, yet "how many customers in Canada" is answerable: the space carries the field."""
    cat = Catalog()
    record = (
        {"sourceId": "music_sql", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}
        if sql
        else {"sourceId": "music_graph", "sourceSubType": "RDF_SPARQL"}
    )
    cat.register_source(NS, source_from_record(record))
    for kind, doc in _docs(sql):
        if kind == "segment" and doc["name"] == "boughtGenre":
            continue
        if kind == "entity":
            cat.create_entity(NS, doc, entity_id="customer")
        else:
            getattr(cat, f"create_{kind}")(NS, doc)
    view = matcher_view(cat, NS, "customer")
    assert view is not None
    (d,) = view.definitions
    assert d.fragment is None
    assert d.member_space is not None
    assert (dict(d.member_space.dimensions), tuple(d.member_space.subject)) == ({"country": "m.country"}, ("buyers",))
    assert "livesIn" not in view.segments and view.dimension_segments["country"].segment == "livesIn"
    registry = build_registry(view.definitions, view.values)
    assert registry is not None and registry.metrics() == []


def test_values_and_value_synonyms_resolve_to_the_canonical_value_of_their_class() -> None:
    values = _view(sql=False).values
    assert values.resolve(["rap"]).value == "hip hop/rap"
    assert values.resolve(["rap"]).cls == "lines.genre"
    assert values.resolve(["us"]).cls == "country"
    assert _view(sql=False).segments["boughtGenre"].stored["hip hop/rap"] == "Hip Hop/Rap"


def test_definitions_come_in_segment_name_order_whatever_the_import_order() -> None:
    """The matcher is order-sensitive and stored ids are minted in import order: the view sorts by name."""
    cat = Catalog()
    cat.register_source(
        NS, source_from_record({"sourceId": "music_sql", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"})
    )
    docs = _docs(sql=True)
    extra = {
        "name": "aBoughtGenreToo",
        "parameters": [{"name": "genre", "type": "enum", "allowedValues": GENRES, "operator": "="}],
        "absence": "no_row_or_edge",
        "scope": {"dataset": "lines"},
        "body": {"sqlText": "genre = :genre"},
    }
    for kind, doc in [*docs, ("segment", extra)]:
        if kind == "entity":
            cat.create_entity(NS, doc, entity_id="customer")
        else:
            getattr(cat, f"create_{kind}")(NS, doc)
    view = matcher_view(cat, NS, "customer")
    assert [d.name for d in view.definitions] == ["aBoughtGenreToo", "boughtGenre"]


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
def test_a_parameter_free_member_segment_is_the_universe(sql: bool) -> None:
    """Every member: the implicit include of a call that names none, as both routes need one included segment."""
    cat = Catalog()
    record = (
        {"sourceId": "music_sql", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}
        if sql
        else {"sourceId": "music_graph", "sourceSubType": "RDF_SPARQL"}
    )
    cat.register_source(NS, source_from_record(record))
    every = (
        {"scope": {"dataset": "customers"}, "body": {"sqlText": "country <> ''"}}
        if sql
        else {
            "scope": {"entityId": "customer"},
            "body": {
                "sparql": {"languageVersion": "1.1", "memberVariable": "member", "text": f"?member <{CH}country> ?c"}
            },
        }
    )
    for kind, doc in [*_docs(sql), ("segment", {"name": "everyone", "absence": "no_row_or_edge", **every})]:
        if kind == "entity":
            cat.create_entity(NS, doc, entity_id="customer")
        else:
            getattr(cat, f"create_{kind}")(NS, doc)
    view = matcher_view(cat, NS, "customer")
    assert view.universe == "everyone"
    assert "everyone" not in {d.name for d in view.definitions}


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
def test_the_evaluate_catalog_body_gives_the_same_view_as_the_catalog(sql: bool) -> None:
    """Serve reads the catalog through GET /evaluate-metrics/catalog: its documents must give the same view."""
    from coa_common.governed_model.datasets import encode_dataset
    from coa_common.governed_model.entities import encode_entity
    from coa_common.governed_model.relationships import encode_relationship
    from coa_common.governed_model.segments import encode_segment
    from coa_serve.tier1.matcher_catalog import CatalogBody

    cat = Catalog()
    record = (
        {"sourceId": "music_sql", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}
        if sql
        else {"sourceId": "music_graph", "sourceSubType": "RDF_SPARQL"}
    )
    cat.register_source(NS, source_from_record(record))
    for kind, doc in _docs(sql):
        if kind == "entity":
            cat.create_entity(NS, doc, entity_id="customer")
        else:
            getattr(cat, f"create_{kind}")(NS, doc)
    body = {
        "entities": [{"entityId": e.entity_id, **encode_entity(e)} for e in cat.entities(NS)],
        "datasets": [encode_dataset(d) for d in cat.datasets(NS)],
        "relationships": [encode_relationship(r) for r in cat.relationships(NS)],
        "segments": [{"segmentId": s.segment_id, **encode_segment(s)} for s in cat.segments(NS)],
        "metrics": [],
    }
    from_body = matcher_view(CatalogBody.decode(json.loads(json.dumps(body))), NS, "customer")
    assert from_body is not None
    assert _shape(from_body) == _shape(matcher_view(cat, NS, "customer"))


def test_the_catalogs_read_side_fields_do_not_cost_a_segment_or_a_metric_its_place() -> None:
    """The catalog route names each segment's member ``entity`` and each metric's compatible ``entities``. They are not
    part of a definition: a strict decoder refused every segment and metric, and Tier 1 saw no condition at all."""
    body = {
        "entities": [],
        "datasets": [],
        "relationships": [],
        "segments": [
            {
                "segmentId": "big",
                "name": "big",
                "entity": "invoice",
                "scope": {"dataset": "invoices"},
                "parameters": [],
                "presets": {},
                "absence": "no_row_or_edge",
                "body": {"sql": {"predicate": {"all": [{"field": "total", "op": "GT", "value": {"number": "5"}}]}}},
            }
        ],
        "metrics": [
            {
                "metricId": "n",
                "name": "n",
                "dataset": "invoices",
                "entities": ["invoice"],
                "measure": {"agg": "COUNT_DISTINCT", "field": "invoices.invoiceid"},
            }
        ],
    }
    from coa_serve.tier1.matcher_catalog import CatalogBody

    catalog = CatalogBody.decode(body)
    assert [s.name for s in catalog.segments(NS)] == ["big"]
    assert [m.name for m in catalog.metrics(NS)] == ["n"]


def _fixed_condition_view() -> MatcherView:
    """The graph catalog plus a segment that fixes its condition: thresholds only, no value to bind."""
    cat = Catalog()
    cat.register_source(NS, source_from_record({"sourceId": "music_graph", "sourceSubType": "RDF_SPARQL"}))
    big_spenders = {
        "name": "bigSpenders",
        "parameters": [{"name": "minSpend", "type": "number", "minimum": "0", "default": "100", "operator": ">"}],
        "absence": "no_row_or_edge",
        "scope": {"entityId": "customer"},
        "body": {
            "sparql": {
                "languageVersion": "1.1",
                "memberVariable": "member",
                "text": f"?member <{CH}spend> ?s . FILTER(?s > ?minSpend)",
            }
        },
        "matching": {"synonyms": ["big spenders"]},
    }
    for kind, doc in [*_docs(sql=False), ("segment", big_spenders)]:
        if kind == "entity":
            cat.create_entity(NS, doc, entity_id="customer")
        else:
            getattr(cat, f"create_{kind}")(NS, doc)
    view = matcher_view(cat, NS, "customer")
    assert view is not None
    return view


def test_a_thresholds_only_segment_is_a_condition_its_synonyms_name() -> None:
    view = _fixed_condition_view()
    (definition,) = [d for d in view.definitions if d.name == "bigSpenders"]
    assert tuple(definition.synonyms) == ("big spenders",)
    assert set(definition.fragment.parameters) == {"minSpend"}
    assert view.segments["bigSpenders"] == SegmentRef("bigSpenders", "", numbers=("minSpend",))


def test_a_fixed_condition_binds_by_name_and_the_call_sends_no_value_so_the_engine_applies_the_default() -> None:
    from coa_serve.tier1.composer.evaluate import to_evaluate_call
    from coa_serve.tier1.matcher.spacy import SpacyMatcher
    from coa_serve.tier1.metric_types import ResolvedCall

    view = _fixed_condition_view()
    shaped = asyncio.run(SpacyMatcher().match("how many big spenders are there", view.definitions, view.values, "en"))
    assert isinstance(shaped, ResolvedCall)
    assert [c.metric.name for c in shaped.conditions] == ["bigSpenders"]
    assert to_evaluate_call(view, shaped) == {
        "entity": "customer",
        "segments": [{"segment": "bigSpenders", "params": {}}],
        "read": "count",
    }


def test_metric_filter_call_uses_the_declared_parameter_type_for_stored_text() -> None:
    from coa_serve.tier1.matcher_catalog import CatalogBody, _filter_segments

    catalog = CatalogBody.decode(
        {
            "segments": [
                {
                    "segmentId": "s1",
                    "name": "qualified",
                    "scope": {"dataset": "customers"},
                    "parameters": [
                        {"name": "minimum", "type": "number"},
                        {"name": "code", "type": "enum", "allowedValues": ["001"]},
                    ],
                    "body": {"sqlText": "amount > :minimum AND code = :code"},
                }
            ],
            "metrics": [
                {
                    "metricId": "m1",
                    "name": "total",
                    "dataset": "customers",
                    "measure": {"agg": "SUM", "field": "customers.amount"},
                    "filters": [{"segment": "s1", "values": {"minimum": "0.8", "code": "001"}}],
                }
            ],
        }
    )
    (metric,) = catalog.metrics(NS)
    assert _filter_segments(catalog, NS, metric) == (("qualified", {"minimum": 0.8, "code": "001"}),)


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
def test_every_segment_records_what_it_compares_on_both_back_ends(sql: bool) -> None:
    view = _view(sql)
    assert view.segment_terms["livesIn"].constraints == (Constraint(None, "country", Op.EQ, param="country"),)
    (bought,) = view.segment_terms["boughtGenre"].constraints
    assert (bought.hop, bought.field, bought.op, bought.param) == ("lines", "genre", Op.EQ, "genre")


# --- the surfaces a question uses for a stored value, derived from the value itself --------------------------------


def _view_with_genres(monkeypatch: pytest.MonkeyPatch, genres: list[str], sql: bool = True) -> MatcherView:
    monkeypatch.setattr(sys.modules[__name__], "GENRES", genres)
    return _view(sql=sql)


_DERIVED_GENRES = [
    "Hip Hop/Rap",
    "Electronic Dance Music (EDM)",
    "Rock & Roll",
    "Love Song",
    "Jazz",
    "Heavy Metal Band",
]


@pytest.mark.parametrize("sql", [True, False])
@pytest.mark.parametrize(
    ("span", "stored"),
    [
        (["electronic", "dance", "music"], "electronic dance music (edm)"),  # the name without its parenthetical
        (["edm"], None),  # a parenthetical is no name: a short form is a label on the node, read from the graph
        (["love", "songs"], "love song"),  # an inflection of a common noun
        (["rock", "and", "roll"], "rock & roll"),  # a symbol spelled out
        (["roll"], None),  # a part of a name is no name of it
        (["heavy", "metal"], None),  # a shortened name is read only where a class is expected
    ],
)
def test_a_value_is_also_named_by_the_surfaces_derived_from_it(
    monkeypatch: pytest.MonkeyPatch, sql: bool, span: list[str], stored: str | None
) -> None:
    values = _view_with_genres(monkeypatch, _DERIVED_GENRES, sql).values
    hit = values.resolve(span)
    assert (hit.value if hit else None) == stored
    assert stored is None or hit.cls == "lines.genre"


def test_a_shortened_name_covering_less_than_the_share_resolves_nowhere(monkeypatch: pytest.MonkeyPatch) -> None:
    # "heavy metal" is 10 of the 14 letters of "Heavy Metal Band": under the default share of 0.8, no.
    values = _view_with_genres(monkeypatch, _DERIVED_GENRES).values
    assert values.resolve_short_as(["heavy", "metal"], "lines.genre") is None


def test_a_shortened_name_unique_in_its_class_resolves_where_the_class_is_expected_and_the_share_allows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TIER1_VALUE_NAME_SHARE", "0.6")
    values = _view_with_genres(monkeypatch, _DERIVED_GENRES).values
    hit = values.resolve_short_as(["heavy", "metal"], "lines.genre")
    assert hit is not None and hit.value == "heavy metal band"


def test_a_derived_surface_never_takes_over_an_authored_value_or_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    # "rap" is an authored alias of "Hip Hop/Rap"; a value that would derive it too must not steal it.
    values = _view_with_genres(monkeypatch, ["Hip Hop/Rap", "Rap Metal", "Jazz"]).values
    assert values.resolve(["rap"]).value == "hip hop/rap"
    assert values.resolve(["jazz"]).value == "jazz"


def test_a_digits_only_iri_tail_is_an_identifier_not_a_name() -> None:
    """Value ids that are numbers (".../genre/5") must not be named by a number in the question."""
    from coa_serve.tier1.matcher_catalog import _iri_surfaces

    assert _iri_surfaces("https://example.test/id/genre/5", "Harbor Cup") == {"harbor cup"}
    assert _iri_surfaces("https://example.test/id/genre/5", None) == set()
    assert _iri_surfaces("https://example.test/id/genre/Harbor_Cup", None) == {"harbor cup"}
    # A label that is itself a number is a real name and still counts.
    assert _iri_surfaces("https://example.test/id/network/7982", "10") == {"10"}


def test_a_digits_only_iri_literal_is_spoken_as_itself_not_as_its_number() -> None:
    from coa_serve.tier1.value_index import spoken_name

    assert spoken_name("https://example.test/id/genre/5") == "https://example.test/id/genre/5"
    assert spoken_name("https://example.test/id/app/youtube_tv") == "youtube_tv"
    assert spoken_name("plain value") == "plain value"


# --- a graph value parameter bound on a predicate no dataset field declares ----------------------------------------

STATES = ["California", "Texas"]
# The body, and the operator a parameter declares for it (a parameter bound as an object compares nothing).
_STATE_BODIES = {
    "object": (f"?member <{CH}stateOfResidence> ?state", None),
    "filter": (f"?member <{CH}stateOfResidence> ?st . FILTER (?st = ?state)", "="),
}


def _enum(name: str, values: list[str], operator: str | None = None) -> dict:
    return {"name": name, "type": "enum", "allowedValues": values, **({"operator": operator} if operator else {})}


def _graph_view_with(segment: dict) -> MatcherView:
    """The graph catalog plus ``segment`` (scoped to the entity unless it says otherwise)."""
    cat = Catalog()
    cat.register_source(NS, source_from_record({"sourceId": "music_graph", "sourceSubType": "RDF_SPARQL"}))
    text = segment.pop("text")
    doc = {
        "absence": "no_row_or_edge",
        "scope": {"entityId": "customer"},
        "body": {"sparql": {"languageVersion": "1.1", "memberVariable": "member", "text": text}},
        **segment,
    }
    for kind, d in [*_docs(sql=False), ("segment", doc)]:
        if kind == "entity":
            cat.create_entity(NS, d, entity_id="customer")
        else:
            getattr(cat, f"create_{kind}")(NS, d)
    view = matcher_view(cat, NS, "customer")
    assert view is not None
    return view


def _state_view(text: str, operator: str | None, states: list[str] = STATES) -> MatcherView:
    """An enum segment on ``stateOfResidence``, a predicate no member field declares."""
    return _graph_view_with({"name": "livesInState", "parameters": [_enum("state", states, operator)], "text": text})


@pytest.mark.parametrize(("text", "operator"), _STATE_BODIES.values(), ids=_STATE_BODIES.keys())
def test_a_graph_enum_segment_on_an_undeclared_predicate_names_its_values(text: str, operator: str | None) -> None:
    from coa_serve.tier1.composer.evaluate import to_evaluate_call
    from coa_serve.tier1.matcher.spacy import SpacyMatcher
    from coa_serve.tier1.metric_types import ResolvedCall

    view = _state_view(text, operator)
    assert view.segments["livesInState"] == SegmentRef(
        "livesInState", "state", {"california": "California", "texas": "Texas"}
    )
    assert view.values.resolve(["california"]).cls == "livesInState.state"
    assert view.segment_terms["livesInState"].constraints == (
        Constraint("livesInState", "state", Op.EQ, param="state"),
    )
    shaped = asyncio.run(SpacyMatcher().match("how many buyers in California", view.definitions, view.values, "en"))
    assert isinstance(shaped, ResolvedCall)
    call = to_evaluate_call(view, shaped)
    assert call["segments"] == [{"segment": "livesInState", "params": {"state": "California"}}]


@pytest.mark.parametrize("kind", ["entity", "enum"])
def test_a_member_dataset_segment_on_an_undeclared_predicate_is_read(kind: str) -> None:
    parameter = (
        {"name": "home", "type": "entity", "entityClass": CH + "City"} if kind == "entity" else _enum("home", STATES)
    )
    view = _graph_view_with(
        {
            "name": "livesAt",
            "parameters": [parameter],
            "scope": {"dataset": "customers"},
            "text": f"?member <{CH}livesAt> ?home",
        }
    )
    assert view.segments["livesAt"].parameter == "home"


def _not_matchable(segment: dict) -> list[tuple[str, str, str, str]]:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        view = _graph_view_with(segment)
    assert segment["name"] not in view.segments
    return [
        (e["log_level"], e["segment"], e["entity"], e["reason"])
        for e in logs
        if e["event"] == "tier1_segment_not_matchable"
    ]


def test_a_fact_dataset_segment_on_an_undeclared_predicate_is_not_read_and_says_so() -> None:
    fact = {
        "name": "boughtLabel",
        "parameters": [_enum("label", STATES)],
        "scope": {"dataset": "lines"},
        "text": f"?member <{CH}purchased> ?l . ?l <{CH}label> ?label",
    }
    assert _not_matchable(fact) == [("info", "boughtLabel", "customer", "no_value_parameter")]


def test_a_segment_with_parameters_that_nothing_binds_is_logged_not_silently_dropped() -> None:
    unbound = {
        "name": "livesInState",
        "parameters": [_enum("state", STATES, "<")],
        "text": f"?member <{CH}stateOfResidence> ?st . FILTER (?st < ?state)",
    }
    assert _not_matchable(unbound) == [("info", "livesInState", "customer", "no_value_parameter")]


def test_a_segment_with_two_value_parameters_is_logged_not_silently_dropped() -> None:
    two = {
        "name": "livesInRegion",
        "parameters": [_enum("state", STATES), _enum("region", ["West", "South"])],
        "text": f"?member <{CH}stateOfResidence> ?state . ?member <{CH}region> ?region",
    }
    assert _not_matchable(two) == [("info", "livesInRegion", "customer", "several_value_parameters")]


def test_the_rebuild_with_values_read_does_not_log_a_drop_again() -> None:
    from structlog.testing import capture_logs

    cat = Catalog()
    cat.register_source(NS, source_from_record({"sourceId": "music_graph", "sourceSubType": "RDF_SPARQL"}))
    for kind, d in _docs(sql=False):
        if kind == "entity":
            cat.create_entity(NS, d, entity_id="customer")
        else:
            getattr(cat, f"create_{kind}")(NS, d)
    cat.create_segment(
        NS,
        {
            "name": "livesInRegion",
            "parameters": [_enum("state", STATES), _enum("region", ["West", "South"])],
            "absence": "no_row_or_edge",
            "scope": {"entityId": "customer"},
            "body": {
                "sparql": {
                    "languageVersion": "1.1",
                    "memberVariable": "member",
                    "text": f"?member <{CH}stateOfResidence> ?state . ?member <{CH}region> ?region",
                }
            },
        },
    )
    with capture_logs() as logs:
        matcher_view(cat, NS, "customer", {})
    assert [e for e in logs if e["event"] == "tier1_segment_not_matchable"] == []


def test_an_undeclared_enum_value_another_class_also_names_is_resolved_only_in_context() -> None:
    values = _state_view(*_STATE_BODIES["filter"], ["California", "Canada"]).values
    assert values.resolve(["canada"]) is None
    assert values.resolve_as(["canada"], "country").value == "canada"
    assert values.resolve_as(["canada"], "livesInState.state").value == "canada"


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
def test_segments_every_field_declares_are_read_as_before_and_none_is_dropped(sql: bool) -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        view = _view(sql)
    assert set(view.segments) == {"boughtGenre"} and view.dimension_segments["country"].segment == "livesIn"
    assert [e for e in logs if e["event"] == "tier1_segment_not_matchable"] == []
