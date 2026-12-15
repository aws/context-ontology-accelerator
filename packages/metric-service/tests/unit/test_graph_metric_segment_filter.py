# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A graph metric filtered by a segment answers on the graph route, and the console can save one.

A SPARQL SUM, AVG, MIN or MAX measure is stored as SQL stores it: a metric on the entity's dataset, filtered by the
segment with its bound values (here COUNT_DISTINCT of the housemates' market, of those that love YouTube). The graph
route carries that filter into the runtime as the call's own segment, the path a call-time segment takes, so the
filtered metric answers exactly as the unfiltered metric named with that segment in the call: the same value and the
same query. A segment the call adds is ANDed with it. A call that names a filtered metric beside a metric with
another filter or none, or that ORs its top-level segments, is refused before any execution, since one call can't
apply a filter to one metric only. Under a grant that names only the filtered metric, its segment is part of it: the
metric answers as for an unrestricted caller.

The console's save declares the measured property as a field of the entity's member dataset. When that dataset
exists, the save sends it again with the field added (governed-document ImportMetrics, replace). This additive
change applies in place, so the entity, segments and relationships on it stay as they are.
"""

from __future__ import annotations

import copy
import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import Source
from coa_metrics.api import graph_source
from coa_metrics.governed_store import NeptuneEnvelopeStore

from . import h2_recorder as h2

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

XSD_DECIMAL = "http://www.w3.org/2001/XMLSchema#decimal"
SCHEMA = "https://example.test/affinity/schema/"

YOUTUBE = {"app": "https://example.test/affinity/id/app/youtube", "minScore": "0.8"}
FILTERED = "youtube_fans_dma_count"
UNFILTERED = "dma_count"
SPORTS = {
    "segment": "genreAffinity",
    "params": {"genre": "https://example.test/affinity/id/genre/sports", "minScore": 0.5},
}


def _catalog(registered: bool = False) -> Catalog:
    catalog = Catalog(store=NeptuneEnvelopeStore([h2.NS]), require_segment_semantics=False)
    if registered:
        catalog.register_source(h2.NS, Source("affinity_graph", "sparql", "1.1"))
    return catalog


def _with_filtered_metric() -> None:
    catalog = _catalog()
    (segment,) = [s for s in catalog.segments(h2.NS) if s.name == "appAffinity"]
    count = {"dataset": "housemates", "measure": {"agg": "COUNT_DISTINCT", "field": "housemates.dma"}}
    catalog.create_metric(h2.NS, {"name": UNFILTERED, "description": "Markets with a housemate", **count}, "author")
    catalog.create_metric(
        h2.NS,
        {
            "name": FILTERED,
            "description": "Markets with a housemate that loves YouTube",
            **count,
            "filters": [{"segment": segment.segment_id, "values": YOUTUBE}],
        },
        "author",
    )


def _call(metric: str, *segments: dict[str, Any], logic: str | None = None) -> dict[str, Any]:
    call: dict[str, Any] = {"entity": "housemate", "metrics": [metric]}
    if segments:
        call["segments"] = list(segments)
    if logic is not None:
        call["segmentLogic"] = logic
    return call


def _answers(*calls: dict[str, Any], allowed: list[str] | None = None) -> list[dict[str, Any]]:
    with h2.built("graph-aggregates"), h2._caller(allowed):
        _with_filtered_metric()
        return [h2._send("POST", h2.EVALUATE, copy.deepcopy(c)) for c in calls]


def _same_answer(filtered: dict[str, Any], unfiltered: dict[str, Any]) -> None:
    assert filtered["status"] == unfiltered["status"] == 200, (filtered, unfiltered)
    assert filtered["body"]["status"] == unfiltered["body"]["status"] == "ok", (filtered, unfiltered)
    assert filtered["body"]["value"] == unfiltered["body"]["value"]
    assert filtered["body"]["query"] == unfiltered["body"]["query"]


_YOUTUBE_CALL = {"segment": "appAffinity", "params": {**YOUTUBE, "minScore": 0.8}}


@pytest.mark.parametrize(
    ("added", "twin"),
    [((), (_YOUTUBE_CALL,)), ((SPORTS,), (SPORTS, _YOUTUBE_CALL))],
    ids=["filter-alone", "call-segment-anded"],
)
def test_a_filtered_metric_answers_as_its_metric_with_the_segment_in_the_call(added: tuple, twin: tuple) -> None:
    """A segment the call adds is ANDed with the filter's, which comes after it, so the twin names them in order."""
    filtered, unfiltered = _answers(_call(FILTERED, *added), _call(UNFILTERED, *twin))
    _same_answer(filtered, unfiltered)


CITYCARS = {"brand": "https://example.test/affinity/id/brand/citycars", "minScore": 0.5}


def test_a_filtered_metric_with_segments_the_call_ors_is_refused_by_that_guard() -> None:
    """A valid OR call: without the guard the OR would read as an AND (the filter's segment is ANDed in)."""
    (answer,) = _answers(_call(FILTERED, SPORTS, {"segment": "brandAffinity", "params": CITYCARS}, logic="OR"))
    assert answer["status"] == 200, answer
    assert (answer["body"]["status"], answer["body"]["code"]) == ("refused", "unsupported_capability"), answer
    assert answer["body"]["answerExecutions"] == 0


_GROUPS = [{"segments": [SPORTS]}, {"segments": [{"segment": "brandAffinity", "params": CITYCARS}]}]


@pytest.mark.parametrize(
    "call",
    [
        {"entity": "housemate", "metrics": [FILTERED, UNFILTERED]},
        {"entity": "housemate", "metrics": [FILTERED], "segmentGroups": _GROUPS, "segmentLogic": "OR"},
    ],
    ids=["beside-another", "segment-groups-the-call-ors"],
)
def test_metric_filters_refuses_a_filtered_metric_it_cannot_apply_alone(call: dict[str, Any]) -> None:
    """Beside another metric (a guard for callers allowing more than one), or in groups the call ORs (read as AND)."""
    with h2.built("graph-aggregates"), h2._caller(None):
        _with_filtered_metric()
        with pytest.raises(ModelError) as refused:
            graph_source.metric_filters(_catalog(), h2.NS, call)
    assert refused.value.code == "unsupported_capability"


def _affinity_entity(catalog: Catalog) -> Any:
    """The entity ``affinity`` of the same graph source, and its segment highScore."""
    identity = {"kind": "RDF_IRI", "class": f"{SCHEMA}Affinity", "memberVariable": "member"}
    catalog.create_entity(h2.NS, {"name": "affinity", "identity": identity}, entity_id="01JENTITYAFFINITY000000000")
    return catalog.create_segment(
        h2.NS,
        {
            "name": "highScore",
            "scope": {"entityId": "01JENTITYAFFINITY000000000"},
            "parameters": [{"name": "min", "type": "number", "default": "0.9", "operator": ">"}],
            "body": {"sparql": f"?member <{SCHEMA}score> ?s . FILTER (?s > ?min)"},
            "absence": "no_row_or_edge",
        },
        segment_id="01JSEGMENTHIGHSCORE0000000",
    )


def test_a_filter_on_another_entity_s_segment_is_refused_before_any_execution() -> None:
    """A segment scoped on another entity can't select the call's members: refused as a call-time one is."""
    with h2.built("graph-aggregates"), h2._caller(None):
        catalog = _catalog(registered=True)
        high = _affinity_entity(catalog)
        catalog.create_metric(
            h2.NS,
            {"name": "avg_score_high", "dataset": "app_affinity_records", "scale": 4,
             "measure": {"agg": "AVG", "field": "app_affinity_records.score"},
             "filters": [{"segment": high.segment_id, "values": {}}]},
            "author",
        )  # fmt: skip
        answer = h2._send("POST", h2.EVALUATE, _call("avg_score_high"))
    assert answer["status"] == 200, answer
    assert (answer["body"]["status"], answer["body"]["code"]) == ("refused", "incompatible_member"), answer
    assert answer["body"]["answerExecutions"] == 0


def test_a_carried_filter_is_translated_and_any_other_filtered_metric_is_still_refused() -> None:
    """The translation refuses a filtered metric unless the call carries its filter (metric_filters)."""
    with h2.built("graph-aggregates"), h2._caller(None):
        _with_filtered_metric()
        catalog = _catalog()
        carried = graph_source.prototype_measures(catalog, h2.NS, "housemate", [FILTERED], carried=[FILTERED])
        with pytest.raises(ModelError) as refused:
            graph_source.prototype_measures(catalog, h2.NS, "housemate", [FILTERED])
    assert FILTERED in carried["measures"]
    assert refused.value.code == "unsupported_capability" and "filters" in refused.value.message


def test_the_graph_files_refuse_a_filtered_metric_the_call_does_not_carry() -> None:
    """stored_files carries a filtered metric's filter only beside its segment (``extra``); without it, refused."""
    with h2.built("graph-aggregates"), h2._caller(None):
        _with_filtered_metric()
        catalog = _catalog()
        files = graph_source.demo_files(h2.NS)
        assert files is not None
        with (
            pytest.raises(ModelError) as refused,
            graph_source.stored_files(catalog, h2.NS, files, _call(FILTERED), ()),
        ):
            pass
    assert refused.value.code == "unsupported_capability" and "filters" in refused.value.message


def test_a_filter_on_a_segment_scoped_by_the_entity_s_dataset_answers_as_its_twin() -> None:
    """A segment scoped ``{"dataset": "housemates"}`` is on the housemate entity (its dataset declares the class)."""
    with h2.built("graph-aggregates"), h2._caller(None):
        catalog = _catalog(registered=True)
        (segment,) = [s for s in catalog.segments(h2.NS) if s.name == "appAffinity"]
        stored = next(r for r in catalog.listing(h2.NS) if r.kind == "segment" and r.key == segment.segment_id)
        document = {**catalog.stored_document(h2.NS, stored), "name": "appAffinityOfHousemates",
                    "scope": {"dataset": "housemates"}}  # fmt: skip
        on_dataset = catalog.create_segment(h2.NS, document, segment_id="01JSEGMENTDATASETSCOPED000")
        count = {"dataset": "housemates", "measure": {"agg": "COUNT_DISTINCT", "field": "housemates.dma"}}
        catalog.create_metric(h2.NS, {"name": UNFILTERED, **count}, "author")
        catalog.create_metric(
            h2.NS,
            {"name": FILTERED, **count, "filters": [{"segment": on_dataset.segment_id, "values": YOUTUBE}]},
            "author",
        )
        filtered = h2._send("POST", h2.EVALUATE, _call(FILTERED))
        unfiltered = h2._send("POST", h2.EVALUATE, _call(UNFILTERED, _YOUTUBE_CALL))
    _same_answer(filtered, unfiltered)


def _with_a_second_entity() -> None:
    """The entity ``affinity`` of the same graph source, and an AVG on its member dataset."""
    catalog = _catalog(registered=True)
    _affinity_entity(catalog)
    catalog.create_metric(
        h2.NS,
        {"name": "avg_score", "dataset": "app_affinity_records", "scale": 4,
         "measure": {"agg": "AVG", "field": "app_affinity_records.score"}},
        "author",
    )  # fmt: skip


_AVG_SCORE = {"entity": "affinity", "metrics": ["avg_score"]}


@pytest.mark.parametrize(
    "call",
    [_AVG_SCORE, {**_AVG_SCORE, "segments": [{"segment": "highScore", "params": {"min": 0.9}}]}],
    ids=["metric", "metric-and-segment"],
)
def test_a_call_on_another_entity_of_the_graph_source_is_refused_before_any_execution(call: dict[str, Any]) -> None:
    """The runtime has one member space per source (housemates here): a call on another entity can't be answered
    over its own members, so it is refused, not answered empty."""
    with h2.built("graph-aggregates"), h2._caller(None):
        _with_a_second_entity()
        answer = h2._send("POST", h2.EVALUATE, call)
    assert answer["status"] == 200, answer
    body = {k: v for k, v in answer["body"].items() if k != "message"}
    assert body == {"status": "refused", "code": "incompatible_member", "answerExecutions": 0}, answer
    assert answer["body"]["message"], answer  # a refusal says why


def test_under_a_grant_naming_only_the_filtered_metric_it_answers_as_unrestricted() -> None:
    """The filter's segment is part of the metric: hidden from the caller, applied for it."""
    (restricted,) = _answers(_call(FILTERED), allowed=[FILTERED])
    (unrestricted,) = _answers(_call(FILTERED))
    _same_answer(restricted, unrestricted)


GOVERNED_IMPORT = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"
DMA = "https://example.test/affinity/schema/dma"


def test_the_save_adds_the_measured_property_to_the_member_dataset_and_the_metric_answers() -> None:
    """The console's save of a measured graph metric: the member dataset again with the property field added
    (replace, an additive change), and the metric filtered by the segment, in one import."""
    with h2.built("graph-aggregates"), h2._caller(None):
        catalog = _catalog()
        (segment,) = [s for s in catalog.segments(h2.NS) if s.name == "appAffinity"]
        housemates = next(r for r in catalog.listing(h2.NS) if r.kind == "dataset" and r.key == "housemates")
        dataset = dict(catalog.stored_document(h2.NS, housemates))
        dataset["fields"] = [*dataset["fields"], {"name": "market", "datatype": "string", "expr": {"predicate": DMA}}]
        metric = {
            "name": "youtube_fans_market_count",
            "dataset": "housemates",
            "measure": {"agg": "COUNT_DISTINCT", "field": "housemates.market"},
            "filters": [{"segment": segment.segment_id, "values": YOUTUBE}],
        }
        documents = [
            {"kind": "dataset", "key": "housemates", "document": dataset},
            {"kind": "metric", "key": "01JSAVEDMEASURE00000000000", "document": metric},
        ]
        body = {"dataSourceId": "affinity_graph", "documents": documents, "replace": True}
        saved = h2._send("POST", GOVERNED_IMPORT, body)
        _with_filtered_metric()
        answered = h2._send("POST", h2.EVALUATE, _call("youtube_fans_market_count"))
        twin = h2._send("POST", h2.EVALUATE, _call(FILTERED))
    assert saved["status"] == 200, saved
    assert answered["body"]["status"] == "ok", answered
    assert answered["body"]["value"] == twin["body"]["value"]


# -- SUM, AVG, MIN and MAX of a numeric member property ----------------------------------------------------------------

INCOME = json.loads((Path(__file__).parent / "fixtures" / "graph_measures" / "housemate_income.json").read_text())
DATA = json.loads((h2.gc.AFFINITY / "data.json").read_text())
FANS = sorted(
    h for h, item in DATA.items() if Decimal(item["scores"].get("app", {}).get("youtube", "0")) > Decimal("0.8")
)
AGGREGATES = ("SUM", "AVG", "MIN", "MAX")


def _expected(agg: str, housemates: list[str]) -> Decimal:
    values = [Decimal(INCOME["values"][h]) for h in housemates]
    exact = {"SUM": sum(values), "MIN": min(values), "MAX": max(values), "AVG": sum(values) / len(values)}[agg]
    assert exact == exact.quantize(Decimal("0.01")), (agg, exact)  # the fixture keeps every answer exact
    return exact


def _with_income() -> None:
    """The member property in the runtime's graph and policy, and as a field of the member dataset housemates."""
    folder = Path(os.environ["COA_DEMO_GRAPH_CATALOG"]).parent
    triples = "\n".join(
        f'  <{INCOME["member"].format(housemate=h)}> <{INCOME["predicate"]}> "{v}"^^<{XSD_DECIMAL}> .'
        for h, v in INCOME["values"].items()
    )
    with (folder / "graph.trig").open("a") as trig:
        trig.write(f"\n<{INCOME['graph']}> {{\n{triples}\n}}\n")
    sources = json.loads((folder / "sources.json").read_text())
    source = sources["sources"]["affinity"]
    source["allowed_predicates"] = sorted({*source["allowed_predicates"], INCOME["predicate"]})
    source["predicate_policy"][INCOME["predicate"]] = {"functional": True, "datatypes": [XSD_DECIMAL]}
    (folder / "sources.json").write_text(json.dumps(sources))


def _income_field() -> dict[str, Any]:
    return {"name": "income", "datatype": "decimal", "scale": 2, "expr": {"predicate": INCOME["predicate"]}}


def _income_metric(agg: str, filtered: bool, segment_id: str) -> dict[str, Any]:
    metric: dict[str, Any] = {
        "name": f"income_{agg.lower()}{'_youtube_fans' if filtered else ''}",
        "dataset": "housemates",
        "measure": {"agg": agg, "field": "housemates.income"},
        "scale": 2,
    }
    return {**metric, "filters": [{"segment": segment_id, "values": YOUTUBE}]} if filtered else metric


def _value(answer: dict[str, Any]) -> Decimal:
    assert answer["status"] == 200 and answer["body"]["status"] == "ok", answer
    value = answer["body"]["value"]
    if isinstance(value, dict):  # an AVG answers its average beside the sum and count it divides
        assert Decimal(value["avg"]) * value["count"] == Decimal(value["sum"]), value
        value = value["avg"]
    return Decimal(str(value))


@pytest.mark.parametrize("agg", AGGREGATES)
def test_each_aggregate_of_a_member_property_answers_exactly_filtered_and_unfiltered(agg: str) -> None:
    with h2.built("graph-aggregates"), h2._caller(None):
        _with_income()
        catalog = _catalog(registered=True)
        (segment,) = [s for s in catalog.segments(h2.NS) if s.name == "appAffinity"]
        housemates = catalog.get_dataset(h2.NS, "housemates")
        stored = dict(catalog.stored_document(h2.NS, next(r for r in catalog.listing(h2.NS) if r.key == "housemates")))
        catalog.update(h2.NS, "dataset", "housemates", {**stored, "fields": [*stored["fields"], _income_field()]},
                       catalog.revision(h2.NS, "dataset", housemates.name), "author")  # fmt: skip
        for filtered in (False, True):
            catalog.create_metric(h2.NS, _income_metric(agg, filtered, segment.segment_id), "author")
        unfiltered = h2._send("POST", h2.EVALUATE, _call(f"income_{agg.lower()}"))
        filtered_answer = h2._send("POST", h2.EVALUATE, _call(f"income_{agg.lower()}_youtube_fans"))
    assert _value(unfiltered) == _expected(agg, sorted(DATA))
    assert _value(filtered_answer) == _expected(agg, FANS)


@pytest.mark.parametrize("agg", AGGREGATES)
def test_each_aggregate_saved_as_the_console_saves_it_answers_exactly(agg: str) -> None:
    """Save-then-evaluate: the member dataset with the property added (replace) and the filtered metric, one import."""
    with h2.built("graph-aggregates"), h2._caller(None):
        _with_income()
        catalog = _catalog()
        (segment,) = [s for s in catalog.segments(h2.NS) if s.name == "appAffinity"]
        stored = dict(catalog.stored_document(h2.NS, next(r for r in catalog.listing(h2.NS) if r.key == "housemates")))
        documents = [
            {"kind": "dataset", "key": "housemates",
             "document": {**stored, "fields": [*stored["fields"], _income_field()]}},
            {"kind": "metric", "key": "01JSAVEDINCOME000000000000",
             "document": _income_metric(agg, True, segment.segment_id)},
        ]  # fmt: skip
        saved = h2._send(
            "POST", GOVERNED_IMPORT, {"dataSourceId": "affinity_graph", "documents": documents, "replace": True}
        )
        answer = h2._send("POST", h2.EVALUATE, _call(f"income_{agg.lower()}_youtube_fans"))
    assert saved["status"] == 200, saved
    assert _value(answer) == _expected(agg, FANS)


@pytest.mark.parametrize("grouped", [False, True])
def test_a_stale_pin_on_another_entity_keeps_the_scope_refusal(grouped: bool) -> None:
    with h2.built("graph-aggregates"), h2._caller(None):
        high = _affinity_entity(_catalog(registered=True))
        wrong_scope = {"segment": high.segment_id, "expectedRevision": high.revision + 1}
        call = _call("member_count", SPORTS)
        if grouped:
            call["segmentGroups"] = [{"logic": "OR", "segments": [_YOUTUBE_CALL, wrong_scope]}]
        else:
            call["segments"].append(wrong_scope)
        response = h2._send("POST", h2.EVALUATE, call)
    answer = response["body"]
    assert (response["status"], answer["status"], answer["code"], answer["answerExecutions"]) == (
        200,
        "refused",
        "incompatible_member",
        0,
    ), answer
