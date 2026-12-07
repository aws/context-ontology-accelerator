# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A governed metric holds every field a metric-store metric holds, so one view can show both.

A metric-store metric carries ``aiContext`` (Tier 1's synonyms), ``ontologyConcepts`` and ``effectiveFrom``, and its
``sourceTable`` is any text up to 256 characters (the CreateMetric contract). The governed metric takes them as
optional members, kept verbatim. A document without them is stored exactly as before.
"""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.metrics import AiContext, decode_metric, encode_metric
from coa_common.governed_model.refusals import ModelError

pytestmark = pytest.mark.unit

STATEMENT = {
    "sqlStatement": {
        "dialects": {"POSTGRESQL": "SELECT COUNT(DISTINCT customer_id) FROM public.customers"},
        "sourceTable": "public.customers",
        "dataSourceId": "ds-warehouse-prod",
    }
}
FULL = {
    "name": "active_customers",
    "description": "Count of customers with at least one order in the last 90 days",
    "measure": STATEMENT,
    "returnType": "integer",
    "aiContext": {
        "synonyms": ["engaged customers", "active users"],
        "instructions": "Use for questions about customer engagement, active user counts, or retention.",
        "examples": [],
    },
    "ontologyConcepts": ["https://example.test/schema/Customer"],
    "effectiveFrom": "2026-01-15",
}


def test_the_metric_store_members_round_trip_verbatim() -> None:
    metric = decode_metric(FULL, "m1")
    assert metric.ai_context == AiContext(
        synonyms=("engaged customers", "active users"),
        instructions="Use for questions about customer engagement, active user counts, or retention.",
        examples=(),
    )
    assert metric.ontology_concepts == ("https://example.test/schema/Customer",)
    assert metric.effective_from == "2026-01-15"
    assert encode_metric(metric) == FULL


def test_an_empty_ai_context_text_is_kept_verbatim_as_create_metric_stores_it() -> None:
    # CreateMetric stores synonyms [""]; the metric view must read the same record back, not call it corrupt.
    doc = {**FULL, "aiContext": {"synonyms": ["", "active users"], "instructions": "", "examples": [""]}}
    metric = decode_metric(doc, "m1")
    assert metric.ai_context == AiContext(synonyms=("", "active users"), instructions="", examples=("",))
    assert encode_metric(metric) == doc


def test_an_empty_ontology_concept_is_kept_verbatim_as_create_metric_stores_it() -> None:
    # CreateMetric keeps the concepts as sent when it cannot resolve them, so [""] can be stored.
    doc = {**FULL, "ontologyConcepts": ["", "urn:coa:entity-class:customer"]}
    metric = decode_metric(doc, "m1")
    assert metric.ontology_concepts == ("", "urn:coa:entity-class:customer")
    assert encode_metric(metric) == doc


def test_an_ontology_concept_that_is_not_text_is_refused() -> None:
    with pytest.raises(ModelError) as refused:
        decode_metric({"name": "m", "measure": STATEMENT, "ontologyConcepts": [5]}, "m1")
    assert refused.value.code == refusals.SCHEMA_VALIDATION and "ontologyConcepts" in refused.value.message


@pytest.mark.parametrize("member", ["synonyms", "examples"])
def test_an_ai_context_text_that_is_not_text_is_refused(member: str) -> None:
    with pytest.raises(ModelError) as refused:
        decode_metric({"name": "m", "measure": STATEMENT, "aiContext": {member: [5]}}, "m1")
    assert refused.value.code == refusals.SCHEMA_VALIDATION and member in refused.value.message


def test_a_document_without_them_is_stored_exactly_as_before() -> None:
    plain = {"name": "active_customers", "measure": STATEMENT}
    assert encode_metric(decode_metric(plain, "m1")) == plain


@pytest.mark.parametrize("table", ["awsdatacatalog.sales.orders", "sales-db.orders", '"Order Lines"', "t" * 256])
def test_a_statement_s_source_table_is_any_text_create_metric_accepts(table: str) -> None:
    doc = {"name": "m", "measure": {"sqlStatement": {**STATEMENT["sqlStatement"], "sourceTable": table}}}
    assert encode_metric(decode_metric(doc, "m1"))["measure"]["sqlStatement"]["sourceTable"] == table


def test_a_source_table_longer_than_create_metric_allows_is_refused() -> None:
    doc = {"name": "m", "measure": {"sqlStatement": {**STATEMENT["sqlStatement"], "sourceTable": "t" * 257}}}
    with pytest.raises(ModelError) as refused:
        decode_metric(doc, "m1")
    assert refused.value.code == refusals.SCHEMA_VALIDATION


@pytest.mark.parametrize(
    "member",
    [
        {"aiContext": {"synonyms": "active users"}},
        {"aiContext": {"tone": "formal"}},
        {"ontologyConcepts": "https://example.test/schema/Customer"},
        {"effectiveFrom": "15/01/2026"},
    ],
)
def test_a_malformed_member_is_refused_by_name(member: dict[str, object]) -> None:
    with pytest.raises(ModelError) as refused:
        decode_metric({"name": "m", "measure": STATEMENT, **member}, "m1")
    assert refused.value.code in (refusals.SCHEMA_VALIDATION, refusals.UNDECLARED_FIELD)
    assert next(iter(member)) in refused.value.message
