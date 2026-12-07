# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the source-scan reaper handler.

The reaper is the out-of-band backstop for database and document executions
that end abnormally (ExecutionTimedOut / ABORTED / FAILED) with no in-machine
terminal-status write. It drives the source to SCAN_FAILED — but only when the
row is still active, so it is idempotent against redelivery and against the
in-machine error chain having already run.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.exceptions import ClientError
from coa_common.dao import DynamoDBDAO
from coa_control_plane_server.models.source_status import SourceStatus
from coa_sources.database.pipeline.reaper_handler import handler as reap
from moto import mock_aws

from tests.unit.conftest import dao_double

MODULE = "coa_sources.database.pipeline.reaper_handler"
DOC_STATE_MACHINE_ARN = "arn:aws:states:us-east-1:123456789012:stateMachine:documents"


@pytest.fixture(autouse=True)
def env_vars(monkeypatch):
    monkeypatch.setenv("SOURCES_TABLE", "test-sources")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("DOC_INGESTION_STATE_MACHINE_ARN", DOC_STATE_MACHINE_ARN)


@pytest.fixture(autouse=True)
def reset_singletons(env_vars):
    """Reset the module-level DAO singleton between tests."""
    import coa_sources.database.pipeline.reaper_handler as mod

    mod._dao = None
    mod._semaphore_table = None
    mod.DOC_INGESTION_STATE_MACHINE_ARN = DOC_STATE_MACHINE_ARN
    yield
    mod._dao = None
    mod._semaphore_table = None


def _event(
    status: str = "TIMED_OUT",
    input_payload: object = None,
    *,
    state_machine_arn: str = "arn:aws:states:us-east-1:123456789012:stateMachine:sm",
    execution_name: str = "exec-1",
) -> dict:
    """Build a Step Functions execution-status-change EventBridge event.

    ``input_payload`` is embedded as the raw ``detail.input`` string exactly as
    EventBridge delivers it (the original StartExecution input, JSON-encoded).
    """
    detail: dict[str, object] = {
        "executionArn": f"arn:aws:states:us-east-1:123456789012:execution:sm:{execution_name}",
        "stateMachineArn": state_machine_arn,
        "name": execution_name,
        "status": status,
    }
    if input_payload is not None:
        detail["input"] = input_payload
    return {
        "detail-type": "Step Functions Execution Status Change",
        "source": "aws.states",
        "time": "2026-09-11T01:00:00Z",
        "detail": detail,
    }


def _active_input() -> str:
    return json.dumps({"namespaceId": "ns-1", "sourceId": "src-1", "scanType": "full"})


def _document_event(status: str, input_payload: object = None) -> dict:
    return _event(
        status=status,
        input_payload=input_payload,
        state_machine_arn=DOC_STATE_MACHINE_ARN,
        execution_name="ingest-doc-1-message",
    )


class TestReaperHandler:
    @patch(f"{MODULE}._get_dao")
    def test_reaper_active_source_marks_scan_failed(self, mock_get_dao):
        """A source still in an active status (ENRICHING) is driven to SCAN_FAILED."""
        from coa_sources.database.pipeline.reaper_handler import handler

        dao = dao_double()
        dao.get.return_value = {
            "status": SourceStatus.ENRICHING,
            "updatedAt": "2026-09-11T00:59:00Z",
        }
        mock_get_dao.return_value = dao

        handler(_event(status="TIMED_OUT", input_payload=_active_input()), None)

        dao.update.assert_called_once()
        kwargs = dao.update.call_args.kwargs
        assert kwargs["key"] == {"PK": "NS#ns-1", "SK": "SRC#src-1"}
        assert kwargs["update_fields"]["status"] == SourceStatus.SCAN_FAILED
        assert "lastScanAt" in kwargs["update_fields"]
        assert "TIMED_OUT" in kwargs["update_fields"]["errorMessage"]
        assert kwargs["condition"] == (
            "attribute_exists(PK) AND #current_status = :expected_status AND #current_updated_at = :expected_updated_at"
        )
        assert kwargs["condition_names"] == {
            "#current_status": "status",
            "#current_updated_at": "updatedAt",
        }
        assert kwargs["condition_values"] == {
            ":expected_status": SourceStatus.ENRICHING,
            ":expected_updated_at": "2026-09-11T00:59:00Z",
        }
        assert "raise_on_error" not in kwargs

    @patch(f"{MODULE}._get_dao")
    def test_reaper_accepts_document_ingestion_input_keys(self, mock_get_dao):
        from coa_sources.database.pipeline.reaper_handler import handler

        dao = dao_double()
        dao.get.return_value = {"status": SourceStatus.SCANNING}
        mock_get_dao.return_value = dao
        doc_input = json.dumps({"namespace_id": "ns-doc", "doc_source_id": "doc-1"})

        with patch(f"{MODULE}._release_document_execution_slot", return_value=True) as release:
            handler(_document_event(status="ABORTED", input_payload=doc_input), None)

        release.assert_called_once_with("ingest-doc-1-message")
        assert dao.update.call_args.kwargs["key"] == {
            "PK": "NS#ns-doc",
            "SK": "SRC#doc-1",
        }
        assert dao.update.call_args.kwargs["update_fields"]["status"] == SourceStatus.SCAN_FAILED

    @patch(f"{MODULE}._get_dao")
    def test_reaper_terminal_source_no_update(self, mock_get_dao):
        """A source already in a terminal status is left untouched (idempotent)."""
        from coa_sources.database.pipeline.reaper_handler import handler

        dao = dao_double()
        dao.get.return_value = {"status": SourceStatus.COMPLETED}
        mock_get_dao.return_value = dao

        handler(_event(status="ABORTED", input_payload=_active_input()), None)

        dao.update.assert_not_called()

    @patch(f"{MODULE}._get_dao")
    def test_reaper_ignores_delayed_event_after_a_newer_source_update(self, mock_get_dao):
        """An old terminal event must not fail a newer scan with the same status."""
        from coa_sources.database.pipeline.reaper_handler import handler

        dao = dao_double()
        dao.get.return_value = {
            "status": SourceStatus.SCANNING,
            "updatedAt": "2026-09-11T01:00:01Z",
        }
        mock_get_dao.return_value = dao

        handler(_event(status="FAILED", input_payload=_active_input()), None)

        dao.update.assert_not_called()

    @patch(f"{MODULE}._get_dao")
    def test_reaper_missing_source_no_update_no_raise(self, mock_get_dao):
        """A missing source row (already deleted) is a no-op, never a raise."""
        from coa_sources.database.pipeline.reaper_handler import handler

        dao = dao_double()
        dao.get.return_value = None
        mock_get_dao.return_value = dao

        handler(_event(status="FAILED", input_payload=_active_input()), None)

        dao.update.assert_not_called()

    @patch(f"{MODULE}._get_dao")
    def test_reaper_unparseable_input_no_raise(self, mock_get_dao):
        """A malformed detail.input must be logged and ignored, never raised —
        a single bad event cannot poison the rule for subsequent ones."""
        from coa_sources.database.pipeline.reaper_handler import handler

        dao = dao_double()
        mock_get_dao.return_value = dao

        handler(_event(status="TIMED_OUT", input_payload="{not valid json"), None)

        dao.get.assert_not_called()
        dao.update.assert_not_called()

    @patch(f"{MODULE}._get_dao")
    def test_reaper_empty_input_no_raise(self, mock_get_dao):
        """A missing detail.input is a no-op (nothing to reap), never a raise."""
        from coa_sources.database.pipeline.reaper_handler import handler

        dao = dao_double()
        mock_get_dao.return_value = dao

        handler(_event(status="TIMED_OUT", input_payload=None), None)

        dao.get.assert_not_called()
        dao.update.assert_not_called()

    @patch(f"{MODULE}._get_dao")
    def test_reaper_input_missing_keys_no_update(self, mock_get_dao):
        """Parseable input that lacks namespaceId/sourceId is a no-op, never a raise."""
        from coa_sources.database.pipeline.reaper_handler import handler

        dao = dao_double()
        mock_get_dao.return_value = dao

        handler(_event(status="FAILED", input_payload=json.dumps({"scanType": "full"})), None)

        dao.get.assert_not_called()
        dao.update.assert_not_called()

    @pytest.mark.parametrize("payload", ["123", "[]", "null", '"just-a-string"'])
    @patch(f"{MODULE}._get_dao")
    def test_reaper_non_dict_json_input_no_update(self, mock_get_dao, payload):
        """Valid JSON that is not an object (number, list, null, bare string) is a
        no-op, never an AttributeError — it must not reach the .get() lookups."""
        from coa_sources.database.pipeline.reaper_handler import handler

        dao = dao_double()
        mock_get_dao.return_value = dao

        handler(_event(status="TIMED_OUT", input_payload=payload), None)

        dao.get.assert_not_called()
        dao.update.assert_not_called()

    @patch(f"{MODULE}._get_dao")
    def test_reaper_dao_get_client_error_requests_eventbridge_retry(self, mock_get_dao):
        """A transient lookup failure must not be acknowledged as success."""
        from botocore.exceptions import ClientError
        from coa_sources.database.pipeline.reaper_handler import handler

        dao = dao_double()
        dao.get.side_effect = ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
            "GetItem",
        )
        mock_get_dao.return_value = dao

        with pytest.raises(ClientError):
            handler(_event(status="TIMED_OUT", input_payload=_active_input()), None)

        dao.get.assert_called_once()
        dao.update.assert_not_called()

    @patch(f"{MODULE}._get_dao")
    def test_reaper_update_client_error_requests_eventbridge_retry(self, mock_get_dao):
        from botocore.exceptions import ClientError
        from coa_sources.database.pipeline.reaper_handler import handler

        dao = dao_double()
        dao.get.return_value = {"status": SourceStatus.SCANNING}
        dao.update.side_effect = ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
            "UpdateItem",
        )
        mock_get_dao.return_value = dao

        with pytest.raises(ClientError):
            handler(_event(status="TIMED_OUT", input_payload=_active_input()), None)

    @patch(f"{MODULE}._get_dao")
    def test_reaper_concurrent_source_change_is_a_benign_noop(self, mock_get_dao):
        from botocore.exceptions import ClientError
        from coa_sources.database.pipeline.reaper_handler import handler

        dao = dao_double()
        dao.get.return_value = {"status": SourceStatus.SCANNING}
        dao.update.side_effect = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "gone"}},
            "UpdateItem",
        )
        mock_get_dao.return_value = dao

        handler(_event(status="ABORTED", input_payload=_active_input()), None)

        dao.update.assert_called_once()


class TestDocumentAdmissionRelease:
    @patch(f"{MODULE}._get_dao")
    @patch(f"{MODULE}._release_document_execution_slot", return_value=True)
    def test_success_releases_slot_without_touching_source(self, mock_release, mock_get_dao):
        from coa_sources.database.pipeline.reaper_handler import handler

        handler(_document_event(status="SUCCEEDED"), None)

        mock_release.assert_called_once_with("ingest-doc-1-message")
        mock_get_dao.assert_not_called()

    @patch(f"{MODULE}._get_dao")
    @patch(f"{MODULE}._release_document_execution_slot", return_value=False)
    def test_duplicate_success_event_is_harmless(self, mock_release, mock_get_dao):
        from coa_sources.database.pipeline.reaper_handler import handler

        handler(_document_event(status="SUCCEEDED"), None)

        mock_release.assert_called_once_with("ingest-doc-1-message")
        mock_get_dao.assert_not_called()

    @patch(f"{MODULE}._get_dao")
    @patch(f"{MODULE}._release_document_execution_slot", return_value=True)
    def test_success_of_the_current_run_never_fails_the_source(self, mock_release, mock_get_dao):
        """A real success event carries the run's input; it must not mark the source SCAN_FAILED."""
        from coa_sources.database.pipeline.reaper_handler import handler

        payload = json.dumps({"namespace_id": "ns-1", "doc_source_id": "src-1", "run_id": "run-1"})
        handler(_document_event(status="SUCCEEDED", input_payload=payload), None)

        mock_release.assert_called_once_with("ingest-doc-1-message")
        mock_get_dao.assert_not_called()

    @patch(f"{MODULE}._get_semaphore_table")
    def test_conditional_release_failure_is_a_noop(self, mock_get_table):
        from botocore.exceptions import ClientError
        from coa_sources.database.pipeline.reaper_handler import (
            _release_document_execution_slot,
        )

        table = MagicMock()
        table.update_item.side_effect = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "gone"}},
            "UpdateItem",
        )
        mock_get_table.return_value = table

        assert _release_document_execution_slot("exec-1") is False

    @patch(f"{MODULE}._get_semaphore_table")
    def test_transient_release_failure_requests_eventbridge_retry(self, mock_get_table):
        from botocore.exceptions import ClientError
        from coa_sources.database.pipeline.reaper_handler import (
            _release_document_execution_slot,
        )

        table = MagicMock()
        table.update_item.side_effect = ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
            "UpdateItem",
        )
        mock_get_table.return_value = table

        with pytest.raises(ClientError):
            _release_document_execution_slot("exec-1")

    @patch(f"{MODULE}._get_semaphore_table")
    def test_release_removes_the_slot_acquisition_time_with_the_slot(self, mock_get_table):
        """The trigger writes both in one update; leaving the time behind would add
        an attribute to the semaphore item for every ingestion."""
        from coa_sources.database.pipeline.reaper_handler import (
            _release_document_execution_slot,
        )

        table = MagicMock()
        mock_get_table.return_value = table

        assert _release_document_execution_slot("ingest-doc-1-message") is True

        kwargs = table.update_item.call_args.kwargs
        assert kwargs["UpdateExpression"] == "DELETE #active :execution_set REMOVE #acquired"
        assert kwargs["ExpressionAttributeNames"]["#acquired"] == "acquiredAt#ingest-doc-1-message"
        assert kwargs["ExpressionAttributeValues"][":execution_set"] == {"ingest-doc-1-message"}


# Scan-job SKs: the failed execution's run, and a re-scan started after it failed.
_THIS_SCAN_JOB = "2026-11-06T01:00:00.000000Z"
_NEWER_SCAN_JOB = "2026-11-06T01:00:20.000000Z"
_KEY = {"PK": "NS#ns-1", "SK": "SRC#src-1"}


def _run_input(scan_job_sk: str) -> str:
    return json.dumps({"namespaceId": "ns-1", "sourceId": "src-1", "scanType": "full", "scanJobSK": scan_job_sk})


@pytest.fixture()
def sources() -> Iterator[tuple[Any, DynamoDBDAO]]:
    """A moto sources table behind the reaper's DAO, so its conditions are really evaluated."""
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="test-sources",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK")],
            BillingMode="PAY_PER_REQUEST",
        )
        dao = DynamoDBDAO("test-sources", region="us-east-1")
        with patch(f"{MODULE}._get_dao", return_value=dao):
            yield table, dao


def _row(table: Any) -> dict[str, Any]:
    return table.get_item(Key=_KEY)["Item"]


class TestReaperOnlyFailsItsOwnRun:
    def test_reaper_source_taken_by_newer_run_left_scanning(self, sources):
        """The failed run's execution ends after a re-scan took the source: the newer scan keeps running."""
        table, _dao = sources
        table.put_item(Item={**_KEY, "status": SourceStatus.SCANNING, "currentScanJobId": _NEWER_SCAN_JOB})

        reap(_event(status="FAILED", input_payload=_run_input(_THIS_SCAN_JOB)), None)

        assert _row(table)["status"] == SourceStatus.SCANNING

    def test_reaper_newer_run_taking_source_after_the_read_left_scanning(self, sources):
        """A re-scan that takes the source between the reaper's read and its write still wins."""
        table, dao = sources
        table.put_item(Item={**_KEY, "status": SourceStatus.SCANNING, "currentScanJobId": _NEWER_SCAN_JOB})
        read_before_the_rescan = {**_KEY, "status": SourceStatus.SCANNING, "currentScanJobId": _THIS_SCAN_JOB}

        with patch.object(dao, "get", return_value=read_before_the_rescan):
            reap(_event(status="TIMED_OUT", input_payload=_run_input(_THIS_SCAN_JOB)), None)

        assert _row(table)["status"] == SourceStatus.SCANNING

    @patch(f"{MODULE}._get_dao")
    def test_reaper_newer_run_recorded_no_write_attempted(self, mock_get_dao):
        """Read-side check: an expected skip makes no doomed write (and no failed-write warning)."""
        dao = dao_double()
        dao.get.return_value = {"status": SourceStatus.SCANNING, "currentScanJobId": _NEWER_SCAN_JOB}
        mock_get_dao.return_value = dao

        reap(_event(status="FAILED", input_payload=_run_input(_THIS_SCAN_JOB)), None)

        dao.update.assert_not_called()

    def test_reaper_own_run_still_active_marks_scan_failed(self, sources):
        table, _dao = sources
        table.put_item(Item={**_KEY, "status": SourceStatus.ENRICHING, "currentScanJobId": _THIS_SCAN_JOB})

        reap(_event(status="TIMED_OUT", input_payload=_run_input(_THIS_SCAN_JOB)), None)

        row = _row(table)
        assert row["status"] == SourceStatus.SCAN_FAILED
        assert "TIMED_OUT" in row["errorMessage"]

    def test_reaper_row_without_recorded_run_marks_scan_failed(self, sources):
        """No run recorded: not fenced, so the source is reaped."""
        table, _dao = sources
        table.put_item(Item={**_KEY, "status": SourceStatus.SCANNING})

        reap(_event(status="ABORTED", input_payload=_run_input(_THIS_SCAN_JOB)), None)

        assert _row(table)["status"] == SourceStatus.SCAN_FAILED

    @patch(f"{MODULE}._get_dao")
    def test_reaper_failed_fence_is_logged_without_raising(self, mock_get_dao, caplog):
        """A failed fence is expected and logged; any other DynamoDB error is raised for a retry
        (test_reaper_update_client_error_requests_eventbridge_retry)."""
        dao = dao_double()
        dao.get.return_value = {"status": SourceStatus.SCANNING, "currentScanJobId": _THIS_SCAN_JOB}
        dao.update.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        mock_get_dao.return_value = dao

        with caplog.at_level(logging.INFO, logger=MODULE):
            reap(_event(status="TIMED_OUT", input_payload=_run_input(_THIS_SCAN_JOB)), None)

        record = caplog.records[-1]
        assert record.levelno == logging.INFO
        assert "src-1" in record.getMessage()


_RUN = "6f1c2c1e-1d7a-4a39-9a3e-0f7c2a3b4c5d"
_NEWER_RUN = "0b2f4e8a-5c1d-4e6f-8a9b-1c2d3e4f5a6b"
_BEFORE_EVENT = "2026-09-11T00:59:00Z"
_AFTER_EVENT = "2026-09-11T01:00:05Z"


def _run_event(kind: str, status: str, run_id: str | None) -> dict:
    """A terminal event for the database scan or the document ingestion of src-1."""
    if kind == "database":
        payload: dict[str, object] = {"namespaceId": "ns-1", "sourceId": "src-1", "scanType": "full"}
        if run_id is not None:
            payload["runId"] = run_id
        return _event(status=status, input_payload=json.dumps(payload))
    payload = {"namespace_id": "ns-1", "doc_source_id": "src-1"}
    if run_id is not None:
        payload["run_id"] = run_id
    return _document_event(status=status, input_payload=json.dumps(payload))


@pytest.fixture()
def sources_table(monkeypatch):
    """The sources table in moto, so the reaper's real condition expressions run."""
    import boto3
    import coa_sources.database.pipeline.reaper_handler as mod
    from moto import mock_aws

    monkeypatch.setattr(mod, "AWS_REGION", "us-east-1")
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="test-sources",
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield table


def _put_source(table, status: str, updated_at: str, run_id: str | None) -> None:
    item = {**_KEY, "status": status, "updatedAt": updated_at}
    if run_id is not None:
        item["currentRunId"] = run_id
    table.put_item(Item=item)


def _source(table) -> dict:
    return table.get_item(Key=_KEY, ConsistentRead=True)["Item"]


@pytest.mark.parametrize("kind", ["database", "document"])
class TestRunIdentity:
    """The reaper decides whether an event is the source's current run by run ID, not by time."""

    @pytest.mark.parametrize("status", ["TIMED_OUT", "ABORTED"])
    def test_progress_written_after_the_run_ended_does_not_block_the_repair(self, sources_table, kind, status):
        from coa_sources.database.pipeline.reaper_handler import handler

        # The task kept running after the execution ended and wrote progress.
        _put_source(sources_table, SourceStatus.SCANNING_KG_BUILD, _AFTER_EVENT, _RUN)

        handler(_run_event(kind, status, _RUN), None)

        item = _source(sources_table)
        assert item["status"] == SourceStatus.SCAN_FAILED
        assert status in item["errorMessage"]

    @pytest.mark.parametrize("current", [SourceStatus.REGISTERED, SourceStatus.ENRICHING])
    def test_failed_execution_of_the_current_run_is_repaired(self, sources_table, kind, current):
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_source(sources_table, current, _AFTER_EVENT, _RUN)

        handler(_run_event(kind, "FAILED", _RUN), None)

        assert _source(sources_table)["status"] == SourceStatus.SCAN_FAILED

    def test_progress_between_read_and_write_does_not_block_the_repair(self, sources_table, kind, monkeypatch):
        import coa_sources.database.pipeline.reaper_handler as mod
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_source(sources_table, SourceStatus.SCANNING, _BEFORE_EVENT, _RUN)
        dao = mod._get_dao()
        read = dao.get

        def read_then_progress(key, **kwargs):
            snapshot = read(key, **kwargs)
            _put_source(sources_table, SourceStatus.SCANNING_KG_BUILD, _AFTER_EVENT, _RUN)
            return snapshot

        monkeypatch.setattr(dao, "get", read_then_progress)

        handler(_run_event(kind, "ABORTED", _RUN), None)

        assert _source(sources_table)["status"] == SourceStatus.SCAN_FAILED

    @pytest.mark.parametrize("status", ["TIMED_OUT", "ABORTED", "FAILED"])
    def test_late_event_of_an_earlier_run_leaves_the_rescan_running(self, sources_table, kind, status):
        from coa_sources.database.pipeline.reaper_handler import handler

        # Updated before the event time, so only the run ID tells the runs apart.
        _put_source(sources_table, SourceStatus.SCANNING, _BEFORE_EVENT, _NEWER_RUN)

        handler(_run_event(kind, status, _RUN), None)

        item = _source(sources_table)
        assert item["status"] == SourceStatus.SCANNING
        assert item["currentRunId"] == _NEWER_RUN

    def test_rescan_started_between_read_and_write_is_not_failed(self, sources_table, kind, monkeypatch):
        import coa_sources.database.pipeline.reaper_handler as mod
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_source(sources_table, SourceStatus.SCANNING, _BEFORE_EVENT, _RUN)
        dao = mod._get_dao()
        read = dao.get

        def read_then_rescan(key, **kwargs):
            snapshot = read(key, **kwargs)
            _put_source(sources_table, SourceStatus.SCANNING, _AFTER_EVENT, _NEWER_RUN)
            return snapshot

        monkeypatch.setattr(dao, "get", read_then_rescan)

        handler(_run_event(kind, "ABORTED", _RUN), None)

        item = _source(sources_table)
        assert item["status"] == SourceStatus.SCANNING
        assert item["currentRunId"] == _NEWER_RUN

    def test_duplicate_event_of_the_same_run_changes_nothing_more(self, sources_table, kind):
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_source(sources_table, SourceStatus.SCANNING, _BEFORE_EVENT, _RUN)
        handler(_run_event(kind, "TIMED_OUT", _RUN), None)
        repaired = _source(sources_table)

        handler(_run_event(kind, "TIMED_OUT", _RUN), None)

        assert _source(sources_table) == repaired

    def test_late_event_of_an_earlier_run_attempts_no_write(self, sources_table, kind, monkeypatch):
        import coa_sources.database.pipeline.reaper_handler as mod
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_source(sources_table, SourceStatus.SCANNING, _BEFORE_EVENT, _NEWER_RUN)
        update = MagicMock()
        monkeypatch.setattr(mod._get_dao(), "update", update)

        handler(_run_event(kind, "FAILED", _RUN), None)

        update.assert_not_called()

    def test_source_being_deleted_is_left_to_the_delete(self, sources_table, kind):
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_source(sources_table, SourceStatus.DELETING, _BEFORE_EVENT, _RUN)

        handler(_run_event(kind, "FAILED", _RUN), None)

        assert _source(sources_table)["status"] == SourceStatus.DELETING

    def test_event_without_a_run_id_does_not_fail_a_run_started_after_it(self, sources_table, kind):
        """An execution without a run ID ended before the source's current run started."""
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_source(sources_table, SourceStatus.SCANNING, _AFTER_EVENT, _NEWER_RUN)

        handler(_run_event(kind, "TIMED_OUT", None), None)

        assert _source(sources_table)["status"] == SourceStatus.SCANNING

    def test_event_without_a_run_id_still_repairs_the_run_it_belongs_to(self, sources_table, kind):
        """The API already wrote the run ID, but the trigger that started the run did not pass it on."""
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_source(sources_table, SourceStatus.SCANNING, _BEFORE_EVENT, _RUN)

        handler(_run_event(kind, "TIMED_OUT", None), None)

        assert _source(sources_table)["status"] == SourceStatus.SCAN_FAILED

    @pytest.mark.parametrize(
        "terminal",
        [SourceStatus.PENDING_REVIEW, SourceStatus.COMPLETED, SourceStatus.SCAN_FAILED],
    )
    def test_terminal_status_written_between_read_and_write_is_kept(self, sources_table, kind, monkeypatch, terminal):
        import coa_sources.database.pipeline.reaper_handler as mod
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_source(sources_table, SourceStatus.ENRICHING, _BEFORE_EVENT, _RUN)
        dao = mod._get_dao()
        read = dao.get

        def read_then_finish(key, **kwargs):
            snapshot = read(key, **kwargs)
            _put_source(sources_table, terminal, _AFTER_EVENT, _RUN)
            return snapshot

        monkeypatch.setattr(dao, "get", read_then_finish)

        handler(_run_event(kind, "ABORTED", _RUN), None)

        item = _source(sources_table)
        assert item["status"] == terminal
        assert "errorMessage" not in item

    def test_run_the_source_does_not_hold_is_not_repaired(self, sources_table, kind):
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_source(sources_table, SourceStatus.SCANNING, _BEFORE_EVENT, None)

        handler(_run_event(kind, "TIMED_OUT", _RUN), None)

        assert _source(sources_table)["status"] == SourceStatus.SCANNING

    def test_run_started_before_run_ids_is_repaired(self, sources_table, kind):
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_source(sources_table, SourceStatus.SCANNING, _BEFORE_EVENT, None)

        handler(_run_event(kind, "TIMED_OUT", None), None)

        assert _source(sources_table)["status"] == SourceStatus.SCAN_FAILED

    def test_run_started_before_run_ids_keeps_the_time_guard(self, sources_table, kind):
        """Without run IDs on either side, a later update still marks the event as stale."""
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_source(sources_table, SourceStatus.SCANNING, _AFTER_EVENT, None)

        handler(_run_event(kind, "TIMED_OUT", None), None)

        assert _source(sources_table)["status"] == SourceStatus.SCANNING


def test_repairable_statuses_are_the_active_statuses_a_run_holds():
    """A status a delete (or any other workflow) holds must not be failed by a scan event.

    When a new active status is added, decide here whether a scan or ingestion
    run holds it.
    """
    from coa_common.constants import SOURCE_ACTIVE_STATUSES
    from coa_sources.database.pipeline.reaper_handler import _RUN_STATUSES

    # STOPPING belongs to the run cleanup workflow, which ends it SCAN_STOPPED
    # or STOP_FAILED itself; a scan event must not fail a stop in progress.
    assert SOURCE_ACTIVE_STATUSES - {SourceStatus.DELETING, SourceStatus.STOPPING} == _RUN_STATUSES


def _fenced_document_event(status: str, generation: int = 2) -> dict:
    """A document-ingestion terminal event carrying the full run identity."""
    payload = {"namespace_id": "ns-1", "doc_source_id": "src-1", "run_id": _RUN, "ingestion_generation": generation}
    return _document_event(status=status, input_payload=json.dumps(payload))


def _put_fenced_source(table, status: str, *, generation: int = 2, cancellation: str = "NONE") -> None:
    table.put_item(
        Item={
            **_KEY,
            "status": status,
            "updatedAt": _BEFORE_EVENT,
            "currentRunId": _RUN,
            "ingestionGeneration": generation,
            "cancellationState": cancellation,
        }
    )


class TestDocumentRunFence:
    """A document run's repair is a run-fenced write, like every other write of the run."""

    @pytest.fixture(autouse=True)
    def _no_slot_release(self, monkeypatch):
        import coa_sources.database.pipeline.reaper_handler as mod

        monkeypatch.setattr(mod, "_release_document_execution_slot", lambda _name: True)

    def test_failed_run_that_still_owns_the_source_is_repaired(self, sources_table):
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_fenced_source(sources_table, SourceStatus.SCANNING)

        handler(_fenced_document_event("FAILED"), None)

        assert _source(sources_table)["status"] == SourceStatus.SCAN_FAILED

    def test_a_stop_in_progress_is_left_to_the_run_cleanup(self, sources_table):
        """A stop records REQUESTED before it aborts the execution; the abort must not fail the source."""
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_fenced_source(sources_table, SourceStatus.SCANNING, cancellation="REQUESTED")

        handler(_fenced_document_event("ABORTED"), None)

        item = _source(sources_table)
        assert item["status"] == SourceStatus.SCANNING
        assert item["cancellationState"] == "REQUESTED"

    def test_an_event_of_an_earlier_generation_changes_nothing(self, sources_table):
        from coa_sources.database.pipeline.reaper_handler import handler

        _put_fenced_source(sources_table, SourceStatus.SCANNING, generation=3)

        handler(_fenced_document_event("FAILED", generation=2), None)

        assert _source(sources_table)["status"] == SourceStatus.SCANNING
