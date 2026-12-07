# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One writer: CreateMetric and UpdateMetric write every metric as a governed envelope.

A raw SQL metric's envelope also writes its projection, the metric-store subject main's CreateMetric writes, byte for
byte. A fragment metric is a ``fragment`` envelope alone, with no metric-store subject. A metric only main wrote is
migrated on its first edit, under its derived id, guarded on main's subject as it was read.
"""

from __future__ import annotations

import copy
import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics import governed_store
from coa_metrics.api import create_metric, metric_api_handler, update_metric
from coa_metrics.governed_store import NeptuneEnvelopeStore
from coa_metrics.neptune_client import MetricDefinition, MetricDialect, MetricNeptuneClient
from structlog.testing import capture_logs

from . import golden_compat as gc
from . import h2_recorder as h2

pytestmark = pytest.mark.unit

NS = gc.NAMESPACE
SOURCE = gc.SQL_SOURCE["sourceId"]
RAW = {
    "name": "orders_total",
    "label": "Orders (total)",
    "description": "Every order",
    "dataSourceId": SOURCE,
    "sourceTable": "orders",
    "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT COUNT(*) FROM orders"}]},
}
FRAGMENT = {
    "name": "affinity_to",
    "description": "Members with an affinity to a topic",
    "dataSourceId": SOURCE,
    "sourceTable": "members",
    "fragment": {
        "memberKey": "m.id",
        "joins": [
            {"table": "affinities", "alias": "a", "on": [{"left": "a.member_id", "right": "m.id"}],
             "relationship": "ONE_TO_MANY"}
        ],
        "filters": [{"column": "a.topic_id", "op": "EQ", "param": "topic"}],
        "parameters": [{"name": "topic", "type": "ENTITY"}],
    },
}  # fmt: skip
MAIN = MetricDefinition(
    name="main-written",
    description="Written by main",
    expression_dialects=[MetricDialect(dialect="TRINO", expression="SELECT COUNT(*) FROM orders")],
    data_source_id=SOURCE,
    source_table="orders",
    effective_from="2026-01-15",
    defined_by="main-author",
)


def _subject(name: str) -> list[tuple[str, str]]:
    """The metric-store subject ``name`` as (predicate, object) terms, sorted."""
    rows = NeptuneEnvelopeStore([NS]).main_subject(NS, name)
    return sorted((row["p"]["value"], row["o"]["value"]) for row in rows)


def _envelopes() -> dict[str, dict[str, Any]]:
    """Every governed metric envelope by name: its key, revision, document and facts."""
    store = NeptuneEnvelopeStore([NS])
    out = {}
    for key in store.keys(NS, "metric"):
        stored = store.get((NS, "metric", key))
        out[stored.document["name"]] = {"key": key, "revision": stored.revision, **stored.document, **stored.facts}
    return out


@pytest.fixture
def world() -> Any:
    quiet = {"_get_opensearch": MagicMock(), "_get_eventbridge": MagicMock()}
    with (
        gc.local_store(),
        patch.object(gc._Sources, "items", h2.SOURCES),
        h2._caller(None),
        patch.multiple(create_metric, **quiet),
        patch.multiple(update_metric, **quiet),
    ):
        yield


def test_a_raw_sql_create_is_an_envelope_whose_projection_is_main_s_subject(world: None) -> None:
    created = h2._send("POST", h2.METRICS, RAW)
    assert created["status"] == 201, created
    envelope = _envelopes()["orders_total"]
    assert "sqlStatement" in envelope["measure"] and envelope["label"] == "Orders (total)"
    projection = _subject("orders_total")
    with gc.local_store():  # main's CreateMetric, on a store of its own
        MetricNeptuneClient().create_metric(
            NS,
            MetricDefinition(
                name="orders_total",
                description="Every order",
                expression_dialects=[MetricDialect(dialect="TRINO", expression="SELECT COUNT(*) FROM orders")],
                data_source_id=SOURCE,
                source_table="orders",
                defined_by=gc.PRINCIPAL,
                effective_from=envelope["effectiveFrom"],
                label="Orders (total)",
            ),
        )
        main = _subject("orders_total")
    assert projection == main  # byte-identical to main's CreateMetric, displayLabel included


def test_a_fragment_create_is_a_fragment_envelope_and_no_metric_store_subject(world: None) -> None:
    created = h2._send("POST", h2.METRICS, FRAGMENT)
    assert created["status"] == 201, created
    envelope = _envelopes()["affinity_to"]
    assert envelope["measure"]["fragment"]["spec"]["member_key"] == "m.id"
    assert envelope["measure"]["fragment"]["sourceTable"] == "members"
    assert _subject("affinity_to") == []


def test_a_fragment_create_is_refused_a_name_the_metric_store_holds(world: None) -> None:
    MetricNeptuneClient().create_metric(NS, MetricDefinition(**{**vars(MAIN), "name": "affinity_to"}))
    before = (_subject("affinity_to"), _envelopes())
    refused = h2._send("POST", h2.METRICS, FRAGMENT)
    assert refused["status"] == 409, refused
    assert (_subject("affinity_to"), _envelopes()) == before


def test_a_fragment_metric_is_updated_through_its_envelope(world: None) -> None:
    assert h2._send("POST", h2.METRICS, FRAGMENT)["status"] == 201
    body = copy.deepcopy(FRAGMENT)
    body.pop("name")
    body["description"] = "Changed"
    updated = h2._send("PUT", h2.METRIC, body, name="affinity_to")
    assert updated["status"] == 200, updated
    envelope = _envelopes()["affinity_to"]
    assert (envelope["revision"], envelope["description"]) == (2, "Changed")
    assert _subject("affinity_to") == []


def _main_body(**changes: Any) -> dict[str, Any]:
    return {
        "description": "Edited",
        "dataSourceId": SOURCE,
        "sourceTable": "orders",
        "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT COUNT(*) FROM orders"}]},
        **changes,
    }


def test_an_edit_of_a_metric_only_main_wrote_migrates_it_under_its_derived_id(world: None) -> None:
    MetricNeptuneClient().create_metric(NS, MAIN)
    updated = h2._send("PUT", h2.METRIC, _main_body(), name="main-written")
    assert updated["status"] == 200, updated
    envelope = _envelopes()["main-written"]
    assert envelope["key"] == governed_store.metric_store_id(NS, "main-written")
    assert (envelope["definedBy"], envelope["updatedBy"]) == ("main-author", gc.PRINCIPAL)
    served = MetricNeptuneClient().get_metric(NS, "main-written")
    assert served is not None
    assert (served.description, served.defined_by, served.effective_from) == ("Edited", gc.PRINCIPAL, "2026-01-15")
    again = h2._send("PUT", h2.METRIC, _main_body(description="Twice"), name="main-written")
    assert again["status"] == 200, again
    assert _envelopes()["main-written"]["revision"] == 2


def _main_insert(definition: MetricDefinition) -> list[tuple[str, str]]:
    """Main's create of ``definition`` (``insert_metric``) on a store of its own: the subject it writes."""
    with gc.local_store():
        MetricNeptuneClient().insert_metric(NS, definition)
        return _subject(definition.name)


def test_a_subject_in_main_s_own_form_is_adopted_on_its_first_edit_with_main_s_projection(world: None) -> None:
    """A raw SQL metric main wrote (its subject alone, as ``insert_metric`` writes it) reads as main's until it is
    edited; its first edit adopts it under its derived id at revision 1, and its projection is main's subject, byte
    for byte."""
    MetricNeptuneClient().insert_metric(NS, MetricDefinition(**{**vars(MAIN), "name": "orders_total"}))
    assert _envelopes() == {}
    legacy = {"view": "metrics"}
    before = h2._send("GET", h2.METRIC, name="orders_total", query=legacy)
    assert before["status"] == 200 and before["body"]["metric"]["description"] == "Written by main", before
    edited = h2._send("PUT", h2.METRIC, {k: v for k, v in RAW.items() if k != "name"}, name="orders_total")
    assert edited["status"] == 200, edited
    envelope = _envelopes()["orders_total"]
    assert (envelope["key"], envelope["revision"]) == (governed_store.metric_store_id(NS, "orders_total"), 1)
    stored = MetricNeptuneClient().get_metric(NS, "orders_total")
    assert stored is not None
    assert _subject("orders_total") == _main_insert(stored)
    after = h2._send("GET", h2.METRIC, name="orders_total", query=legacy)
    assert after["status"] == 200 and after["body"]["metric"]["description"] == "Every order", after


def test_an_edit_that_turns_a_main_metric_into_a_fragment_leaves_no_metric_store_subject(world: None) -> None:
    MetricNeptuneClient().create_metric(NS, MetricDefinition(**{**vars(MAIN), "name": "main_written"}))
    body = {k: v for k, v in FRAGMENT.items() if k != "name"}
    updated = h2._send("PUT", h2.METRIC, body, name="main_written")
    assert updated["status"] == 200, updated
    assert "fragment" in _envelopes()["main_written"]["measure"]
    assert _subject("main_written") == []


def test_a_fragment_metric_s_name_is_an_identifier_even_when_main_s_was_not(world: None) -> None:
    MetricNeptuneClient().create_metric(NS, MAIN)
    body = {k: v for k, v in FRAGMENT.items() if k != "name"}
    refused = h2._send("PUT", h2.METRIC, body, name="main-written")
    assert refused["status"] == 400, refused
    assert refused["body"]["code"] == "schema_validation"
    assert _envelopes() == {} and _subject("main-written") != []


def test_migrate_on_edit_never_overwrites_a_concurrent_main_update(world: None) -> None:
    MetricNeptuneClient().create_metric(NS, MAIN)
    real = NeptuneEnvelopeStore.main_subject

    def read_then_main_writes(self: NeptuneEnvelopeStore, namespace: str, name: str) -> list[dict[str, Any]]:
        snapshot = real(self, namespace, name)
        MetricNeptuneClient().update_metric(NS, name, MetricDefinition(**{**vars(MAIN), "description": "Main's"}))
        return snapshot

    with patch.object(NeptuneEnvelopeStore, "main_subject", read_then_main_writes):
        refused = h2._send("PUT", h2.METRIC, _main_body(), name="main-written")
    assert refused["status"] == 409, refused
    assert _envelopes() == {}
    served = MetricNeptuneClient().get_metric(NS, "main-written")
    assert served is not None and served.description == "Main's"


REPEATED = [
    {"dialect": "POSTGRESQL", "expression": "SELECT COUNT(*) FROM orders"},
    {"dialect": "POSTGRESQL", "expression": "SELECT COUNT(1) FROM orders"},
]


def test_a_body_the_governed_form_cannot_hold_is_written_as_main_wrote_it(world: None) -> None:
    """A repeated dialect, which main accepts: main's old-form subject only, logged ``adoption_refused``."""
    body = {**RAW, "expression": {"dialects": REPEATED}}
    with capture_logs() as logs:
        created = h2._send("POST", h2.METRICS, body)
    assert created["status"] == 201, created
    assert _envelopes() == {}
    served = MetricNeptuneClient().get_metric(NS, "orders_total")
    assert served is not None and [d.expression for d in served.expression_dialects] == [
        d["expression"] for d in REPEATED
    ]
    refused = [entry for entry in logs if entry["event"] == "adoption_refused"]
    assert refused == [{"event": "adoption_refused", "code": "schema_validation", "log_level": "info"}]
    assert h2._send("POST", h2.METRICS, body)["status"] == 409


def test_an_edit_the_governed_form_cannot_hold_keeps_main_s_subject(world: None) -> None:
    MetricNeptuneClient().create_metric(NS, MAIN)
    updated = h2._send("PUT", h2.METRIC, _main_body(expression={"dialects": REPEATED}), name="main-written")
    assert updated["status"] == 200, updated
    assert _envelopes() == {}
    served = MetricNeptuneClient().get_metric(NS, "main-written")
    assert served is not None and served.description == "Edited" and len(served.expression_dialects) == 2


# -- what a write answers: main's shape for raw SQL, the Metric shape for another kind ---------------------------------


def _raw_send(method: str, resource: str, body: dict[str, Any], name: str | None = None) -> tuple[int, str]:
    """The handler's status and response body exactly as sent, bytes and member order included."""
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": NS, **({"name": name} if name else {})},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"principalId": gc.PRINCIPAL, "email": gc.PRINCIPAL}},
    }
    response = metric_api_handler.handler(event, None)
    return response["statusCode"], response["body"]


UNVERIFIED = (
    '{"field": "table_reference", "message": "Source table \'orders\' was not verified because data source catalog '
    'metadata is not configured", "severity": "WARNING"}'
)


def _raw_sql_answer(description: str, effective_from: str) -> str:
    return (
        f'{{"metric": {{"name": "orders_total", "description": "{description}", "expression": {{"dialects": '
        '[{"dialect": "TRINO", "expression": "SELECT COUNT(*) FROM orders"}]}, '
        f'"dataSourceId": "{SOURCE}", "sourceTable": "orders", "label": "Orders (total)", '
        f'"definedBy": "{gc.PRINCIPAL}", '
        f'"effectiveFrom": "{effective_from}"}}, "warnings": [{UNVERIFIED}]}}'
    )


def test_a_raw_sql_create_and_update_answer_main_s_shape_byte_for_byte(world: None) -> None:
    status, created = _raw_send("POST", h2.METRICS, RAW)
    effective_from = _envelopes()["orders_total"]["effectiveFrom"]
    assert (status, created) == (201, _raw_sql_answer("Every order", effective_from))
    body = {k: v for k, v in RAW.items() if k != "name"} | {"description": "Changed"}
    status, updated = _raw_send("PUT", h2.METRIC, body, name="orders_total")
    assert (status, updated) == (200, _raw_sql_answer("Changed", effective_from))


def _fragment_model(answer: dict[str, Any], revision: int) -> dict[str, Any]:
    assert "metric" not in answer["body"], answer
    model = answer["body"]["model"]
    envelope = _envelopes()["affinity_to"]
    assert (model["metricId"], model["kind"], model["revision"]) == (envelope["key"], "fragment", revision)
    assert model["fragment"]["spec"]["memberKey"] == "m.id"
    assert (model["fragment"]["dataSourceId"], model["fragment"]["sourceTable"]) == (SOURCE, "members")
    assert not {"sql", "sparql", "aggregate"} & model.keys()
    return model


def test_a_fragment_create_answers_the_metric_shape(world: None) -> None:
    created = h2._send("POST", h2.METRICS, FRAGMENT)
    assert created["status"] == 201, created
    model = _fragment_model(created, revision=1)
    viewed = h2._send("GET", h2.METRIC, name="affinity_to", query={"view": "models"})
    assert viewed["body"]["model"] == model  # the same Metric GET view=model reads


def test_a_fragment_update_answers_the_metric_shape(world: None) -> None:
    assert h2._send("POST", h2.METRICS, FRAGMENT)["status"] == 201
    body = {k: v for k, v in FRAGMENT.items() if k != "name"} | {"description": "Changed"}
    updated = h2._send("PUT", h2.METRIC, body, name="affinity_to")
    assert updated["status"] == 200, updated
    assert _fragment_model(updated, revision=2)["description"] == "Changed"


def test_an_update_answers_the_shape_of_the_kind_it_writes(world: None) -> None:
    assert h2._send("POST", h2.METRICS, RAW)["status"] == 201
    to_fragment = {k: v for k, v in FRAGMENT.items() if k != "name"}
    turned = h2._send("PUT", h2.METRIC, to_fragment, name="orders_total")
    assert turned["status"] == 200 and set(turned["body"]) <= {"model", "warnings"}, turned
    assert turned["body"]["model"]["kind"] == "fragment" and "fragment" in turned["body"]["model"]
    as_raw = {k: v for k, v in RAW.items() if k != "name"}
    assert h2._send("PUT", h2.METRIC, as_raw, name="orders_total")["body"]["code"] == "kind_mismatch"
    back = h2._send("PUT", h2.METRIC, as_raw, name="orders_total", query={"view": "models"})  # the opt-in
    assert back["status"] == 200 and "model" not in back["body"], back
    assert back["body"]["metric"]["expression"]["dialects"][0]["dialect"] == "TRINO"
