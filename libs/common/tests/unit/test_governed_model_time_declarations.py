# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A metric declares its timezone and time semantics; both optional, today's default kept."""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import encode_metric
from coa_common.governed_model.sources import Source
from coa_common.governed_model.store import EnvelopeStore

pytestmark = pytest.mark.unit


def _orders(stored_timezone: str | None = None) -> dict:
    dimension: dict = {"isTime": True, "grains": ["DAY", "MONTH"], "defaultGrain": "DAY"}
    if stored_timezone is not None:
        dimension["storedTimezone"] = stored_timezone
    return {
        "name": "orders",
        "source": {"dataSourceId": "S1", "table": "orders"},
        "primaryKey": ["order_id"],
        "fields": [
            {"name": "order_id", "datatype": "string"},
            {"name": "amount", "datatype": "decimal"},
            {"name": "ordered_at", "datatype": "dateTime", "dimension": dimension},
        ],
    }


def _catalog(store: EnvelopeStore | None = None, stored_timezone: str | None = None, **flags: bool) -> Catalog:
    catalog = Catalog(store=store, **flags)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    if store is None or not store.keys("N1", "dataset"):
        catalog.create_dataset("N1", _orders(stored_timezone))
    return catalog


TIMED = {
    "name": "revenue",
    "dataset": "orders",
    "measure": {"agg": "SUM", "field": "orders.amount"},
    "timeDimension": "orders.ordered_at",
}


def _refused(catalog: Catalog, doc: dict) -> str:
    with pytest.raises(refusals.ModelError) as caught:
        catalog.create_metric("N1", doc, "P")
    return caught.value.code


def test_timezone_and_time_semantics_read_back_and_are_stored_only_when_declared() -> None:
    catalog = _catalog()
    declared = catalog.create_metric("N1", {**TIMED, "timezone": "Europe/London", "timeSemantics": "AS_OF"}, "P")
    read = catalog.get_metric("N1", declared.metric_id)
    assert (read.timezone, read.time_semantics) == ("Europe/London", "AS_OF")
    assert {"timezone": "Europe/London", "timeSemantics": "AS_OF"}.items() <= encode_metric(read).items()
    plain = catalog.create_metric("N1", {**TIMED, "name": "plain"}, "P")
    assert (plain.timezone, plain.time_semantics) == (None, None)
    assert not {"timezone", "timeSemantics"} & set(encode_metric(plain))


@pytest.mark.parametrize(
    "extra",
    [{"timezone": "Mars/Olympus"}, {"timezone": 3}, {"timeSemantics": "LATER"}, {"timeSemantics": "as_of"}],
)
def test_an_unknown_zone_or_semantics_is_schema_validation(extra: dict) -> None:
    assert _refused(_catalog(), {**TIMED, **extra}) == refusals.SCHEMA_VALIDATION


def test_a_time_aware_metric_must_declare_semantics_and_a_zone_when_required() -> None:
    catalog = _catalog(require_time_declarations=True)
    assert _refused(catalog, {**TIMED, "timezone": "UTC"}) == refusals.SCHEMA_VALIDATION
    assert _refused(catalog, {**TIMED, "timeSemantics": "EVENT"}) == refusals.SCHEMA_VALIDATION
    admitted = catalog.create_metric("N1", {**TIMED, "timezone": "UTC", "timeSemantics": "EVENT"}, "P")
    assert admitted.time_semantics == "EVENT"
    untimed = {k: v for k, v in TIMED.items() if k != "timeDimension"}
    assert catalog.create_metric("N1", {**untimed, "name": "total"}, "P").timezone is None
    with pytest.raises(refusals.ModelError) as caught:
        catalog.update("N1", "metric", admitted.metric_id, {**TIMED, "timezone": "UTC"}, 1, "P")
    assert caught.value.code == refusals.SCHEMA_VALIDATION


def test_the_time_fields_stored_zone_satisfies_the_zone_requirement() -> None:
    catalog = _catalog(stored_timezone="America/New_York", require_time_declarations=True)
    admitted = catalog.create_metric("N1", {**TIMED, "timeSemantics": "EVENT"}, "P")
    assert (admitted.timezone, admitted.time_semantics) == (None, "EVENT")


def test_a_stored_undeclared_time_metric_stays_readable_under_the_requirement() -> None:
    store = EnvelopeStore()
    stored = _catalog(store).create_metric("N1", TIMED, "P")
    strict = _catalog(store, require_time_declarations=True)
    assert strict.get_metric("N1", stored.metric_id).timezone is None
    assert [row.status for row in strict.listing("N1")] == ["ok", "ok"]


def test_by_default_a_time_aware_metric_needs_no_declaration() -> None:
    assert _catalog().create_metric("N1", TIMED, "P").time_dimension == "orders.ordered_at"
