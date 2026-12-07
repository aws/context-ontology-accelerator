# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A write that lands after its source was deleted must not recreate the source row.

An unconditioned UpdateItem creates a missing item, leaving a skeleton row that
holds only the written fields. Each test runs the real DAO against moto.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.exceptions import ClientError
from coa_common.dao import DynamoDBDAO
from moto import mock_aws

_NAMESPACE_ID = "550e8400-e29b-41d4-a716-446655440000"
_SOURCE_ID = "11111111-2222-4333-8444-555555555555"
_KEY = {"PK": f"NS#{_NAMESPACE_ID}", "SK": f"SRC#{_SOURCE_ID}"}
_QUEUE_URL = "https://sqs.us-east-1.amazonaws.com/123456789012/scl-dev-sources-delete-queue"


def _source_item(status="APPROVED"):
    return {
        **_KEY,
        "sourceId": _SOURCE_ID,
        "namespaceId": _NAMESPACE_ID,
        "name": "my-db",
        "sourceType": "DATABASE",
        "sourceSubType": "GLUE_DATABASE",
        "status": status,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
    }


def _modules():
    # Lazy: these modules read env vars at import, and sources_handler must load
    # before database_routes to break their circular import.
    import coa_sources.api.sources_handler as sh  # noqa: I001
    import coa_sources.api.database_routes as dr
    import coa_sources.database.bulk_review.worker as wk

    return sh, dr, wk


@pytest.fixture
def table():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        yield ddb.create_table(
            TableName="sources",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )


@pytest.fixture
def dao(table):
    return DynamoDBDAO("sources", region="us-east-1")


def _row(table):
    return table.get_item(Key=_KEY).get("Item")


def _parse(result):
    return result["statusCode"], json.loads(result["body"])


def _throttle(operation="UpdateItem"):
    return ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, operation)


def _throttled_dao_updates():
    # Throttle below the DAO so its own error handling (raise_on_error) still runs.
    real_update = DynamoDBDAO.update

    def update(self, *args, **kwargs):
        with patch.object(self._table, "update_item", side_effect=_throttle()):
            return real_update(self, *args, **kwargs)

    return patch.object(DynamoDBDAO, "update", update)


def _events(log_method):
    return [c.args[0] for c in log_method.call_args_list]


class TestMarkSourceScanFailed:
    def test_gone_source_is_not_recreated(self, table, dao):
        _, dr, _ = _modules()
        with patch.object(dr, "_get_dao", return_value=dao):
            dr._mark_source_scan_failed(_NAMESPACE_ID, _SOURCE_ID, "boom")
        assert _row(table) is None

    def test_existing_source_is_marked_scan_failed(self, table, dao):
        _, dr, _ = _modules()
        table.put_item(Item=_source_item("REGISTERED"))
        with patch.object(dr, "_get_dao", return_value=dao):
            dr._mark_source_scan_failed(_NAMESPACE_ID, _SOURCE_ID, "boom")
        assert _row(table)["status"] == "SCAN_FAILED"
        assert _row(table)["errorMessage"] == "boom"


class TestBulkReviewEnqueueRollback:
    def _review(self, dr, dao):
        enqueue_error = dr.api_response(500, {"error": "Internal server error"})
        with (
            patch.object(dr, "_get_dao", return_value=dao),
            patch.object(dr, "_transition_to_transient", return_value=({"status": "PENDING_REVIEW"}, None)),
            patch.object(dr, "_enqueue_bulk_review", return_value=enqueue_error),
        ):
            return _parse(dr._handle_bulk_review({}, _NAMESPACE_ID, _SOURCE_ID, "APPROVED"))

    def test_gone_source_is_not_recreated(self, table, dao):
        _, dr, _ = _modules()
        status, _ = self._review(dr, dao)
        assert status == 500
        assert _row(table) is None

    def test_existing_source_rolls_back_to_failed(self, table, dao):
        _, dr, _ = _modules()
        table.put_item(Item=_source_item("APPROVING"))
        status, _ = self._review(dr, dao)
        assert status == 500
        assert _row(table)["status"] == "APPROVAL_FAILED"


class TestUpdateMetadata:
    def test_source_deleted_after_the_read_answers_404_without_recreating(self, table, dao):
        _, dr, _ = _modules()
        with patch.object(dr, "_get_dao", return_value=dao), patch.object(dao, "get", return_value=_source_item()):
            status, body = _parse(
                dr._handle_update_metadata({"body": json.dumps({"name": "renamed"})}, _NAMESPACE_ID, _SOURCE_ID)
            )
        assert status == 404
        assert body == {"error": f"Source '{_SOURCE_ID}' not found"}
        assert _row(table) is None

    def test_existing_source_is_renamed(self, table, dao):
        _, dr, _ = _modules()
        table.put_item(Item=_source_item())
        with patch.object(dr, "_get_dao", return_value=dao):
            status, body = _parse(
                dr._handle_update_metadata({"body": json.dumps({"name": "renamed"})}, _NAMESPACE_ID, _SOURCE_ID)
            )
        assert status == 200
        assert body["status"] == "APPROVED"
        assert _row(table)["name"] == "renamed"

    def test_other_write_error_answers_500_not_404(self, table, dao):
        _, dr, _ = _modules()
        table.put_item(Item=_source_item())
        with patch.object(dr, "_get_dao", return_value=dao), patch.object(dao, "update", side_effect=_throttle()):
            status, body = _parse(
                dr._handle_update_metadata({"body": json.dumps({"name": "renamed"})}, _NAMESPACE_ID, _SOURCE_ID)
            )
        assert status == 500
        assert body == {"error": "Internal server error"}


class TestDeleteEnqueueFailure:
    def _delete(self, sh, dao, send_message):
        sqs = MagicMock()
        sqs.send_message.side_effect = send_message
        with (
            patch.object(sh, "_get_dao", return_value=dao),
            patch.object(sh, "_SOURCE_DELETE_QUEUE_URL", _QUEUE_URL),
            patch.object(sh, "_get_sqs", return_value=sqs),
            patch.object(sh, "_revoke_native_lf_grant"),
            patch.object(sh, "_delete_rescan_schedule"),
            patch.object(sh, "_disable_event_rule"),
            patch.object(sh, "adjust_namespace_source_count"),
            patch.object(sh, "logger") as logger,
        ):
            return (*_parse(sh._handle_delete(_NAMESPACE_ID, _SOURCE_ID)), logger)

    def test_source_deleted_before_the_delete_failed_mark_is_not_recreated(self, table, dao):
        sh, _, _ = _modules()
        table.put_item(Item=_source_item())

        def delete_row_then_fail(**_):
            table.delete_item(Key=_KEY)
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "SendMessage")

        status, _, logger = self._delete(sh, dao, delete_row_then_fail)
        assert status == 500
        assert _row(table) is None
        assert "delete_failed_write_source_gone" in _events(logger.warning)
        assert "ddb_update_delete_failed_status_failed" not in _events(logger.exception)

    def test_other_error_on_the_delete_failed_mark_is_logged_as_an_exception(self, table, dao):
        sh, _, _ = _modules()
        table.put_item(Item=_source_item())
        real_update = dao.update

        def throttle_the_delete_failed_mark(key, fields, **kwargs):
            if fields.get("status") == "DELETE_FAILED":
                raise _throttle()
            return real_update(key, fields, **kwargs)

        with patch.object(dao, "update", side_effect=throttle_the_delete_failed_mark):
            status, _, logger = self._delete(sh, dao, ClientError({"Error": {"Code": "AccessDenied"}}, "SendMessage"))
        assert status == 500
        assert "ddb_update_delete_failed_status_failed" in _events(logger.exception)
        assert "delete_failed_write_source_gone" not in _events(logger.warning)

    def test_existing_source_is_marked_delete_failed(self, table, dao):
        sh, _, _ = _modules()
        table.put_item(Item=_source_item())
        status, _, _ = self._delete(sh, dao, ClientError({"Error": {"Code": "AccessDenied"}}, "SendMessage"))
        assert status == 500
        assert _row(table)["status"] == "DELETE_FAILED"


class TestBulkReviewWorker:
    def _persist(self, wk):
        with patch.object(wk, "_write_review_scan_job") as audit:
            wk._persist_terminal_state(
                "sources",
                "us-east-1",
                _NAMESPACE_ID,
                _SOURCE_ID,
                "APPROVED",
                3,
                scan_jobs_table="scan-jobs",
                decision="APPROVED",
            )
        return audit

    def test_terminal_state_for_a_gone_source_writes_nothing(self, table):
        _, _, wk = _modules()
        audit = self._persist(wk)
        assert _row(table) is None
        audit.assert_not_called()

    def test_terminal_state_for_an_existing_source_is_persisted_and_audited(self, table):
        _, _, wk = _modules()
        table.put_item(Item=_source_item("APPROVING"))
        audit = self._persist(wk)
        assert _row(table)["status"] == "APPROVED"
        assert _row(table)["tablesApproved"] == 3
        audit.assert_called_once()

    def test_terminal_state_write_error_raises_without_auditing(self, table):
        _, _, wk = _modules()
        table.put_item(Item=_source_item("APPROVING"))
        with _throttled_dao_updates(), pytest.raises(ClientError):
            self._persist(wk)
        assert _row(table)["status"] == "APPROVING"

    def test_rescan_reject_write_error_redelivers_and_keeps_the_backup(self, table):
        _, _, wk = _modules()
        table.put_item(Item=_source_item("REJECTING"))
        record = {
            "messageId": "m-1",
            "body": json.dumps(
                {"namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID, "decision": "REJECTED", "isRescan": True}
            ),
        }
        with (
            patch.object(wk, "_SOURCES_TABLE", "sources"),
            patch.object(wk, "_AWS_REGION", "us-east-1"),
            patch.object(wk, "_resolve_project_id", return_value="project-1"),
            patch.object(wk, "_build_smus_client"),
            patch.object(wk, "_read_backup", return_value={"source_summary": {"tablesApproved": 2}}),
            patch.object(wk, "_process_rescan_reject", return_value=[]),
            patch.object(wk, "_write_review_scan_job") as audit,
            patch.object(wk, "_delete_backup") as delete_backup,
            patch.object(wk, "_mark_failed") as mark_failed,
            _throttled_dao_updates(),
            pytest.raises(ClientError),
        ):
            wk.handler({"Records": [record]}, None)
        delete_backup.assert_not_called()
        audit.assert_not_called()
        mark_failed.assert_not_called()
        assert _row(table)["status"] == "REJECTING"

    def test_mark_failed_for_a_gone_source_writes_nothing(self, table):
        _, _, wk = _modules()
        with patch.object(wk, "_SOURCES_TABLE", "sources"), patch.object(wk, "_AWS_REGION", "us-east-1"):
            wk._mark_failed(_NAMESPACE_ID, _SOURCE_ID, "APPROVED")
        assert _row(table) is None

    def test_mark_failed_for_an_existing_source_flags_it(self, table):
        _, _, wk = _modules()
        table.put_item(Item=_source_item("REJECTING"))
        with patch.object(wk, "_SOURCES_TABLE", "sources"), patch.object(wk, "_AWS_REGION", "us-east-1"):
            wk._mark_failed(_NAMESPACE_ID, _SOURCE_ID, "REJECTED")
        assert _row(table)["status"] == "REJECTION_FAILED"
