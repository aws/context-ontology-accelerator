# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Queued jobs re-resolve their owner's current grant and refuse unowned legacy work."""

import json
from unittest.mock import Mock

import pytest
from botocore.exceptions import EndpointConnectionError
from coa_authorization import policy_loader
from coa_common import metric_grant_read
from coa_metrics import metric_grant

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants, pytest.mark.usefixtures("job_role_policies")]
OWNER = {"sub": "job-owner", "email": "owner@example.com"}


@pytest.mark.parametrize("job", [{}, {"jobSchema": 2, "metricGrant": {"allowedMetrics": None, "strict": True}}])
def test_job_without_an_established_owner_cannot_write(job: dict) -> None:
    grant = metric_grant.for_job(job, "NS", "ImportOsi")
    assert grant.allowed == frozenset() and grant.strict


@pytest.mark.parametrize("allowed", [[], ["revenue"], ["cost"]])
def test_recorded_authority_does_not_override_the_owner_current_grant(
    allowed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    lookup = Mock(
        return_value=[
            {
                "resourceId": "NS",
                "role": "data-steward",
                "principalKey": "User::owner@example.com",
                "allowedMetrics": allowed,
            }
        ]
    )
    monkeypatch.setattr(metric_grant_read, "caller_grants", lookup)
    job = {"grantCaller": OWNER, "metricGrant": {"allowedMetrics": ["revenue", "cost"], "strict": True}}
    grant = metric_grant.for_job(job, "NS", "ImportOsi")
    assert grant.allowed == frozenset(allowed)
    lookup.assert_called_once_with(OWNER, "NS")


def test_owner_current_grant_read_failure_remains_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        metric_grant_read,
        "caller_grants",
        Mock(side_effect=metric_grant_read.GrantReadError("private backend failure")),
    )
    with pytest.raises(metric_grant.GrantRefusedError) as refused:
        metric_grant.for_job({"grantCaller": OWNER}, "NS", "ImportOsi")
    assert refused.value.response["statusCode"] == 503
    assert "private backend" not in refused.value.response["body"]


def test_deleted_owner_grants_cannot_become_unrestricted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metric_grant_read, "caller_grants", Mock(return_value=[]))
    grant = metric_grant.for_job({"grantCaller": OWNER}, "NS", "ImportOsi")
    assert grant.allowed == frozenset() and grant.strict


def test_current_owner_authority_without_a_declared_list_is_unrestricted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        metric_grant_read,
        "caller_grants",
        Mock(return_value=[{"resourceId": "NS", "role": "data-steward", "principalKey": "User::owner@example.com"}]),
    )
    grant = metric_grant.for_job({"grantCaller": OWNER}, "NS", "ImportOsi")
    assert grant.allowed is None


@pytest.mark.parametrize("failure", ["missing-identity", "other-namespace-role"])
def test_owner_without_current_namespace_authority_cannot_write(
    failure: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lookup = Mock(
        side_effect=metric_grant_read.NoCallerIdentityError("private owner details")
        if failure == "missing-identity"
        else None,
        return_value=[{"resourceId": "OTHER", "role": "data-steward", "principalKey": "User::owner@example.com"}],
    )
    monkeypatch.setattr(metric_grant_read, "caller_grants", lookup)
    grant = metric_grant.for_job({"grantCaller": OWNER}, "NS", "ImportOsi")
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert grant.allowed == frozenset() and grant.strict
    assert not grant.permits("revenue")
    lookup.assert_called_once_with(OWNER, "NS")
    reason = "no_caller_identity" if failure == "missing-identity" else "no_namespace_role"
    assert {"event": "metric_grant_job_authority_unavailable", "reason": reason} in [
        {"event": line["event"], "reason": line.get("reason")} for line in logs
    ]
    assert "private" not in str(logs) and "owner@example.com" not in str(logs)


@pytest.mark.parametrize("mode", ["strict", "report"])
def test_job_requires_current_manage_metric_even_during_report_mode(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("METRIC_GRANT_MODE", mode)
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", "2999-01-01")
    item = {"resourceId": "NS", "role": "data-analyst", "principalKey": "User::owner@example.com"}
    monkeypatch.setattr(metric_grant_read, "caller_grants", lambda *_: [item])
    decision = metric_grant.for_job({"grantCaller": OWNER}, "NS", "ImportOsi")
    assert decision.strict and not decision.permits("revenue")


@pytest.mark.parametrize(("key", "expected"), [("Group::importers", True), ("User::job-owner", False)])
def test_custom_policy_uses_the_route_principal_and_group_keys(
    key: str, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = {"principalKey": key, "role": "custom-writer", "resourceId": "NS"}
    monkeypatch.setattr(metric_grant_read, "caller_grants", lambda *_: [item])
    policy = """permit(principal, action == SCL::Action::"manageMetric", resource is SCL::Metric)
        when { principal.resourceRoles.contains({"role": "custom-writer", "resourceUID": resource.namespace})
        && context.namespaceStatus == "ACTIVE" };"""
    load = Mock(return_value=policy)
    monkeypatch.setattr(policy_loader, "load_policies_for_roles", load)
    grant = metric_grant.for_job({"grantCaller": {**OWNER, "groups": "importers"}}, "NS", "ImportOsi")
    assert grant.permits("revenue") is expected
    assert load.call_args.args[0] == ({"default", "custom-writer"} if expected else {"default"})


def test_unavailable_worker_role_policy_store_is_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    item = {"resourceId": "NS", "role": "custom-writer", "principalKey": "User::owner@example.com"}
    monkeypatch.setattr(metric_grant_read, "caller_grants", lambda *_: [item])
    monkeypatch.setattr(
        policy_loader,
        "load_policies_for_roles",
        Mock(side_effect=EndpointConnectionError(endpoint_url="http://private.invalid")),
    )
    with pytest.raises(metric_grant.GrantRefusedError) as refused:
        metric_grant.for_job({"grantCaller": OWNER}, "NS", "ImportOsi")
    assert refused.value.response["statusCode"] == 503
    assert "private" not in refused.value.response["body"]


@pytest.mark.parametrize("wire", [{"groupsJson": '["legal,hold"]'}, {}])
def test_current_job_authority_preserves_group_forbids(wire: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = {**OWNER, "groups": "legal,hold", **wire}
    rows = [
        {"principalKey": key, "role": role, "resourceId": "NS"}
        for key, role in (("User::owner@example.com", "writer"), ("Group::legal%2Chold", "restricted"))
    ]
    monkeypatch.setenv("RRM_TABLE_NAME", "test-rrm")
    monkeypatch.setattr(metric_grant_read, "_dao", lambda *_: Mock())
    monkeypatch.setattr(
        metric_grant_read, "read_principal_grants", lambda _, keys: [row for row in rows if row["principalKey"] in keys]
    )
    policies = "permit(principal, action, resource);"
    forbid = (
        "forbid(principal, action, resource) when { "
        'principal.resourceRoles.contains({"role":"restricted","resourceUID":"NS"}) };'
    )
    monkeypatch.setattr(
        policy_loader, "load_policies_for_roles", lambda roles, *_: policies + (forbid if "restricted" in roles else "")
    )
    assert not metric_grant.for_job({"grantCaller": owner}, "NS", "ImportOsi").permits("revenue")
