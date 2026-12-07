# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""metric-service applies the caller's allowedMetrics grant on GetMetric, ListMetrics and ExportOsi.

The grant is read as serve reads it (coa_common.data_restrictions over ResourceRoleMappings): unrestricted when no
grant on the namespace declares allowedMetrics, else the union of the declared lists. A denied metric answers exactly
like a missing one, and a list or export is the one a namespace without the denied metrics would give. The lookup
fails closed: no caller identity is 403, a failed grant read is 503. Only DynamoDB is stubbed here (query_all), so the
real identity, read and merge run. Get and list read main's store through ``view=metrics`` (v0.3.11); every kind under
a grant is covered on the local engine in ``test_metric_authorization_matrix``.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.dao.dynamodb import DynamoDBDAO
from coa_metrics.api.export_osi import handler as export_handler
from coa_metrics.api.get_metric import handler as get_handler
from coa_metrics.api.list_metrics import handler as list_handler
from coa_metrics.neptune_client import MetricDefinition, MetricDialect
from structlog.testing import capture_logs

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

NS = "11111111-1111-4111-8111-111111111111"
# The context the API Gateway token authorizer passes (control-plane authorization/handler.py auth_context):
# userId is the token's principal (its email), sub the token's sub, groups comma-joined.
USER = {
    "userId": "analyst@example.com",
    "sub": "analyst-sub",
    "email": "analyst@example.com",
    "groups": "analysts",
    "globalRoles": "",
    "tokenType": "id",
}
# The context the MCP server builds by hand for its direct invokes (mcp-server server.py _build_authorizer_context).
MCP_USER = {
    "principalId": "analyst-sub",
    "userId": "analyst-sub",
    "sub": "analyst-sub",
    "email": "analyst@example.com",
    "groups": "",
    "globalRoles": "",
}


def _digests(namespace: str, names: list[str]) -> list[str]:
    """What report mode logs for hidden names: a digest of each, never the name."""
    return sorted(hashlib.sha256(f"{namespace}/{n}".encode()).hexdigest()[:12] for n in names)


def _metric(name: str) -> MetricDefinition:
    return MetricDefinition(
        name=name,
        description=f"{name} metric",
        expression_dialects=[MetricDialect(dialect="trino", expression=f"SUM({name})")],
        data_source_id="ds-2" if name.startswith("x") else "ds-1",
        source_table="returns" if name.endswith("2") else "orders",
        defined_by="steward@example.com",
        effective_from="2026-05-01",
    )


class _Neptune:
    """The namespace's legacy metric store, sorted by name as Neptune's ORDER BY ?s sorts it."""

    def __init__(self, names: list[str]) -> None:
        self.metrics = {n: _metric(n) for n in sorted(names)}
        self.calls: list[tuple[str, Any]] = []

    def get_metric(self, namespace: str, name: str) -> MetricDefinition | None:
        self.calls.append(("get_metric", name))
        return self.metrics.get(name)

    def list_metrics(
        self, namespace: str, data_source_id: Any = None, source_table: Any = None, limit: int = 100, offset: int = 0
    ) -> list[MetricDefinition]:
        self.calls.append(("list_metrics", (limit, offset)))
        rows = [
            m
            for m in self.metrics.values()
            if data_source_id in (None, m.data_source_id) and source_table in (None, m.source_table)
        ]
        return rows[offset : offset + limit]

    def get_metrics_bulk(self, namespace: str, names: list[str] | None = None) -> list[MetricDefinition]:
        """As Neptune's: no names (None or empty) omits the VALUES clause and reads every metric."""
        self.calls.append(("get_metrics_bulk", tuple(names) if names else None))
        return [m for n, m in self.metrics.items() if not names or n in names]


WITH_DENIED = ["revenue", "cost"]  # the namespace; the grant allows revenue only
WORLD_WITHOUT = ["revenue"]  # the same namespace had cost never been created


def _grants(*items: dict[str, Any]):
    """ResourceRoleMappings answers: these items for every principal key queried."""

    def query_all(self: Any, params: Any) -> list[dict[str, Any]]:
        return [dict(item) for item in items]

    return patch.object(DynamoDBDAO, "query_all", query_all)


ONLY_REVENUE = {"resourceId": NS, "role": "data-analyst", "allowedMetrics": ["revenue"]}


@pytest.fixture(autouse=True)
def _rrm(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("RRM_TABLE_NAME", "rrm-test")
    with patch.object(DynamoDBDAO, "__init__", lambda self, *a, **k: None):
        yield


def _event(
    method: str,
    path: dict[str, str],
    query: dict[str, Any] | None = None,
    *,
    identity: bool = True,
    authorizer: dict[str, Any] | None = None,
    multi: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "httpMethod": method,
        "pathParameters": {"namespaceId": NS, **path},
        "queryStringParameters": query,
        "multiValueQueryStringParameters": multi,
    }
    event["requestContext"] = {"authorizer": dict(authorizer or USER)} if identity else {}
    return event


STORE_CALLS: list[list[tuple[str, Any]]] = []  # the store reads of each call, latest last


def _call(handler: Any, module: str, names: list[str], event: dict[str, Any]) -> tuple[int, Any, Any]:
    neptune = _Neptune(names)
    with patch(f"coa_metrics.api.{module}._get_neptune", return_value=neptune):
        response = handler(event, None)
    STORE_CALLS.append(neptune.calls)
    return response["statusCode"], json.loads(response["body"]), response.get("headers")


LEGACY = {"view": "metrics"}


def _get(name: str, names: list[str] = WITH_DENIED, **kw: Any) -> tuple[int, Any, Any]:
    return _call(get_handler, "get_metric", names, _event("GET", {"name": name}, LEGACY, **kw))


def _list(names: list[str] = WITH_DENIED, query: dict[str, Any] | None = None, **kw: Any) -> tuple[int, Any, Any]:
    return _call(list_handler, "list_metrics", names, _event("GET", {}, {**LEGACY, **(query or {})}, **kw))


def _export(wanted: list[str] | None, names: list[str] = WITH_DENIED, **kw: Any) -> tuple[int, Any, Any]:
    multi = {"names": wanted} if wanted else None
    query = {"names": wanted[-1]} if wanted else None
    return _call(export_handler, "export_osi", names, _event("GET", {}, query, multi=multi, **kw))


def test_get_metric_denied_is_missing() -> None:
    with _grants(ONLY_REVENUE):
        denied, made_up = _get("cost"), _get("cosx")
    assert denied == made_up and denied[0] == 404 and denied[1] == {"message": "Metric not found in namespace"}


def test_get_metric_granted_is_served() -> None:
    with _grants(ONLY_REVENUE):
        status, body, _ = _get("revenue")
    assert status == 200 and body["metric"]["name"] == "revenue"


def test_list_metrics_shows_only_the_grant() -> None:
    with _grants(ONLY_REVENUE):
        assert _list() == _list(WORLD_WITHOUT)
        status, body, _ = _list(query={"maxResults": "1"})
    assert status == 200 and [m["name"] for m in body["metrics"]] == ["revenue"] and "nextToken" not in body


def test_export_osi_denied_names_are_missing() -> None:
    with _grants(ONLY_REVENUE):
        assert _export(["cost"]) == _export(["cosx"])
        assert _export(["cost"])[0] == 404
        assert _export(["revenue", "cost"]) == _export(["revenue"], WORLD_WITHOUT)
        assert _export(None) == _export(None, WORLD_WITHOUT)


def test_an_empty_declared_grant_hides_every_metric() -> None:
    with _grants({**ONLY_REVENUE, "allowedMetrics": []}):
        assert _get("revenue") == _get("cosx")
        status, body, _ = _list()
    assert status == 200 and body["metrics"] == []


def test_an_unrestricted_caller_sees_no_change() -> None:
    """No grant on the namespace declares allowedMetrics (and a GLOBAL grant never restricts): every metric, the
    same answers, and the store is read exactly as before."""
    for items in ({"resourceId": NS, "role": "data-analyst"}, {"resourceId": "GLOBAL", "role": "platform-admin"}):
        with _grants(items):
            assert _get("cost")[0] == 200
            status, body, _ = _list()
            assert [m["name"] for m in body["metrics"]] == ["cost", "revenue"]
            assert _export(None)[0] == 200
    neptune = _Neptune(WITH_DENIED)
    with (
        _grants({"resourceId": NS, "role": "data-analyst"}),
        patch("coa_metrics.api.list_metrics._get_neptune", return_value=neptune),
    ):
        list_handler(_event("GET", {}, {**LEGACY, "maxResults": "1"}), None)
    assert neptune.calls == [("list_metrics", (2, 0))]  # the same single paged read as before


@pytest.mark.parametrize("op", ["get", "list", "export"])
def test_no_caller_identity_fails_closed(op: str) -> None:
    with _grants(ONLY_REVENUE):
        status, body, _ = {
            "get": lambda: _get("revenue", identity=False),
            "list": lambda: _list(identity=False),
            "export": lambda: _export(None, identity=False),
        }[op]()
    assert status == 403 and "metric" not in body and "metrics" not in body


@pytest.mark.parametrize("op", ["get", "list", "export"])
def test_a_failed_grant_read_fails_closed(op: str) -> None:
    def broken(self: Any, params: Any) -> list[dict[str, Any]]:
        raise RuntimeError("DynamoDB unavailable")

    with patch.object(DynamoDBDAO, "query_all", broken):
        status, body, _ = {"get": lambda: _get("revenue"), "list": _list, "export": lambda: _export(None)}[op]()
    assert status == 503 and "metric" not in body and "metrics" not in body


def test_report_mode_serves_and_logs_what_strict_mode_would_hide(monkeypatch: pytest.MonkeyPatch) -> None:
    """The per-deployment switch METRIC_GRANT_MODE=report: answers as for an unrestricted caller, and logs each
    metric strict mode would have hidden, so an operator can review a short window before strict."""
    monkeypatch.setenv("METRIC_GRANT_MODE", "report")
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", "2999-01-01T00:00:00Z")  # report mode is a window with an end
    with _grants(ONLY_REVENUE), capture_logs() as logs:
        assert _get("cost")[0] == 200
        assert [m["name"] for m in _list()[1]["metrics"]] == ["cost", "revenue"]
        assert _export(["cost"])[0] == 200
    hidden = [e for e in logs if e.get("event") == "metric_grant_would_hide"]
    assert [(e["surface"], e["hidden_count"], e["hidden_digests"]) for e in hidden] == [
        (surface, 1, _digests(NS, ["cost"])) for surface in ("GetMetric", "ListMetrics", "ExportOsi")
    ]
    assert "cost" not in repr(hidden)


def test_report_mode_still_answers_503_when_the_grant_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report mode relaxes only the enforcement of a grant that was read; an unread one is 503 in every mode."""
    monkeypatch.setenv("METRIC_GRANT_MODE", "report")
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", "2999-01-01T00:00:00Z")  # report mode is a window with an end

    def broken(self: Any, params: Any) -> list[dict[str, Any]]:
        raise RuntimeError("DynamoDB unavailable")

    with patch.object(DynamoDBDAO, "query_all", broken):
        status, body, _ = _get("cost")
    assert (status, body) == (503, {"message": "the metric catalog is unavailable; retry later"})


def test_report_mode_still_refuses_a_request_without_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report mode previews what a grant hides; it never turns an anonymous request into an unrestricted one."""
    monkeypatch.setenv("METRIC_GRANT_MODE", "report")
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", "2999-01-01T00:00:00Z")  # report mode is a window with an end
    with _grants(ONLY_REVENUE):
        status, body, _ = _get("cost", identity=False)
    assert (status, body) == (403, {"message": "Access denied"})


def test_an_unknown_mode_is_strict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("METRIC_GRANT_MODE", "Report ")
    with _grants(ONLY_REVENUE):
        assert _get("cost")[0] == 404


def _keyed(grants: dict[str, list[dict[str, Any]]], seen: list[str] | None = None):
    """ResourceRoleMappings answering per principal key, as the PrincipalIndex does."""

    def query_all(self: Any, params: Any) -> list[dict[str, Any]]:
        key = params.expression_values[":pk"]
        if seen is not None:
            seen.append(key)
        return [dict(item) for item in grants.get(key, [])]

    return patch.object(DynamoDBDAO, "query_all", query_all)


def test_the_grant_is_read_under_every_principal_key_of_the_caller() -> None:
    """The keys serve reads (sub, email, each comma-joined group); the authorizer's userId is the email.

    GetMetric reads the grant for its metric names, then for its table and column restrictions (``DATA_SURFACES``).
    """
    seen: list[str] = []
    with _keyed({"Group::analysts": [ONLY_REVENUE]}, seen):
        assert _get("cost")[0] == 404
    assert seen == ["User::analyst-sub", "User::analyst@example.com", "Group::analysts"] * 2


@pytest.mark.parametrize("shape", ["api_gateway", "mcp"])
def test_a_grant_written_under_the_sub_restricts_every_caller_shape(shape: str) -> None:
    """A grant keyed by the token's sub restricts through API Gateway (userId = email) and MCP (userId = sub)."""
    authorizer = USER if shape == "api_gateway" else MCP_USER
    with _keyed({"User::analyst-sub": [ONLY_REVENUE]}):
        assert _get("cost", authorizer=authorizer) == _get("cosx", authorizer=authorizer)
        assert _get("cost", authorizer=authorizer)[0] == 404
        assert _get("revenue", authorizer=authorizer)[0] == 200


def test_an_empty_or_disjoint_grant_exports_nothing() -> None:
    """An empty readable set never reaches get_metrics_bulk, whose empty names would read every metric."""
    for allowed in ([], ["cosx"]):
        with _grants({**ONLY_REVENUE, "allowedMetrics": allowed}):
            assert _export(None) == _export(None, [])
            assert _export(None)[0] == 404 and (allowed or STORE_CALLS[-1] == [])
            assert _export(["revenue"]) == _export(["revenue"], [])
            assert _list() == _list([])


def test_a_denied_get_reads_nothing_from_the_store() -> None:
    with _grants(ONLY_REVENUE):
        _get("cost")
        denied = STORE_CALLS[-1]
        _get("cosx")
        made_up = STORE_CALLS[-1]
    assert denied == made_up == []


def test_pages_walk_the_readable_metrics_only() -> None:
    """Denied metrics interleaved with readable ones: every page, filter and token is the world-without's."""
    namespace = ["a", "b", "c", "d", "e", "f", "x1", "x2", "y2"]
    readable = ["b", "d", "f", "x1", "y2"]
    world = [n for n in namespace if n in readable]
    with _grants({**ONLY_REVENUE, "allowedMetrics": readable}):
        for query in ({}, {"dataSourceId": "ds-1"}, {"sourceTable": "returns"}, {"dataSourceId": "ds-2"}):
            for size in ("1", "2", "3"):
                token: str | None = None
                while True:
                    page = {**query, "maxResults": size, **({"nextToken": token} if token else {})}
                    restricted, without = _list(namespace, page), _list(world, page)
                    assert restricted == without, (query, size, token)
                    token = restricted[1].get("nextToken")
                    if token is None:
                        break


def test_grants_merge_deny_wins_and_union() -> None:
    """An undeclared grant does not lift another's list; two lists unite; a GLOBAL grant never restricts."""
    unrestricted = {"resourceId": NS, "role": "data-viewer"}
    with _grants(ONLY_REVENUE, unrestricted):
        assert _get("cost")[0] == 404
    with _grants(ONLY_REVENUE, {**unrestricted, "allowedMetrics": ["cost"]}):
        assert _get("cost")[0] == 200 and _get("revenue")[0] == 200
    with _grants({"resourceId": "GLOBAL", "role": "platform-viewer", "allowedMetrics": []}):
        assert _get("cost")[0] == 200


def test_report_mode_answers_byte_for_byte_as_unrestricted(monkeypatch: pytest.MonkeyPatch) -> None:
    unrestricted = {"resourceId": NS, "role": "data-analyst"}
    with _grants(unrestricted):
        expected = [_get("cost"), _list(), _list(query={"maxResults": "1"}), _export(["cost"]), _export(None)]
    monkeypatch.setenv("METRIC_GRANT_MODE", "report")
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", "2999-01-01T00:00:00Z")  # report mode is a window with an end
    with _grants(ONLY_REVENUE):
        assert [_get("cost"), _list(), _list(query={"maxResults": "1"}), _export(["cost"]), _export(None)] == expected


@pytest.mark.parametrize("case", ["table_unconfigured", "malformed_grant"])
def test_an_unreadable_grant_is_503(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """No grant table configured, or a stored grant the merge cannot read, is the failed-read 503, never a 502."""
    if case == "table_unconfigured":
        monkeypatch.delenv("RRM_TABLE_NAME")
    with _grants({**ONLY_REVENUE, "allowedMetrics": ["revenue", 3]}):
        status, body, _ = _get("revenue")
    assert status == 503 and body == {"message": "the metric catalog is unavailable; retry later"}


def test_a_grant_entry_no_metric_can_have_never_reaches_a_query() -> None:
    """Entries with characters a SPARQL IRI forbids (control characters, spaces, brackets) are left out of reads."""
    with _grants({**ONLY_REVENUE, "allowedMetrics": ["revenue", "rev\u0001", "a b", "x>y"]}):
        assert _list()[1]["metrics"][0]["name"] == "revenue"
        assert STORE_CALLS[-1] == [("get_metrics_bulk", ("revenue",))]
        assert _export(None)[0] == 200 and STORE_CALLS[-1] == [("get_metrics_bulk", ("revenue",))]


@pytest.mark.parametrize("malformed", ["revenue", {"revenue"}, {"revenue": True}, 7, True])
def test_a_malformed_allowed_metrics_is_503_never_unrestricted(malformed: Any) -> None:
    """A declared allowedMetrics that is not a list of names (a string, a DynamoDB String Set, a map) is a grant the
    service cannot read: 503 on every route, as a failed read, never "not declared" and so unrestricted."""
    with _grants({**ONLY_REVENUE, "allowedMetrics": malformed}):
        answers = [_get("cost"), _get("revenue"), _list(), _export(None)]
    assert {status for status, _, _ in answers} == {503}
    assert all(body == {"message": "the metric catalog is unavailable; retry later"} for _, body, _ in answers)


def test_an_explicitly_null_allowed_metrics_is_not_declared() -> None:
    """None is how the grant writer leaves the field out (create_handler omits it), so it restricts nothing."""
    with _grants({**ONLY_REVENUE, "allowedMetrics": None}):
        assert _get("cost")[0] == 200
