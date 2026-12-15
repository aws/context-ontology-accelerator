# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Metric routes for every kind of caller over one local namespace; role gating itself is the authorizer's.

A metric the grant denies answers exactly as an absent one (same status, headers and body bar the name), and nothing
is written or run for it. Only DynamoDB and the SQL engine are replaced.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from coa_common.governed_model.catalog import Catalog
from coa_metrics import governed_store, neptune_client
from coa_metrics.api import bulk_delete_metrics, create_metric, delete_metric, evaluate_metrics, update_metric
from coa_metrics.governed_store import NeptuneEnvelopeStore
from coa_metrics.neptune_client import _envelope_graph

from . import golden_compat as gc
from . import h2_recorder as h2
from .interchange_fixtures import dispatch
from .test_evaluate_metrics_table_grant import _Executor
from .test_governed_store import FakeNeptune
from .test_governed_store import neptune as neptune  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

FULL = {"canViewSource": "true", "canViewOntology": "true"}
BLIND = {"canViewSource": "false", "canViewOntology": "false"}
GRANTED = ["revenue", "total_revenue"]
CALLERS: dict[str, tuple[dict[str, str], dict[str, Any]]] = {
    "owner": ({"sub": "owner", "email": "owner@example.com", **FULL}, {"role": "owner"}),
    "steward": ({"sub": "steward", "email": "steward@example.com", **FULL}, {"role": "data-steward"}),
    "analyst": ({"sub": "analyst", "email": "analyst@example.com", **BLIND}, {"role": "data-analyst"}),
    "restricted": (
        {"sub": "restricted", "email": "restricted@example.com", **FULL},
        {"role": "data-analyst", "allowedMetrics": GRANTED},
    ),
    "empty-allowlist": (
        {"sub": "empty", "email": "empty@example.com", **FULL},
        {"role": "data-analyst", "allowedMetrics": []},
    ),
    "no-identity": (dict(FULL), {"role": "owner"}),
    "unreadable-grant": (
        {"sub": "unreadable", "email": "unreadable@example.com", **FULL},
        {"role": "data-analyst", "allowedMetrics": {"revenue"}},  # a DynamoDB String Set, not a list
    ),
}
PERMITTED = ["owner", "steward", "analyst", "restricted"]
UNRESTRICTED = ["owner", "steward", "analyst"]
DENYING = ["restricted", "empty-allowlist"]
ALLOWED = {"restricted": set(GRANTED), "empty-allowlist": set()}
TARGETS = {"legacy": ("total_revenue", "avg_order_value"), "governed": ("revenue", "order_count")}
ABSENT = "no_such_metric"
ORDER = {"name": "order", "identity": {"kind": "SQL_KEY", "dataset": "orders", "key": ["order_id"]}}
RAW = {
    "description": "Revenue",
    "dataSourceId": "ds-warehouse-prod",
    "sourceTable": "public.orders",
    "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT SUM(amount) FROM public.orders"}]},
}
OSI = """osi_spec_version: "1.0"
metrics:
  - name: {name}
    description: "Revenue"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT SUM(amount) FROM public.orders"
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-warehouse-prod
          source_table: public.orders
"""
NS_ROUTE = "/namespaces/{namespaceId}"
SCHEMA_TEXT = ("SELECT", "public.orders", "sales.orders", "orders.amount", "order_id")


@dataclass(frozen=True)
class Route:
    method: str
    resource: str
    kind: str
    request: Callable[[str], dict[str, Any]]
    granted: int


ROUTES = {
    "get": Route("GET", h2.METRIC, "legacy", lambda t: {"name": t}, 200),
    "get-legacy": Route("GET", h2.METRIC, "legacy", lambda t: {"name": t, "query": {"view": "metrics"}}, 200),
    "get-governed": Route("GET", h2.METRIC, "governed", lambda t: {"name": t}, 200),
    "get-model": Route("GET", h2.METRIC, "governed", lambda t: {"name": t, "query": {"view": "models"}}, 200),
    "evaluate": Route("POST", h2.EVALUATE, "governed", lambda t: {"body": {"entity": "order", "metrics": [t]}}, 200),
    "compile": Route(
        "POST", h2.EVALUATE + "/compile", "governed", lambda t: {"body": {"entity": "order", "metrics": [t]}}, 200
    ),
    "validate": Route("POST", h2.METRICS + "/validate", "legacy", lambda t: {"body": {**RAW, "name": t}}, 200),
    "import-osi": Route(
        "POST", NS_ROUTE + "/import-osi", "legacy", lambda t: {"body": {"content": OSI.format(name=t)}}, 200
    ),
    "import-metrics": Route(
        "POST",
        NS_ROUTE + "/import-metrics?documentFormat=osi",
        "legacy",
        lambda t: {"body": {"content": OSI.format(name=t)}},
        200,
    ),
    "bulk-delete": Route("POST", NS_ROUTE + "/bulk-delete-metrics", "legacy", lambda t: {"body": {"names": [t]}}, 200),
    "delete": Route("DELETE", h2.METRIC, "legacy", lambda t: {"name": t}, 204),
    "delete-legacy": Route("DELETE", h2.METRIC, "legacy", lambda t: {"name": t, "query": {"view": "metrics"}}, 204),
    "delete-governed": Route("DELETE", h2.METRIC, "governed", lambda t: {"name": t}, 204),
    "delete-model": Route("DELETE", h2.METRIC, "governed", lambda t: {"name": t, "query": {"view": "models"}}, 204),
    "update": Route("PUT", h2.METRIC, "legacy", lambda t: {"name": t, "body": {**RAW, "name": t}}, 200),
    # Both targets exist, so a permitted create reaches the name-conflict check (409); a denied one never does.
    "create": Route("POST", h2.METRICS, "legacy", lambda t: {"body": {**RAW, "name": t}}, 409),
}


def _osi_names(body: dict[str, Any]) -> set[str]:
    return {m["name"] for m in yaml.safe_load(body["content"]).get("metrics") or []}


LISTINGS: dict[str, tuple[str, dict[str, str] | None, Callable[[dict[str, Any]], set[str]]]] = {
    "list": (h2.METRICS, None, lambda b: {m["name"] for m in b["models"]}),
    "list-legacy": (h2.METRICS, {"view": "metrics"}, lambda b: {m["name"] for m in b["metrics"]}),
    "list-model": (h2.METRICS, {"view": "models"}, lambda b: {m["name"] for m in b["models"]}),
    "catalog": (h2.CATALOG, None, lambda b: {m["name"] for m in b["metrics"]}),
    "export-osi": (NS_ROUTE + "/export-osi", None, _osi_names),
    "export-records": (
        NS_ROUTE + "/export-metrics?documentFormat=metric-records",
        None,
        lambda b: {m["name"] for m in json.loads(b["content"])["metrics"]},
    ),
}


@dataclass
class Answer:
    response: dict[str, Any]
    writes: int
    statements: list[str]

    @property
    def status(self) -> int:
        return self.response["statusCode"]

    @property
    def body(self) -> Any:
        return json.loads(self.response["body"] or "null")

    def without(self, name: str) -> dict[str, Any]:
        return {**self.response, "body": str(self.response["body"]).replace(name, "<name>")}


def _send(caller: str, method: str, resource: str, **request: Any) -> Answer:
    authorizer, row = CALLERS[caller]
    body, name, query = request.get("body"), request.get("name"), request.get("query")
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": h2.NS, **({"name": name} if name else {})},
        "queryStringParameters": query,
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": dict(authorizer)},
    }
    executor = _Executor()
    with (
        h2.grant_row(**row),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(neptune_client, "_sparql_update", side_effect=neptune_client._sparql_update) as writes,
    ):
        response = dispatch(event, None)
    return Answer(response, writes.call_count, executor.statements)


def _call(caller: str, route: Route, target: str) -> Answer:
    return _send(caller, route.method, route.resource, **route.request(target))


@pytest.fixture(autouse=True)
def world(neptune: FakeNeptune) -> Iterator[None]:
    """``neptune`` is requested so the legacy deletes run their governed half."""
    quiet = {"_get_opensearch": MagicMock(), "_get_eventbridge": MagicMock()}
    with (
        h2.built("sql-metrics-mixed"),
        patch.multiple(delete_metric, **quiet),
        patch.multiple(create_metric, **quiet),
        patch.multiple(update_metric, **quiet),
        patch.object(bulk_delete_metrics, "_get_opensearch", MagicMock()),
    ):
        Catalog(store=NeptuneEnvelopeStore([h2.NS]), require_segment_semantics=False).create_entity(h2.NS, ORDER)
        yield


def _call_any(caller: str, route: str) -> Answer:
    if route in ROUTES:
        return _call(caller, ROUTES[route], TARGETS[ROUTES[route].kind][0])
    resource, query, _ = LISTINGS[route]
    return _send(caller, "GET", resource, query=query)


@pytest.mark.parametrize("route", [*ROUTES, *LISTINGS])
@pytest.mark.parametrize(
    ("caller", "expected"),
    [
        ("no-identity", (403, {"message": "Access denied"})),
        ("unreadable-grant", (503, {"message": "the metric catalog is unavailable; retry later"})),
    ],
    ids=["no-identity-refused", "unreadable-grant-unavailable"],
)
def test_a_caller_without_a_usable_grant_is_turned_away_on_every_route(
    caller: str, expected: tuple[int, Any], route: str
) -> None:
    answer = _call_any(caller, route)
    assert (answer.status, answer.body) == expected, answer.response
    assert (answer.writes, answer.statements) == (0, [])


@pytest.mark.parametrize("route_name", ROUTES)
@pytest.mark.parametrize(("caller", "target"), [(c, 0) for c in PERMITTED] + [(c, 1) for c in UNRESTRICTED])
def test_permitted_routes(caller: str, target: int, route_name: str) -> None:
    route = ROUTES[route_name]
    answer = _call(caller, route, TARGETS[route.kind][target])
    assert answer.status == route.granted, answer.response
    if route_name == "evaluate":
        assert len(answer.statements) == 1
    if route_name == "compile":
        assert answer.body["status"] == "ok"
    if route_name == "bulk-delete":
        assert answer.body == {"deleted": 1}


_NOT_FOUND = (404, {"message": "Metric not found in namespace"})
_REFUSED = (403, {"message": "Access denied"})
DENIED: dict[str, Callable[[str], tuple[int, Any]]] = {
    "get": lambda _: _NOT_FOUND,
    "get-model": lambda _: _NOT_FOUND,
    "get-legacy": lambda _: _NOT_FOUND,
    "get-governed": lambda _: _NOT_FOUND,
    "evaluate": lambda _: (200, {"status": "refused", "code": "unknown_metric", "answerExecutions": 0}),
    "compile": lambda _: (200, {"status": "refused", "code": "unknown_metric"}),
    "validate": lambda _: _REFUSED,
    "import-osi": lambda _: _REFUSED,
    "import-metrics": lambda _: _REFUSED,
    "bulk-delete": lambda name: (200, {"deleted": 0, "notFound": [name]}),
    "delete": lambda _: _NOT_FOUND,
    "delete-legacy": lambda _: _NOT_FOUND,
    "delete-governed": lambda _: _NOT_FOUND,
    "delete-model": lambda _: _NOT_FOUND,
    "update": lambda _: _REFUSED,
    "create": lambda _: _REFUSED,
}


@pytest.mark.parametrize("route_name", ROUTES)
@pytest.mark.parametrize("caller", DENYING)
def test_a_denied_metric_answers_exactly_as_an_absent_one(caller: str, route_name: str) -> None:
    route = ROUTES[route_name]
    granted, hidden = TARGETS[route.kind]
    denied = [hidden] if caller == "restricted" else [hidden, granted]
    absent = _call(caller, route, ABSENT)
    for name in denied:
        answer = _call(caller, route, name)
        assert answer.without(name) == absent.without(ABSENT), (name, answer.response, absent.response)
        body = answer.body
        if route_name in ("evaluate", "compile") and isinstance(body, dict):
            body = {k: v for k, v in body.items() if k != "message"}  # a refusal says why; the same words as the absent
        assert (answer.status, body) == DENIED[route_name](name), answer.response
        assert (answer.writes, answer.statements) == (0, []), name


@pytest.mark.parametrize("caller", [*PERMITTED, "empty-allowlist"])
def test_every_listing_shows_exactly_the_metrics_the_grant_permits(caller: str) -> None:
    allowed = ALLOWED.get(caller)
    for listing, (resource, query, names) in LISTINGS.items():
        owner = _send("owner", "GET", resource, query=query)
        assert owner.status == 200, owner.response
        everything = names(owner.body)
        if listing in {"catalog", "list"}:
            assert set(TARGETS["legacy" if listing == "list" else "governed"]) <= everything
        answer = owner if caller == "owner" else _send(caller, "GET", resource, query=query)
        expected = everything if allowed is None else everything & allowed
        if listing == "export-osi" and not expected:
            assert (answer.status, answer.body) == (404, {"message": "No metrics found in namespace"})
            continue
        assert answer.status == 200, (listing, answer.response)
        assert names(answer.body) == expected, listing
        assert answer.writes == 0


@pytest.mark.parametrize("route", ["get", "get-model", "evaluate", "compile", *LISTINGS])
def test_a_schema_blind_analyst_sees_no_sql_table_or_column(route: str) -> None:
    owner, analyst = _call_any("owner", route), _call_any("analyst", route)
    assert owner.status == analyst.status == 200, analyst.response
    assert any(text in owner.response["body"] for text in SCHEMA_TEXT), route
    shown = [text for text in SCHEMA_TEXT if text in analyst.response["body"]]
    assert not shown, (route, shown, analyst.body)
    assert "query" not in analyst.body


def test_a_schema_blind_analyst_cannot_export_whole_model_documents() -> None:
    answer = _send("analyst", "GET", NS_ROUTE + "/export-metrics?documentFormat=ossie")
    assert answer.status == 403, answer.response
    assert not any(text in answer.response["body"] for text in SCHEMA_TEXT)


def _corrupt_envelope(key: str) -> None:
    graph = _envelope_graph(h2.NS)
    neptune_client._sparql_update(
        f"DELETE {{ GRAPH <{graph}> {{ ?s <{governed_store.ENVELOPE}> ?v }} }} "
        f'INSERT {{ GRAPH <{graph}> {{ ?s <{governed_store.ENVELOPE}> "{{not json" }} }} '
        f'WHERE {{ GRAPH <{graph}> {{ ?s <{governed_store.KEY}> "{key}" ; <{governed_store.ENVELOPE}> ?v }} }}'
    )


@contextlib.contextmanager
def _record_unreadable() -> Iterator[None]:
    _corrupt_envelope("order_count")
    assert _call("owner", ROUTES["get-model"], "order_count").status != 200
    yield


@contextlib.contextmanager
def _source_gone() -> Iterator[None]:
    with patch.dict(h2.SOURCES):
        del h2.SOURCES[gc.SQL_SOURCE["sourceId"]]
        assert _call("owner", ROUTES["evaluate"], "order_count").body["code"] == "invalid_dataset"
        yield


@pytest.mark.parametrize("route_name", [name for name, route in ROUTES.items() if route.kind == "governed"])
@pytest.mark.parametrize("broken", [_record_unreadable, _source_gone], ids=["record-unreadable", "source-gone"])
def test_a_denied_metric_whose_record_or_source_is_broken_still_answers_as_an_absent_one(
    broken: Callable[[], contextlib.AbstractContextManager[None]], route_name: str
) -> None:
    route = ROUTES[route_name]
    with broken():
        hidden, absent = _call("restricted", route, "order_count"), _call("restricted", route, ABSENT)
    assert hidden.without("order_count") == absent.without(ABSENT), (hidden.response, absent.response)
    assert (hidden.writes, hidden.statements) == (0, [])


@pytest.mark.parametrize("listing", [name for name in LISTINGS if name != "list-legacy"])  # it reads no governed record
def test_a_denied_metric_whose_record_is_unreadable_leaves_every_listing_unchanged(listing: str) -> None:
    resource, query, _ = LISTINGS[listing]
    before, owner = _send("restricted", "GET", resource, query=query), _send("owner", "GET", resource, query=query)
    _corrupt_envelope("order_count")
    assert _send("owner", "GET", resource, query=query).response != owner.response  # the record was in the read
    after = _send("restricted", "GET", resource, query=query)
    assert after.response == before.response


def _owner_names(listing: str) -> set[str]:
    resource, query, names = LISTINGS[listing]
    return names(_send("owner", "GET", resource, query=query).body)


@pytest.mark.parametrize(
    "body",
    [{"deleteAll": True}, {"filter": {"dataSourceId": "ds-warehouse-prod"}}, {"filter": {"namePrefix": "a"}}],
    ids=["delete-all", "by-source", "by-prefix"],
)
@pytest.mark.parametrize(
    ("view", "listing"),
    [(None, "list"), ({"view": "metrics"}, "list-legacy"), ({"view": "models"}, "list-model")],
    ids=["default", "metrics", "models"],
)
@pytest.mark.parametrize("caller", DENYING)
def test_a_bulk_delete_by_filter_or_all_removes_only_permitted_metrics(
    caller: str, view: dict[str, str] | None, listing: str, body: dict[str, Any]
) -> None:
    before = _owner_names(listing)
    answer = _send(caller, "POST", NS_ROUTE + "/bulk-delete-metrics", body=body, query=view)
    assert answer.status == 200, answer.response
    after = _owner_names(listing)
    removed = before - after
    assert removed <= ALLOWED[caller], removed
    assert answer.body["deleted"] == len(removed)
    if caller == "restricted" and "deleteAll" in body:
        assert removed == set(GRANTED) & before and removed


def _pages(caller: str, query: dict[str, str] | None) -> list[dict[str, Any]]:
    pages, token = [], None
    while len(pages) < 10:
        paging = {"maxResults": "1", **({"nextToken": token} if token else {})}
        page = _send(caller, "GET", h2.METRICS, query={**(query or {}), **paging})
        pages.append(page.response)
        token = page.body.get("nextToken")
        if token is None:
            return pages
    raise AssertionError("the list did not end")


@pytest.mark.parametrize("query", [None, {"view": "metrics"}, {"view": "models"}], ids=["default", "metrics", "models"])
def test_a_restricted_caller_s_pages_are_those_of_a_namespace_without_the_denied_metrics(
    query: dict[str, str] | None,
) -> None:
    granted = [*GRANTED, "active_customers"]
    authorizer, row = CALLERS["restricted"]
    with patch.dict(CALLERS, {"paging": (authorizer, {**row, "allowedMetrics": granted})}):
        with_denied = _pages("paging", query)
        assert len(with_denied) == (2 if query == {"view": "metrics"} else 3), with_denied
        for name in sorted(_owner_names("list-model") - set(granted)):
            assert _send("owner", "DELETE", h2.METRIC, name=name, query={"view": "models"}).status == 204, name
        assert _owner_names("list-model") == set(granted)
        assert _pages("paging", query) == with_denied


READS = {
    **{listing: (resource, query) for listing, (resource, query, _) in LISTINGS.items()},
    "export-ossie": (NS_ROUTE + "/export-metrics?documentFormat=ossie", None),
    "export-coa-native": (NS_ROUTE + "/export-metrics?documentFormat=coa-native", None),
}


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize("caller", DENYING)
def test_every_read_is_the_one_a_namespace_without_the_denied_metrics_gives(caller: str, read: str) -> None:
    resource, query = READS[read]
    with_denied, owner_before = (
        _send(caller, "GET", resource, query=query),
        _send("owner", "GET", resource, query=query),
    )
    assert with_denied.status == (404 if (caller, read) == ("empty-allowlist", "export-osi") else 200), with_denied
    for name in sorted(_owner_names("list-model") - ALLOWED[caller]):
        assert _send("owner", "DELETE", h2.METRIC, name=name, query={"view": "models"}).status == 204, name
    assert _send("owner", "GET", resource, query=query).response != owner_before.response  # they were in the read
    without = _send(caller, "GET", resource, query=query)
    assert with_denied.response == without.response
