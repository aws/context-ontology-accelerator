# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ingestion dead-letter handler against SQS and DynamoDB fakes (moto)."""

from __future__ import annotations

import json

import boto3
import pytest
from botocore.exceptions import ClientError
from coa_sources.documents.ingestion_dlq import index
from moto import mock_aws
from structlog.testing import capture_logs

_NS = "ns-1"
_SRC = "src-1"
_RUN = "0b6f8a52-7c1e-4d2a-9a51-3f1c2d4e5f60"
_KEY = {"PK": f"NS#{_NS}", "SK": f"SRC#{_SRC}"}


@pytest.fixture()
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("SOURCES_TABLE", "test-sources")
    index._sqs.cache_clear()
    index._ddb.cache_clear()
    with mock_aws():
        table = boto3.resource("dynamodb").create_table(
            TableName="test-sources",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        queue_url = boto3.client("sqs").create_queue(QueueName="doc-ingestion")["QueueUrl"]
        monkeypatch.setenv("DOC_INGESTION_QUEUE_URL", queue_url)
        yield table, queue_url
    index._sqs.cache_clear()
    index._ddb.cache_clear()


def _source(table, **fields) -> None:
    table.put_item(
        Item={
            **_KEY,
            "sourceType": "DOCUMENTS",
            "status": "REGISTERED",
            "currentRunId": _RUN,
            "ingestionGeneration": 2,
            "cancellationState": "NONE",
            **fields,
        }
    )


def _item(table) -> dict:
    return table.get_item(Key=_KEY, ConsistentRead=True)["Item"]


def _body(**fields) -> dict:
    return {"namespace_id": _NS, "doc_source_id": _SRC, "run_id": _RUN, "ingestion_generation": 2, **fields}


def _deliver(body) -> None:
    raw = body if isinstance(body, str) else json.dumps(body)
    index.handler({"Records": [{"messageId": "m-1", "body": raw}]}, None)


def _queued(queue_url) -> dict[str, int]:
    attrs = boto3.client("sqs").get_queue_attributes(
        QueueUrl=queue_url, AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesDelayed"]
    )["Attributes"]
    return {
        "visible": int(attrs["ApproximateNumberOfMessages"]),
        "delayed": int(attrs["ApproximateNumberOfMessagesDelayed"]),
    }


@pytest.mark.unit
class TestIngestionDlqHandler:
    def test_first_arrival_is_redriven_once_with_a_delay_and_the_source_is_untouched(self, aws):
        table, queue_url = aws
        _source(table)
        body = _body(extraction_config={"chunk_size": "512"})

        _deliver(body)

        assert _queued(queue_url) == {"visible": 0, "delayed": 1}, "redriven copy waits out its delay"
        assert _item(table)["status"] == "REGISTERED"

    def test_redriven_copy_keeps_the_body_and_carries_the_mark(self, aws, monkeypatch):
        table, _ = aws
        _source(table)
        sent = []
        monkeypatch.setattr(index._sqs(), "send_message", lambda **kw: sent.append(kw))

        _deliver(_body(extraction_config={"chunk_size": "512"}, dlq_redrive_count=0))

        assert len(sent) == 1
        assert sent[0]["DelaySeconds"] == 60
        assert json.loads(sent[0]["MessageBody"]) == _body(extraction_config={"chunk_size": "512"}, dlq_redrive_count=1)

    def test_second_arrival_fails_the_still_registered_source(self, aws):
        table, queue_url = aws
        _source(table)

        _deliver(_body(dlq_redrive_count=1))

        item = _item(table)
        assert item["status"] == "SCAN_FAILED"
        assert "retry the scan" in item["errorMessage"]
        assert item["updatedAt"].endswith("Z")
        assert "currentRunId" not in item, "a stray duplicate delivery cannot register an execution"
        assert item["ingestionGeneration"] == 2, "a rescan still finds the generation it advances from"
        assert _queued(queue_url) == {"visible": 0, "delayed": 0}

    @pytest.mark.parametrize(
        "fields",
        [
            {"currentExecutionArn": "arn:aws:states:us-east-1:123456789012:execution:sm:run"},
            {"status": "SCANNING_KG_BUILD"},
            {"status": "COMPLETED"},
            {"cancellationState": "REQUESTED"},
        ],
        ids=["execution-started", "running", "finished", "stop-requested"],
    )
    def test_a_source_that_moved_on_is_left_alone(self, aws, fields):
        table, _ = aws
        _source(table, **fields)
        before = _item(table)

        _deliver(_body(dlq_redrive_count=1))

        assert _item(table) == before

    def test_a_deleted_source_is_not_recreated(self, aws):
        table, _ = aws

        _deliver(_body(dlq_redrive_count=1))

        assert "Item" not in table.get_item(Key=_KEY)

    @pytest.mark.parametrize(
        "fields",
        [{"currentRunId": "11111111-2222-4333-8444-555555555555"}, {"ingestionGeneration": 3}],
        ids=["newer-run", "newer-generation"],
    )
    def test_an_old_message_cannot_fail_a_newer_run(self, aws, fields):
        table, _ = aws
        _source(table, **fields)

        _deliver(_body(dlq_redrive_count=1))

        assert _item(table)["status"] == "REGISTERED"

    def test_a_legacy_message_fails_only_a_source_without_a_run(self, aws):
        table, _ = aws
        legacy = {"namespace_id": _NS, "doc_source_id": _SRC, "dlq_redrive_count": 1}

        _source(table)
        _deliver(legacy)
        assert _item(table)["status"] == "REGISTERED", "the source has a run the legacy message does not name"

        table.delete_item(Key=_KEY)
        table.put_item(Item={**_KEY, "sourceType": "DOCUMENTS", "status": "REGISTERED"})
        _deliver(legacy)
        assert _item(table)["status"] == "SCAN_FAILED"

    @pytest.mark.parametrize("mark", ["0", False], ids=["string-zero", "boolean-false"])
    def test_a_non_integer_mark_fails_rather_than_redriving_again(self, aws, mark):
        table, queue_url = aws
        _source(table)

        _deliver(_body(dlq_redrive_count=mark))

        assert _item(table)["status"] == "SCAN_FAILED"
        assert _queued(queue_url) == {"visible": 0, "delayed": 0}

    @pytest.mark.parametrize(
        "body",
        [
            "not json",
            json.dumps(["a list"]),
            json.dumps({"doc_source_id": _SRC}),
            json.dumps({"namespace_id": "", "doc_source_id": _SRC}),
            json.dumps(_body(ingestion_generation="2")),
            json.dumps({"namespace_id": _NS, "doc_source_id": _SRC, "run_id": _RUN}),
        ],
        ids=["unparseable", "not-an-object", "missing-namespace", "empty-namespace", "string-generation", "half-run"],
    )
    def test_malformed_messages_are_dropped_without_side_effects(self, aws, body):
        table, queue_url = aws
        _source(table)

        _deliver(body)

        assert _item(table)["status"] == "REGISTERED"
        assert _queued(queue_url) == {"visible": 0, "delayed": 0}

    def test_a_dynamodb_error_other_than_the_condition_is_raised_for_retry(self, aws, monkeypatch):
        monkeypatch.setenv("SOURCES_TABLE", "missing-table")

        with capture_logs() as logs, pytest.raises(ClientError):
            _deliver(_body(dlq_redrive_count=1))

        failures = [e for e in logs if e["event"] == "ingestion_dlq_recovery_failed"]
        assert failures, "a persistent fault names the stuck source"
        assert (failures[0]["namespace_id"], failures[0]["doc_source_id"], failures[0]["run_id"]) == (_NS, _SRC, _RUN)
