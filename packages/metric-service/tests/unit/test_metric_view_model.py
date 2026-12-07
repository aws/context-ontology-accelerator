# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One /metrics surface. Without ``view`` it reads and deletes every kind and answers both members: ``models`` (every
kind as ``Metric``) and ``metrics`` (the raw SQL ones in main's shape, byte for byte as v0.3.11). ``view=metrics`` is
v0.3.11 (raw SQL only); ``view=models`` (alias ``model``) answers ``models`` only.

The workspace holds a governed aggregate (``revenue``), the affinity graph's governed metrics, a fragment metric held
only as an envelope (``paid_with``) and one of main's raw SQL metrics never adopted (``orders_total``, a metric-store
subject only). Run on the local SPARQL engine.
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.fragment_contract import Filter, FragmentSpec, Join, JoinOn, MetricMeasure, MetricParameter
from coa_metrics import governed_store, metric_grant, metric_reader, neptune_client
from coa_metrics.api import evaluate_metrics, list_metrics, metric_api_handler
from coa_metrics.governed_store import metric_store_id
from coa_metrics.neptune_client import (
    MetricAiContext,
    MetricDefinition,
    MetricDialect,
    MetricNeptuneClient,
    _named_graph,
)

from .test_d1_deletes_clean_up import DELETED as NS
from .test_d1_deletes_clean_up import _Registry, _workspace
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

FRAGMENT_ID = "01JFRAGMENT0000000000000000"[:26]
METRIC = "/namespaces/{namespaceId}/metrics/{name}"
METRICS = "/namespaces/{namespaceId}/metrics"
BULK = "/namespaces/{namespaceId}/bulk-delete-metrics"
MISSING = {"message": "Metric not found in namespace"}
SPEC = FragmentSpec(
    member_key="c.member_key",
    joins=[Join("orders", "o", [JoinOn("o.customer_id", "c.customer_id")], "one_to_many")],
    filters=[Filter("o.payment_type", "eq", param="payment_type")],
    parameters=[MetricParameter("payment_type", "entity", entity_class="payment_type")],
    measures=[MetricMeasure("spend", "sum", column="o.amount")],
    dimensions={"state": "c.state"},
)


def _fragment_envelope() -> None:
    store = governed_store.NeptuneEnvelopeStore([NS])
    document = {
        "name": "paid_with",
        "label": "Paid with",
        "description": "Customers who paid with a payment type",
        "measure": {"fragment": {"spec": SPEC.to_dict(), "sourceTable": "customers", "dataSourceId": "S1"}},
    }
    store.put((NS, "metric", FRAGMENT_ID), document, 1, {"definedBy": "P", "updatedBy": "P"})
    store.flush()


def _main_subject(name: str = "orders_total", metric: MetricDefinition | None = None) -> None:
    client = MetricNeptuneClient()
    metric = metric or MetricDefinition(
        name=name,
        description="every order's amount",
        label="Orders total",
        data_source_id="S1",
        source_table="orders",
        expression_dialects=[MetricDialect(dialect="TRINO", expression="SELECT SUM(amount) FROM orders")],
    )
    client._ensure_base_vocabulary(NS)
    triples = "\n".join(client._build_triples(NS, metric))
    neptune_client._sparql_update(f"INSERT DATA {{ GRAPH {neptune_client._iri(_named_graph(NS))} {{\n{triples}\n}} }}")


@pytest.fixture(autouse=True)
def _namespace(neptune: object) -> None:  # noqa: F811  (after the local engine is up)
    _workspace(NS)
    _fragment_envelope()
    _main_subject()


def _send(
    method: str,
    resource: str,
    *,
    name: str | None = None,
    query: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    flags: dict[str, str] | None = None,
) -> tuple[int, Any]:
    path = {"namespaceId": NS, **({"name": name} if name else {})}
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": path,
        "queryStringParameters": query,
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"authorizer": {"principalId": "owner", **(flags or {})}},
    }
    with (
        patch("coa_metrics.api.delete_metric._get_opensearch"),
        patch("coa_metrics.api.delete_metric._get_eventbridge"),
        patch("coa_metrics.api.bulk_delete_metrics._get_opensearch"),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Registry()),
    ):
        response = metric_api_handler.handler(event, None)
    return response["statusCode"], json.loads(response["body"] or "null")


MODELS = {"view": "models"}
WRONG_VIEW = "nextToken was issued under another view: resend it with that view, or omit nextToken to start again"
LEGACY = {"view": "metrics"}
OTHER_KINDS = ["paid_with", "revenue"]


def _models(query: dict[str, str] | None = None, **kwargs: Any) -> list[dict[str, Any]]:
    status, body = _send("GET", METRICS, query={**MODELS, **(query or {})}, **kwargs)
    assert status == 200 and "metrics" not in body, body
    return body["models"]


def _canonical(value: Any) -> str:
    """The bytes an answer member serializes to, key order included."""
    return json.dumps(value, separators=(",", ":"))


def _pages(query: dict[str, str] | None = None) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    token = None
    while True:
        status, body = _send("GET", METRICS, query={**(query or {}), **({"nextToken": token} if token else {})})
        assert status == 200, body
        pages.append(body)
        token = body.get("nextToken")
        if token is None:
            return pages


# -- view=metrics: v0.3.11, raw SQL only ------------------------------------------------------------------------------


def test_view_metrics_lists_raw_sql_metrics_only() -> None:
    status, body = _send("GET", METRICS, query=LEGACY)
    assert status == 200 and [m["name"] for m in body["metrics"]] == ["orders_total"]
    assert "models" not in body and "fragment" not in body["metrics"][0]


@pytest.mark.parametrize("name", OTHER_KINDS)
def test_view_metrics_get_of_another_kind_is_not_found(name: str) -> None:
    assert _send("GET", METRIC, name=name, query=LEGACY) == (404, MISSING)


@pytest.mark.parametrize("name", OTHER_KINDS)
def test_view_metrics_delete_of_another_kind_is_not_found_and_deletes_nothing(name: str) -> None:
    assert _send("DELETE", METRIC, name=name, query=LEGACY) == (404, MISSING)
    assert name in [m["name"] for m in _models()]


def test_view_metrics_bulk_delete_by_name_leaves_other_kinds() -> None:
    status, body = _send("POST", BULK, query=LEGACY, body={"names": ["paid_with", "revenue", "orders_total"]})
    assert status == 200 and body == {"deleted": 1, "notFound": ["paid_with", "revenue"]}
    names = [m["name"] for m in _models()]
    assert "paid_with" in names and "revenue" in names and "orders_total" not in names


# -- no view: both members, every kind --------------------------------------------------------------------------------


def test_the_default_list_answers_v0_3_11_s_metrics_unchanged_beside_every_kind() -> None:
    status, both = _send("GET", METRICS)
    assert status == 200 and list(both) == ["metrics", "models"]
    _, legacy = _send("GET", METRICS, query=LEGACY)
    assert _canonical(both["metrics"]) == _canonical(legacy["metrics"])
    assert _canonical(both["models"]) == _canonical(_models())
    raw = [m for m in both["models"] if m["kind"] == "raw" and "sql" in m]
    assert [m["name"] for m in both["metrics"]] == [m["name"] for m in raw] == ["orders_total"]


def test_the_default_list_keeps_v0_3_11_s_metrics_for_a_schema_blind_caller() -> None:
    blind = {"canViewSource": "false", "canViewOntology": "false"}
    _, both = _send("GET", METRICS, flags=blind)
    _, legacy = _send("GET", METRICS, query=LEGACY, flags=blind)
    assert _canonical(both["metrics"]) == _canonical(legacy["metrics"])
    assert both["models"] == _models(flags=blind)


def test_models_is_strictly_additive_to_a_raw_only_namespace() -> None:
    for name in OTHER_KINDS:
        assert _send("DELETE", METRIC, name=name) == (204, {})
    _, both = _send("GET", METRICS)
    _, legacy = _send("GET", METRICS, query=LEGACY)
    assert _canonical(both["metrics"]) == _canonical(legacy["metrics"])
    assert {k: v for k, v in both.items() if k != "models"} == legacy


def test_the_default_get_answers_both_members_for_raw_sql_and_model_for_every_kind() -> None:
    status, raw = _send("GET", METRIC, name="orders_total")
    assert status == 200 and list(raw) == ["metric", "model"]
    assert _canonical(raw["metric"]) == _canonical(_send("GET", METRIC, name="orders_total", query=LEGACY)[1]["metric"])
    assert raw["model"] == _send("GET", METRIC, name="orders_total", query=MODELS)[1]["model"]
    for name in OTHER_KINDS:
        status, body = _send("GET", METRIC, name=name)
        assert status == 200 and set(body) == {"model"} and body["model"]["name"] == name
    assert _send("GET", METRIC, name="made_up") == (404, MISSING)


@pytest.mark.parametrize("name", ["paid_with", "revenue", "orders_total"])
def test_the_default_delete_deletes_any_kind(name: str) -> None:
    assert _send("DELETE", METRIC, name=name) == (204, {})
    assert name not in [m["name"] for m in _models()]
    assert _send("DELETE", METRIC, name=name) == (404, MISSING)


def test_the_default_bulk_delete_by_name_deletes_any_kind() -> None:
    status, body = _send("POST", BULK, body={"names": ["paid_with", "revenue", "made_up"]})
    assert status == 200 and body == {"deleted": 2, "notFound": ["made_up"]}
    assert [m["name"] for m in _models()] == ["orders_total"]


def test_the_default_list_pages_every_kind_with_one_token() -> None:
    every = _models()
    pages = _pages({"maxResults": "1"})
    assert [m for page in pages for m in page["models"]] == every
    assert [m["name"] for page in pages for m in page["metrics"]] == ["orders_total"]
    assert any(page["models"] and not page["metrics"] for page in pages)  # a short page for an old client


def test_a_token_answers_only_under_the_view_that_issued_it() -> None:
    default = _send("GET", METRICS, query={"maxResults": "1"})[1]["nextToken"]
    models = _send("GET", METRICS, query={**MODELS, "maxResults": "1"})[1]["nextToken"]
    _main_subject("orders_z")
    legacy = _send("GET", METRICS, query={**LEGACY, "maxResults": "1"})[1]["nextToken"]
    assert legacy == "1"
    refused = [({}, models), (MODELS, default), (MODELS, legacy), (LEGACY, default), (LEGACY, models)]
    for query, token in refused:
        status, body = _send("GET", METRICS, query={**query, "nextToken": token})
        assert status == 400 and body == {"message": WRONG_VIEW}, (query, token)
    for query, token in [({}, default), (MODELS, models), ({"view": "model"}, models), (LEGACY, legacy), ({}, legacy)]:
        assert _send("GET", METRICS, query={**query, "nextToken": token})[0] == 200
    for query in ({}, MODELS, LEGACY):
        assert _send("GET", METRICS, query={**query, "nextToken": "x" * 129}) == (400, {"message": "Invalid nextToken"})


def test_a_v0_3_11_offset_token_sent_without_a_view_pages_on_as_view_metrics() -> None:
    """A client that paged before the deploy holds an offset token: without a view it continues as v0.3.11 paged."""
    _main_subject("orders_z")
    first = _send("GET", METRICS, query={**LEGACY, "maxResults": "1"})[1]
    status, rest = _send("GET", METRICS, query={"maxResults": "1", "nextToken": first["nextToken"]})
    assert status == 200 and rest == _send("GET", METRICS, query={**LEGACY, "maxResults": "1", "nextToken": "1"})[1]
    assert list(rest) == ["metrics"] and [m["name"] for m in rest["metrics"]] == ["orders_z"]


def test_a_development_record_without_sql_is_listed_only_by_view_metrics() -> None:
    """A metric-store subject with no SQL statement (a development ``fragmentSpec`` record) has no body ``Metric``
    can carry, so ``models`` leaves it out, without view and with ``view=models``; ``view=metrics`` lists it as
    v0.3.11 did."""
    client = MetricNeptuneClient()
    leftover = MetricDefinition(
        name="dev_leftover",
        description="written by a development build",
        data_source_id="S1",
        source_table="customers",
        expression_dialects=[],
        fragment=SPEC,
    )
    triples = "\n".join(client._build_triples(NS, leftover))
    neptune_client._sparql_update(f"INSERT DATA {{ GRAPH {neptune_client._iri(_named_graph(NS))} {{\n{triples}\n}} }}")
    _, both = _send("GET", METRICS)
    assert "dev_leftover" not in {m["name"] for m in both["models"] + both["metrics"]}
    assert "dev_leftover" not in {m["name"] for m in _models()}
    assert "dev_leftover" in {m["name"] for m in _send("GET", METRICS, query=LEGACY)[1]["metrics"]}


def _leftover_subject(name: str) -> None:
    """A metric-store subject with no SQL statement, as a development build could leave it."""
    client = MetricNeptuneClient()
    leftover = MetricDefinition(
        name=name,
        description="written by a development build",
        data_source_id="S1",
        source_table="customers",
        expression_dialects=[],
        fragment=SPEC,
    )
    triples = "\n".join(client._build_triples(NS, leftover))
    neptune_client._sparql_update(f"INSERT DATA {{ GRAPH {neptune_client._iri(_named_graph(NS))} {{\n{triples}\n}} }}")


def test_a_leftover_record_without_sql_does_not_hide_the_governed_metric_of_its_name() -> None:
    """``paid_with`` is a fragment envelope; a no-SQL subject of the same name must not hide it from default reads."""
    _leftover_subject("paid_with")
    _, both = _send("GET", METRICS)
    assert "paid_with" in {m["name"] for m in both["models"]}
    assert "paid_with" not in {m["name"] for m in both["metrics"]}
    assert "paid_with" in {m["name"] for m in _models()}
    status, body = _send("GET", METRIC, name="paid_with")
    assert status == 200 and set(body) == {"model"} and body["model"]["kind"] == "fragment"


def test_a_sql_envelope_whose_subject_is_gone_is_deleted_by_the_default_delete() -> None:
    """An adopted metric's subject removed by a v0.3.11 delete after a rollback leaves its sqlStatement envelope,
    which no read lists; the default delete clears it, so the name can be created again."""
    store = governed_store.NeptuneEnvelopeStore([NS])
    document = {
        "name": "orphaned",
        "description": "Revenue",
        "measure": {"sqlStatement": {"dialects": {"TRINO": "SELECT 1"}, "sourceTable": "orders", "dataSourceId": "S1"}},
    }
    store.put((NS, "metric", "01JORPHAN00000000000000000"[:26]), document, 1, {"definedBy": "P", "updatedBy": "P"})
    store.flush()
    assert _send("GET", METRIC, name="orphaned") == (404, MISSING)
    assert _send("DELETE", METRIC, name="orphaned", query=LEGACY) == (404, MISSING)
    assert _send("DELETE", METRIC, name="orphaned") == (204, {})
    assert _send("DELETE", METRIC, name="orphaned", query=MODELS) == (404, MISSING)
    store = governed_store.NeptuneEnvelopeStore([NS])
    with _granting("orders_total"):
        store.put((NS, "metric", "01JORPHAN00000000000000000"[:26]), document, 1, {"definedBy": "P", "updatedBy": "P"})
        store.flush()
        assert _send("DELETE", METRIC, name="orphaned") == (404, MISSING)


def _granting(*names: str) -> Any:
    def grant(event: dict, namespace: str, surface: str) -> metric_grant.MetricGrant:
        return metric_grant.MetricGrant(surface=surface, namespace=namespace, allowed=frozenset(names), strict=True)

    return patch.object(metric_grant, "for_caller", grant)


def test_under_a_grant_the_default_pages_carry_view_metrics_entries_byte_for_byte() -> None:
    for name in ("a_raw", "b_raw", "c_raw", "d_raw", "e_raw"):
        _main_subject(name)
    with _granting("a_raw", "c_raw", "d_raw", "paid_with", "revenue", "orders_total"):
        default = _pages({"maxResults": "2"})
        legacy = _pages({**LEGACY, "maxResults": "2"})
    expected = [m for page in legacy for m in page["metrics"]]
    assert [m["name"] for m in expected] == ["a_raw", "c_raw", "d_raw", "orders_total"]
    assert _canonical([m for page in default for m in page["metrics"]]) == _canonical(expected)
    by_name = {m["name"]: _canonical(m) for m in expected}
    for page in default:
        assert all(by_name[m["name"]] == _canonical(m) for m in page["metrics"]), page
        assert [m["name"] for m in page["metrics"]] == [m["name"] for m in page["models"] if m["kind"] == "raw"]
    assert len(default) > len(legacy)  # the default pages count every kind


_AI = MetricAiContext(synonyms=["takings"], instructions="net of refunds", examples=["takings last week"])
_DETAILED = MetricDefinition(
    name="a_detailed",
    description="Net takings",
    label="Takings",
    data_source_id="S1",
    source_table="payments",
    expression_dialects=[
        MetricDialect(dialect="TRINO", expression="SELECT SUM(net) FROM payments"),
        MetricDialect(dialect="ANSI_SQL", expression="SELECT SUM(net) FROM payments"),
    ],
    default_time_grain="DAY",
    unit="USD",
    return_type="decimal",
    ai_context=_AI,
)
# v0.3.11's answers for these two metrics, written out by hand: main's key order, schema-blind blanks.
_GOLDEN_DETAILED = (
    '{"name":"a_detailed","description":"Net takings","expression":{"dialects":[{"dialect":"TRINO",'
    '"expression":"SELECT SUM(net) FROM payments"},{"dialect":"ANSI_SQL",'
    '"expression":"SELECT SUM(net) FROM payments"}]},'
    '"dataSourceId":"S1","sourceTable":"payments","label":"Takings","defaultTimeGrain":"DAY","unit":"USD",'
    '"returnType":"decimal","aiContext":{"synonyms":["takings"],"instructions":"net of refunds",'
    '"examples":["takings last week"]}}'
)
_GOLDEN_TOTAL = (
    '{"name":"orders_total","description":"every order\'s amount","expression":{"dialects":[{"dialect":"TRINO",'
    '"expression":"SELECT SUM(amount) FROM orders"}]},"dataSourceId":"S1","sourceTable":"orders",'
    '"label":"Orders total"}'
)
_GOLDEN_TOTAL_BLIND = (
    '{"name":"orders_total","description":"every order\'s amount","expression":{"dialects":[]},"dataSourceId":"S1",'
    '"sourceTable":"","label":"Orders total"}'
)
_GOLDEN_DETAILED_BLIND = (
    '{"name":"a_detailed","description":"Net takings","expression":{"dialects":[]},"dataSourceId":"S1",'
    '"sourceTable":"","label":"Takings","defaultTimeGrain":"DAY","unit":"USD","returnType":"decimal",'
    '"aiContext":{"synonyms":["takings"],"instructions":"net of refunds","examples":["takings last week"]}}'
)


@pytest.mark.parametrize(
    ("caller", "golden"),
    [
        ("full", [_GOLDEN_DETAILED, _GOLDEN_TOTAL]),
        ("schema-blind", [_GOLDEN_DETAILED_BLIND, _GOLDEN_TOTAL_BLIND]),
        ("restricted", [_GOLDEN_TOTAL]),
    ],
)
def test_the_default_metrics_and_metric_members_equal_a_frozen_v0_3_11_answer(caller: str, golden: list[str]) -> None:
    _main_subject(metric=_DETAILED)
    flags = {"canViewSource": "false", "canViewOntology": "false"} if caller == "schema-blind" else None
    grant = _granting("orders_total", "paid_with") if caller == "restricted" else nullcontext()
    with grant:
        _, listed = _send("GET", METRICS, flags=flags)
        got = {name: _send("GET", METRIC, name=name, flags=flags)[1] for name in ("a_detailed", "orders_total")}
    assert [_canonical(m) for m in listed["metrics"]] == golden
    for item in golden:
        name = json.loads(item)["name"]
        assert _canonical(got[name]["metric"]) == item
    if caller == "restricted":
        assert got["a_detailed"] == MISSING


def test_a_default_get_reads_one_metric_s_envelope_not_every_envelope() -> None:
    loaded: list[tuple[str, str]] = []
    real = governed_store.NeptuneEnvelopeStore._load_object

    def counting(self: Any, namespace: str, local: str, props: Any) -> None:
        loaded.append(tuple(local.split(":", 1)))  # type: ignore[arg-type]
        real(self, namespace, local, props)

    with patch.object(governed_store.NeptuneEnvelopeStore, "_load_object", counting):
        everything = len(governed_store.NeptuneEnvelopeStore([NS]).keys(NS, "metric"))
        loaded.clear()
        status, body = _send("GET", METRIC, name="paid_with")
        read_by_get = list(loaded)
        loaded.clear()
        assert _send("DELETE", METRIC, name="no_such_metric") == (404, MISSING)
    assert status == 200 and body["model"]["kind"] == "fragment"
    assert everything > 1
    assert {kind for kind, _ in read_by_get} <= {"metric", "dataset"}
    assert [key for kind, key in read_by_get if kind == "metric"] == [FRAGMENT_ID]
    assert [key for kind, key in loaded if kind == "metric"] == []


# -- view=models: every kind, the new member only ---------------------------------------------------------------------


def test_the_models_list_reads_every_kind_sorted_by_name() -> None:
    models = _models()
    by_name = {m["name"]: m for m in models}
    assert [m["name"] for m in models] == sorted(by_name)
    assert {"orders_total", "paid_with", "revenue"} <= by_name.keys()
    raw = by_name["orders_total"]
    assert raw["kind"] == "raw" and raw["metricId"] == metric_store_id(NS, "orders_total")
    assert raw["label"] == "Orders total" and raw["revision"] == 1
    assert raw["sql"]["sourceTable"] == "orders" and raw["sql"]["dataSourceId"] == "S1"
    assert raw["sql"]["expression"]["dialects"][0]["dialect"] == "TRINO"
    fragment = by_name["paid_with"]
    assert fragment["kind"] == "fragment" and fragment["metricId"] == FRAGMENT_ID
    assert fragment["fragment"]["spec"]["memberKey"] == "c.member_key"
    assert fragment["fragment"]["sourceTable"] == "customers" and fragment["definedBy"] == "P"
    aggregate = by_name["revenue"]
    assert aggregate["kind"] == "aggregate"
    assert aggregate["aggregate"] == {"dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}
    for model in models:
        assert sum(k in model for k in ("sql", "sparql", "fragment", "aggregate")) == 1, model


def test_the_kind_names_the_body() -> None:
    kinds = {"sql": "raw", "sparql": "raw", "fragment": "fragment", "aggregate": "aggregate"}
    for model in _models():
        (member,) = [k for k in kinds if k in model]
        assert model["kind"] == kinds[member], model


def test_the_models_get_reads_a_fragment_metric_alone() -> None:
    status, body = _send("GET", METRIC, name="paid_with", query=MODELS)
    assert status == 200 and set(body) == {"model"}
    assert body["model"]["fragment"]["spec"]["measures"][0]["name"] == "spend"
    assert body["model"]["label"] == "Paid with" and body["model"]["kind"] == "fragment"
    assert set(_send("GET", METRIC, name="orders_total", query=MODELS)[1]) == {"model"}
    assert _send("GET", METRIC, name="made_up", query=MODELS) == (404, MISSING)


def test_model_is_an_alias_of_models() -> None:
    alias = {"view": "model"}
    assert _send("GET", METRICS, query=alias) == _send("GET", METRICS, query=MODELS)
    assert _send("GET", METRIC, name="paid_with", query=alias) == _send("GET", METRIC, name="paid_with", query=MODELS)
    assert _send("DELETE", METRIC, name="paid_with", query=alias) == (204, {})


def test_a_view_other_than_metrics_or_models_is_400() -> None:
    refused = (400, {"message": "view must be 'metrics' or 'models'"})
    for view in ("MODELS", "both", "full", "", "metric"):
        assert _send("GET", METRICS, query={"view": view}) == refused, view
    assert _send("GET", METRIC, name="paid_with", query={"view": "full"}) == refused
    assert _send("DELETE", METRIC, name="paid_with", query={"view": ""}) == refused
    assert _send("POST", BULK, query={"view": "x"}, body={"names": ["paid_with"]}) == refused
    assert "paid_with" in [m["name"] for m in _models()]


def test_the_models_list_pages_by_name() -> None:
    every = [m["name"] for m in _models()]
    pages = _pages({**MODELS, "maxResults": "2"})
    assert [m["name"] for page in pages for m in page["models"]] == every
    for page in pages[:-1]:
        assert list_metrics._token_view(page["nextToken"]) == ("models", page["models"][-1]["name"])
    assert _send("GET", METRICS, query={**MODELS, "nextToken": "x" * 129})[0] == 400


def test_the_models_list_filters_by_source_and_table() -> None:
    assert [m["name"] for m in _models({"sourceTable": "customers"})] == ["paid_with"]
    assert [m["name"] for m in _models({"dataSourceId": "S1"})] == ["orders_total", "paid_with"]
    _, both = _send("GET", METRICS, query={"dataSourceId": "S1"})
    assert [m["name"] for m in both["metrics"]] == ["orders_total"]
    assert [m["name"] for m in both["models"]] == ["orders_total", "paid_with"]


@pytest.mark.parametrize("empty", [False, True], ids=["restricted", "no-metrics"])
def test_model_page_reads_one_governed_snapshot_and_only_checks_one_extra_match(empty: bool) -> None:
    grant = metric_grant.MetricGrant(
        "ListMetrics", NS, frozenset() if empty else None, True, {"tableAllowlist": ["orders"]}
    )
    with (
        patch.object(metric_grant, "for_caller", return_value=grant),
        patch.object(metric_reader, "NeptuneEnvelopeStore", wraps=governed_store.NeptuneEnvelopeStore) as store,
        patch.object(metric_reader.ReadMetric, "matches", autospec=True, return_value=True) as matches,
        patch.object(neptune_client.MetricNeptuneClient, "get_metrics_bulk", autospec=True, return_value=[]) as raw,
    ):
        status, page = _send("GET", METRICS, query={**MODELS, "maxResults": "1"})
    assert status == 200
    assert store.call_count == raw.call_count == (0 if empty else 1)
    assert matches.call_count == (0 if empty else 2)
    if empty:
        assert page == {"models": []}
    else:
        assert list_metrics._token_view(page["nextToken"]) == ("models", page["models"][0]["name"])


def test_small_model_page_does_not_shape_the_tail_or_lose_report_mode_denials() -> None:
    _main_subject("z_last")
    grant = metric_grant.MetricGrant("ListMetrics", NS, frozenset(), False)
    with (
        patch.object(metric_grant, "for_caller", return_value=grant),
        patch.object(metric_reader, "_from_envelope", wraps=metric_reader._from_envelope) as envelopes,
        patch.object(metric_reader, "_from_subject", wraps=metric_reader._from_subject) as subjects,
        patch.object(metric_grant.MetricGrant, "permits_object", autospec=True, return_value=True) as checked,
    ):
        page = _models({"maxResults": "1"})
    assert len(page) == 1
    assert envelopes.call_count + subjects.call_count == 2
    assert checked.call_count > 2


def test_a_grant_names_a_metric_by_id_or_by_name() -> None:
    def by_id(event: dict, namespace: str, surface: str) -> metric_grant.MetricGrant:
        allowed = frozenset({FRAGMENT_ID, "orders_total"})
        return metric_grant.MetricGrant(surface=surface, namespace=namespace, allowed=allowed, strict=True)

    with patch.object(metric_grant, "for_caller", by_id):
        assert [m["name"] for m in _models()] == ["orders_total", "paid_with"]
        assert _send("GET", METRIC, name="revenue", query=MODELS) == (404, MISSING)
        assert _send("DELETE", METRIC, name="revenue", query=MODELS) == (404, MISSING)
    assert "revenue" in [m["name"] for m in _models()]


def test_a_schema_blind_caller_reads_no_source_schema() -> None:
    blind = {"canViewSource": "false", "canViewOntology": "false"}
    by_name = {m["name"]: m for m in _models(flags=blind)}
    assert by_name["orders_total"]["sql"] == {"dataSourceId": "S1"}
    assert by_name["paid_with"]["fragment"] == {"dataSourceId": "S1"}
    assert by_name["revenue"]["aggregate"] == {"measure": {"agg": "SUM"}}
    assert all(set(m.get("sparql", {})) <= {"dataSourceId"} and "ontologyConcepts" not in m for m in by_name.values())
    for model in by_name.values():
        assert sum(k in model for k in ("sql", "sparql", "fragment", "aggregate")) == 1, model
    assert _send("GET", METRICS, query={**MODELS, "sourceTable": "customers"}, flags=blind)[1]["models"] == []


@pytest.mark.parametrize("name", ["paid_with", "revenue", "orders_total"])
def test_the_models_delete_deletes_any_kind(name: str) -> None:
    assert _send("DELETE", METRIC, name=name, query=MODELS) == (204, {})
    assert name not in [m["name"] for m in _models()]
    assert _send("DELETE", METRIC, name=name, query=MODELS) == (404, MISSING)


@pytest.mark.parametrize("query", [None, MODELS], ids=["default", "models"])
def test_the_bulk_delete_by_name_deletes_any_kind(query: dict[str, str] | None) -> None:
    status, body = _send("POST", BULK, query=query, body={"names": ["paid_with", "revenue", "made_up"]})
    assert status == 200 and body == {"deleted": 2, "notFound": ["made_up"]}
    assert not {"paid_with", "revenue"} & {m["name"] for m in _models()}


@pytest.mark.parametrize("query", [None, MODELS], ids=["default", "models"])
def test_the_bulk_delete_by_filter_matches_the_body_s_table(query: dict[str, str] | None) -> None:
    status, body = _send("POST", BULK, query=query, body={"filter": {"sourceTable": "customers"}})
    assert (status, body) == (200, {"deleted": 1})
    assert "paid_with" not in [m["name"] for m in _models()] and "orders_total" in [m["name"] for m in _models()]


@pytest.mark.parametrize("query", [None, MODELS], ids=["default", "models"])
def test_the_bulk_delete_all_deletes_every_kind(query: dict[str, str] | None) -> None:
    status, body = _send("POST", BULK, query=query, body={"deleteAll": True})
    assert status == 200 and body["deleted"] >= 3
    assert _models() == []
