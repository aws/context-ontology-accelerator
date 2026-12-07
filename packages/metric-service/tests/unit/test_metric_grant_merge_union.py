# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Several grants on one namespace combine as the union of the lists they declare (deploying.md, Metric grants).

A grant that omits a list neither restricts nor widens; denying everything takes an empty list on every grant that
declares one. GLOBAL and other namespaces' grants never take part. Table and column lists union the same way.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from coa_common.dao.dynamodb import DynamoDBDAO
from coa_metrics import metric_grant

from .test_allowed_metrics import NS, USER, _event, _get, _list
from .test_allowed_metrics import _rrm as _rrm  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

STORED = ["cost", "margin", "revenue"]
EVERY = set(STORED)
USER_KEY, GROUP_KEY = "User::analyst-sub", "Group::analysts"


def _on(namespace: str = NS, **fields: Any) -> dict[str, Any]:
    return {"resourceId": namespace, "role": "data-analyst", **fields}


def _stored(by_key: dict[str, list[dict[str, Any]]]):
    """ResourceRoleMappings answers by principal key: the user's own items and its group's."""

    def query_all(self: Any, params: Any) -> list[dict[str, Any]]:
        return [dict(item) for item in by_key.get(params.expression_values[":pk"], [])]

    return patch.object(DynamoDBDAO, "query_all", query_all)


MERGES = {
    "user-empty-group-lists-one": (
        {USER_KEY: [_on(allowedMetrics=[])], GROUP_KEY: [_on(allowedMetrics=["revenue"])]},
        {"revenue"},
    ),
    "user-lists-one-group-undeclared": ({USER_KEY: [_on(allowedMetrics=["revenue"])], GROUP_KEY: [_on()]}, {"revenue"}),
    "user-empty-group-undeclared": ({USER_KEY: [_on(allowedMetrics=[])], GROUP_KEY: [_on()]}, set()),
    "two-lists": (
        {USER_KEY: [_on(allowedMetrics=["revenue"])], GROUP_KEY: [_on(allowedMetrics=["cost"])]},
        {"revenue", "cost"},
    ),
    "every-declared-list-empty": ({USER_KEY: [_on(allowedMetrics=[])], GROUP_KEY: [_on(allowedMetrics=[])]}, set()),
    "group-undeclared-only": ({GROUP_KEY: [_on()]}, EVERY),
    "global-list-only": ({USER_KEY: [_on("GLOBAL", role="platform-admin", allowedMetrics=["revenue"])]}, EVERY),
    "global-empty-list-only": ({USER_KEY: [_on("GLOBAL", role="platform-admin", allowedMetrics=[])]}, EVERY),
    "global-list-does-not-widen": (
        {USER_KEY: [_on(allowedMetrics=["revenue"]), _on("GLOBAL", role="platform-admin", allowedMetrics=["cost"])]},
        {"revenue"},
    ),
    "other-namespace-list-does-not-widen": (
        {USER_KEY: [_on(allowedMetrics=["revenue"])], GROUP_KEY: [_on("other-namespace", allowedMetrics=["cost"])]},
        {"revenue"},
    ),
}  # fmt: skip


@pytest.mark.parametrize(("by_key", "readable"), MERGES.values(), ids=MERGES.keys())
def test_the_caller_reads_the_union_of_the_declared_lists(by_key: dict[str, Any], readable: set[str]) -> None:
    with _stored(by_key):
        status, body, _ = _list(STORED)
        answers = {name: _get(name, STORED) for name in STORED}
        absent = _get("never_defined", STORED)
    assert status == 200 and {m["name"] for m in body["metrics"]} == readable
    for name, answer in answers.items():
        if name in readable:
            assert answer[0] == 200 and answer[1]["metric"]["name"] == name
        else:
            assert answer == absent and answer[0] == 404


@pytest.mark.parametrize(("by_key", "readable"), MERGES.values(), ids=MERGES.keys())
def test_writes_follow_the_same_union(by_key: dict[str, Any], readable: set[str]) -> None:
    with _stored(by_key):
        grant = metric_grant.for_caller(_event("POST", {}), NS, "CreateMetric")
    for name in [*STORED, "brand_new"]:
        if grant.allowed is None or name in readable:
            grant.require_write(name)
            continue
        with pytest.raises(metric_grant.GrantRefusedError) as refused:
            grant.require_write(name)
        assert refused.value.response["statusCode"] == 403


DATA_MERGES = {
    "allowlists-union": (
        {USER_KEY: [_on(tableAllowlist=["orders"])], GROUP_KEY: [_on(tableAllowlist=["customers"])]},
        {"tableAllowlist": ["customers", "orders"]},
    ),
    "empty-allowlist-with-undeclared-group": (
        {USER_KEY: [_on(tableAllowlist=[])], GROUP_KEY: [_on()]},
        {"tableAllowlist": []},
    ),
    "denylists-union": (
        {USER_KEY: [_on(columnDenylist={"orders": ["amount"]})], GROUP_KEY: [_on(columnDenylist={"orders": ["cost"]})]},
        {"columnDenylist": {"orders": ["amount", "cost"]}},
    ),
    "unrestricted-group-does-not-erase-a-denylist": (
        {USER_KEY: [_on(columnDenylist={"orders": ["amount"]})], GROUP_KEY: [_on()]},
        {"columnDenylist": {"orders": ["amount"]}},
    ),
    "global-restrictions-ignored": (
        {USER_KEY: [_on("GLOBAL", role="platform-admin", tableAllowlist=[], columnDenylist={"orders": ["amount"]})]},
        None,
    ),
}  # fmt: skip


@pytest.mark.parametrize(("by_key", "profile"), DATA_MERGES.values(), ids=DATA_MERGES.keys())
def test_table_and_column_restrictions_merge_the_same_way(by_key: dict[str, Any], profile: Any) -> None:
    with _stored(by_key):
        assert metric_grant.data_profile(_event("GET", {}, authorizer=USER), NS) == profile
