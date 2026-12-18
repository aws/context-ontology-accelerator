# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for tests/cdk/lambda/glue-eni-cleanup/index.py (integ-test stack's Glue ENI cleanup).

The rules that matter: on Delete, wait until the connection's ENIs are gone, and delete one only
when Glue has detached it (``available``); never touch an attached one. Act only on a security
group this stack created and on ENIs Glue named, whatever the event says. Create/Update do nothing
but keep the id until the security group changes.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest import mock

import pytest
from botocore.exceptions import ClientError

_HANDLER = Path(__file__).parents[1] / "cdk" / "lambda" / "glue-eni-cleanup" / "index.py"
if not _HANDLER.exists():
    pytest.skip("tests/cdk/ is absent from this checkout (public mirror)", allow_module_level=True)
PROPS = {"VpcId": "vpc-1", "SecurityGroupId": "sg-1", "ConnectionType": "POSTGRESQL"}
STACK = "arn:aws:cloudformation:us-east-1:123456789012:stack/scl-integ-test-databases/abc"
GLUE_DESC = "0123456789ab-POSTGRESQL"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONNECTION_TYPE", "POSTGRESQL")
    monkeypatch.setenv("STACK_ID", STACK)


class _FakeEc2:
    def __init__(
        self,
        enis: list[tuple[str, str]],
        missing: set[str] | None = None,
        groups: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        self.enis = [{"NetworkInterfaceId": i, "Status": s, "Description": GLUE_DESC} for i, s in enis]
        self.missing = missing or set()
        # group id -> (vpc id, stack-id tag)
        self.groups = {"sg-1": ("vpc-1", STACK)} if groups is None else groups
        self.deleted: list[str] = []
        self.filters: list | None = None

    def describe_security_groups(self, GroupIds: list[str]) -> dict:  # noqa: N803 - boto3 kwarg
        [gid] = GroupIds
        if gid not in self.groups:
            raise ClientError({"Error": {"Code": "InvalidGroup.NotFound", "Message": "gone"}}, "Describe")
        vpc, stack = self.groups[gid]
        tags = [{"Key": "aws:cloudformation:stack-id", "Value": stack}] if stack else []
        return {"SecurityGroups": [{"GroupId": gid, "VpcId": vpc, "Tags": tags}]}

    def get_paginator(self, name: str):
        assert name == "describe_network_interfaces"
        fake = self

        class _P:
            def paginate(self, Filters: list):  # noqa: N803 - boto3 kwarg
                fake.filters = Filters
                return [{"NetworkInterfaces": list(fake.enis)}]

        return _P()

    def delete_network_interface(self, NetworkInterfaceId: str) -> None:  # noqa: N803 - boto3 kwarg
        if NetworkInterfaceId in self.missing:
            raise ClientError(
                {"Error": {"Code": "InvalidNetworkInterfaceID.NotFound", "Message": "gone"}},
                "DeleteNetworkInterface",
            )
        self.deleted.append(NetworkInterfaceId)
        self.enis = [e for e in self.enis if e["NetworkInterfaceId"] != NetworkInterfaceId]


def _load(ec2: _FakeEc2):
    with mock.patch("boto3.client", side_effect=lambda name, **_: {"ec2": ec2}[name]):
        spec = importlib.util.spec_from_file_location("glue_eni_cleanup_handler", _HANDLER)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


def _event(request: str, props: dict | None = None) -> dict:
    return {
        "RequestType": request,
        "PhysicalResourceId": "glue-eni-cleanup",
        "ResourceProperties": props or PROPS,
        "OldResourceProperties": PROPS,
    }


@pytest.mark.unit
@pytest.mark.parametrize("request_type", ["Create", "Update"])
def test_create_and_update_touch_no_eni(request_type: str) -> None:
    ec2 = _FakeEc2([("eni-1", "available")])
    h = _load(ec2)
    h.on_event(_event(request_type))
    assert h.is_complete(_event(request_type)) == {"IsComplete": True}
    assert ec2.deleted == [] and ec2.filters is None


@pytest.mark.unit
def test_on_event_id_changes_only_with_the_security_group() -> None:
    h = _load(_FakeEc2([]))
    create = {"RequestType": "Create", "ResourceProperties": PROPS}  # CloudFormation sends no id on Create
    assert h.on_event(create)["PhysicalResourceId"] == "glue-eni-cleanup-sg-1"
    # Same group: the id stays, including the old fixed id of an earlier deploy.
    for kept in ("glue-eni-cleanup", "glue-eni-cleanup-sg-1"):
        same = {"RequestType": "Update", "PhysicalResourceId": kept, "ResourceProperties": {**PROPS, "VpcId": "x"}}
        assert h.on_event({**same, "OldResourceProperties": PROPS})["PhysicalResourceId"] == kept
    new_group = {
        "RequestType": "Update",
        "PhysicalResourceId": "glue-eni-cleanup",
        "ResourceProperties": {**PROPS, "SecurityGroupId": "sg-2"},
        "OldResourceProperties": PROPS,
    }
    assert h.on_event(new_group)["PhysicalResourceId"] == "glue-eni-cleanup-sg-2"


@pytest.mark.unit
@pytest.mark.parametrize("physical_id", ["glue-eni-cleanup", "glue-eni-cleanup-sg-1"])
def test_on_event_delete_keeps_the_id(physical_id: str) -> None:
    # The Provider framework fails a Delete that changes the id; "glue-eni-cleanup" is the old fixed id.
    h = _load(_FakeEc2([]))
    delete = {"RequestType": "Delete", "PhysicalResourceId": physical_id, "ResourceProperties": PROPS}
    assert h.on_event(delete)["PhysicalResourceId"] == physical_id


@pytest.mark.unit
def test_delete_looks_only_at_the_connections_enis_in_its_group() -> None:
    ec2 = _FakeEc2([])
    # The event's VpcId and ConnectionType are ignored: the type comes from the function's config.
    event = _event("Delete", {**PROPS, "VpcId": "vpc-other", "ConnectionType": "*"})
    assert _load(ec2).is_complete(event) == {"IsComplete": True}
    assert ec2.filters == [
        {"Name": "group-id", "Values": ["sg-1"]},
        {"Name": "description", "Values": ["*-POSTGRESQL"]},
    ]


@pytest.mark.unit
def test_delete_removes_a_detached_eni() -> None:
    ec2 = _FakeEc2([("eni-1", "available")])
    assert _load(ec2).is_complete(_event("Delete")) == {"IsComplete": True}
    assert ec2.deleted == ["eni-1"]


@pytest.mark.unit
def test_delete_waits_for_an_attached_eni_and_never_deletes_it() -> None:
    ec2 = _FakeEc2([("eni-1", "in-use"), ("eni-2", "available")])
    h = _load(ec2)
    assert h.is_complete(_event("Delete")) == {"IsComplete": False}
    assert ec2.deleted == ["eni-2"]
    ec2.enis = []  # Glue released it
    assert h.is_complete(_event("Delete")) == {"IsComplete": True}
    assert ec2.deleted == ["eni-2"]


@pytest.mark.unit
def test_an_eni_already_gone_counts_as_deleted() -> None:
    ec2 = _FakeEc2([("eni-1", "available")], missing={"eni-1"})
    assert _load(ec2).is_complete(_event("Delete")) == {"IsComplete": True}


@pytest.mark.unit
@pytest.mark.parametrize(
    "code", ["RequestLimitExceeded", "Throttling", "ThrottlingException", "EC2ThrottledException", "RequestThrottled"]
)
@pytest.mark.parametrize("call", ["describe_security_groups", "delete_network_interface"])
def test_throttling_waits_for_the_next_poll(call: str, code: str) -> None:
    ec2 = _FakeEc2([("eni-1", "available")])
    setattr(ec2, call, mock.Mock(side_effect=ClientError({"Error": {"Code": code, "Message": "slow"}}, call)))
    assert _load(ec2).is_complete(_event("Delete")) == {"IsComplete": False}


@pytest.mark.unit
def test_other_delete_errors_fail_the_poll() -> None:
    ec2 = _FakeEc2([("eni-1", "available")])
    ec2.delete_network_interface = mock.Mock(  # type: ignore[method-assign]
        side_effect=ClientError({"Error": {"Code": "UnauthorizedOperation", "Message": "no"}}, "Delete")
    )
    with pytest.raises(ClientError):
        _load(ec2).is_complete(_event("Delete"))


@pytest.mark.unit
@pytest.mark.parametrize("stack_tag", ["arn:aws:cloudformation:us-east-1:123456789012:stack/other/def", ""])
def test_delete_refuses_a_group_this_stack_did_not_create(stack_tag: str) -> None:
    ec2 = _FakeEc2([("eni-1", "available")], groups={"sg-x": ("vpc-1", stack_tag)})
    with pytest.raises(ValueError, match="didn't create it"):
        _load(ec2).is_complete(_event("Delete", {**PROPS, "SecurityGroupId": "sg-x"}))
    assert ec2.deleted == [] and ec2.filters is None


@pytest.mark.unit
def test_delete_completes_when_the_group_is_already_gone() -> None:
    ec2 = _FakeEc2([("eni-1", "available")], groups={})
    assert _load(ec2).is_complete(_event("Delete")) == {"IsComplete": True}
    assert ec2.deleted == []


@pytest.mark.unit
@pytest.mark.parametrize("description", ["my-POSTGRESQL", "0123456789ab-POSTGRESQL-extra", "0123456789AB-POSTGRESQL"])
def test_delete_ignores_an_eni_glue_did_not_name(description: str) -> None:
    ec2 = _FakeEc2([("eni-1", "available"), ("eni-2", "in-use")])
    for eni in ec2.enis:
        eni["Description"] = description
    assert _load(ec2).is_complete(_event("Delete")) == {"IsComplete": True}
    assert ec2.deleted == []
