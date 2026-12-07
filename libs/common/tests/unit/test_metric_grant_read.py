# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The one allowedMetrics grant read (``coa_common.metric_grant_read``), which metric reads and the ontology proxy use.

A grant written under any identifier the caller's context names restricts that caller: the token's sub, its email
(the API Gateway authorizer passes it as ``userId`` and ``email``), and each group. The read fails closed: a context
naming no user is ``NoCallerIdentityError``, and an unconfigured table, a failed query or an ``allowedMetrics`` that is
not a list of names is ``GrantReadError``. Neither ever reads as unrestricted.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common import metric_grant_read
from coa_common.dao import QueryParams
from coa_common.principal_keys import build_principal_keys

pytestmark = pytest.mark.unit

NS = "11111111-1111-4111-8111-111111111111"
CONTEXT = {
    "sub": "sub-ana",
    "userId": "Ana@Example.com",
    "email": "Ana@Example.com",
    "groups": "analysts,finance",
    "groupsJson": '["analysts","finance"]',
}


class _Grants:
    """ResourceRoleMappings' PrincipalIndex: the items written under each principal key."""

    def __init__(self, by_key: dict[str, list[dict[str, Any]]], error: Exception | None = None) -> None:
        self.by_key, self.error, self.queried = by_key, error, []

    def query_all(self, params: QueryParams) -> list[dict[str, Any]]:
        key = params.expression_values[":pk"]
        self.queried.append(key)
        if self.error is not None:
            raise self.error
        return [dict(item) for item in self.by_key.get(key, [])]


@pytest.fixture()
def grants(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("RRM_TABLE_NAME", "rrm-test")

    def install(by_key: dict[str, list[dict[str, Any]]], error: Exception | None = None) -> _Grants:
        store = _Grants(by_key, error)
        monkeypatch.setattr(metric_grant_read, "_dao", lambda table: store)
        return store

    return install


def _grant(**fields: Any) -> dict[str, Any]:
    return {"resourceId": NS, "role": "data-analyst", **fields}


def _key(kind: str, identifier: str) -> str:
    (key,) = build_principal_keys(**({"user_id": identifier, "email": "", "groups": []} if kind == "User" else
                                    {"user_id": "", "email": "", "groups": [identifier]}))  # fmt: skip
    return key


@pytest.mark.parametrize(
    ("kind", "identifier"),
    [("User", "sub-ana"), ("User", "Ana@Example.com"), ("Group", "analysts"), ("Group", "finance")],
    ids=["sub", "email-as-userId", "group-1", "group-2"],
)
def test_a_grant_under_any_identifier_the_context_names_restricts(grants: Any, kind: str, identifier: str) -> None:
    store = grants({_key(kind, identifier): [_grant(allowedMetrics=["revenue"])]})
    assert metric_grant_read.allowed_metrics(CONTEXT, NS) == frozenset({"revenue"})
    assert _key(kind, identifier) in store.queried


@pytest.mark.parametrize("context", [{"groups": "a,b"}, {"groupsJson": "{}"}, {"groupsJson": "[1]"}])
def test_unreadable_group_memberships_refuse_the_grant(context: dict[str, Any]) -> None:
    with pytest.raises(metric_grant_read.NoCallerIdentityError):
        metric_grant_read.caller_grants({"userId": "ana", **context}, NS)


def test_a_comma_in_a_group_names_one_principal() -> None:
    assert set(metric_grant_read.principal_keys({"userId": "ana", "groups": "a,b", "groupsJson": '["a,b"]'})) == {
        "User::ana",
        "Group::a%2Cb",
    }


def test_every_identifier_is_queried_once() -> None:
    keys = metric_grant_read.principal_keys(CONTEXT)
    assert len(keys) == len(set(keys)) == 4
    assert set(keys) == {_key("User", "sub-ana"), _key("User", "ana@example.com"), _key("Group", "analysts"),
                         _key("Group", "finance")}  # fmt: skip


@pytest.mark.parametrize(
    "context",
    [{"userId": "mcp-user", "sub": "mcp-user"}, {"sub": "s", "groups": ["analysts", "finance"]}],
    ids=["mcp-passes-its-user-id-as-both", "groups-as-a-list"],
)
def test_the_other_context_shapes_name_their_keys(grants: Any, context: dict[str, Any]) -> None:
    key = _key("User", context["sub"])
    grants({key: [_grant(allowedMetrics=["revenue"])]})
    assert metric_grant_read.allowed_metrics(context, NS) == frozenset({"revenue"})


@pytest.mark.parametrize(
    "context",
    [{}, {"groups": "analysts"}, {"principalId": "ana@example.com"}, {"sub": "", "userId": "", "email": ""}],
    ids=["empty", "groups-only", "principal-id-only", "blank-ids"],
)
def test_a_context_naming_no_user_is_refused_before_any_read(grants: Any, context: dict[str, Any]) -> None:
    store = grants({})
    with pytest.raises(metric_grant_read.NoCallerIdentityError):
        metric_grant_read.allowed_metrics(context, NS)
    assert store.queried == []


@pytest.mark.parametrize(
    "value",
    ["revenue", {"revenue"}, {"revenue": True}, ["revenue", 3], 7],
    ids=["a-string", "a-set", "a-map", "a-list-with-a-number", "a-number"],
)
def test_a_malformed_allowed_metrics_is_a_failed_read_never_unrestricted(grants: Any, value: Any) -> None:
    grants({_key("User", "sub-ana"): [_grant(allowedMetrics=value)]})
    with pytest.raises(metric_grant_read.GrantReadError):
        metric_grant_read.allowed_metrics(CONTEXT, NS)


def test_a_malformed_grant_on_another_namespace_does_not_matter(grants: Any) -> None:
    other = {"resourceId": "22222222-2222-4222-8222-222222222222", "allowedMetrics": "revenue"}
    grants({_key("User", "sub-ana"): [other, _grant(allowedMetrics=["revenue"])]})
    assert metric_grant_read.allowed_metrics(CONTEXT, NS) == frozenset({"revenue"})


def test_no_grant_table_is_a_failed_read(grants: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    grants({})
    monkeypatch.delenv("RRM_TABLE_NAME")
    with pytest.raises(metric_grant_read.GrantReadError):
        metric_grant_read.allowed_metrics(CONTEXT, NS)


def test_a_failed_query_is_a_failed_read(grants: Any) -> None:
    grants({}, error=RuntimeError("DynamoDB unavailable"))
    with pytest.raises(metric_grant_read.GrantReadError):
        metric_grant_read.allowed_metrics(CONTEXT, NS)


@pytest.mark.parametrize(
    ("items", "allowed"),
    [
        ([], None),
        ([_grant()], None),
        ([_grant(allowedMetrics=None)], None),
        ([_grant(allowedMetrics=["a"]), _grant(allowedMetrics=["b"])], frozenset({"a", "b"})),
        ([_grant(allowedMetrics=["a"]), _grant()], frozenset({"a"})),
        ([_grant(allowedMetrics=[])], frozenset()),
        ([{"resourceId": "GLOBAL", "role": "platform-admin", "allowedMetrics": ["a"]}], None),
    ],
    ids=[
        "no-grant",
        "undeclared",
        "declared-null",
        "two-lists-union",
        "unrestricted-grant-does-not-erase",
        "empty-list-permits-nothing",
        "global-grant-ignored",
    ],  # fmt: skip
)
def test_the_namespace_grants_merge_deny_wins(grants: Any, items: list[dict[str, Any]], allowed: Any) -> None:
    grants({_key("User", "sub-ana"): items})
    assert metric_grant_read.allowed_metrics(CONTEXT, NS) == allowed
