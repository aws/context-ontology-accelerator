# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A definition that makes a question's term name two things is refused when it is written.

Metrics that share a name or synonym with a different definition, segments of one member space that share a synonym,
a preset phrase at two levels over one value class, and fixed conditions that share a trigger are each refused with a
typed code naming both objects and the phrase. A phrase shared across value classes stays accepted, a replace never
collides with the object it replaces, and a catalog stored earlier is never re-checked.
"""

from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any

import pytest
from coa_common.governed_model import ambiguity, refusals
from coa_common.governed_model.ambiguity import fold_term, name_term
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import export_namespace, import_legacy_metrics, import_namespace
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.segments import decode_segment, encode_segment
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

S = "https://example.test/streaming/"
GENRE = f"{S}Genre"
APP = f"{S}App"


def _catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    catalog.create_dataset(
        "N1",
        {
            "name": "housemates",
            "source": {"dataSourceId": "G1", "graphClass": f"{S}Housemate"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    catalog.create_entity(
        "N1",
        {"name": "housemate", "identity": {"kind": "RDF_IRI", "class": f"{S}Housemate", "memberVariable": "member"}},
        entity_id="housemate",
    )
    return catalog


def _bare() -> Catalog:
    """A namespace with its source registered and nothing stored."""
    catalog = Catalog()
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    return catalog


def _leveled(name: str, cls: str = GENRE, **extra: Any) -> dict[str, Any]:
    """A graph segment: members with a score above ``minScore`` for one value of class ``cls``."""
    doc: dict[str, Any] = {
        "name": name,
        "scope": {"entityId": "housemate"},
        "parameters": [
            {"name": "item", "type": "entity", "entityClass": cls},
            {"name": "minScore", "type": "number", "operator": ">", "default": "0.5"},
        ],
        "absence": "no_row_or_edge",
        "body": {
            "sparql": f"?member <{S}{name}> ?a .\n?a <{S}about> ?item .\n?a <{S}score> ?score .\n"
            "FILTER (?score > ?minScore)"
        },
    }
    return {**doc, **extra}


def _fixed(name: str, **extra: Any) -> dict[str, Any]:
    """A fixed condition: thresholds only, no value to bind."""
    doc: dict[str, Any] = {
        "name": name,
        "scope": {"entityId": "housemate"},
        "parameters": [{"name": "minScore", "type": "number", "operator": ">", "default": "0.5"}],
        "absence": "no_row_or_edge",
        "body": {"sparql": f"?member <{S}{name}> ?a .\n?a <{S}score> ?score .\nFILTER (?score > ?minScore)"},
    }
    return {**doc, **extra}


def _refused(write: Any, *args: Any, **kwargs: Any) -> ModelError:
    with pytest.raises(ModelError) as caught:
        write(*args, **kwargs)
    return caught.value


def _import_refused(catalog: Catalog, documents: list[dict[str, Any]]) -> ModelError:
    return _refused(import_namespace, catalog, "N1", {"documents": documents, "loss": []}, principal="P")


def _metric(name: str, synonyms: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {"name": name, "dataset": "orders", "measure": {"agg": "COUNT", "field": "orders.order_id"}}
    if synonyms is not None:
        doc["aiContext"] = {"synonyms": synonyms}
    return {**doc, **extra}


def _sql_catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [
                {"name": "order_id", "datatype": "string"},
                {"name": "amount", "datatype": "decimal"},
                {"name": "status", "datatype": "string", "dimension": True},
            ],
        },
    )
    catalog.create_segment(
        "N1",
        {
            "name": "big_orders",
            "scope": {"dataset": "orders"},
            "parameters": [{"name": "floor", "type": "number", "operator": ">", "default": "10"}],
            "absence": "no_row_or_edge",
            "body": {"sqlText": "amount > :floor"},
        },
        segment_id="big",
    )
    return catalog


def _filtered(name: str, floor: str, synonyms: list[str]) -> dict[str, Any]:
    return _metric(name, synonyms, filters=[{"segment": "big", "values": {"floor": floor}}])


# -- metrics --------------------------------------------------------------------------------------------------


def test_two_metrics_sharing_a_synonym_with_different_definitions_are_ambiguous() -> None:
    catalog = _sql_catalog()
    catalog.create_metric("N1", _filtered("big_order_count", "10", ["large order count"]), "P")
    error = _refused(
        lambda: catalog.create_metric("N1", _filtered("huge_order_count", "50", ["Large  Order_Count"]), "P")
    )
    assert error.code == refusals.AMBIGUOUS_TERM
    for named in ("big_order_count", "huge_order_count", "large order count", "synonym"):
        assert named in error.message, error.message
    assert [m.name for m in catalog.metrics("N1")] == ["big_order_count"]


def test_a_synonym_equal_to_another_metrics_name_is_ambiguous_in_both_orders() -> None:
    first = _sql_catalog()
    first.create_metric("N1", _filtered("order_count", "10", []), "P")
    assert _refused(lambda: first.create_metric("N1", _filtered("big", "50", ["order count"]), "P")).code == (
        refusals.AMBIGUOUS_TERM
    )
    second = _sql_catalog()
    second.create_metric("N1", _filtered("big", "50", ["order count"]), "P")
    assert _refused(lambda: second.create_metric("N1", _filtered("order_count", "10", []), "P")).code == (
        refusals.AMBIGUOUS_TERM
    )


def test_a_name_written_camel_case_collides_with_the_same_words_in_snake_case() -> None:
    catalog = _sql_catalog()
    catalog.create_metric("N1", _filtered("order_count", "10", []), "P")
    assert _refused(lambda: catalog.create_metric("N1", _filtered("orderCount", "50", []), "P")).code == (
        refusals.AMBIGUOUS_TERM
    )


def test_a_repeated_definition_that_shares_a_phrase_is_a_duplicate_naming_the_existing_metric() -> None:
    catalog = _sql_catalog()
    catalog.create_metric("N1", _filtered("big_order_count", "10", ["large orders"]), "P")
    error = _refused(lambda: catalog.create_metric("N1", _filtered("large_order_count", "10", ["large orders"]), "P"))
    assert error.code == refusals.DUPLICATE_DEFINITION
    assert "big_order_count" in error.message and "large_order_count" in error.message


def test_a_filter_left_at_the_segments_default_is_the_same_definition_as_stating_it() -> None:
    catalog = _sql_catalog()
    catalog.create_metric("N1", _filtered("big_order_count", "10", ["large orders"]), "P")
    bare = _metric("order_total", ["large orders"], filters=[{"segment": "big"}])
    assert _refused(lambda: catalog.create_metric("N1", bare, "P")).code == refusals.DUPLICATE_DEFINITION


def test_metrics_with_distinct_phrases_are_accepted_even_when_one_calculation_repeats() -> None:
    catalog = _sql_catalog()
    catalog.create_metric("N1", _filtered("big_order_count", "10", ["large orders"]), "P")
    catalog.create_metric("N1", _filtered("many_order_count", "10", ["numerous orders"]), "P")
    assert len(catalog.metrics("N1")) == 2


def test_an_import_refuses_a_metric_collision_inside_the_batch_in_either_order() -> None:
    counted = {"kind": "metric", "key": "M0", "document": _metric("alpha_count", ["shared phrase"])}
    summed = {"kind": "metric", "key": "M1", "document": _metric("beta_total", ["Shared Phrase"])}
    summed["document"]["measure"] = {"agg": "SUM", "field": "orders.amount"}
    twin = {"kind": "metric", "key": "M2", "document": _metric("gamma_count", ["shared phrase"])}
    for ordered, code in (
        ([counted, summed], refusals.AMBIGUOUS_TERM),
        ([summed, counted], refusals.AMBIGUOUS_TERM),
        ([counted, twin], refusals.DUPLICATE_DEFINITION),
    ):
        catalog = _sql_catalog()
        error = _import_refused(catalog, ordered)
        assert error.code == code
        assert catalog.metrics("N1") == []  # all or nothing


def test_an_import_with_replace_does_not_collide_with_the_metric_it_replaces() -> None:
    catalog = _sql_catalog()
    catalog.create_metric("N1", _filtered("big_order_count", "10", ["large orders"]), "P", metric_id="M1")
    again = {
        "documents": [
            {"kind": "metric", "key": "M1", "document": _filtered("big_order_count", "20", ["large orders"])}
        ],
        "loss": [],
    }
    assert _refused(lambda: import_namespace(catalog, "N1", again, principal="P")).code == refusals.DUPLICATE_NAME
    import_namespace(catalog, "N1", again, principal="P", replace=True)
    assert catalog.get_metric("N1", "M1").filters[0].values == {"floor": Decimal("20")}


def test_an_update_may_keep_a_phrase_it_already_had_but_may_not_take_a_new_shared_one() -> None:
    catalog = _sql_catalog()
    catalog.create_metric("N1", _filtered("big_order_count", "10", ["large orders"]), "P", metric_id="M1")
    catalog.create_metric("N1", _filtered("huge_order_count", "50", ["huge orders"]), "P", metric_id="M2")
    clash = _filtered("huge_order_count", "50", ["huge orders", "large orders"])
    assert _refused(lambda: catalog.update("N1", "metric", "M2", clash, 1, "P")).code == refusals.AMBIGUOUS_TERM
    harmless = _filtered("huge_order_count", "50", ["huge orders", "enormous orders"])
    assert catalog.update("N1", "metric", "M2", harmless, 1, "P").revision == 2


def test_a_catalog_stored_with_a_collision_still_reads_and_lists() -> None:
    catalog = _sql_catalog()
    catalog.create_metric("N1", _filtered("big_order_count", "10", ["large orders"]), "P", metric_id="M1")
    store = catalog.store
    # a record an earlier build stored: written under the envelope store, bypassing today's write checks
    doc = copy.deepcopy(catalog.stored_document("N1", next(r for r in catalog.listing("N1") if r.kind == "metric")))
    doc["name"] = "huge_order_count"
    doc["filters"][0]["values"] = {"floor": "50"}
    store.put(("N1", "metric", "M2"), doc, 1, {"definedBy": "P", "updatedBy": "P"})
    assert sorted(m.name for m in catalog.metrics("N1")) == ["big_order_count", "huge_order_count"]
    assert all(row.status == "ok" for row in catalog.listing("N1"))


# -- segments -------------------------------------------------------------------------------------------------


def test_two_segments_of_one_entity_sharing_a_synonym_are_refused_naming_both() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", matching={"synonyms": ["genre fans"]}))
    error = _refused(
        lambda: catalog.create_segment("N1", _leveled("streamed_genre", GENRE, matching={"synonyms": ["Genre  Fans"]}))
    )
    assert error.code == refusals.AMBIGUOUS_TERM
    for named in ("watched_genre", "streamed_genre", "genre fans", "housemate"):
        assert named in error.message, error.message


def test_a_synonym_equal_to_another_segments_name_is_refused() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre"))
    doc = _leveled("streamed_genre", matching={"synonyms": ["watched genre"]})
    assert _refused(catalog.create_segment, "N1", doc).code == refusals.AMBIGUOUS_TERM


def test_a_synonym_shared_by_segments_of_different_entities_is_accepted() -> None:
    catalog = _catalog()
    catalog.create_dataset(
        "N1",
        {
            "name": "devices",
            "source": {"dataSourceId": "G1", "graphClass": f"{S}Device"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    catalog.create_entity(
        "N1",
        {"name": "device", "identity": {"kind": "RDF_IRI", "class": f"{S}Device", "memberVariable": "member"}},
        entity_id="device",
    )
    catalog.create_segment("N1", _leveled("watched_genre", matching={"synonyms": ["genre fans"]}))
    other = _leveled("streamed_genre", matching={"synonyms": ["genre fans"]}, scope={"entityId": "device"})
    catalog.create_segment("N1", other)


def test_a_segment_scoped_to_the_member_dataset_shares_the_entitys_space() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", matching={"synonyms": ["genre fans"]}))
    doc = _leveled("streamed_genre", matching={"synonyms": ["genre fans"]}, scope={"dataset": "housemates"})
    assert _refused(catalog.create_segment, "N1", doc).code == refusals.AMBIGUOUS_TERM


LOVE_HIGH = {"love": {"minScore": "0.95"}}
LOVE_LOW = {"love": {"minScore": "0.8"}}


def test_the_same_preset_phrase_at_two_levels_over_one_value_class_is_refused() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", presets=LOVE_LOW))
    error = _refused(lambda: catalog.create_segment("N1", _leveled("streamed_genre", presets=LOVE_HIGH)))
    assert error.code == refusals.AMBIGUOUS_TERM
    for named in ("watched_genre", "streamed_genre", "love", "0.95", "0.8", "Genre"):
        assert named in error.message, error.message


def test_the_same_preset_phrase_over_different_value_classes_is_accepted() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", GENRE, presets=LOVE_LOW))
    catalog.create_segment("N1", _leveled("used_app", APP, presets=LOVE_HIGH))


def test_the_same_preset_phrase_at_the_same_level_is_not_two_levels() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", presets=LOVE_LOW))
    catalog.create_segment("N1", _leveled("streamed_genre", presets=LOVE_LOW))


def test_a_preset_shared_over_one_class_is_accepted_when_each_segment_has_its_own_trigger() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", presets=LOVE_LOW, matching={"triggers": ["watched"]}))
    catalog.create_segment("N1", _leveled("streamed_genre", presets=LOVE_HIGH, matching={"triggers": ["streamed"]}))


def test_a_preset_shared_over_one_class_is_refused_when_the_triggers_overlap() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", presets=LOVE_LOW, matching={"triggers": ["watched"]}))
    doc = _leveled("streamed_genre", presets=LOVE_HIGH, matching={"triggers": ["Watched", "streamed"]})
    assert _refused(catalog.create_segment, "N1", doc).code == refusals.AMBIGUOUS_TERM


def test_a_trigger_shared_by_segments_of_different_value_classes_is_accepted() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", GENRE, matching={"triggers": ["watched"]}))
    catalog.create_segment("N1", _leveled("watched_app", APP, matching={"triggers": ["watched"]}))


def test_two_fixed_conditions_sharing_a_trigger_or_synonym_are_refused_in_either_order() -> None:
    for first, second in (("trigger", "synonym"), ("synonym", "trigger"), ("trigger", "trigger")):
        catalog = _catalog()
        catalog.create_segment("N1", _fixed("night_owls", matching={f"{first}s": ["late viewers"]}))
        doc = _fixed("binge_watchers", matching={f"{second}s": ["Late Viewers"]})
        error = _refused(catalog.create_segment, "N1", doc)
        assert error.code == refusals.AMBIGUOUS_TERM, (first, second)
        assert "night_owls" in error.message and "binge_watchers" in error.message and "late viewers" in error.message


def test_a_fixed_condition_and_a_valued_segment_may_share_a_trigger() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _fixed("night_owls", matching={"triggers": ["watched"]}))
    catalog.create_segment("N1", _leveled("watched_genre", matching={"triggers": ["watched"]}))


def test_an_import_refuses_a_segment_collision_inside_the_batch_in_either_order() -> None:
    docs = [
        {"kind": "segment", "key": "A", "document": _leveled("watched_genre", presets=LOVE_LOW)},
        {"kind": "segment", "key": "B", "document": _leveled("streamed_genre", presets=LOVE_HIGH)},
    ]
    for ordered in (docs, docs[::-1]):
        catalog = _catalog()
        error = _import_refused(catalog, ordered)
        assert error.code == refusals.AMBIGUOUS_TERM
        assert catalog.segments("N1") == []


def test_an_import_with_replace_does_not_collide_with_the_segment_it_replaces() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", presets=LOVE_LOW), segment_id="A")
    again = {"documents": [{"kind": "segment", "key": "A", "document": _leveled("watched_genre", presets=LOVE_HIGH)}]}
    import_namespace(catalog, "N1", {**again, "loss": []}, principal="P", replace=True)
    assert catalog.get_segment("N1", "A").presets == {"love": {"minScore": Decimal("0.95")}}


def test_an_update_may_keep_a_claim_it_already_made_but_may_not_add_a_shared_one() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", matching={"synonyms": ["genre fans"]}), segment_id="A")
    catalog.create_segment("N1", _leveled("streamed_genre"), segment_id="B")
    clash = _leveled("streamed_genre", matching={"synonyms": ["genre fans"]})
    assert _refused(lambda: catalog.update("N1", "segment", "B", clash, 1, "P")).code == refusals.AMBIGUOUS_TERM
    fine = _leveled("watched_genre", matching={"synonyms": ["genre fans", "genre lovers"]})
    assert catalog.update("N1", "segment", "A", fine, 1, "P").revision == 2


def test_a_segment_stored_with_a_collision_still_reads_and_updates_without_touching_the_phrase() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", matching={"synonyms": ["genre fans"]}), segment_id="A")
    catalog.create_segment("N1", _leveled("streamed_genre"), segment_id="B")
    old = _leveled("streamed_genre", matching={"synonyms": ["genre fans"]})
    catalog.store.put(("N1", "segment", "B"), encode_segment(decode_segment(old, "B")), 2, {})
    assert {s.segment_id for s in catalog.segments("N1")} == {"A", "B"}
    reworded = {**old, "description": "streamed genres"}
    assert catalog.update("N1", "segment", "B", reworded, 2, "P").description == "streamed genres"


def test_terms_fold_as_the_matcher_folds_them() -> None:
    assert fold_term("  Large  Order_Count! ") == "large order count"
    assert fold_term("high-value") == "high value"
    assert name_term("orderCount") == name_term("order_count") == "order count"


def test_a_fixture_standing_for_an_earlier_catalog_can_store_a_collision() -> None:
    catalog = Catalog(require_segment_semantics=False, refuse_ambiguous_terms=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "orders",
            "source": {"dataSourceId": "S1", "table": "orders"},
            "primaryKey": ["order_id"],
            "fields": [{"name": "order_id", "datatype": "string"}, {"name": "amount", "datatype": "decimal"}],
        },
    )
    catalog.create_metric("N1", _metric("order_count", ["orders"]), "P")
    catalog.create_metric(
        "N1", {**_metric("order_total", ["orders"]), "measure": {"agg": "SUM", "field": "orders.amount"}}, "P"
    )
    assert sorted(m.name for m in catalog.metrics("N1")) == ["order_count", "order_total"]


# -- triggers against names and against each other ------------------------------------------------------------


def test_a_fixed_conditions_trigger_that_is_another_segments_name_is_refused_in_either_order() -> None:
    for first, second in (
        (_fixed("active"), _fixed("night_owls", matching={"triggers": ["active"]})),
        (_fixed("night_owls", matching={"triggers": ["active"]}), _fixed("active")),
        (_fixed("night_owls", matching={"triggers": ["watched genre"]}), _leveled("watched_genre")),
        (_leveled("watched_genre"), _fixed("night_owls", matching={"triggers": ["watched genre"]})),
    ):
        catalog = _catalog()
        catalog.create_segment("N1", first)
        error = _refused(catalog.create_segment, "N1", second)
        assert error.code == refusals.AMBIGUOUS_TERM
        assert first["name"] in error.message and second["name"] in error.message, error.message
        assert "trigger" in error.message and "name" in error.message, error.message


def test_two_segments_over_one_value_class_sharing_a_trigger_are_refused_but_not_over_two_classes() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", GENRE, matching={"triggers": ["likes"]}))
    error = _refused(
        lambda: catalog.create_segment("N1", _leveled("streamed_genre", GENRE, matching={"triggers": ["Likes"]}))
    )
    assert error.code == refusals.AMBIGUOUS_TERM and "trigger" in error.message and "likes" in error.message
    catalog.create_segment("N1", _leveled("used_app", APP, matching={"triggers": ["likes"]}))


def test_enum_parameters_with_one_set_of_values_share_a_value_space_on_graph_segments() -> None:
    def tiered(name: str, level: str) -> dict[str, Any]:
        doc = _leveled(name, presets={"love": {"minScore": level}})
        doc["parameters"][0] = {"name": "item", "type": "enum", "allowedValues": ["gold", "silver"]}
        return doc

    catalog = _catalog()
    catalog.create_segment("N1", tiered("watched_tier", "0.8"))
    error = _refused(lambda: catalog.create_segment("N1", tiered("streamed_tier", "0.95")))
    assert error.code == refusals.AMBIGUOUS_TERM and "love" in error.message


# -- inflection and NFKC --------------------------------------------------------------------------------------


@pytest.fixture
def inflections():
    """The matcher's word comparison, stood in for by a small one: plural and past forms of the probes."""
    forms = {frozenset(p) for p in (("bought", "buy"), ("buyer", "buyers"), ("orders", "order"))}
    previous = ambiguity._same_word
    ambiguity.use_word_matcher(lambda a, b: a == b or frozenset((a, b)) in forms)
    yield
    ambiguity.use_word_matcher(previous)


def test_triggers_and_synonyms_that_differ_only_by_inflection_are_the_same_phrase(inflections: None) -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", matching={"triggers": ["bought"], "synonyms": ["buyer"]}))
    for doc in (
        _leveled("streamed_genre", matching={"triggers": ["buy"]}),
        _leveled("heard_genre", matching={"synonyms": ["Buyers"]}),
    ):
        assert _refused(catalog.create_segment, "N1", doc).code == refusals.AMBIGUOUS_TERM


def test_metric_terms_compare_up_to_inflection_and_nfkc(inflections: None) -> None:
    catalog = _sql_catalog()
    catalog.create_metric("N1", _filtered("big_order_count", "10", ["orders", "KPI"]), "P")
    for synonym in ("order", "ＫＰＩ"):
        error = _refused(catalog.create_metric, "N1", _filtered("huge_order_count", "50", [synonym]), "P")
        assert error.code == refusals.AMBIGUOUS_TERM, synonym


def test_words_that_only_look_alike_are_not_the_same_phrase(inflections: None) -> None:
    catalog = _sql_catalog()
    catalog.create_metric("N1", _filtered("big_order_count", "10", ["order total"]), "P")
    catalog.create_metric("N1", _filtered("huge_order_count", "50", ["order totals of last year"]), "P")
    assert fold_term("ＫＰＩ") == "kpi" and fold_term("high-value") == fold_term("high_value") == "high value"


# -- metrics against segments, segments of one name -----------------------------------------------------------


def _count_over_members(name: str, synonyms: list[str]) -> dict[str, Any]:
    return {
        "name": name,
        "dataset": "housemates",
        "measure": {"agg": "COUNT", "field": "housemates.member"},
        "aiContext": {"synonyms": synonyms},
    }


def test_a_metric_and_a_segment_of_one_member_space_answering_to_a_phrase_are_refused_in_either_order() -> None:
    first = _catalog()
    first.create_segment("N1", _leveled("watched_genre", matching={"synonyms": ["genre fans"]}))
    error = _refused(lambda: first.create_metric("N1", _count_over_members("fan_count", ["Genre Fans"]), "P"))
    assert error.code == refusals.AMBIGUOUS_TERM
    assert "fan_count" in error.message and "watched_genre" in error.message and "genre fans" in error.message
    second = _catalog()
    second.create_metric("N1", _count_over_members("fan_count", ["genre fans"]), "P")
    error = _refused(
        lambda: second.create_segment("N1", _leveled("watched_genre", matching={"synonyms": ["genre fans"]}))
    )
    assert error.code == refusals.AMBIGUOUS_TERM and "fan_count" in error.message


def test_a_metric_named_as_a_segment_of_its_space_is_refused() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre"))
    assert _refused(lambda: catalog.create_metric("N1", _count_over_members("watchedGenre", []), "P")).code == (
        refusals.AMBIGUOUS_TERM
    )


def test_two_segments_whose_names_read_alike_in_different_scopes_of_one_member_space_are_refused() -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre"))
    doc = _leveled("watchedGenre", scope={"dataset": "housemates"})
    error = _refused(catalog.create_segment, "N1", doc)
    assert error.code == refusals.AMBIGUOUS_TERM
    assert "watched_genre" in error.message and "watchedGenre" in error.message
    catalog.create_segment("N1", _leveled("watched_genre", scope={"dataset": "housemates"}))  # reused by id, by design


# -- catalogs that are already ambiguous ----------------------------------------------------------------------


def _already_ambiguous() -> Catalog:
    """A catalog an earlier build stored: two segments of one entity that share a synonym."""
    catalog = _catalog()
    catalog.create_segment("N1", _leveled("watched_genre", matching={"synonyms": ["genre fans"]}), segment_id="A")
    old = Catalog(refuse_ambiguous_terms=False, store=catalog.store)
    old.create_segment("N1", _leveled("streamed_genre", matching={"synonyms": ["genre fans"]}), segment_id="B")
    return catalog


def test_exporting_an_ambiguous_catalog_and_importing_it_over_itself_is_not_blocked() -> None:
    catalog = _already_ambiguous()
    exported = export_namespace(catalog, "N1")
    import_namespace(catalog, "N1", exported, principal="P", replace=True)
    assert {s.segment_id for s in catalog.segments("N1")} == {"A", "B"}


def test_importing_an_ambiguous_export_into_a_new_namespace_is_refused_unless_it_tolerates_it() -> None:
    exported = export_namespace(_already_ambiguous(), "N1")
    strict = _bare()
    assert _refused(import_namespace, strict, "N1", exported, principal="P").code == refusals.AMBIGUOUS_TERM
    assert strict.segments("N1") == []
    lenient = _bare()
    with lenient.tolerating_ambiguity():
        import_namespace(lenient, "N1", exported, principal="P")
    assert {s.segment_id for s in lenient.segments("N1")} == {"A", "B"}


def test_the_legacy_metric_import_keeps_records_whose_names_read_alike() -> None:
    catalog = _sql_catalog()

    def record(name: str, metric_id: str) -> dict[str, Any]:
        return {
            "metricId": metric_id,
            "name": name,
            "description": name,
            "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT COUNT(*) FROM orders"}]},
            "dataSourceId": "S1",
            "sourceTable": "orders",
        }

    records = [record("order_count", "01J00000000000000000000AAA"), record("orderCount", "01J00000000000000000000BBB")]
    import_legacy_metrics(catalog, "N1", records, principal="migration")
    assert sorted(m.name for m in catalog.metrics("N1")) == ["orderCount", "order_count"]
