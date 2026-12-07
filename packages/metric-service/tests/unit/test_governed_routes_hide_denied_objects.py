# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On the governed routes: a metric or segment the caller's allowedMetrics grant hides is missing.

The routes: GetEvaluateCatalog, ListSegments, GetSegment, EvaluateMetrics (SQL and graph, with its pins) and the
Ossie and COA-native exports. A grant names a governed metric or segment by name or by id. Each answer for a caller
whose grant hides objects equals, byte for byte, the answer in a "world without" twin: the same workspace built with
the same ids but without the hidden objects. A segment used inside a permitted metric's own definition (its filter)
is part of that metric: the metric evaluates as for an unrestricted caller, and the segment is neither listed, got
nor evaluable on its own. The grant read fails closed (403 without an identity, 503 on a failed read), and an
unrestricted caller sees no change. Only DynamoDB is stubbed for the grant (test_allowed_metrics.py's helpers).
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.dao.dynamodb import DynamoDBDAO
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source, source_from_record
from coa_metrics import governed_store, readable_catalog
from coa_metrics.api import evaluate_metrics
from coa_metrics.demo_catalog import LocalSources, load_demo_catalog
from coa_metrics.metric_grant import MetricGrant
from coa_metrics.neptune_client import MetricNeptuneClient
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall

from .interchange_fixtures import dispatch
from .test_allowed_metrics import USER
from .test_allowed_metrics import _rrm as _rrm  # noqa: F401  (the RRM table and DAO stub, autouse)
from .test_evaluate_metrics_handler import CELLS, PG_ITEM, _Executor
from .test_governed_store import (
    _main_metric,
    neptune,  # noqa: F401  (the local SPARQL engine fixture)
)
from .test_segment_discovery_graph import AFFINITY, _calls, _patched

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune"), pytest.mark.real_metric_grants]

NS, TWIN = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
ENTITY, MEMBER = "01J00000000000000000000E01", "01J00000000000000000000E02"
SEG = {
    "real": "01J00000000000000000000S01",
    "vip": "01J00000000000000000000S02",
    "fans": "01J00000000000000000000S03",
    "lurkers": "01J00000000000000000000S04",
}
MET = {
    "revenue": "01J00000000000000000000M01",
    "cost": "01J00000000000000000000M02",
    "real_revenue": "01J00000000000000000000M03",
}
CATALOG = "/namespaces/{namespaceId}/evaluate-metrics/catalog"
SEGMENTS = "/namespaces/{namespaceId}/segments"
SEGMENT = "/namespaces/{namespaceId}/segments/{segmentId}"
EVALUATE = "/namespaces/{namespaceId}/evaluate-metrics"
OSSIE = "/namespaces/{namespaceId}/export-metrics?documentFormat=ossie"
NATIVE = "/namespaces/{namespaceId}/export-metrics?documentFormat=coa-native"


def _stored(namespace: str) -> Catalog:
    return Catalog(store=governed_store.NeptuneEnvelopeStore([namespace]), require_segment_semantics=False)


def _world(namespace: str, objects: set[str]) -> None:
    """The SQL workspace with the given segments and metrics, every id fixed (so two worlds compare byte for byte)."""
    catalog = _stored(namespace)
    catalog.register_source(namespace, Source("S1", "sql", "POSTGRESQL"))
    catalog.register_source(namespace, Source("G1", "sparql", "1.1"))
    columns = {"fromColumns": ["customer_id"], "toColumns": ["customer_id"]}
    for name, key, fields in (
        ("customers", "customer_id", [("customer_id", "string"), ("is_test", "boolean"), ("tier", "string")]),
        (
            "orders",
            "order_id",
            [("order_id", "string"), ("customer_id", "string"), ("amount", "decimal"), ("cost", "decimal")],
        ),
    ):
        catalog.create_dataset(
            namespace,
            {
                "name": name,
                "source": {"dataSourceId": "S1", "table": name},
                "primaryKey": [key],
                "fields": [{"name": f, "datatype": t} for f, t in fields],
            },
        )
    relationship = {"name": "orders_to_customers", "from": "orders", "to": "customers", "cardinality": "MANY_TO_ONE"}
    catalog.create_relationship(namespace, {**relationship, **columns})
    catalog.create_entity(
        namespace,
        {"name": "customer", "identity": {"kind": "SQL_KEY", "dataset": "customers", "key": ["customer_id"]}},
        entity_id=ENTITY,
    )
    predicates = {"real": "is_test = FALSE", "vip": "tier = 'vip'"}
    for name in ("real", "vip"):
        if name in objects:
            document = {
                "name": name,
                "scope": {"dataset": "customers"},
                "body": {"sql": {"predicate": predicates[name]}},
                "absence": "no_row_or_edge",
            }
            catalog.create_segment(namespace, document, segment_id=SEG[name])
    member = "https://example.test/schema/Member"  # the graph half: what COA-native exports
    members = {"source": {"dataSourceId": "G1", "graphClass": member}, "primaryKey": ["member"]}
    catalog.create_dataset(namespace, {"name": "members", **members, "fields": [{"name": "member", "datatype": "iri"}]})
    catalog.create_entity(
        namespace,
        {"name": "member", "identity": {"kind": "RDF_IRI", "class": member, "memberVariable": "member"}},
        entity_id=MEMBER,
    )
    for name, predicate in (("fans", "fanOf"), ("lurkers", "lurks")):
        if name in objects:
            body = {"sparql": f"?member <https://example.test/{predicate}> ?o"}
            document = {"name": name, "scope": {"entityId": MEMBER}, "body": body, "absence": "no_row_or_edge"}
            catalog.create_segment(namespace, document, segment_id=SEG[name])
    measures = {
        "revenue": {"agg": "SUM", "field": "orders.amount"},
        "cost": {"agg": "SUM", "field": "orders.cost"},
        "real_revenue": {"agg": "SUM", "field": "orders.amount"},
    }
    for name in ("revenue", "cost", "real_revenue"):
        if name in objects:
            document: dict[str, Any] = {"name": name, "dataset": "orders", "measure": measures[name]}
            if name == "real_revenue":
                document["filters"] = [{"segment": SEG["real"]}]
            catalog.create_metric(namespace, document, "P", metric_id=MET[name])


ALL = {"real", "vip", "fans", "lurkers", "revenue", "cost", "real_revenue"}


class _Sources:
    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        item = {"S1": PG_ITEM, "G1": {"sourceId": "G1", "sourceSubType": "RDF_SPARQL"}}.get(data_source_id, {})
        return {**item, "status": item.get("status", "APPROVED")} if item else {}  # a verified source

    lookup_source = get_source

    async def namespace_exists(self, namespace: str) -> bool:
        return namespace in (NS, TWIN)


def _grant(*allowed: str | None) -> Any:
    """Grants on both worlds: allowedMetrics=list(allowed), or no declared list for _grant(None)."""
    rows = []
    for namespace in (NS, TWIN):
        row: dict[str, Any] = {"resourceId": namespace, "role": "data-analyst"}
        if allowed != (None,):
            row["allowedMetrics"] = list(allowed)
        rows.append(row)

    def query_all(self: Any, params: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in rows]

    return patch.object(DynamoDBDAO, "query_all", query_all)


def _send(
    method: str, resource: str, namespace: str, path: dict[str, str] | None = None, body: Any = None,
    query: dict[str, str] | None = None, identity: bool = True,
) -> tuple[int, Any, list[Any]]:  # fmt: skip
    """(status, body, the SQL executor's calls)."""
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": namespace, **(path or {})},
        "queryStringParameters": query,
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": dict(USER)} if identity else {},
    }
    executor = _Executor([CELLS])
    with (
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Sources()),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_firewall", return_value=SQLFirewall(cedar_authorizer=NullCedarAuthorizer())),
    ):
        response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"] or "null"), executor.calls


def _both(method: str, resource: str, **kw: Any) -> tuple[tuple[int, Any, list[Any]], tuple[int, Any, list[Any]]]:
    return _send(method, resource, NS, **kw), _send(method, resource, TWIN, **kw)


def _as_without(answer: Any) -> Any:
    """The twin's answer with its namespace named as NS's, to compare byte for byte."""
    return tuple(json.loads(json.dumps(answer).replace(TWIN, NS)))


@pytest.fixture
def worlds(neptune: Any) -> None:  # noqa: F811  (the local SPARQL engine first)
    """NS holds everything; TWIN only what the grant SHOWN permits (a metric, a SQL and a graph segment)."""
    _world(NS, ALL)
    _world(TWIN, set(SHOWN))


SHOWN = ("revenue", "vip", "fans")


@pytest.mark.usefixtures("worlds")
def test_the_evaluate_catalog_is_the_world_without() -> None:
    with _grant(*SHOWN):
        restricted, without = _both("GET", CATALOG)
    assert restricted == without and restricted[0] == 200
    assert [m["name"] for m in restricted[1]["metrics"]] == ["revenue"]
    assert sorted(s["name"] for s in restricted[1]["segments"]) == ["fans", "vip"]


@pytest.mark.usefixtures("worlds")
def test_list_and_get_segment_are_the_world_without() -> None:
    with _grant(*SHOWN):
        assert _send("GET", SEGMENTS, NS) == _send("GET", SEGMENTS, TWIN)
        for segment_id in (SEG["real"], SEG["vip"]):
            got = _send("GET", SEGMENT, NS, path={"segmentId": segment_id})
            assert got == _send("GET", SEGMENT, TWIN, path={"segmentId": segment_id})
        assert _send("GET", SEGMENT, NS, path={"segmentId": SEG["real"]})[0] == 404


@pytest.mark.usefixtures("worlds")
@pytest.mark.parametrize(
    "call",
    [
        {"entity": "customer", "metrics": ["cost"], "segments": [{"segment": "vip"}]},
        {"entity": "customer", "metrics": ["revenue"], "segments": [{"segment": "real"}]},
        {"entity": "customer", "metrics": ["revenue"], "segments": [{"segment": SEG["real"]}]},
        {"entity": "customer", "metrics": ["revenue", "cost"], "segments": [{"segment": "vip"}]},
    ],
)
def test_evaluate_sql_on_a_hidden_object_is_the_world_without(call: dict[str, Any]) -> None:
    """A hidden metric or segment, by name or id: the refusal a missing one gets, and nothing runs."""
    with _grant(*SHOWN):
        restricted, without = _both("POST", EVALUATE, body=call)
    assert restricted == without
    assert restricted[1]["status"] == "refused" and restricted[2] == []


@pytest.mark.usefixtures("worlds")
def test_evaluate_sql_on_permitted_objects_answers_as_unrestricted() -> None:
    call = {"entity": "customer", "metrics": ["revenue"], "segments": [{"segment": "vip"}]}
    with _grant(*SHOWN):
        restricted = _send("POST", EVALUATE, NS, body=call)
    with _grant(None):
        unrestricted = _send("POST", EVALUATE, NS, body=call)
    assert restricted == unrestricted and restricted[1]["status"] == "ok"


@pytest.mark.usefixtures("worlds")
def test_a_pin_on_a_hidden_metric_is_ignored_as_on_a_missing_one() -> None:
    call = {"entity": "customer", "metrics": ["revenue"], "segments": [{"segment": "vip"}]}
    with _grant(*SHOWN):
        denied = _send("POST", EVALUATE, NS, body={**call, "expectedMetricRevisions": {"cost": 999}})
        made_up = _send("POST", EVALUATE, NS, body={**call, "expectedMetricRevisions": {"cosx": 999}})
        permitted = _send("POST", EVALUATE, NS, body={**call, "expectedMetricRevisions": {"revenue": 999}})
    assert denied == made_up and denied[1]["status"] == "ok"
    assert permitted[1]["code"] == "revision_mismatch"  # a pin on a readable metric still pins


@pytest.mark.usefixtures("worlds")
@pytest.mark.parametrize("route", [OSSIE, NATIVE])
def test_the_exports_are_the_world_without(route: str) -> None:
    with _grant(*SHOWN):
        restricted, without = _both("GET", route)
    assert restricted[0] == without[0] == 200
    assert restricted[1]["content"] == without[1]["content"].replace(TWIN, NS)
    assert '"lurkers"' not in restricted[1]["content"]
    assert ('"fans"' in restricted[1]["content"]) if route == NATIVE else ('"revenue"' in restricted[1]["content"])


def test_a_segment_inside_a_permitted_metric_works_as_part_of_it_and_only_so() -> None:
    """real_revenue's filter is the segment real; a grant naming only real_revenue: the metric answers as for an
    unrestricted caller (the same statement runs), and real is not listed, got or evaluable on its own."""
    _world(NS, ALL)
    call = {"entity": "customer", "metrics": ["real_revenue"], "segments": [{"segment": "vip"}]}
    with _grant(None):
        unrestricted = _send("POST", EVALUATE, NS, body=call)
    with _grant("real_revenue", "vip"):
        restricted = _send("POST", EVALUATE, NS, body=call)
        alone = _send("POST", EVALUATE, NS, body={**call, "segments": [{"segment": "real"}]})
        made_up = _send("POST", EVALUATE, NS, body={**call, "segments": [{"segment": "reax"}]})
        listed = _send("GET", SEGMENTS, NS)[1]
        got = _send("GET", SEGMENT, NS, path={"segmentId": SEG["real"]})
        catalog = _send("GET", CATALOG, NS)[1]
    assert restricted == unrestricted and restricted[1]["status"] == "ok"
    assert alone[1]["status"] == made_up[1]["status"] == "refused" and alone[2] == made_up[2] == []
    assert alone[1]["code"] == made_up[1]["code"]
    assert [s["name"] for s in listed["segments"]] == ["vip"]
    assert got[0] == 404
    assert [s["name"] for s in catalog["segments"]] == ["vip"]  # the graph segments are not granted here
    assert [m["name"] for m in catalog["metrics"]] == ["real_revenue"]


def test_a_graph_segment_hidden_by_the_grant_is_the_world_without(tmp_path: Path) -> None:
    """Graph route (the affinity demo on the local seam): a call on a segment the grant hides answers as the same
    call in the workspace without that segment; a call on a granted one is answered."""
    load_demo_catalog("N1", AFFINITY / "demo_catalog.json", LocalSources())
    with _graph_grant(None):
        descriptions = {d["name"]: d for d in _discovered_with(tmp_path)}
    shown, hidden = descriptions["appAffinity"], descriptions["brandAffinity"]
    with _graph_grant([shown["name"]]):
        answered = _graph_evaluate(tmp_path, _calls(shown)[0])
        restricted = _graph_evaluate(tmp_path, _calls(hidden)[0])
        catalog = _stored("N1")
        catalog.register_source(
            "N1", source_from_record(json.loads((AFFINITY / "demo_catalog.json").read_text())["source"])
        )
        catalog.delete("N1", "segment", hidden["segmentId"])
        without = _graph_evaluate(tmp_path, _calls(hidden)[0])
    assert answered["status"] == "ok"
    assert restricted == without and restricted["status"] == "refused"


def _graph_grant(allowed: list[str] | None) -> Any:
    row: dict[str, Any] = {"resourceId": "N1", "role": "data-analyst"}
    if allowed is not None:
        row["allowedMetrics"] = allowed
    return patch.object(DynamoDBDAO, "query_all", lambda self, params: [dict(row)])


def _graph_event(resource: str, body: Any = None) -> dict[str, Any]:
    text = None if body is None else json.dumps(body, default=lambda d: float(d) if isinstance(d, Decimal) else d)
    return {
        "httpMethod": "POST" if body is not None else "GET",
        "resource": resource,
        "pathParameters": {"namespaceId": "N1"},
        "body": text,
        "requestContext": {"authorizer": dict(USER)},
    }


def _discovered_with(tmp_path: Path) -> list[dict[str, Any]]:
    env, registry = _patched(tmp_path, "affinity")
    with env, registry:
        response = dispatch(_graph_event(SEGMENTS), None)
    segments: list[dict[str, Any]] = json.loads(response["body"])["segments"]
    return segments


def _graph_evaluate(tmp_path: Path, call: dict[str, Any]) -> dict[str, Any]:
    env, registry = _patched(tmp_path, "affinity")
    with env, registry:
        answer: dict[str, Any] = json.loads(evaluate_metrics.handler(_graph_event(EVALUATE, call), None)["body"])
    return answer


@pytest.mark.usefixtures("worlds")
@pytest.mark.parametrize("route", [CATALOG, SEGMENTS, OSSIE, NATIVE])
def test_an_unrestricted_caller_sees_no_change(route: str) -> None:
    """No grant declares allowedMetrics: every object, the same answer as before the grant existed."""
    with _grant(None):
        unrestricted = _send("GET", route, NS)
    with patch("coa_metrics.metric_grant.for_caller", _no_grant_read):
        before = _send("GET", route, NS)
    assert unrestricted == before and unrestricted[0] == 200


def _no_grant_read(event: dict[str, Any], namespace: str, surface: str) -> MetricGrant:
    return MetricGrant(surface=surface, namespace=namespace, allowed=None, strict=True)


IMPORT_OSSIE = "/namespaces/{namespaceId}/import-metrics?documentFormat=ossie"
PART_OF_GRANT = ("real_revenue", "vip")


def test_a_metric_using_a_segment_outside_the_grant_is_left_out_of_the_export_with_a_named_loss() -> None:
    """Real_revenue's filter is the segment real, which the grant does not name. The export leaves the metric
    out and says so (a named loss), so the file holds no dangling reference and imports into an empty namespace."""
    _world(NS, ALL)
    with _grant(*PART_OF_GRANT):
        status, body, _ = _send("GET", OSSIE, NS)
    assert status == 200
    content, losses = body["content"], body["losses"]
    assert "real_revenue" not in content and SEG["real"] not in content
    assert {
        "object": "metric:real_revenue",
        "path": "record",
        "reason": "outside_grant",
        "message": "not exported: it uses a segment outside your grant",
    } in losses
    with _grant(None):
        imported = _send("POST", IMPORT_OSSIE, TWIN, body={"content": content, "dataSourceId": "S1"})
    assert imported[0] == 200, imported[1]


def test_a_granted_segment_is_named_even_when_a_part_of_segment_shares_its_name() -> None:
    """A second segment named real, granted by id, beside the real that is only part of real_revenue: the
    caller sees one real, and naming it answers on it, exactly as if the part-of one did not exist."""
    _world(NS, ALL)
    catalog = _stored(NS)
    catalog.register_source(NS, Source("S1", "sql", "POSTGRESQL"))
    twin_id = "01J00000000000000000000S05"
    document = {"name": "real", "scope": {"entityId": ENTITY}, "body": {"sql": {"predicate": "tier = 'gold'"}}}
    catalog.create_segment(NS, document, segment_id=twin_id)
    call = {"entity": "customer", "metrics": ["real_revenue"], "segments": [{"segment": "real"}]}
    with _grant("real_revenue", twin_id):
        by_name = _send("POST", EVALUATE, NS, body=call)
        by_id = _send("POST", EVALUATE, NS, body={**call, "segments": [{"segment": twin_id}]})
    assert by_name[1]["status"] == "ok" and by_name == by_id


def test_two_requests_draw_different_private_keys_and_none_is_echoed() -> None:
    """The key a part-of segment gets in the compiler is drawn per request and never echoed;
    a call naming such a key (it starts with NUL) is refused before validation."""
    _world(NS, ALL)
    drawn: list[str] = []
    real = readable_catalog.secrets.token_hex

    def spy(n: int) -> str:
        drawn.append(real(n))
        return drawn[-1]

    call = {"entity": "customer", "metrics": ["real_revenue"], "segments": [{"segment": "vip"}]}
    with _grant(*PART_OF_GRANT), patch.object(readable_catalog.secrets, "token_hex", spy):
        answers = [_send("POST", EVALUATE, NS, body=call) for _ in range(2)]
        forged = _send("POST", EVALUATE, NS, body={**call, "segments": [{"segment": f"\x00{drawn[-1]}:{SEG['real']}"}]})
    assert len(drawn) >= 2 and drawn[0] != drawn[1]
    assert all("\x00" not in json.dumps(a[1]) and drawn[0] not in json.dumps(a[1]) for a in answers)
    assert forged[0] == 400 and forged[2] == []


def test_a_grant_by_id_reads_as_the_grant_by_name() -> None:
    """A grant names an object by name or by id; granting revenue, vip and fans by their ids answers
    every route exactly as granting them by name."""
    _world(NS, ALL)
    routes = [ROUTES[r] for r in ("catalog", "segments", "ossie-export", "native-export", "evaluate")]
    with _grant(*SHOWN):
        by_name = [_send(m, r, NS, **kw) for m, r, kw in routes]
    with _grant(MET["revenue"], SEG["vip"], SEG["fans"]):
        by_id = [_send(m, r, NS, **kw) for m, r, kw in routes]
    assert by_id == by_name and by_name[0][0] == 200


def test_a_hidden_legacy_only_metric_is_not_in_the_export_s_losses() -> None:
    """A metric only the legacy store holds is reported as a loss for an unrestricted caller, and
    not at all for a caller whose grant hides it, as in a workspace without it."""
    _world(NS, ALL)
    _world(TWIN, ALL)
    MetricNeptuneClient().create_metric(NS, _main_metric("legacy_kpi"))
    with _grant(None):
        assert "metric:legacy_kpi" in json.dumps(_send("GET", OSSIE, NS)[1]["losses"])
    with _grant(*SHOWN):
        restricted, without = _send("GET", OSSIE, NS)[1], _send("GET", OSSIE, TWIN)[1]
    assert "legacy_kpi" not in json.dumps(restricted)
    assert restricted["losses"] == without["losses"]


IMPORT_NATIVE = "/namespaces/{namespaceId}/import-metrics?documentFormat=coa-native"
NEW_METRIC = "01J00000000000000000000M09"


def _native_import(segment: str) -> dict[str, Any]:
    """A COA-native file with one new graph metric filtered by ``segment`` (an existing graph segment's id)."""
    metric = {
        "name": "segment_revenue",
        "dataset": "members",
        "measure": {"agg": "COUNT_DISTINCT", "field": "members.member"},
        "filters": [{"segment": segment, "values": {}}],
    }
    content = {
        "format": "coa-native-governed-model",
        "schema": "urn:coa:schema:governed-model:1",
        "formatVersion": 1,
        "name": NS,
        "documents": [{"kind": "metric", "key": NEW_METRIC, "document": metric}],
        "loss": [],
        "sources": [
            {"dataSourceId": "S1", "name": "S1", "sourceSubType": "JDBC_DATABASE"},
            {"dataSourceId": "G1", "name": "G1", "sourceSubType": "RDF_SPARQL"},
        ],
    }
    return {"content": json.dumps(content)}


_COLUMNS = {"from_columns": ["customer_id"], "to_columns": ["customer_id"]}


def _ossie_import(segment: str) -> dict[str, Any]:
    """An Ossie file with a new dataset joined to customers and a metric on it filtered by ``segment`` (an id)."""
    fields = [
        {"name": n, "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": n}]}, "datatype": t}
        for n, t in (("order_id", "String"), ("customer_id", "String"), ("amount", "Decimal"))
    ]
    dataset = {
        "name": "orders_b",
        "source": "orders",
        "primary_key": ["order_id"],
        "fields": fields,
        "custom_extensions": [
            {"vendor_name": "COA", "data": json.dumps({"dataSourceId": "S1", "sourceKind": "table"})}
        ],
    }
    payload = {"metric": {"dataset": "orders_b", "filters": [{"segment": segment, "values": {}}]}}
    metric = {
        "name": "segment_revenue",
        "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "SUM(orders_b.amount)"}]},
        "custom_extensions": [{"vendor_name": "COA", "data": json.dumps(payload)}],
    }
    sources = {"formatVersion": 1, "sources": [{"dataSourceId": "S1", "name": "S1", "sourceSubType": "JDBC_DATABASE"}]}
    content = {
        "version": "0.2.0.dev0",
        "name": NS,
        "datasets": [dataset],
        "relationships": [
            {"name": "orders_b_to_customers", "from": "orders_b", "to": "customers", **_COLUMNS},
        ],
        "metrics": [metric],
        "custom_extensions": [{"vendor_name": "COA", "data": json.dumps(sources)}],
    }
    return {"content": json.dumps(content), "dataSourceId": "S1"}


_EVALUATE_CALL = {"entity": "customer", "metrics": ["revenue"], "segments": [{"segment": "vip"}]}
ROUTES = {
    "catalog": ("GET", CATALOG, {}),
    "segments": ("GET", SEGMENTS, {}),
    "segment": ("GET", SEGMENT, {"path": {"segmentId": SEG["vip"]}}),
    "evaluate": ("POST", EVALUATE, {"body": _EVALUATE_CALL}),
    "ossie-export": ("GET", OSSIE, {}),
    "native-export": ("GET", NATIVE, {}),
    "coa-native-import": ("POST", IMPORT_NATIVE, {"body": _native_import(SEG["fans"])}),
    "ossie-import": ("POST", IMPORT_OSSIE, {"body": _ossie_import(SEG["vip"])}),
}


def _unavailable(self: Any, params: Any) -> list[dict[str, Any]]:
    raise RuntimeError("DynamoDB unavailable")


@pytest.mark.usefixtures("worlds")
@pytest.mark.parametrize(("method", "resource", "kw"), list(ROUTES.values()), ids=list(ROUTES))
def test_the_grant_read_fails_closed(method: str, resource: str, kw: dict[str, Any]) -> None:
    with _grant(*SHOWN):
        assert _send(method, resource, NS, identity=False, **kw)[:2] == (403, {"message": "Access denied"})
    with patch.object(DynamoDBDAO, "query_all", _unavailable):
        status, body, calls = _send(method, resource, NS, **kw)
    assert (status, body, calls) == (503, {"message": "the metric catalog is unavailable; retry later"}, [])


IMPORTS = {
    "coa-native": (IMPORT_NATIVE, _native_import, ("lurkers", "fans")),
    "ossie": (IMPORT_OSSIE, _ossie_import, ("real", "vip")),
}


def _stored_metric_names(namespace: str) -> set[str]:
    catalog = _stored(namespace)
    return {str(row.key) for row in catalog.listing(namespace) if row.kind == "metric"}


@pytest.mark.usefixtures("worlds")
@pytest.mark.parametrize("name", sorted(IMPORTS))
def test_an_import_referencing_a_hidden_segment_is_the_world_without(name: str) -> None:
    """The file names a segment the grant hides by its id: refused exactly as a made-up id is, and nothing written."""
    route, body, (hidden, _) = IMPORTS[name]
    before = _stored_metric_names(NS)
    with _grant(*SHOWN, "segment_revenue", NEW_METRIC):
        restricted, without = _both("POST", route, body=body(SEG[hidden]))
        made_up = _send("POST", route, NS, body=body("01J00000000000000000000S99"))
    assert restricted == _as_without(without), (restricted, without)  # its namespace named
    assert restricted[0] == made_up[0] == 400 and restricted[1]["code"] == made_up[1]["code"]
    assert _stored_metric_names(NS) == before


@pytest.mark.usefixtures("worlds")
@pytest.mark.parametrize("dry_run", [True, False])
def test_a_segment_used_by_a_granted_metric_is_not_a_write_reference(dry_run: bool) -> None:
    before = _stored_metric_names(NS)
    with _grant("real_revenue", "segment_revenue", NEW_METRIC):
        status, answer, _ = _send("POST", IMPORT_OSSIE, NS, body={**_ossie_import(SEG["real"]), "dryRun": dry_run})
    assert status == (200 if dry_run else 400) and answer.get("valid") is not True
    assert answer["code"] == "unknown_reference"
    assert _stored_metric_names(NS) == before


@pytest.mark.usefixtures("worlds")
@pytest.mark.parametrize("name", sorted(IMPORTS))
def test_an_import_referencing_a_permitted_segment_is_written(name: str) -> None:
    route, body, (_, shown) = IMPORTS[name]
    with _grant(*SHOWN, "segment_revenue", NEW_METRIC):
        status, answer, _ = _send("POST", route, NS, body=body(SEG[shown]))
    assert status == 200, answer


GOVERNED_IMPORT = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents"


def _native_file(documents: list[dict[str, Any]], carried: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    content = json.loads(_native_import(SEG["fans"])["content"])
    content["documents"] = documents
    if carried is not None:
        content["carried"] = carried
    return {"content": json.dumps(content)}


def _carried(namespace: str, path: str) -> list[dict[str, Any]]:
    catalog = _stored(namespace)
    return catalog.carried(namespace, path)


@pytest.mark.usefixtures("worlds")
@pytest.mark.parametrize("items", [[{"vendor_name": "OTHER", "data": "x"}], []], ids=["overwrite", "wipe"])
def test_an_import_never_writes_a_hidden_object_s_carried_items(items: list[dict[str, Any]]) -> None:
    """A carried path naming a hidden metric answers as for a missing one, and leaves the hidden metric unchanged."""
    catalog = _stored(NS)
    catalog.carry(NS, "metric:cost", [{"vendor_name": "ORIGINAL", "data": "kept"}])
    before = _carried(NS, "metric:cost")
    body = _native_file([], carried=[{"path": "metric:cost", "items": items}])
    with _grant(*SHOWN):
        restricted, without = _both("POST", IMPORT_NATIVE, body=body)
    assert restricted == _as_without(without)
    assert _carried(NS, "metric:cost") == before


@pytest.mark.usefixtures("worlds")
def test_a_document_keyed_as_a_hidden_object_is_refused_as_the_governed_import_refuses_it() -> None:
    """Every import refuses an ungranted key before checking whether an object holds it."""
    document = {
        "kind": "metric",
        "key": MET["cost"],
        "document": {"name": "cost_two", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.cost"}},
    }
    with _grant(*SHOWN):
        native = _send("POST", IMPORT_NATIVE, NS, body=_native_file([document]))
        governed = _send("POST", GOVERNED_IMPORT, NS, body={"dataSourceId": "S1", "documents": [document]})
    assert native[:2] == governed[:2] == (403, {"message": "Access denied"})


def _with_extras(namespace: str) -> None:
    """A visible SQL dataset with a field named as the hidden segment on customers (``real``), and one that is not."""
    catalog = _stored(namespace)
    fields = [{"name": n, "datatype": "string"} for n in ("id", "real", "plain")]
    catalog.register_source(namespace, Source("S1", "sql", "POSTGRESQL"))
    source = {"dataSourceId": "S1", "table": "extras"}
    catalog.create_dataset(namespace, {"name": "extras", "source": source, "primaryKey": ["id"], "fields": fields})


@pytest.mark.usefixtures("worlds")
def test_a_visible_field_keeps_its_carried_items_whatever_hidden_segment_shares_its_name() -> None:
    """A carried path is hidden only when it is a hidden object's own path: ``field:customers.real`` is the hidden
    segment's, ``field:extras.real`` is a visible field's, so the import writes it and the export shows it."""
    for namespace in (NS, TWIN):
        _with_extras(namespace)
    catalog = _stored(NS)
    catalog.carry(NS, "field:customers.real", [{"vendor_name": "ORIGINAL", "data": "kept"}])
    items = [{"vendor_name": "MARK", "data": "m"}]
    paths = ("field:extras.real", "field:extras.plain", "field:customers.real")
    body = _native_file([], carried=[{"path": path, "items": items} for path in paths])
    with _grant(*SHOWN):
        restricted, without = _both("POST", IMPORT_NATIVE, body=body)
        exported, exported_without = _both("GET", OSSIE)
    assert restricted[0] == 200 and restricted == _as_without(without)
    assert _carried(NS, "field:extras.real") == _carried(TWIN, "field:extras.real") == items
    assert _carried(NS, "field:customers.real") == [{"vendor_name": "ORIGINAL", "data": "kept"}]
    assert exported[1]["content"] == exported_without[1]["content"].replace(TWIN, NS)
    assert exported[1]["content"].count("MARK") == 2


def _ossie_keyed(kind: str, key: str) -> dict[str, Any]:
    """The Ossie import file with one more object, new by name, keyed ``key``: a metric (its COA ``metricId``), a
    model segment, or a field segment on the file's dataset."""
    body = _ossie_import(SEG["vip"])
    content = json.loads(body["content"])
    if kind == "metric":
        payload = {"metric": {"dataset": "orders_b", "metricId": key}}
        content["metrics"][0]["custom_extensions"] = [{"vendor_name": "COA", "data": json.dumps(payload)}]
        content["metrics"][0]["name"] = "cost_two"
    elif kind == "segment":
        segment = {"segmentId": key, "name": "real_two", "scope": {"dataset": "customers"},
                   "body": {"sql": {"predicate": "tier = 'x'"}}, "absence": "no_row_or_edge"}  # fmt: skip
        model = {**json.loads(content["custom_extensions"][0]["data"]), "segments": [segment]}
        content["custom_extensions"] = [{"vendor_name": "COA", "data": json.dumps(model)}]
    else:
        payload = {"segment": {"segmentId": key, "absence": "no_row_or_edge"}}
        content["datasets"][0]["fields"].append({
            "name": "large", "datatype": "Boolean",
            "expression": {"dialects": [{"dialect": "ANSI_SQL", "expression": "amount > 100"}]},
            "custom_extensions": [{"vendor_name": "COA", "data": json.dumps(payload)}],
        })  # fmt: skip
    return {**body, "content": json.dumps(content)}


def _governed_keyed(kind: str, key: str) -> dict[str, Any]:
    if kind == "metric":
        metric = {"name": "cost_two", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.cost"}}
        return {"kind": "metric", "key": key, "document": metric}
    segment = {"name": "real_two", "scope": {"dataset": "customers"}, "body": {"sql": {"predicate": "tier = 'x'"}},
               "absence": "no_row_or_edge"}  # fmt: skip
    return {"kind": "segment", "key": key, "document": segment}


@pytest.mark.usefixtures("worlds")
@pytest.mark.parametrize(
    ("kind", "key"),
    [("metric", MET["cost"]), ("segment", SEG["real"]), ("field segment", SEG["lurkers"])],
    ids=["metric-id", "segment-id", "field-segment-id"],
)
def test_an_ossie_object_keyed_as_a_hidden_one_is_refused_as_the_other_imports_refuse_it(kind: str, key: str) -> None:
    """Every codec refuses ungranted keys uniformly in the hidden and absent worlds."""
    governed = _governed_keyed("metric" if kind == "metric" else "segment", key)
    refused = (403, {"message": "Access denied"})
    with _grant(*SHOWN):
        ossie = _send("POST", IMPORT_OSSIE, NS, body=_ossie_keyed(kind, key))
        imported_without = _send("POST", IMPORT_OSSIE, TWIN, body=_ossie_keyed(kind, key))
        native = _send("POST", IMPORT_NATIVE, NS, body=_native_file([governed]))
        governed_answer = _send("POST", GOVERNED_IMPORT, NS, body={"dataSourceId": "S1", "documents": [governed]})
    assert ossie[:2] == imported_without[:2] == native[:2] == governed_answer[:2] == refused
    with _grant(None):
        permitted_without = _send("POST", IMPORT_OSSIE, TWIN, body=_ossie_keyed(kind, key))
    assert permitted_without[0] == 200, permitted_without  # the input is valid under unrestricted authority


def _with_unreadable_metric_after(body: dict[str, Any]) -> dict[str, Any]:
    """The file with one more metric after the keyed object, whose COA entry repeats a key (which no import reads)."""
    content = json.loads(body["content"])
    unreadable = {**content["metrics"][0], "name": "unreadable"}
    unreadable["custom_extensions"] = [
        {"vendor_name": "COA", "data": '{"metric": {"dataset": "orders_b"}, "metric": {}}'}
    ]
    content["metrics"].append(unreadable)
    return {**body, "content": json.dumps(content)}


@pytest.mark.usefixtures("worlds")
@pytest.mark.parametrize(
    ("kind", "key", "visible"),
    [
        ("metric", MET["cost"], MET["revenue"]),
        ("segment", SEG["real"], SEG["vip"]),
        ("field segment", SEG["lurkers"], SEG["fans"]),
    ],
    ids=["metric-id", "segment-id", "field-segment-id"],
)
def test_an_unreadable_ossie_entry_after_an_ungranted_key_still_gets_uniform_refusal(
    kind: str, key: str, visible: str
) -> None:
    """A later unreadable entry does not make ungranted key or rename conflicts observable."""
    with _grant(*SHOWN):
        hidden = _send("POST", IMPORT_OSSIE, NS, body=_with_unreadable_metric_after(_ossie_keyed(kind, key)))
        shown = _send("POST", IMPORT_OSSIE, NS, body=_with_unreadable_metric_after(_ossie_keyed(kind, visible)))
    assert hidden[:2] == shown[:2] == (403, {"message": "Access denied"})
    assert key not in json.dumps(hidden) and visible not in json.dumps(shown)


def _keyed(key: Any, kind: Any = "metric", document: Any = None) -> dict[str, Any]:
    metric = {"name": "keyed", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.amount"}}
    return _native_file([{"kind": kind, "key": key, "document": metric if document is None else document}])


_M77 = "01J00000000000000000000M77"
MALFORMED_NATIVE = {
    "carried-text": (_native_file([], carried=[{"path": "metric:cost", "items": "x"}]), 400, None),
    "carried-not-objects": (_native_file([], carried=[{"path": "metric:cost", "items": [1]}]), 400, None),
    "document-text": (_keyed(_M77, document="not-an-object"), 400, None),
    "kind-list": (_keyed(_M77, ["metric"], {"name": "x"}), 400, None),
    "key-list": (_keyed(["k"], document={"name": "x"}), 400, None),
    "key-integer": (_keyed(7), 400, "invalid_shape"),
    "key-boolean": (_keyed(True), 400, "invalid_shape"),
    "key-object": (_keyed({"k": 1}), 400, "invalid_shape"),
    "key-null": (
        _keyed(
            None,
            document={
                "name": "keyed",
                "dataset": "members",
                "measure": {"agg": "COUNT_DISTINCT", "field": "members.member"},
            },
        ),
        200,
        None,
    ),
}


@pytest.mark.usefixtures("worlds")
@pytest.mark.parametrize(("body", "status", "code"), list(MALFORMED_NATIVE.values()), ids=list(MALFORMED_NATIVE))
def test_a_malformed_native_import_is_answered_alike_whether_or_not_the_grant_hides_anything(
    body: dict[str, Any], status: int, code: str | None
) -> None:
    """A malformed carried entry, document or key: refused (a null key imports) exactly as in the world without."""
    with _grant(*SHOWN, "keyed", "x", _M77):
        restricted, without = _both("POST", IMPORT_NATIVE, body=body)
    assert restricted[0] == status, restricted
    assert code is None or restricted[1]["code"] == code, restricted
    assert restricted == _as_without(without)


GOVERNED_VALIDATE = "/namespaces/{namespaceId}/import-metrics?documentFormat=governed-documents&dryRun=true"


@pytest.mark.usefixtures("worlds")
@pytest.mark.parametrize(
    "document",
    [
        {"kind": "metric", "key": "01J00000000000000000000M88",
         "document": {"name": "cost", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.cost"}}},
        {"kind": "metric", "key": MET["cost"],
         "document": {"name": "cost_two", "dataset": "orders", "measure": {"agg": "SUM", "field": "orders.cost"}}},
    ],
    ids=["hidden-name", "hidden-key"],
)  # fmt: skip
def test_validation_answers_for_a_hidden_object_as_for_a_missing_one(document: dict[str, Any]) -> None:
    """Validation and import refuse ungranted names and keys alike before testing their existence."""
    body = {"dataSourceId": "S1", "documents": [document]}
    with _grant(*SHOWN):
        hidden, missing = _both("POST", GOVERNED_VALIDATE, body=body)
        imported = _send("POST", GOVERNED_IMPORT, NS, body=body)
    assert hidden[:2] == missing[:2] == imported[:2] == (403, {"message": "Access denied"})


@pytest.mark.usefixtures("worlds")
def test_validation_answers_for_a_segment_only_inside_a_permitted_metric_as_for_a_missing_one() -> None:
    """Permission for a metric alone never authorizes a new segment with its private segment's name."""
    segment = {"kind": "segment", "key": "01J00000000000000000000S88", "document": {
        "name": "real", "scope": {"dataset": "customers"}, "body": {"sql": {"predicate": "tier = 'x'"}},
        "absence": "no_row_or_edge"}}  # fmt: skip
    body = {"dataSourceId": "S1", "documents": [segment]}
    with _grant("real_revenue"):
        part_of, missing = _both("POST", GOVERNED_VALIDATE, body=body)
    assert part_of[:2] == missing[:2] == (403, {"message": "Access denied"}), (part_of, missing)
