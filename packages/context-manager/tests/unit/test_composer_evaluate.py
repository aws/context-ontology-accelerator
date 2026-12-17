# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The governed composer: a matched call becomes the same EvaluateMetrics call for a SQL and a graph catalog."""

from __future__ import annotations

from dataclasses import replace

import pytest
from coa_serve.tier1.composer.evaluate import GRAPH, SQL, to_evaluate_call
from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.matcher_catalog import MatcherView
from coa_serve.tier1.metric_types import (
    ComposeRefusal,
    Condition,
    ConditionGroup,
    Filter,
    FragmentMetric,
    Op,
    Polarity,
    Read,
    RefusalReason,
    ResolvedCall,
)

from .test_matcher_catalog import _view

pytestmark = pytest.mark.unit


def _bought(view: MatcherView, genre: str, polarity: Polarity = Polarity.INCLUDE) -> Condition:
    (d,) = [d for d in view.definitions if d.name == "boughtGenre"]
    return Condition(d.fragment, {"genre": genre}, polarity)


def _lives(country: str, polarity: Polarity = Polarity.INCLUDE) -> Condition:
    attr = FragmentMetric(name="attr:country", filters=(Filter("m.country", Op.EQ, value=country),))
    return Condition(attr, {}, polarity)


def _call(view: MatcherView, *conditions: Condition, **kw) -> dict | ComposeRefusal:
    return to_evaluate_call(view, ResolvedCall(space=view.definitions[0].member_space, conditions=conditions, **kw))


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
def test_a_condition_names_its_governed_segment_with_the_stored_value(sql: bool) -> None:
    view = _view(sql)
    assert _call(view, _bought(view, "hip hop/rap"), read=Read.COUNT) == {
        "entity": "customer",
        "segments": [{"segment": "boughtGenre", "params": {"genre": "Hip Hop/Rap"}}],
        "read": "count",
    }


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
def test_a_member_dimension_value_is_the_segment_comparing_that_field(sql: bool) -> None:
    view = _view(sql)
    call = _call(view, _bought(view, "jazz"), _lives("usa"), read=Read.MEMBERS)
    assert call["segments"] == [
        {"segment": "boughtGenre", "params": {"genre": "Jazz"}},
        {"segment": "livesIn", "params": {"country": "USA"}},
    ]
    assert (call["read"], call["maxMembers"]) == ("members", 10_000)


@pytest.mark.parametrize(("setting", "bound"), [("250", 250), ("", 10_000), ("0", 10_000), ("many", 10_000)])
def test_a_members_read_asks_for_tier1_max_members(monkeypatch: pytest.MonkeyPatch, setting: str, bound: int) -> None:
    monkeypatch.setenv("TIER1_MAX_MEMBERS", setting)
    view = _view(True)
    assert _call(view, _bought(view, "jazz"), read=Read.MEMBERS)["maxMembers"] == bound


def test_both_catalogs_give_the_same_call() -> None:
    sql, graph = _view(True), _view(False)
    for conditions, kw in [
        ((_bought(sql, "rock"),), {"read": Read.COUNT}),
        ((_bought(sql, "rock"), _bought(sql, "jazz")), {"logic": "OR"}),
        ((_lives("canada"), _bought(sql, "rock", Polarity.EXCLUDE)), {}),
    ]:
        graph_conditions = tuple(
            Condition(graph.definitions[0].fragment, c.params, c.polarity) if c.metric.name == "boughtGenre" else c
            for c in conditions
        )
        assert _call(sql, *conditions, **kw) == _call(graph, *graph_conditions, **kw)


def test_or_and_exclusion_and_groups_keep_their_shape() -> None:
    view = _view(True)
    either = _call(view, _bought(view, "rock"), _bought(view, "jazz"), logic="OR", read=Read.COUNT)
    assert either["segmentLogic"] == "OR"
    excluded = _call(view, _lives("canada"), _bought(view, "rock", Polarity.EXCLUDE), read=Read.COUNT)
    assert excluded["segments"][1] == {"segment": "boughtGenre", "params": {"genre": "Rock"}, "polarity": "exclude"}
    grouped = _call(
        view,
        _lives("usa"),
        groups=(ConditionGroup("OR", (_bought(view, "rock"), _bought(view, "jazz"))),),
        read=Read.COUNT,
    )
    assert grouped["segmentGroups"] == [
        {
            "logic": "OR",
            "segments": [
                {"segment": "boughtGenre", "params": {"genre": "Rock"}},
                {"segment": "boughtGenre", "params": {"genre": "Jazz"}},
            ],
        }
    ]


def test_a_group_by_is_a_member_count_per_governed_dimension() -> None:
    view = _view(False)
    call = _call(view, _bought(view, "rock"), group_by="country")
    assert (call["metrics"], call["groupBy"]) == (["member_count"], [{"field": "customers.country"}])


def test_a_call_with_no_included_segment_without_a_universe_is_refused() -> None:
    view = _view(True)  # this catalog declares no parameter-free member segment
    refused = _call(view, _bought(view, "rock", Polarity.EXCLUDE), read=Read.COUNT)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_COMPOSITION


def test_a_dimension_with_no_segment_is_a_filter_on_sql_and_refused_on_graph() -> None:
    attr = FragmentMetric(name="attr:city", filters=(Filter("m.city", Op.EQ, value="Paris"),))
    for view, caps in ((_view(True), SQL), (_view(False), GRAPH)):
        object.__setattr__(view, "dimensions", {**view.dimensions, "city": "customers.city"})
        call = to_evaluate_call(
            view,
            ResolvedCall(
                space=view.definitions[0].member_space, conditions=(_bought(view, "rock"), Condition(attr, {}))
            ),
            caps,
        )
        if caps is SQL:
            assert call["filters"] == [{"dimension": "customers.city", "operator": "equals", "values": ["Paris"]}]
        else:
            assert isinstance(call, ComposeRefusal) and call.reason is RefusalReason.UNDECLARED_FILTER


def test_a_value_the_parameter_does_not_store_is_refused() -> None:
    view = _view(True)
    refused = _call(view, _bought(view, "k-pop"), read=Read.COUNT)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.NOT_IN_ENUM


def _measured_view(sql: bool) -> MatcherView:
    from coa_common.governed_model.catalog import Catalog
    from coa_common.governed_model.sources import source_from_record
    from coa_serve.tier1.matcher_catalog import matcher_view

    from .test_matcher_catalog import NS, _docs

    cat = Catalog()
    record = (
        {"sourceId": "music_sql", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}
        if sql
        else {"sourceId": "music_graph", "sourceSubType": "RDF_SPARQL"}
    )
    cat.register_source(NS, source_from_record(record))
    docs = [
        *_docs(sql),
        ("metric", {"name": "lines_bought", "dataset": "lines", "measure": {"agg": "COUNT", "field": "lines.line_id"}}),
    ]
    for kind, doc in docs:
        if kind == "entity":
            cat.create_entity(NS, doc, entity_id="customer")
        elif kind == "metric":
            cat.create_metric(NS, doc, "tester")
        else:
            getattr(cat, f"create_{kind}")(NS, doc)
    view = matcher_view(cat, NS, "customer")
    assert view is not None
    return view


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
def test_the_entity_s_governed_metrics_are_measures_of_every_condition(sql: bool) -> None:
    view = _measured_view(sql)
    assert view.measures == ("lines_bought",)
    assert set(view.definitions[0].fragment.measures) == {"lines_bought"}


def test_a_measured_call_names_the_metric_and_groups_by_a_dimension() -> None:
    view = _measured_view(True)
    space = view.definitions[0].member_space
    one = to_evaluate_call(view, ResolvedCall(space=space, conditions=(_bought(view, "jazz"),), measure="lines_bought"))
    assert one["metrics"] == ["lines_bought"] and "read" not in one
    by = to_evaluate_call(
        view, ResolvedCall(space=space, conditions=(_bought(view, "jazz"),), measure="lines_bought", group_by="country")
    )
    assert (by["metrics"], by["groupBy"]) == (["lines_bought"], [{"field": "customers.country"}])
    unknown = to_evaluate_call(view, ResolvedCall(space=space, conditions=(_bought(view, "jazz"),), measure="revenue"))
    assert isinstance(unknown, ComposeRefusal) and unknown.reason is RefusalReason.UNKNOWN_MEASURE


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
def test_a_negated_dimension_value_excludes_its_segment(sql: bool) -> None:
    # "Which customers are not from the USA?" reads as country != USA: the call must exclude, never include.
    view = _view(sql)
    attr = FragmentMetric(name="attr:country", filters=(Filter("m.country", Op.NE, value="usa"),))
    call = _call(view, _bought(view, "jazz"), Condition(attr, {}), read=Read.COUNT)
    assert call["segments"][1] == {"segment": "livesIn", "params": {"country": "USA"}, "polarity": "exclude"}
    twice = _call(view, _bought(view, "jazz"), Condition(attr, {}, Polarity.EXCLUDE), read=Read.COUNT)
    assert twice["segments"][1] == {"segment": "livesIn", "params": {"country": "USA"}}


def test_a_range_on_a_dimension_value_is_refused() -> None:
    view = _view(True)
    attr = FragmentMetric(name="attr:country", filters=(Filter("m.country", Op.GT, value="usa"),))
    refused = _call(view, _bought(view, "jazz"), Condition(attr, {}), read=Read.COUNT)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_FEATURE


def test_an_excluded_range_on_a_dimension_is_refused_not_raised() -> None:
    # The grounder's "not between 1980 and 1990" is one excluded condition with two bounds.
    view = _view(True)
    bounds = (Filter("m.country", Op.GTE, value="a"), Filter("m.country", Op.LTE, value="m"))
    attr = FragmentMetric(name="attr:country", filters=bounds)
    refused = _call(view, _bought(view, "jazz"), Condition(attr, {}, Polarity.EXCLUDE), read=Read.COUNT)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_FEATURE


DOMESTIC_COUNT = {
    "name": "domestic_count",
    "dataset": "customers",
    "measure": {"agg": "COUNT_DISTINCT", "field": "customers.customer_id"},
    "filters": [{"segment": "livesIn", "values": {"country": "USA"}}],
    "aiContext": {"synonyms": ["home market count"]},
}


def _metric_view(
    sql: bool,
    *,
    universe: bool = False,
    metrics: tuple[dict, ...] = (DOMESTIC_COUNT,),
    unreadable: tuple[str, ...] = (),
    segments: tuple[dict, ...] = (),
) -> MatcherView:
    """The catalog plus governed metrics that bind a segment filter: matchable by their name and synonyms.

    ``unreadable`` segments are left out of the catalog the view reads, as for a caller who may not read them.
    """
    from coa_common.governed_model.catalog import Catalog
    from coa_common.governed_model.sources import source_from_record
    from coa_serve.tier1.matcher_catalog import CatalogBody, matcher_view

    from .test_matcher_catalog import NS, _docs

    # Some callers store colliding definitions on purpose, as a catalog an earlier build stored: the read side must
    # still drop or decline the shared term, so the save-time ambiguity check is off here.
    cat = Catalog(refuse_ambiguous_terms=False)
    record = (
        {"sourceId": "music_sql", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"}
        if sql
        else {"sourceId": "music_graph", "sourceSubType": "RDF_SPARQL"}
    )
    cat.register_source(NS, source_from_record(record))
    docs = [*_docs(sql), *(("segment", doc) for doc in segments)]
    for kind, doc in docs:
        if kind == "dataset" and doc["name"] == "customers":
            doc["fields"] = [*doc["fields"], {"name": "spend", "datatype": "integer"}]
    if universe:
        docs.append(
            (
                "segment",
                {
                    "name": "everyone",
                    "absence": "no_row_or_edge",
                    "scope": {"dataset": "customers"},
                    "body": {"sqlText": "country <> ''"},
                },
            )
        )
    for kind, doc in docs:
        if kind == "entity":
            cat.create_entity(NS, doc, entity_id="customer")
        else:
            getattr(cat, f"create_{kind}")(NS, doc)
    ids = {s.name: s.segment_id for s in cat.segments(NS)}
    for metric in metrics:
        filters = [{**f, "segment": ids[f["segment"]]} for f in metric.get("filters", [])]
        cat.create_metric(NS, {**metric, "filters": filters}, "tester")
    read = cat
    if unreadable:
        read = CatalogBody(
            tuple(cat.datasets(NS)),
            tuple(cat.entities(NS)),
            tuple(cat.relationships(NS)),
            tuple(s for s in cat.segments(NS) if s.name not in unreadable),
            tuple(cat.metrics(NS)),
        )
    view = matcher_view(read, NS, "customer")
    assert view is not None
    return view


BIG_SPENDERS = {
    "name": "bigSpenders",
    "scope": {"dataset": "customers"},
    "parameters": [{"name": "minAmount", "type": "number", "minimum": "0", "default": "50", "operator": ">"}],
    "body": {"sqlText": "spend > :minAmount"},
    "absence": "no_row_or_edge",
}
DOMESTIC_ONLY = {
    "name": "domesticOnly",
    "scope": {"dataset": "customers"},
    "body": {"sqlText": "country = 'USA'"},
    "absence": "no_row_or_edge",
}


def _spenders_view() -> MatcherView:
    """A metric of the members who spend over 100, beside a threshold segment whose own default is 50."""
    metric = {
        **DOMESTIC_COUNT,
        "name": "spenders_count",
        "aiContext": {"synonyms": []},
        "filters": [{"segment": "bigSpenders", "values": {"minAmount": 100}}],
    }
    return _metric_view(True, metrics=(metric,), segments=(BIG_SPENDERS,))


def _spenders(view: MatcherView, polarity: Polarity = Polarity.INCLUDE, **params: object) -> Condition:
    (d,) = [d for d in view.definitions if d.name == "bigSpenders"]
    return Condition(d.fragment, params, polarity)


def _metric_condition(view: MatcherView, name: str) -> Condition:
    (d,) = [d for d in view.definitions if d.name == name]
    return Condition(d.fragment, {})


@pytest.mark.parametrize(
    ("polarity", "params", "empty"),
    [
        (Polarity.EXCLUDE, {"minAmount": 50}, True),  # everyone over 100 is over 50
        (Polarity.EXCLUDE, {}, True),  # the unstated threshold is the default, 50
        (Polarity.EXCLUDE, {"minAmount": 100}, True),  # the metric's own threshold
        (Polarity.EXCLUDE, {"minAmount": 500}, False),  # members between 100 and 500 are left
        (Polarity.INCLUDE, {"minAmount": 500}, False),  # a subset of the metric's members
        (Polarity.INCLUDE, {"minAmount": 50}, False),  # the metric's members, wider than asked
        (Polarity.INCLUDE, {}, False),
    ],
)
def test_a_threshold_condition_is_compared_with_the_metric_s_threshold_by_the_segment_s_operator(
    polarity: Polarity, params: dict, empty: bool
) -> None:
    view = _spenders_view()
    call = _call(view, _metric_condition(view, "spenders_count"), _spenders(view, polarity, **params))
    if empty:
        assert isinstance(call, ComposeRefusal) and call.reason is RefusalReason.UNSUPPORTED_COMPOSITION
        assert "spenders_count" in call.detail and "bigSpenders" in call.detail
    else:
        assert isinstance(call, dict) and call["metrics"] == ["spenders_count"]


def _domestic_only_view(*, unreadable: tuple[str, ...] = ()) -> MatcherView:
    metric = {
        **DOMESTIC_COUNT,
        "name": "usa_count",
        "aiContext": {"synonyms": []},
        "filters": [{"segment": "domesticOnly", "values": {}}],
    }
    return _metric_view(True, metrics=(metric,), segments=(DOMESTIC_ONLY,), unreadable=unreadable)


@pytest.mark.parametrize(
    ("country", "polarity", "empty"),
    [
        ("canada", Polarity.INCLUDE, True),  # a member of a fixed USA segment is not in Canada
        ("usa", Polarity.INCLUDE, False),
        ("usa", Polarity.EXCLUDE, True),
        ("canada", Polarity.EXCLUDE, False),
    ],
)
def test_a_value_condition_is_compared_with_a_fixed_segment_of_the_metric(
    country: str, polarity: Polarity, empty: bool
) -> None:
    view = _domestic_only_view()
    call = _call(view, _metric_condition(view, "usa_count"), _lives(country, polarity))
    if empty:
        assert isinstance(call, ComposeRefusal) and call.reason is RefusalReason.UNSUPPORTED_COMPOSITION
    else:
        assert isinstance(call, dict) and call["metrics"] == ["usa_count"]


@pytest.mark.parametrize(("country", "empty"), [("Canada", True), ("USA", False)])
def test_a_dimension_filter_is_compared_with_the_metric_s_filter_on_the_same_field(country: str, empty: bool) -> None:
    view = _domestic_only_view(unreadable=("livesIn",))  # no segment compares the country: a dimension filter
    attr = FragmentMetric(name="attr:country", filters=(Filter("m.country", Op.EQ, value=country),))
    call = _call(view, _metric_condition(view, "usa_count"), Condition(attr, {}))
    if empty:
        assert isinstance(call, ComposeRefusal) and call.reason is RefusalReason.UNSUPPORTED_COMPOSITION
        assert "country=Canada" in call.detail
    else:
        assert isinstance(call, dict) and call["filters"][0]["values"] == ["USA"]


def test_a_relation_that_cannot_be_decided_is_refused_not_answered() -> None:
    # The segment's threshold has no default, so what an unstated "big spenders" excludes is not known.
    no_default = {**BIG_SPENDERS, "parameters": [{**BIG_SPENDERS["parameters"][0], "default": None}]}
    no_default["parameters"][0].pop("default")
    metric = {
        **DOMESTIC_COUNT,
        "name": "spenders_count",
        "aiContext": {"synonyms": []},
        "filters": [{"segment": "bigSpenders", "values": {"minAmount": 100}}],
    }
    view = _metric_view(True, metrics=(metric,), segments=(no_default,))
    call = _call(view, _metric_condition(view, "spenders_count"), _spenders(view, Polarity.EXCLUDE))
    assert isinstance(call, ComposeRefusal) and "cannot tell" in call.detail
    stated = _call(view, _metric_condition(view, "spenders_count"), _spenders(view, Polarity.EXCLUDE, minAmount=500))
    assert isinstance(stated, dict)


def _ask(view: MatcherView, question: str) -> object:
    import asyncio

    from coa_serve.tier1.matcher.spacy import SpacyMatcher

    return asyncio.run(SpacyMatcher().match(question, view.definitions, view.values, "en"))


@pytest.mark.parametrize("sql", [True, False], ids=["sql", "graph"])
def test_a_governed_metric_is_a_definition_named_by_its_name_and_synonyms(sql: bool) -> None:
    view = _metric_view(sql)
    (d,) = [d for d in view.definitions if d.name == "domestic_count"]
    assert tuple(d.synonyms) == ("home market count", "domestic count")
    assert not d.fragment.parameters
    ref = view.metric_conditions["domestic_count"]
    assert ref.metric == "domestic_count"
    assert ref.filter_segments == (("livesIn", {"country": "USA"}),)


@pytest.mark.parametrize("question", ["what is the domestic count?", "what is the home market count"])
def test_a_question_naming_a_governed_metric_evaluates_that_metric_not_a_bare_segment_count(question: str) -> None:
    view = _metric_view(True)
    shaped = _ask(view, question)
    assert isinstance(shaped, ResolvedCall), shaped
    # No universe: the metric's own filter segment is the included segment; the metric (with its filter) is measured.
    assert to_evaluate_call(view, shaped) == {
        "entity": "customer",
        "segments": [{"segment": "livesIn", "params": {"country": "USA"}}],
        "metrics": ["domestic_count"],
    }


def test_a_governed_metric_is_measured_over_the_universe_when_one_is_declared() -> None:
    view = _metric_view(True, universe=True)
    shaped = _ask(view, "what is the domestic count?")
    assert isinstance(shaped, ResolvedCall), shaped
    assert to_evaluate_call(view, shaped) == {
        "entity": "customer",
        "segments": [{"segment": "everyone", "params": {}}],
        "metrics": ["domestic_count"],
    }


def test_a_governed_metric_keeps_the_question_s_other_conditions_and_its_group_by() -> None:
    view = _metric_view(True)
    space = view.definitions[0].member_space
    (metric,) = [d for d in view.definitions if d.name == "domestic_count"]
    named = Condition(metric.fragment, {})
    call = to_evaluate_call(
        view, ResolvedCall(space=space, conditions=(named, _bought(view, "jazz")), group_by="country")
    )
    assert call == {
        "entity": "customer",
        "segments": [{"segment": "boughtGenre", "params": {"genre": "Jazz"}}],
        "metrics": ["domestic_count"],
        "groupBy": [{"field": "customers.country"}],
    }


def test_a_governed_metric_excluded_or_beside_another_metric_is_refused() -> None:
    northern_doc = {
        **DOMESTIC_COUNT,
        "name": "northern_count",
        "filters": [{"segment": "livesIn", "values": {"country": "Canada"}}],
        "aiContext": {"synonyms": ["northern market count"]},
    }
    view = _metric_view(True, metrics=(DOMESTIC_COUNT, northern_doc))
    space = view.definitions[0].member_space
    defs = {d.name: d for d in view.definitions}
    domestic, northern = Condition(defs["domestic_count"].fragment, {}), Condition(defs["northern_count"].fragment, {})
    excluded = Condition(defs["domestic_count"].fragment, {}, Polarity.EXCLUDE)
    for conditions, measure in (((domestic, northern), None), ((excluded,), None), ((domestic,), "northern_count")):
        refused = to_evaluate_call(view, ResolvedCall(space=space, conditions=conditions, measure=measure))
        assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_COMPOSITION


def test_a_filter_segment_the_caller_cannot_read_is_never_named() -> None:
    """A metric whose filter segment the caller's catalog does not list, and no universe: the call is refused."""
    hidden = _metric_view(True, unreadable=("livesIn",))
    assert hidden.metric_conditions["domestic_count"].filter_segments is None
    shaped = _ask(hidden, "what is the domestic count?")
    assert isinstance(shaped, ResolvedCall), shaped
    refused = to_evaluate_call(hidden, shaped)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_COMPOSITION


def _domestic(view: MatcherView) -> Condition:
    (d,) = [d for d in view.definitions if d.name == "domestic_count"]
    return Condition(d.fragment, {})


def test_a_condition_contradicting_the_metric_s_own_filter_is_refused_not_a_confident_zero() -> None:
    view = _metric_view(True)
    shaped = _ask(view, "what is the domestic count in Canada")
    assert isinstance(shaped, ResolvedCall), shaped
    refused = to_evaluate_call(view, shaped)
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_COMPOSITION
    assert "domestic_count" in refused.detail and "livesIn(country=Canada)" in refused.detail


@pytest.mark.parametrize("universe", [False, True], ids=["no-universe", "universe"])
def test_a_condition_repeating_the_metric_s_own_filter_is_answered(universe: bool) -> None:
    view = _metric_view(True, universe=universe)
    assert _call(view, _domestic(view), _lives("usa")) == {
        "entity": "customer",
        "segments": [{"segment": "livesIn", "params": {"country": "USA"}}],
        "metrics": ["domestic_count"],
    }


def test_an_exclusion_contradicts_the_metric_s_filter_only_when_it_excludes_the_filter_s_value() -> None:
    view = _metric_view(True, universe=True)
    refused = _call(view, _domestic(view), _lives("usa", Polarity.EXCLUDE))
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_COMPOSITION
    assert "not livesIn(country=USA)" in refused.detail
    # "not in Canada" beside a metric of the USA: redundant, answered as asked.
    call = _call(view, _domestic(view), _lives("canada", Polarity.EXCLUDE))
    assert isinstance(call, dict) and call["metrics"] == ["domestic_count"]


def test_a_group_contradicts_the_metric_s_filter_when_every_branch_it_needs_does() -> None:
    view = _metric_view(True, universe=True)
    space = view.definitions[0].member_space

    def call(logic: str, *branches: Condition) -> dict | ComposeRefusal:
        group = ConditionGroup(logic, branches)
        return to_evaluate_call(view, ResolvedCall(space=space, conditions=(_domestic(view),), groups=(group,)))

    for refused in (
        call("AND", _bought(view, "jazz"), _lives("canada")),  # every one: Canada contradicts
        call("OR", _lives("canada"), _lives("usa", Polarity.EXCLUDE)),  # any one: each contradicts
    ):
        assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_COMPOSITION
    # Any one of Canada or the USA: the USA branch holds members of the metric.
    answered = call("OR", _lives("canada"), _lives("usa"))
    assert isinstance(answered, dict) and answered["metrics"] == ["domestic_count"]


def test_a_governed_metric_or_a_group_is_refused() -> None:
    view = _metric_view(True, universe=True)
    space = view.definitions[0].member_space
    group = ConditionGroup("AND", (_bought(view, "jazz"), _bought(view, "rock")))
    refused = to_evaluate_call(
        view, ResolvedCall(space=space, conditions=(_domestic(view),), groups=(group,), logic="OR")
    )
    assert isinstance(refused, ComposeRefusal) and refused.reason is RefusalReason.UNSUPPORTED_COMPOSITION


@pytest.mark.parametrize(
    ("synonym", "kept"),
    [
        ("Hip-Hop/Rap", "a value label, folded"),
        ("rap", "a value synonym"),
        ("genre buyers", "a segment synonym"),
        ("country", "a dimension name"),
        ("bought genre", "a segment's spoken name"),
    ],
)
def test_a_metric_synonym_another_definition_says_is_dropped_with_a_warning(synonym: str, kept: str) -> None:
    from structlog.testing import capture_logs

    doc = {**DOMESTIC_COUNT, "aiContext": {"synonyms": [synonym, "home market count"]}}
    with capture_logs() as logs:
        view = _metric_view(True, metrics=(doc,))
    (d,) = [d for d in view.definitions if d.name == "domestic_count"]
    assert tuple(d.synonyms) == ("home market count", "domestic count"), kept
    assert [(e["metric"], e["term"]) for e in logs if e["event"] == "governed_metric_term_dropped"] == [
        ("domestic_count", synonym)
    ]


def _filtered_metric(name: str, synonyms: list[str], country: str = "USA") -> dict:
    return {
        **DOMESTIC_COUNT,
        "name": name,
        "aiContext": {"synonyms": synonyms},
        "filters": [{"segment": "livesIn", "values": {"country": country}}],
    }


def test_a_metric_s_own_name_and_another_metric_s_synonym_are_one_term_the_question_does_not_settle() -> None:
    from structlog.testing import capture_logs

    abroad = _filtered_metric("abroad_count", ["domestic count"], "Canada")
    with capture_logs() as logs:
        view = _metric_view(True, metrics=(abroad, DOMESTIC_COUNT))
    by_name = {d.name: d for d in view.definitions}
    assert tuple(by_name["abroad_count"].synonyms) == ("abroad count",)  # the definition keeps no rival's term
    assert "domestic count" in by_name["domestic_count"].synonyms
    # ... but the term is recorded with both definitions, and the warning names the other one.
    assert [
        (e["metric"], e["term"], e["candidates"]) for e in logs if e["event"] == "governed_metric_term_dropped"
    ] == [("abroad_count", "domestic count", ["metric domestic_count"])]
    (holders,) = [h for t, h in view.definitions[0].member_space.shared_terms.items() if t == "domestic count"]
    assert [(h.kind, h.name) for h in holders] == [("metric", "abroad_count"), ("metric", "domestic_count")]
    shaped = _ask(view, "what is the domestic count?")
    assert isinstance(shaped, MatchDecline)
    assert "'domestic count' names 2 metrics (abroad_count, domestic_count)" in shaped.reason
    # A name only one of them says still answers.
    shaped = _ask(view, "what is the abroad count?")
    assert isinstance(shaped, ResolvedCall), shaped
    assert [c.metric.name for c in shaped.conditions] == ["abroad_count"]


def test_a_term_two_metrics_list_as_synonyms_belongs_to_neither() -> None:
    first = _filtered_metric("abroad_count", ["overseas count"], "Canada")
    second = _filtered_metric("northern_count", ["overseas count"], "Canada")
    view = _metric_view(True, metrics=(first, second))
    assert {d.name: tuple(d.synonyms) for d in view.definitions if d.name.endswith("_count")} == {
        "abroad_count": ("abroad count",),
        "northern_count": ("northern count",),
    }
    shaped = _ask(view, "what is the overseas count?")
    # declined, and the reason names the term and each metric that says it
    assert isinstance(shaped, MatchDecline)
    assert "'overseas count' names 2 metrics (abroad_count, northern_count)" in shaped.reason


def test_two_metrics_of_one_spoken_name_are_measures_only() -> None:
    view = _metric_view(True, metrics=(_filtered_metric("domestic_count", []), _filtered_metric("domesticCount", [])))
    assert view.metric_conditions == {} and sorted(view.measures) == ["domesticCount", "domestic_count"]


def test_what_is_the_jazz_stays_the_genre_not_a_metric_synonym() -> None:
    doc = {**DOMESTIC_COUNT, "aiContext": {"synonyms": ["jazz"]}}
    view = _metric_view(True, metrics=(doc,))
    for question in ("what is the jazz", "how many buyers bought jazz"):
        shaped = _ask(view, question)
        assert isinstance(shaped, ResolvedCall), shaped
        assert [(c.metric.name, c.params) for c in shaped.conditions] == [("boughtGenre", {"genre": "jazz"})]


@pytest.mark.parametrize(
    ("name", "logged"), [("boughtGenre", False), ("Jazz", True)], ids=["a-segment-s-name", "a-value-label"]
)
def test_a_metric_whose_name_another_definition_says_is_a_measure_only(name: str, logged: bool) -> None:
    from structlog.testing import capture_logs

    clash = {key: value for key, value in DOMESTIC_COUNT.items() if key != "aiContext"} | {"name": name}
    with capture_logs() as logs:
        view = _metric_view(True, metrics=(clash,))
    assert name not in view.metric_conditions and view.measures == (name,)
    assert [d.name for d in view.definitions] == ["boughtGenre"]
    # a value label's clash is a dropped term, logged; a segment's own name is simply not a condition
    assert any(e["event"] == "governed_metric_term_dropped" and e["metric"] == name for e in logs) is logged


# --- an exclusion needs the level it denies ----------------------------------------------------------------------


def _scored_view() -> MatcherView:
    """The SQL view with ``boughtGenre`` read as a valued segment with a score threshold the engine defaults."""
    view = _view(True)
    ref = view.segments["boughtGenre"]
    return replace(view, segments={**view.segments, "boughtGenre": replace(ref, numbers=("minScore",))})


def test_an_exclusion_at_the_segments_default_threshold_is_refused() -> None:
    # "never bought rock" says at no level; the engine would deny only above the default, a different set of members.
    view = _scored_view()
    refused = _call(view, _lives("canada"), _bought(view, "rock", Polarity.EXCLUDE))
    assert isinstance(refused, ComposeRefusal) and "default" in refused.detail


def test_an_exclusion_at_a_stated_threshold_is_answered() -> None:
    view = _scored_view()
    (d,) = [d for d in view.definitions if d.name == "boughtGenre"]
    stated = Condition(d.fragment, {"genre": "rock", "minScore": 0.8}, Polarity.EXCLUDE)
    call = _call(view, _lives("canada"), stated)
    assert call["segments"][1] == {
        "segment": "boughtGenre",
        "params": {"genre": "Rock", "minScore": 0.8},
        "polarity": "exclude",
    }


def test_an_inclusion_at_the_default_threshold_is_answered() -> None:
    view = _scored_view()
    assert not isinstance(_call(view, _bought(view, "rock")), ComposeRefusal)


def _wire_form(view_catalog_metrics: tuple[dict, ...]) -> tuple[MatcherView, MatcherView]:
    """The same catalog read in process (filter values are Decimals) and from the evaluate catalog's wire form
    (``encode_metric`` writes every filter value as a string)."""
    from coa_common.governed_model.catalog import Catalog
    from coa_common.governed_model.metrics import decode_metric, encode_metric
    from coa_common.governed_model.sources import source_from_record
    from coa_serve.tier1.matcher_catalog import CatalogBody, matcher_view

    from .test_matcher_catalog import NS, _docs

    cat = Catalog()
    cat.register_source(
        NS, source_from_record({"sourceId": "music_sql", "sourceSubType": "GLUE_DATABASE", "queryEngine": "ATHENA"})
    )
    for kind, doc in [*_docs(True), ("segment", BIG_SPENDERS)]:
        if kind == "dataset" and doc["name"] == "customers":
            doc["fields"] = [*doc["fields"], {"name": "spend", "datatype": "integer"}]
        if kind == "entity":
            cat.create_entity(NS, doc, entity_id="customer")
        else:
            getattr(cat, f"create_{kind}")(NS, doc)
    ids = {s.name: s.segment_id for s in cat.segments(NS)}
    for metric in view_catalog_metrics:
        cat.create_metric(NS, {**metric, "filters": [{**f, "segment": ids[f["segment"]]} for f in metric["filters"]]},
                          "tester")  # fmt: skip
    wire = CatalogBody(
        tuple(cat.datasets(NS)),
        tuple(cat.entities(NS)),
        tuple(cat.relationships(NS)),
        tuple(cat.segments(NS)),
        tuple(decode_metric(encode_metric(m), m.metric_id) for m in cat.metrics(NS)),
    )
    in_process, from_wire = matcher_view(cat, NS, "customer"), matcher_view(wire, NS, "customer")
    assert in_process is not None and from_wire is not None
    return in_process, from_wire


@pytest.mark.parametrize(("stored", "sent"), [(100, 100), ("0.8", 0.8)])
def test_a_metric_s_numeric_filter_read_from_the_wire_is_sent_as_a_number(stored: object, sent: object) -> None:
    # The evaluate catalog sends {"minAmount": "0.8"}: sent as the string "0.8" the engine refuses the call
    # (invalid_type). The segment declares minAmount a number, so the call carries 0.8 as in process.
    metric = {**DOMESTIC_COUNT, "name": "spenders_count", "aiContext": {"synonyms": []},
              "filters": [{"segment": "bigSpenders", "values": {"minAmount": stored}}]}  # fmt: skip
    in_process, from_wire = _wire_form((metric,))
    (wire_filter,) = from_wire.metric_conditions["spenders_count"].filter_segments
    assert wire_filter == ("bigSpenders", {"minAmount": sent})
    assert type(wire_filter[1]["minAmount"]) is type(sent)
    calls = [_call(v, _metric_condition(v, "spenders_count")) for v in (in_process, from_wire)]
    assert calls[0] == calls[1] and isinstance(calls[0], dict)


def test_a_metric_s_text_filter_from_the_wire_stays_text() -> None:
    _, from_wire = _wire_form(({**DOMESTIC_COUNT, "filters": [{"segment": "livesIn", "values": {"country": "USA"}}]},))
    assert from_wire.metric_conditions["domestic_count"].filter_segments == (("livesIn", {"country": "USA"}),)
