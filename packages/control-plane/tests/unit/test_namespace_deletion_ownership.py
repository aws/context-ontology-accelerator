# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Namespace deletion races, replayed against a DynamoDB table that evaluates the conditions.

The delete and status handlers run unmocked against a moto table. Step Functions is a
fake that, like the real service, joins a running execution started again with the same
name and input, and refuses a name a closed execution still holds.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import patch

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

pytestmark = pytest.mark.unit

NS_ID = "11111111-1111-4111-8111-111111111111"
KEY = {"PK": f"NS#{NS_ID}", "SK": "METADATA"}
SFN_ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:ns-delete"


class _ExecutionAlreadyExists(Exception):
    pass


@dataclass
class _Execution:
    arn: str
    input: str
    status: str = "RUNNING"


@dataclass
class FakeStepFunctions:
    executions: dict[str, _Execution] = field(default_factory=dict)
    # Each start runs the next hook after the execution exists and before the call returns.
    on_start: list[Callable[[], None]] = field(default_factory=list)
    exceptions = SimpleNamespace(ExecutionAlreadyExists=_ExecutionAlreadyExists)

    def start_execution(self, stateMachineArn: str, name: str, input: str) -> dict:  # noqa: N803 - boto3 shape
        existing = self.executions.get(name)
        if existing and (existing.status != "RUNNING" or existing.input != input):
            raise _ExecutionAlreadyExists(name)
        arn = f"{stateMachineArn.replace(':stateMachine:', ':execution:')}:{name}"
        execution = existing or _Execution(arn=arn, input=input)
        self.executions[name] = execution
        if self.on_start:
            self.on_start.pop(0)()
        return {"executionArn": execution.arn}

    def stop_execution(self, executionArn: str, cause: str) -> None:  # noqa: N803 - boto3 shape
        for execution in self.executions.values():
            if execution.arn == executionArn and execution.status == "RUNNING":
                execution.status = "ABORTED"

    def running(self) -> list[str]:
        return [e.arn for e in self.executions.values() if e.status == "RUNNING"]


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("NAMESPACES_TABLE", "test-namespaces")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("DELETION_STATE_MACHINE_ARN", SFN_ARN)
    monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", "http://engine.internal")
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="test-namespaces",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        table.put_item(Item={**KEY, "namespaceId": NS_ID, "name": "sales", "status": "ARCHIVED"})
        yield table
    _reset_singletons()


def _reset_singletons() -> None:
    import coa_control_plane.namespace.delete_handler as dh
    import coa_control_plane.namespace.deletion_pipeline.delete_sources as ds
    import coa_control_plane.namespace.deletion_pipeline.finalize as fin
    import coa_control_plane.namespace.deletion_pipeline.mark_failed as mf
    import coa_control_plane.namespace.update_status_handler as us

    dh._ns_dao = dh._sfn_client = None
    us._ns_dao = ds._ns_dao = fin._ns_dao = mf._ns_dao = None


@pytest.fixture
def sfn():
    fake = FakeStepFunctions()
    with (
        patch("coa_control_plane.namespace.delete_handler._get_sfn_client", return_value=fake),
        patch("coa_control_plane.namespace.delete_handler._check_active_operations", return_value=[]),
    ):
        yield fake


def _delete() -> dict:
    from coa_control_plane.namespace.delete_handler import handler

    return handler({"pathParameters": {"namespaceId": NS_ID}, "httpMethod": "DELETE"}, None)


def _patch(status: str) -> dict:
    from coa_control_plane.namespace.update_status_handler import handler

    return handler({"pathParameters": {"namespaceId": NS_ID}, "body": json.dumps({"status": status})}, None)


def _record(table) -> dict | None:
    return table.get_item(Key=KEY, ConsistentRead=True).get("Item")


class TestDeleteRaces:
    def test_a_losing_delete_cannot_stop_the_winners_execution_across_an_aba_status_cycle(self, table, sfn):
        """B reads ARCHIVED and starts; A reads ARCHIVED and starts; PATCH ACTIVE; A loses; PATCH ARCHIVED; B writes."""
        answers: dict[str, int] = {}

        def a_runs_while_b_is_starting() -> None:
            sfn.on_start.append(lambda: answers.__setitem__("patch_active", _patch("ACTIVE")["statusCode"]))
            answers["a"] = _delete()["statusCode"]
            answers["patch_archived"] = _patch("ARCHIVED")["statusCode"]

        sfn.on_start.append(a_runs_while_b_is_starting)
        answers["b"] = _delete()["statusCode"]

        assert answers == {"patch_active": 200, "a": 409, "patch_archived": 200, "b": 202}
        record = _record(table)
        assert record["status"] == "DELETING"
        # The deletion the namespace waits on is still running, so it can finish.
        assert sfn.running() == [record.get("deletionExecutionArn")]

    def test_delete_that_loses_to_a_patch_answers_409_and_stops_its_execution(self, table, sfn):
        sfn.on_start.append(lambda: _patch("ACTIVE"))

        resp = _delete()

        assert resp["statusCode"] == 409
        assert _record(table)["status"] == "ACTIVE"
        assert sfn.running() == []

    def test_duplicate_delete_answers_202_and_leaves_the_winner_running(self, table, sfn):
        second: dict = {}
        sfn.on_start.append(lambda: second.update(_delete()))

        first = _delete()

        assert (first["statusCode"], second["statusCode"]) == (202, 202)
        record = _record(table)
        assert record["status"] == "DELETING"
        assert sfn.running() == [record.get("deletionExecutionArn")]

    def test_delete_of_a_record_removed_mid_request_answers_404(self, table, sfn):
        sfn.on_start.append(lambda: table.delete_item(Key=KEY))

        resp = _delete()

        assert resp["statusCode"] == 404
        assert sfn.running() == []

    def test_patch_of_a_record_removed_mid_request_answers_404(self, table):
        import coa_control_plane.namespace.update_status_handler as us

        real_update = us.DynamoDBDAO.update

        def remove_then_update(self, *args, **kwargs):
            table.delete_item(Key=KEY)
            return real_update(self, *args, **kwargs)

        with patch.object(us.DynamoDBDAO, "update", remove_then_update):
            resp = _patch("ACTIVE")

        assert resp["statusCode"] == 404
        assert _record(table) is None


class TestPipelineOwnership:
    MINE = f"{SFN_ARN.replace(':stateMachine:', ':execution:')}:delete-{NS_ID}-aaaaaaaa"
    THEIRS = f"{SFN_ARN.replace(':stateMachine:', ':execution:')}:delete-{NS_ID}-bbbbbbbb"

    def _deleting(self, table, owner: str | None) -> None:
        item = {**KEY, "namespaceId": NS_ID, "name": "sales", "status": "DELETING"}
        if owner:
            item["deletionExecutionArn"] = owner
        table.put_item(Item=item)

    def _event(self) -> dict:
        return {"namespaceId": NS_ID, "namespaceName": "sales", "execution": {"arn": self.MINE}}

    @pytest.mark.parametrize(
        ("owner", "expected"), [("mine", "DELETE_FAILED"), (None, "DELETE_FAILED"), ("theirs", "DELETING")]
    )
    def test_mark_failed_writes_only_for_the_owning_execution(self, table, owner, expected):
        from coa_control_plane.namespace.deletion_pipeline import mark_failed

        self._deleting(table, {"mine": self.MINE, "theirs": self.THEIRS}.get(owner))

        result = mark_failed.handler({**self._event(), "error": {"Error": "States.TaskFailed"}}, None)

        assert _record(table)["status"] == expected
        assert result["status"] == (expected if expected == "DELETE_FAILED" else None)

    def test_mark_failed_leaves_a_namespace_that_left_deleting(self, table):
        from coa_control_plane.namespace.deletion_pipeline import mark_failed

        mark_failed.handler({**self._event(), "error": {}}, None)

        assert _record(table)["status"] == "ARCHIVED"

    @pytest.mark.parametrize("owner", ["mine", None])
    def test_finalize_deletes_a_namespace_this_execution_owns(self, table, owner):
        from coa_control_plane.namespace.deletion_pipeline import finalize

        self._deleting(table, self.MINE if owner else None)

        with patch.object(finalize, "delete_namespace_records") as delete:
            assert finalize.handler(self._event(), None)["status"] == "DELETED"

        delete.assert_called_once_with(NS_ID, "sales", self.MINE)

    def test_finalize_refuses_another_executions_deletion(self, table):
        from coa_control_plane.namespace.deletion_pipeline import finalize

        self._deleting(table, self.THEIRS)

        with patch.object(finalize, "delete_namespace_records") as delete, pytest.raises(RuntimeError, match="another"):
            finalize.handler(self._event(), None)

        delete.assert_not_called()

    def test_finalize_deletes_the_record_it_owns_against_the_table(self, table):
        from coa_control_plane.namespace.deletion_pipeline import finalize

        self._deleting(table, self.MINE)

        assert finalize.handler(self._event(), None)["status"] == "DELETED"

        assert _record(table) is None

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param({"status": "ACTIVE"}, id="reactivated"),
            pytest.param({"status": "DELETING", "deletionExecutionArn": THEIRS}, id="another-deletion"),
        ],
    )
    def test_finalize_keeps_a_record_that_changed_after_its_ownership_read(self, table, change):
        """A reactivation or a newer deletion between the read and the delete cancels the delete."""
        from coa_control_plane.namespace.deletion_pipeline import finalize
        from coa_control_plane.namespace.deletion_pipeline.ownership import owned_deleting_record

        self._deleting(table, self.MINE)

        def read_then_change(dao, event):
            record = owned_deleting_record(dao, event)
            table.put_item(Item={**KEY, "namespaceId": NS_ID, "name": "sales", **change})
            return record

        with (
            patch.object(finalize, "owned_deleting_record", side_effect=read_then_change),
            pytest.raises(ClientError, match="TransactionCanceled"),
        ):
            finalize.handler(self._event(), None)

        assert {k: _record(table).get(k) for k in change} == change

    def test_finalize_of_a_record_already_gone_is_a_no_op(self, table):
        from coa_control_plane.namespace.deletion_pipeline import finalize

        table.delete_item(Key=KEY)

        assert finalize.handler(self._event(), None)["status"] == "DELETED"

    def test_delete_sources_refuses_another_executions_deletion(self, table):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        self._deleting(table, self.THEIRS)

        with (
            patch.object(delete_sources, "_list_sources_page") as list_page,
            pytest.raises(RuntimeError, match="another"),
        ):
            delete_sources.handler(self._event(), None)

        list_page.assert_not_called()
