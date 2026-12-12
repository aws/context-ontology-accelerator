# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the ingestion trigger Lambda."""

from __future__ import annotations

import json
import os
import re
import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from coa_common.constants import DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR

os.environ.setdefault("STATE_MACHINE_ARN", "arn:aws:states:us-east-1:123456789012:stateMachine:test")
os.environ.setdefault(
    "BEDROCK_MODEL_ARN",
    "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
)
os.environ.setdefault("SOURCES_TABLE", "test-sources")
os.environ.setdefault("INGESTION_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123456789012/test-ingestion")
os.environ.setdefault("MAX_ACTIVE_EXECUTIONS", "2")
os.environ.setdefault("ADMISSION_RETRY_DELAY_SECONDS", "60")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("SOURCES_TABLE", "test-sources")

from coa_sources.documents.trigger import index


def _make_record(body: dict | str, message_id: str = "msg-001") -> dict:
    return {
        "messageId": message_id,
        "body": json.dumps(body) if isinstance(body, dict) else body,
    }


def _make_event(*records: dict) -> dict:
    return {"Records": list(records)}


_RUN_ID = "4a7c45c7-a837-4d4d-85c9-e2edc4c52f03"

_VALID_BODY = {
    "namespace_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    "doc_source_id": "ds-1",
    "run_id": _RUN_ID,
    "ingestion_generation": 3,
    "s3_prefixes": ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa/raw/ds-1/"],
    "namespace_language": "en",
}

_LEGACY_BODY = {k: v for k, v in _VALID_BODY.items() if k not in ("run_id", "ingestion_generation")}


def _client_error(code: str, message: str = "x") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "Op")


@pytest.fixture(autouse=True)
def mock_ddb():
    """Every test gets a DynamoDB client double; none may reach the network."""
    with patch.object(index, "ddb_client") as ddb:
        yield ddb


@pytest.fixture(autouse=True)
def semaphore_table(monkeypatch):
    """Keep unit tests local and make every normal acquisition succeed."""
    table = MagicMock()
    monkeypatch.setattr(index, "_semaphore_table", table)
    yield table
    index._semaphore_table = None


@pytest.mark.unit
class TestHandlerValidMessage:
    @patch.object(index, "sfn_client")
    def test_starts_execution_for_valid_message(self, mock_sfn):
        index.handler(_make_event(_make_record(_VALID_BODY)), None)
        mock_sfn.start_execution.assert_called_once()
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        assert call_input["namespace_id"] == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        assert "extraction_config" in call_input
        assert call_input["extraction_config"]["extraction_mode"] == "continuous"
        assert call_input["extraction_config"]["use_batch_inference"] == "true"

    @patch.object(index, "sfn_client")
    def test_forwards_the_run_id(self, mock_sfn):
        # The reaper compares it with the source's current run.
        body = {**_VALID_BODY, "run_id": "6f1c2c1e-1d7a-4a39-9a3e-0f7c2a3b4c5d"}
        index.handler(_make_event(_make_record(body)), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        assert call_input["run_id"] == "6f1c2c1e-1d7a-4a39-9a3e-0f7c2a3b4c5d"

    @patch.object(index, "sfn_client")
    def test_processes_multiple_records(self, mock_sfn):
        body2 = {**_VALID_BODY, "doc_source_id": "ds-2"}
        index.handler(_make_event(_make_record(_VALID_BODY), _make_record(body2)), None)
        assert mock_sfn.start_execution.call_count == 2


@pytest.mark.unit
class TestHandlerMalformedMessage:
    @patch.object(index, "sfn_client")
    def test_drops_message_missing_namespace_id(self, mock_sfn):
        body = {"doc_source_id": "ds-1"}
        index.handler(_make_event(_make_record(body)), None)
        mock_sfn.start_execution.assert_not_called()

    @patch.object(index, "sfn_client")
    def test_drops_message_missing_doc_source_id(self, mock_sfn):
        body = {"namespace_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}
        index.handler(_make_event(_make_record(body)), None)
        mock_sfn.start_execution.assert_not_called()

    @patch.object(index, "sfn_client")
    def test_drops_invalid_json(self, mock_sfn):
        record = _make_record("not-json")
        index.handler(_make_event(record), None)
        mock_sfn.start_execution.assert_not_called()

    @patch.object(index, "sfn_client")
    def test_continues_after_malformed_message(self, mock_sfn):
        """A malformed message should not prevent processing of subsequent valid ones."""
        bad = _make_record({"namespace_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}, "bad-msg")
        good = _make_record(_VALID_BODY, "good-msg")
        index.handler(_make_event(bad, good), None)
        mock_sfn.start_execution.assert_called_once()

    @patch.object(index, "sfn_client")
    def test_missing_prefix_is_forwarded_for_task_validation(self, mock_sfn):
        """The trigger cannot infer bucket ownership; preprocessing rejects unsafe input."""
        body = {
            "namespace_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "doc_source_id": "ds-1",
            "namespace_language": "en",
        }
        index.handler(_make_event(_make_record(body)), None)
        mock_sfn.start_execution.assert_called_once()
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        assert "s3_prefixes" not in call_input or call_input.get("s3_prefixes") in (None, [])

    @patch.object(index, "sfn_client")
    def test_multiple_prefixes_passed_through(self, mock_sfn):
        """Multiple prefixes should be forwarded to Step Functions as-is."""
        body = {
            **_VALID_BODY,
            "s3_prefixes": ["reports/2024/", "reports/2025/"],
        }
        index.handler(_make_event(_make_record(body)), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        assert call_input["s3_prefixes"] == ["reports/2024/", "reports/2025/"]


@pytest.mark.unit
class TestHandlerTransientErrors:
    @patch.object(index, "sfn_client")
    def test_ignores_duplicate_execution_and_releases_new_slot(self, mock_sfn, semaphore_table):
        mock_sfn.start_execution.side_effect = ClientError(
            {"Error": {"Code": "ExecutionAlreadyExists", "Message": "Already exists"}},
            "StartExecution",
        )
        # The duplicate's execution has already ended, so the slot this delivery
        # freshly acquired has no future terminal event and is released here.
        mock_sfn.describe_execution.return_value = {"status": "SUCCEEDED"}
        index.handler(_make_event(_make_record(_VALID_BODY)), None)

        assert semaphore_table.update_item.call_count == 2
        release = semaphore_table.update_item.call_args_list[1].kwargs
        # The set member and its acquisition time go in the same update.
        assert release["UpdateExpression"] == "DELETE #active :execution_set REMOVE #acquired"
        name = index._execution_name(_VALID_BODY["doc_source_id"], _RUN_ID)
        assert release["ExpressionAttributeNames"]["#acquired"] == f"acquiredAt#{name}"

    @patch.object(index, "sfn_client")
    def test_reraises_client_error_and_releases_new_slot(self, mock_sfn, semaphore_table):
        mock_sfn.start_execution.side_effect = ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
            "StartExecution",
        )
        with pytest.raises(ClientError):
            index.handler(_make_event(_make_record(_VALID_BODY)), None)

        assert semaphore_table.update_item.call_count == 2
        assert semaphore_table.update_item.call_args_list[1].kwargs["UpdateExpression"].startswith("DELETE")

    @patch.object(index, "sfn_client")
    def test_reraises_unexpected_error_without_releasing_ambiguous_start(self, mock_sfn, semaphore_table):
        mock_sfn.start_execution.side_effect = RuntimeError("unexpected")
        with pytest.raises(RuntimeError):
            index.handler(_make_event(_make_record(_VALID_BODY)), None)

        # A transport failure can arrive after Step Functions accepted the
        # execution. Its terminal event owns release in that ambiguous case.
        assert semaphore_table.update_item.call_count == 1


@pytest.mark.unit
class TestAdmissionControl:
    @staticmethod
    def _conditional_failure() -> ClientError:
        return ClientError(
            {
                "Error": {
                    "Code": "ConditionalCheckFailedException",
                    "Message": "capacity or duplicate",
                }
            },
            "UpdateItem",
        )

    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_full_capacity_requeues_with_same_execution_name(
        self,
        mock_sfn,
        mock_sqs,
        semaphore_table,
    ):
        semaphore_table.update_item.side_effect = self._conditional_failure()
        semaphore_table.get_item.return_value = {"Item": {DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR: {"other-1", "other-2"}}}

        index.handler(_make_event(_make_record(_VALID_BODY, "original-message")), None)

        mock_sfn.start_execution.assert_not_called()
        mock_sqs.send_message.assert_called_once()
        sent = mock_sqs.send_message.call_args.kwargs
        assert sent["QueueUrl"] == index._INGESTION_QUEUE_URL
        assert sent["DelaySeconds"] == 60
        deferred_body = json.loads(sent["MessageBody"])
        expected_name = index._execution_name(_VALID_BODY["doc_source_id"], _RUN_ID)
        # The deferred copy carries the run, which names the execution.
        assert (deferred_body["run_id"], deferred_body["ingestion_generation"]) == (_RUN_ID, 3)

        # The new SQS message gets a new message ID, but carries the same run
        # and therefore the same execution, so it cannot consume a second slot.
        semaphore_table.reset_mock()
        semaphore_table.update_item.side_effect = self._conditional_failure()
        semaphore_table.get_item.return_value = {"Item": {DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR: {expected_name}}}
        index.handler(_make_event(_make_record(deferred_body, "deferred-message")), None)
        assert mock_sfn.start_execution.call_args.kwargs["name"] == expected_name

    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_full_capacity_deferral_keeps_the_dlq_redrive_mark(self, mock_sfn, mock_sqs, semaphore_table):
        # The DLQ handler fails the source on a second dead-lettering only if the mark survives deferral.
        semaphore_table.update_item.side_effect = self._conditional_failure()
        semaphore_table.get_item.return_value = {"Item": {DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR: {"other-1", "other-2"}}}

        index.handler(_make_event(_make_record({**_VALID_BODY, "dlq_redrive_count": 1}, "redriven-message")), None)

        mock_sfn.start_execution.assert_not_called()
        assert json.loads(mock_sqs.send_message.call_args.kwargs["MessageBody"])["dlq_redrive_count"] == 1

    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_full_capacity_deferral_keeps_the_ontology_guide(self, mock_sfn, mock_sqs, semaphore_table):
        # The deferred copy is already flattened, so its next delivery has no nested guide to read.
        body = {
            **_VALID_BODY,
            "extraction_config": {"ontology_guide": {"ontology_s3_uri": "ns1/raw/u1/o.ttl", "authority": "strict"}},
        }
        semaphore_table.update_item.side_effect = self._conditional_failure()
        semaphore_table.get_item.return_value = {"Item": {DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR: {"other-1", "other-2"}}}

        index.handler(_make_event(_make_record(body, "original-message")), None)

        mock_sfn.start_execution.assert_not_called()
        deferred_body = json.loads(mock_sqs.send_message.call_args.kwargs["MessageBody"])
        assert deferred_body["extraction_config"]["ontology_s3_uri"] == "ns1/raw/u1/o.ttl"
        assert deferred_body["extraction_config"]["ontology_authority"] == "strict"

        semaphore_table.reset_mock()
        semaphore_table.update_item.side_effect = None
        index.handler(_make_event(_make_record(deferred_body, "deferred-message")), None)

        ec = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])["extraction_config"]
        assert ec["ontology_s3_uri"] == "ns1/raw/u1/o.ttl"
        assert ec["ontology_authority"] == "strict"
        assert "ontology_guide" not in ec

    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_full_capacity_deferral_of_unguided_message_stays_unguided(self, mock_sfn, mock_sqs, semaphore_table):
        semaphore_table.update_item.side_effect = self._conditional_failure()
        semaphore_table.get_item.return_value = {"Item": {DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR: {"other-1", "other-2"}}}

        index.handler(_make_event(_make_record(_VALID_BODY, "original-message")), None)
        deferred_body = json.loads(mock_sqs.send_message.call_args.kwargs["MessageBody"])

        semaphore_table.reset_mock()
        semaphore_table.update_item.side_effect = None
        index.handler(_make_event(_make_record(deferred_body, "deferred-message")), None)

        ec = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])["extraction_config"]
        assert ec["ontology_s3_uri"] == ""
        assert ec["ontology_authority"] == ""

    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_held_slot_retries_start_instead_of_deferring(
        self,
        mock_sfn,
        mock_sqs,
        semaphore_table,
    ):
        execution_name = index._execution_name(_VALID_BODY["doc_source_id"], _RUN_ID)
        semaphore_table.update_item.side_effect = self._conditional_failure()
        semaphore_table.get_item.return_value = {"Item": {DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR: {execution_name}}}

        index.handler(_make_event(_make_record(_VALID_BODY, "same-message")), None)

        mock_sfn.start_execution.assert_called_once()
        assert mock_sfn.start_execution.call_args.kwargs["name"] == execution_name
        mock_sqs.send_message.assert_not_called()

    @pytest.mark.parametrize("error_code", ["ExecutionAlreadyExists", "ThrottlingException"])
    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_a_start_error_on_a_held_slot_leaves_the_slot_held(self, mock_sfn, mock_sqs, error_code, semaphore_table):
        """A redelivery that finds its slot held must not free a running execution's slot."""
        execution_name = index._execution_name(_VALID_BODY["doc_source_id"], _RUN_ID)
        semaphore_table.update_item.side_effect = self._conditional_failure()
        semaphore_table.get_item.return_value = {"Item": {DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR: {execution_name}}}
        mock_sfn.start_execution.side_effect = ClientError(
            {"Error": {"Code": error_code, "Message": "x"}},
            "StartExecution",
        )

        event = _make_event(_make_record(_VALID_BODY, "same-message"))
        if error_code == "ExecutionAlreadyExists":
            index.handler(event, None)
        else:
            with pytest.raises(ClientError):
                index.handler(event, None)

        # The only write is the failed acquisition; no release follows.
        assert semaphore_table.update_item.call_count == 1

    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_a_sibling_start_keeps_a_freshly_acquired_slot_for_a_running_execution(
        self, mock_sfn, mock_sqs, semaphore_table
    ):
        """A concurrent sibling delivery of the same run started the execution.

        This delivery freshly acquired the slot (acquire succeeds), but by the
        time it calls StartExecution the sibling -- which found the slot held --
        has already started the execution, so StartExecution returns
        ExecutionAlreadyExists and the execution is RUNNING. The running
        execution is backed by this very slot, so it must NOT be released here;
        its terminal event will. Releasing it would drop the count below a
        running execution and admit one over the cap.
        """
        mock_sfn.start_execution.side_effect = ClientError(
            {"Error": {"Code": "ExecutionAlreadyExists", "Message": "x"}},
            "StartExecution",
        )
        mock_sfn.describe_execution.return_value = {"status": "RUNNING"}

        index.handler(_make_event(_make_record(_VALID_BODY, "duplicate-delivery")), None)

        execution_name = index._execution_name(_VALID_BODY["doc_source_id"], _RUN_ID)
        mock_sfn.describe_execution.assert_called_once_with(executionArn=index._execution_arn(execution_name))
        # Only the acquisition write; the running execution's slot is kept.
        assert semaphore_table.update_item.call_count == 1

    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_already_exists_with_describe_error_keeps_the_acquired_slot(self, mock_sfn, mock_sqs, semaphore_table):
        """An uncertain describe must not release the freshly acquired slot.

        This delivery freshly acquired the slot, StartExecution returned
        ExecutionAlreadyExists, but describe_execution fails (e.g. throttling or
        ExecutionDoesNotExist). _execution_has_ended returns False on any error,
        so the slot is left in place for the trigger's reconciliation rather than
        released. Letting the error propagate would fail the SQS batch and loop;
        treating an uncertain describe as ended would admit one over the cap.
        """
        mock_sfn.start_execution.side_effect = ClientError(
            {"Error": {"Code": "ExecutionAlreadyExists", "Message": "x"}},
            "StartExecution",
        )
        mock_sfn.describe_execution.side_effect = ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
            "DescribeExecution",
        )

        # The handler must not raise: the start error is handled and the describe
        # error is swallowed by _execution_has_ended.
        index.handler(_make_event(_make_record(_VALID_BODY, "duplicate-delivery")), None)

        execution_name = index._execution_name(_VALID_BODY["doc_source_id"], _RUN_ID)
        mock_sfn.describe_execution.assert_called_once_with(executionArn=index._execution_arn(execution_name))
        # Only the acquisition write; the uncertain slot is kept, not released.
        assert semaphore_table.update_item.call_count == 1

    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_a_registration_error_after_the_start_leaves_the_slot_held(
        self, mock_sfn, mock_sqs, semaphore_table, mock_ddb
    ):
        """Once the execution exists its terminal event releases the slot, so a later error must not."""
        mock_sfn.start_execution.return_value = {"executionArn": _EXECUTION_ARN}
        mock_ddb.update_item.side_effect = _client_error("ProvisionedThroughputExceededException")

        with pytest.raises(ClientError):
            index.handler(_make_event(_make_record(_VALID_BODY)), None)

        # The only semaphore write is the acquisition; no release follows.
        assert semaphore_table.update_item.call_count == 1

    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_full_capacity_prunes_terminal_slot_and_starts(
        self,
        mock_sfn,
        mock_sqs,
        semaphore_table,
    ):
        stale_name = "ingest-stale-message"
        semaphore_table.update_item.side_effect = [
            self._conditional_failure(),
            {},
            {},
        ]
        semaphore_table.get_item.return_value = {"Item": {DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR: {stale_name}}}
        mock_sfn.describe_execution.return_value = {"status": "SUCCEEDED"}

        index.handler(_make_event(_make_record(_VALID_BODY, "waiting-message")), None)

        mock_sfn.describe_execution.assert_called_once_with(executionArn=index._execution_arn(stale_name))
        mock_sfn.start_execution.assert_called_once()
        mock_sqs.send_message.assert_not_called()
        assert semaphore_table.update_item.call_args_list[1].kwargs["UpdateExpression"].startswith("DELETE")

    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_reconciliation_error_keeps_uncertain_slot_and_defers(
        self,
        mock_sfn,
        mock_sqs,
        semaphore_table,
    ):
        semaphore_table.update_item.side_effect = self._conditional_failure()
        semaphore_table.get_item.return_value = {"Item": {DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR: {"ingest-running"}}}
        mock_sfn.describe_execution.side_effect = ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
            "DescribeExecution",
        )

        index.handler(_make_event(_make_record(_VALID_BODY)), None)

        mock_sfn.start_execution.assert_not_called()
        mock_sqs.send_message.assert_called_once()

    @patch.object(index, "sfn_client")
    def test_acquisition_records_when_the_slot_was_taken(self, mock_sfn, semaphore_table):
        with patch.object(index.time, "time", return_value=1_800_000_000.5):
            index.handler(_make_event(_make_record(_VALID_BODY, "timed-message")), None)

        acquire = semaphore_table.update_item.call_args_list[0].kwargs
        name = index._execution_name(_VALID_BODY["doc_source_id"], _RUN_ID)
        assert acquire["UpdateExpression"] == "ADD #active :execution_set SET #acquired = :now"
        assert acquire["ExpressionAttributeNames"]["#acquired"] == f"acquiredAt#{name}"
        assert acquire["ExpressionAttributeValues"][":now"] == 1_800_000_000

    @pytest.mark.parametrize("age_seconds", [0, 1, 299])
    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_a_young_slot_whose_execution_does_not_exist_yet_is_kept(
        self,
        mock_sfn,
        mock_sqs,
        semaphore_table,
        age_seconds,
    ):
        """The owner has taken the slot and not called StartExecution yet.

        Releasing it would let this delivery take the place while the owner goes on
        to start: one execution more than the cap.
        """
        now = 1_800_000_000
        semaphore_table.update_item.side_effect = self._conditional_failure()
        semaphore_table.get_item.return_value = {
            "Item": {
                DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR: {"ingest-owner"},
                # boto3's resource layer returns DynamoDB numbers as Decimal.
                "acquiredAt#ingest-owner": Decimal(now - age_seconds),
            }
        }
        mock_sfn.describe_execution.side_effect = ClientError(
            {"Error": {"Code": "ExecutionDoesNotExist", "Message": "no such execution"}},
            "DescribeExecution",
        )

        with patch.object(index.time, "time", return_value=now):
            index.handler(_make_event(_make_record(_VALID_BODY, "waiting-message")), None)

        # Only the failed acquisition: no release of the owner's slot.
        assert semaphore_table.update_item.call_count == 1
        mock_sfn.start_execution.assert_not_called()
        mock_sqs.send_message.assert_called_once()

    @pytest.mark.parametrize("acquired_at", [1_800_000_000 - 300, 1_800_000_000 - 86_400, None])
    @patch.object(index, "sqs_client")
    @patch.object(index, "sfn_client")
    def test_an_old_or_untimed_slot_whose_execution_does_not_exist_is_released(
        self,
        mock_sfn,
        mock_sqs,
        semaphore_table,
        acquired_at,
    ):
        """At or past the grace period, or taken before times were recorded."""
        now = 1_800_000_000
        item = {DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR: {"ingest-leaked"}}
        if acquired_at is not None:
            item["acquiredAt#ingest-leaked"] = Decimal(acquired_at)
        semaphore_table.update_item.side_effect = [self._conditional_failure(), {}, {}]
        semaphore_table.get_item.return_value = {"Item": item}
        mock_sfn.describe_execution.side_effect = ClientError(
            {"Error": {"Code": "ExecutionDoesNotExist", "Message": "no such execution"}},
            "DescribeExecution",
        )

        with patch.object(index.time, "time", return_value=now):
            index.handler(_make_event(_make_record(_VALID_BODY, "waiting-message")), None)

        release = semaphore_table.update_item.call_args_list[1].kwargs
        assert release["ExpressionAttributeValues"][":execution_set"] == {"ingest-leaked"}
        assert release["ExpressionAttributeNames"]["#acquired"] == "acquiredAt#ingest-leaked"
        mock_sfn.start_execution.assert_called_once()
        mock_sqs.send_message.assert_not_called()

    def test_duplicate_release_is_a_noop(self, semaphore_table):
        semaphore_table.update_item.side_effect = self._conditional_failure()

        assert index._release_execution_slot("already-gone") is False

    def test_release_propagates_transient_dynamodb_failure(self, semaphore_table):
        semaphore_table.update_item.side_effect = ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
            "UpdateItem",
        )

        with pytest.raises(ClientError):
            index._release_execution_slot("exec-1")


@pytest.mark.unit
class TestExtractionConfigNormalization:
    @patch.object(index, "sfn_client")
    def test_defaults_applied_when_no_config(self, mock_sfn):
        index.handler(_make_event(_make_record(_VALID_BODY)), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        ec = call_input["extraction_config"]
        assert ec["extraction_mode"] == "continuous"
        assert ec["use_batch_inference"] == "true"
        assert ec["enable_versioning"] == "true"
        assert ec["enable_proposition_extraction"] == "true"
        assert ec["delete_prev_versions"] == "false"
        assert ec["bedrock_model_arn"].startswith("arn:aws:bedrock:")

    @patch.object(index, "sfn_client")
    def test_partial_override_merges_with_defaults(self, mock_sfn):
        body = {**_VALID_BODY, "extraction_config": {"extraction_mode": "separated"}}
        index.handler(_make_event(_make_record(body)), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        ec = call_input["extraction_config"]
        assert ec["extraction_mode"] == "separated"
        assert ec["use_batch_inference"] == "true"
        assert ec["enable_versioning"] == "true"

    @patch.object(index, "sfn_client")
    def test_full_override(self, mock_sfn):
        body = {
            **_VALID_BODY,
            "extraction_config": {
                "extraction_mode": "separated",
                "use_batch_inference": False,
                "enable_versioning": False,
                "enable_proposition_extraction": False,
                "delete_prev_versions": True,
            },
        }
        index.handler(_make_event(_make_record(body)), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        ec = call_input["extraction_config"]
        assert ec["extraction_mode"] == "separated"
        assert ec["enable_versioning"] == "false"
        assert ec["enable_proposition_extraction"] == "false"
        assert ec["delete_prev_versions"] == "true"

    @patch.object(index, "sfn_client")
    def test_none_values_ignored(self, mock_sfn):
        body = {**_VALID_BODY, "extraction_config": {"extraction_mode": None}}
        index.handler(_make_event(_make_record(body)), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        assert call_input["extraction_config"]["extraction_mode"] == "continuous"

    @patch.object(index, "sfn_client")
    def test_new_extraction_config_fields_stringified_correctly(self, mock_sfn):
        """list → JSON string, int → str, bool → lower — Step Functions
        container-override JsonPath cannot inline non-string types.
        """
        body = {
            **_VALID_BODY,
            "extraction_config": {
                "preferred_entity_classifications": ["Policy", "Claim", "Loss Ratio"],
                "enable_table_extraction": True,
                "chunk_size": 1024,
                "chunk_overlap": 50,
            },
        }
        index.handler(_make_event(_make_record(body)), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        ec = call_input["extraction_config"]
        assert ec["preferred_entity_classifications"] == '["Policy", "Claim", "Loss Ratio"]'
        assert json.loads(ec["preferred_entity_classifications"]) == ["Policy", "Claim", "Loss Ratio"]
        assert ec["enable_table_extraction"] == "true"
        assert ec["chunk_size"] == "1024"
        assert ec["chunk_overlap"] == "50"

    @patch.object(index, "sfn_client")
    def test_new_extraction_config_defaults(self, mock_sfn):
        """Empty preferred list defaults to "[]" and integers default to "0"
        so the state-machine JsonPath expressions never see a missing key.
        """
        index.handler(_make_event(_make_record(_VALID_BODY)), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        ec = call_input["extraction_config"]
        assert ec["preferred_entity_classifications"] == "[]"
        assert ec["enable_table_extraction"] == "false"
        assert ec["chunk_size"] == "0"
        assert ec["chunk_overlap"] == "0"

    @patch.object(index, "sfn_client")
    def test_ontology_guide_flattened_to_scalar_keys(self, mock_sfn):
        """The nested ontologyGuide is flattened to always-present scalar
        ontology_s3_uri/ontology_authority keys — a Step Functions
        container-override JsonPath resolves a scalar leaf but FAILS on an
        absent nested path."""
        body = {
            **_VALID_BODY,
            "extraction_config": {
                "ontology_guide": {"ontology_s3_uri": "ns1/raw/u1/o.ttl", "authority": "strict"},
            },
        }
        index.handler(_make_event(_make_record(body)), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        ec = call_input["extraction_config"]
        assert ec["ontology_s3_uri"] == "ns1/raw/u1/o.ttl"
        assert ec["ontology_authority"] == "strict"
        assert "ontology_guide" not in ec

    @patch.object(index, "sfn_client")
    def test_no_ontology_guide_yields_empty_scalar_keys(self, mock_sfn):
        """No ontologyGuide at all must still produce both keys — empty
        string, not an absent key — so the flat SFN JsonPath never misses."""
        index.handler(_make_event(_make_record(_VALID_BODY)), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        ec = call_input["extraction_config"]
        assert ec["ontology_s3_uri"] == ""
        assert ec["ontology_authority"] == ""

    @patch.object(index, "sfn_client")
    def test_ontology_guide_null_yields_empty_scalar_keys(self, mock_sfn):
        """An explicit ``null`` ontologyGuide (not merely absent) must not
        crash the ``.pop(...) or {}`` fallback."""
        body = {**_VALID_BODY, "extraction_config": {"ontology_guide": None}}
        index.handler(_make_event(_make_record(body)), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        ec = call_input["extraction_config"]
        assert ec["ontology_s3_uri"] == ""
        assert ec["ontology_authority"] == ""


class TestStringifyConfigValue:
    """Direct unit tests for the extracted _stringify_config_value helper."""

    def test_bool_checked_before_int(self):
        # isinstance(True, int) is True, so bool MUST be handled first —
        # otherwise True would stringify to "1" instead of "true".
        assert index._stringify_config_value(True) == "true"
        assert index._stringify_config_value(False) == "false"

    def test_list_json_encoded(self):
        assert index._stringify_config_value(["A", "B"]) == '["A", "B"]'

    def test_int_stringified(self):
        assert index._stringify_config_value(1024) == "1024"
        assert index._stringify_config_value(0) == "0"

    def test_whole_number_float_stringified_as_int(self):
        # Rescan round-trips the stored config through the Smithy model, so
        # chunk_size/chunk_overlap arrive as floats; ECS env values must be
        # strings and the container parses them with int().
        assert index._stringify_config_value(0.0) == "0"
        assert index._stringify_config_value(1024.0) == "1024"

    def test_fractional_float_stringified(self):
        assert index._stringify_config_value(0.5) == "0.5"

    def test_string_and_other_passthrough(self):
        assert index._stringify_config_value("already") == "already"
        assert index._stringify_config_value(None) is None


def _legacy_body() -> dict:
    return {k: v for k, v in _VALID_BODY.items() if k != "namespace_language"}


def _ns_dao(item=None, error=None):
    dao = MagicMock()
    if error is not None:
        dao.get.side_effect = error
    else:
        dao.get.return_value = item
    return dao


@pytest.mark.unit
class TestNamespaceLanguage:
    @pytest.mark.parametrize("snapshot", ["ja", "", "ja_JP"])
    @patch.object(index, "_NAMESPACES_TABLE", "namespaces")
    @patch.object(index, "DynamoDBDAO")
    @patch.object(index, "sfn_client")
    def test_present_snapshot_is_forwarded_without_reading_the_namespace(self, mock_sfn, mock_dao_cls, snapshot):
        # An invalid or empty snapshot is forwarded unchanged for the KG-build task
        # to reject; it is never re-resolved here (the namespace would answer "en").
        mock_dao_cls.return_value = _ns_dao({"language": "en"})
        index.handler(_make_event(_make_record({**_VALID_BODY, "namespace_language": snapshot})), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        assert call_input["namespace_language"] == snapshot
        mock_dao_cls.assert_not_called()

    @pytest.mark.parametrize(("item", "expected"), [({"language": "ja"}, "ja"), ({}, "en")])
    @patch.object(index, "_NAMESPACES_TABLE", "namespaces")
    @patch.object(index, "DynamoDBDAO")
    @patch.object(index, "sfn_client")
    def test_pre_snapshot_message_resolves_once_from_the_namespace(self, mock_sfn, mock_dao_cls, item, expected):
        mock_dao_cls.return_value = _ns_dao({"PK": "NS#x", "SK": "METADATA", **item})
        index.handler(_make_event(_make_record(_legacy_body())), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        assert call_input["namespace_language"] == expected
        mock_dao_cls.return_value.get.assert_called_once_with(
            {"PK": "NS#aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "SK": "METADATA"}
        )

    @pytest.mark.parametrize("item", [None, {"language": "ja_JP"}])
    @patch.object(index, "_NAMESPACES_TABLE", "namespaces")
    @patch.object(index, "DynamoDBDAO")
    @patch.object(index, "sfn_client")
    def test_unresolvable_namespace_forwards_empty_not_english(self, mock_sfn, mock_dao_cls, item):
        # Missing namespace or unsupported stored value: the KG-build task
        # fails the source (SCAN_FAILED) instead of defaulting to English.
        mock_dao_cls.return_value = _ns_dao(item)
        index.handler(_make_event(_make_record(_legacy_body())), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        assert call_input["namespace_language"] == ""

    @patch.object(index, "_NAMESPACES_TABLE", "namespaces")
    @patch.object(index, "DynamoDBDAO")
    @patch.object(index, "sfn_client")
    def test_null_snapshot_is_forwarded_as_empty_without_reading_the_namespace(self, mock_sfn, mock_dao_cls):
        # A message carrying the key, even as null, is forwarded as "" for the
        # KG-build task to reject, never resolved here (the namespace would answer "ja").
        mock_dao_cls.return_value = _ns_dao({"language": "ja"})
        index.handler(_make_event(_make_record({**_VALID_BODY, "namespace_language": None})), None)
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        assert call_input["namespace_language"] == ""
        mock_dao_cls.assert_not_called()

    @patch.object(index, "_NAMESPACES_TABLE", "")
    @patch.object(index, "DynamoDBDAO")
    @patch.object(index, "sfn_client")
    def test_pre_snapshot_message_without_namespaces_table_forwards_empty(self, mock_sfn, mock_dao_cls):
        # Misconfigured trigger: the execution still starts, and the KG-build
        # task fails the source instead of building it in English.
        index.handler(_make_event(_make_record(_legacy_body())), None)
        mock_sfn.start_execution.assert_called_once()
        call_input = json.loads(mock_sfn.start_execution.call_args.kwargs["input"])
        assert call_input["namespace_language"] == ""
        mock_dao_cls.assert_not_called()

    @patch.object(index, "_NAMESPACES_TABLE", "namespaces")
    @patch.object(index, "DynamoDBDAO")
    @patch.object(index, "sfn_client")
    def test_namespace_read_error_is_retried_not_defaulted(self, mock_sfn, mock_dao_cls):
        error = ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "GetItem")
        mock_dao_cls.return_value = _ns_dao(error=error)
        with pytest.raises(ClientError):
            index.handler(_make_event(_make_record(_legacy_body())), None)
        mock_sfn.start_execution.assert_not_called()


# Derived from the ARN the module actually loaded: another test module may set
# STATE_MACHINE_ARN first, and setdefault above then keeps that value.
_EXECUTION_NAME = index._execution_name("ds-1", _RUN_ID)
_EXECUTION_ARN = index._STATE_MACHINE_ARN.replace(":stateMachine:", ":execution:", 1) + f":{_EXECUTION_NAME}"


@pytest.mark.unit
class TestExactRunExecution:
    """Exact execution: one execution per run, registered under the run fence."""

    @patch.object(index, "sfn_client")
    def test_execution_is_named_after_the_run(self, mock_sfn, mock_ddb):
        mock_sfn.start_execution.return_value = {"executionArn": _EXECUTION_ARN}

        index.handler(_make_event(_make_record(_VALID_BODY)), None)

        kwargs = mock_sfn.start_execution.call_args.kwargs
        assert kwargs["name"] == _EXECUTION_NAME
        call_input = json.loads(kwargs["input"])
        assert call_input["run_id"] == _RUN_ID
        assert call_input["ingestion_generation"] == 3

    @patch.object(index, "sfn_client")
    def test_execution_arn_is_registered_under_the_run_fence(self, mock_sfn, mock_ddb):
        mock_sfn.start_execution.return_value = {"executionArn": _EXECUTION_ARN}

        index.handler(_make_event(_make_record(_VALID_BODY)), None)

        update = mock_ddb.update_item.call_args.kwargs
        assert update["Key"] == {
            "PK": {"S": "NS#aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"},
            "SK": {"S": "SRC#ds-1"},
        }
        assert update["UpdateExpression"] == "SET #execution = :execution"
        assert update["ConditionExpression"] == "#run = :run AND #generation = :generation AND #cancel = :none"
        assert update["ExpressionAttributeNames"]["#execution"] == "currentExecutionArn"
        assert update["ExpressionAttributeValues"] == {
            ":run": {"S": _RUN_ID},
            ":generation": {"N": "3"},
            ":none": {"S": "NONE"},
            ":execution": {"S": _EXECUTION_ARN},
        }
        mock_sfn.stop_execution.assert_not_called()

    @patch.object(index, "sfn_client")
    def test_redelivery_reuses_the_existing_execution(self, mock_sfn, mock_ddb):
        mock_sfn.start_execution.side_effect = _client_error("ExecutionAlreadyExists")

        index.handler(_make_event(_make_record(_VALID_BODY)), None)

        values = mock_ddb.update_item.call_args.kwargs["ExpressionAttributeValues"]
        assert values[":execution"] == {"S": _EXECUTION_ARN}
        mock_sfn.stop_execution.assert_not_called()

    @patch.object(index, "sfn_client")
    def test_superseded_run_stops_the_execution_it_started(self, mock_sfn, mock_ddb):
        mock_sfn.start_execution.return_value = {"executionArn": _EXECUTION_ARN}
        mock_ddb.update_item.side_effect = _client_error("ConditionalCheckFailedException")

        index.handler(_make_event(_make_record(_VALID_BODY)), None)

        mock_sfn.stop_execution.assert_called_once()
        assert mock_sfn.stop_execution.call_args.kwargs["executionArn"] == _EXECUTION_ARN

    @patch.object(index, "sfn_client")
    def test_redelivered_message_of_a_superseded_run_stops_the_derived_execution(self, mock_sfn, mock_ddb):
        # The first delivery started the execution and then crashed before
        # registering it; meanwhile a rescan took the source.
        mock_sfn.start_execution.side_effect = _client_error("ExecutionAlreadyExists")
        mock_ddb.update_item.side_effect = _client_error("ConditionalCheckFailedException")

        index.handler(_make_event(_make_record(_VALID_BODY)), None)

        assert mock_sfn.stop_execution.call_args.kwargs["executionArn"] == _EXECUTION_ARN

    @patch.object(index, "sfn_client")
    def test_start_execution_fault_is_retried_by_sqs_without_registration(self, mock_sfn, mock_ddb):
        mock_sfn.start_execution.side_effect = _client_error("ThrottlingException")

        with pytest.raises(ClientError):
            index.handler(_make_event(_make_record(_VALID_BODY)), None)

        mock_ddb.update_item.assert_not_called()

    @pytest.mark.parametrize(
        ("code", "message"),
        [("ExecutionDoesNotExist", "gone"), ("ValidationException", "Execution is not running")],
    )
    @patch.object(index, "sfn_client")
    def test_superseded_execution_already_ended_counts_as_stopped(self, mock_sfn, mock_ddb, code, message):
        mock_sfn.start_execution.return_value = {"executionArn": _EXECUTION_ARN}
        mock_ddb.update_item.side_effect = _client_error("ConditionalCheckFailedException")
        mock_sfn.stop_execution.side_effect = _client_error(code, message)

        index.handler(_make_event(_make_record(_VALID_BODY)), None)

        mock_sfn.stop_execution.assert_called_once()

    @patch.object(index, "sfn_client")
    def test_superseded_execution_stop_failure_is_retried_by_sqs(self, mock_sfn, mock_ddb):
        mock_sfn.start_execution.return_value = {"executionArn": _EXECUTION_ARN}
        mock_ddb.update_item.side_effect = _client_error("ConditionalCheckFailedException")
        mock_sfn.stop_execution.side_effect = _client_error("ThrottlingException")

        with pytest.raises(ClientError):
            index.handler(_make_event(_make_record(_VALID_BODY)), None)

    @patch.object(index, "sfn_client")
    def test_registration_fault_is_retried_by_sqs(self, mock_sfn, mock_ddb):
        mock_sfn.start_execution.return_value = {"executionArn": _EXECUTION_ARN}
        mock_ddb.update_item.side_effect = _client_error("ProvisionedThroughputExceededException")

        with pytest.raises(ClientError):
            index.handler(_make_event(_make_record(_VALID_BODY)), None)
        mock_sfn.stop_execution.assert_not_called()

    @pytest.mark.parametrize(
        "override",
        [
            {"run_id": "not-a-uuid"},
            {"run_id": _RUN_ID.upper()},
            {"run_id": 7},
            {"ingestion_generation": 0},
            {"ingestion_generation": "3"},
            {"ingestion_generation": True},
            {"ingestion_generation": None},
            {"run_id": None},
        ],
    )
    @patch.object(index, "sfn_client")
    def test_malformed_run_identity_is_dropped(self, mock_sfn, mock_ddb, override):
        body = {**_VALID_BODY, **override}

        index.handler(_make_event(_make_record(body)), None)

        mock_sfn.start_execution.assert_not_called()
        mock_ddb.update_item.assert_not_called()


@pytest.mark.unit
class TestLegacyMessageAdoption:
    """A message queued before run IDs adopts UUIDv5(message ID), generation 1."""

    _EXPECTED_RUN = str(
        uuid.uuid5(uuid.NAMESPACE_URL, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa:ds-1:legacy-msg"),
    )

    @patch.object(index, "sfn_client")
    def test_adopts_a_deterministic_run_for_the_message(self, mock_sfn, mock_ddb):
        mock_sfn.start_execution.return_value = {"executionArn": _EXECUTION_ARN}

        index.handler(_make_event(_make_record(_LEGACY_BODY, "legacy-msg")), None)

        adopt = mock_ddb.update_item.call_args_list[0].kwargs
        assert adopt["ExpressionAttributeValues"][":run"] == {"S": self._EXPECTED_RUN}
        assert adopt["ExpressionAttributeValues"][":one"] == {"N": "1"}
        # Only a REGISTERED document source with no other run can be adopted.
        assert "#status = :registered" in adopt["ConditionExpression"]
        assert "#source_type = :documents" in adopt["ConditionExpression"]
        assert "attribute_not_exists(#run)" in adopt["ConditionExpression"]
        kwargs = mock_sfn.start_execution.call_args.kwargs
        assert kwargs["name"] == index._execution_name("ds-1", self._EXPECTED_RUN)
        assert json.loads(kwargs["input"])["ingestion_generation"] == 1
        # The adopted run is then registered under the same run fence as any other.
        register = mock_ddb.update_item.call_args_list[1].kwargs
        assert register["ConditionExpression"] == "#run = :run AND #generation = :generation AND #cancel = :none"
        assert register["ExpressionAttributeValues"][":run"] == {"S": self._EXPECTED_RUN}
        assert register["ExpressionAttributeValues"][":generation"] == {"N": "1"}

    @patch.object(index, "sfn_client")
    def test_redelivered_legacy_message_adopts_the_same_run(self, mock_sfn, mock_ddb):
        mock_sfn.start_execution.return_value = {"executionArn": _EXECUTION_ARN}

        for _ in range(2):
            index.handler(_make_event(_make_record(_LEGACY_BODY, "legacy-msg")), None)

        names = [c.kwargs["name"] for c in mock_sfn.start_execution.call_args_list]
        assert names == [index._execution_name("ds-1", self._EXPECTED_RUN)] * 2

    @patch.object(index, "sfn_client")
    def test_superseded_legacy_message_is_dropped(self, mock_sfn, mock_ddb):
        mock_ddb.update_item.side_effect = _client_error("ConditionalCheckFailedException")

        index.handler(_make_event(_make_record(_LEGACY_BODY, "legacy-msg")), None)

        mock_sfn.start_execution.assert_not_called()

    @patch.object(index, "sfn_client")
    def test_adoption_fault_is_retried_by_sqs(self, mock_sfn, mock_ddb):
        mock_ddb.update_item.side_effect = _client_error("InternalServerError")

        with pytest.raises(ClientError):
            index.handler(_make_event(_make_record(_LEGACY_BODY, "legacy-msg")), None)
        mock_sfn.start_execution.assert_not_called()


def test_execution_arn_derivation_matches_start_execution_shape(monkeypatch):
    machine = "arn:aws:states:ap-northeast-1:111122223333:stateMachine:coa-ingest"
    monkeypatch.setattr(index, "_STATE_MACHINE_ARN", machine)
    arn = index._execution_arn(_EXECUTION_NAME)
    assert arn == f"arn:aws:states:ap-northeast-1:111122223333:execution:coa-ingest:{_EXECUTION_NAME}"


@pytest.mark.unit
class TestExecutionNaming:
    """The execution name is what makes a running ingestion findable.

    Without it Step Functions assigns a UUID with nothing tying it to the source,
    which left an ingestion impossible to stop: the API had no way to know which
    execution belonged to which source.
    """

    @patch.object(index, "sfn_client")
    def test_execution_is_named_after_the_source(self, mock_sfn):
        index.handler(_make_event(_make_record(_VALID_BODY)), None)
        name = mock_sfn.start_execution.call_args.kwargs["name"]
        # The prefix is the contract the stop handler matches on.
        assert name.startswith("ingest-ds-1-")

    @patch.object(index, "sfn_client")
    def test_duplicate_deliveries_get_the_same_name(self, mock_sfn):
        event = _make_event(_make_record(_VALID_BODY, "same-message"))
        index.handler(event, None)
        index.handler(event, None)

        names = [c.kwargs["name"] for c in mock_sfn.start_execution.call_args_list]
        assert names[0] == names[1]

    @patch.object(index, "sfn_client")
    def test_repeat_ingestions_of_one_source_get_distinct_names(self, mock_sfn):
        # A repeat ingestion (a rescan) is a new run.
        rescan = {**_VALID_BODY, "run_id": "9d1e0c2a-6b1f-4c1e-9a55-2f7d3c0b8e41", "ingestion_generation": 4}
        index.handler(_make_event(_make_record(_VALID_BODY, "first-message")), None)
        index.handler(_make_event(_make_record(rescan, "second-message")), None)

        names = [c.kwargs["name"] for c in mock_sfn.start_execution.call_args_list]
        assert names[0] != names[1]

    @pytest.mark.parametrize(
        "carried",
        [
            "ingest-ds-2-abc",  # another source's name
            "ingest-ds-1-a b",  # a character Step Functions rejects
            "ingest-ds-1-" + "a" * 69,  # 81 characters
            123,
        ],
    )
    @patch.object(index, "sfn_client")
    def test_a_carried_execution_name_is_ignored(self, mock_sfn, carried):
        """The name comes from the run alone; a name carried by an older deferred copy is not used."""
        body = {**_VALID_BODY, "_coa_execution_name": carried}
        index.handler(_make_event(_make_record(body, "the-message")), None)

        name = mock_sfn.start_execution.call_args.kwargs["name"]
        assert name == index._execution_name(_VALID_BODY["doc_source_id"], _RUN_ID)

    @patch.object(index, "sfn_client")
    def test_the_name_only_uses_characters_step_functions_allows(self, mock_sfn):
        index.handler(_make_event(_make_record(_VALID_BODY)), None)
        name = mock_sfn.start_execution.call_args.kwargs["name"]
        assert re.fullmatch(r"[A-Za-z0-9_-]+", name), name
        assert len(name) <= 80, name
