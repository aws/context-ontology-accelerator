# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The admission semaphore against a DynamoDB fake (moto), not a MagicMock.

The MagicMock tests in ``test_index.py`` pin the expressions; these check that
DynamoDB accepts them and that the item does what the code expects of it: the
cap holds, a duplicate delivery finds its own slot, both release paths remove a
slot together with its acquisition time, and the item does not grow.
"""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

os.environ.setdefault("STATE_MACHINE_ARN", "arn:aws:states:us-east-1:123456789012:stateMachine:test")
os.environ.setdefault("SOURCES_TABLE", "test-sources")
os.environ.setdefault("INGESTION_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123456789012/test-ingestion")
os.environ.setdefault("MAX_ACTIVE_EXECUTIONS", "2")
os.environ.setdefault("ADMISSION_RETRY_DELAY_SECONDS", "60")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

from coa_common.constants import (  # noqa: E402
    DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR,
    DOC_INGESTION_SEMAPHORE_PK,
    DOC_INGESTION_SEMAPHORE_SK,
)
from coa_sources.documents.trigger import index  # noqa: E402

_KEY = {"PK": DOC_INGESTION_SEMAPHORE_PK, "SK": DOC_INGESTION_SEMAPHORE_SK}
_NOW = 1_800_000_000


@pytest.fixture()
def table(monkeypatch):
    monkeypatch.setenv("SOURCES_TABLE", "test-sources")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    with mock_aws():
        created = boto3.resource("dynamodb", region_name="us-east-1").create_table(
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
        import coa_sources.database.pipeline.reaper_handler as reaper

        monkeypatch.setattr(index, "_semaphore_table", created)
        monkeypatch.setattr(reaper, "_semaphore_table", created)
        yield created


def _item(table) -> dict:
    return table.get_item(Key=_KEY, ConsistentRead=True).get("Item", {})


def _not_started() -> MagicMock:
    sfn = MagicMock()
    sfn.describe_execution.side_effect = ClientError(
        {"Error": {"Code": "ExecutionDoesNotExist", "Message": "no such execution"}},
        "DescribeExecution",
    )
    return sfn


@pytest.mark.unit
class TestSemaphoreOnDynamoDB:
    def test_the_cap_holds_and_a_duplicate_finds_its_own_slot(self, table):
        running = MagicMock()
        running.describe_execution.return_value = {"status": "RUNNING"}

        with patch.object(index.time, "time", return_value=_NOW), patch.object(index, "sfn_client", running):
            assert index._acquire_execution_slot("ingest-a") == "acquired"
            assert index._acquire_execution_slot("ingest-b") == "acquired"
            assert index._acquire_execution_slot("ingest-a") == "held"
            assert index._acquire_execution_slot("ingest-c") == "full"

        item = _item(table)
        assert item[DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR] == {"ingest-a", "ingest-b"}
        assert item["acquiredAt#ingest-a"] == _NOW
        assert "acquiredAt#ingest-c" not in item

    def test_both_release_paths_leave_nothing_behind(self, table):
        from coa_sources.database.pipeline.reaper_handler import _release_document_execution_slot

        with patch.object(index.time, "time", return_value=_NOW):
            index._acquire_execution_slot("ingest-a")
            index._acquire_execution_slot("ingest-b")

        assert index._release_execution_slot("ingest-a") is True
        assert _release_document_execution_slot("ingest-b") is True
        assert index._release_execution_slot("ingest-a") is False
        assert _release_document_execution_slot("ingest-b") is False

        # DynamoDB drops a string set once its last member is deleted.
        assert _item(table) == _KEY

    def test_a_slot_not_started_yet_is_kept_until_the_grace_period_ends(self, table):
        with patch.object(index.time, "time", return_value=_NOW):
            index._acquire_execution_slot("ingest-a")
            index._acquire_execution_slot("ingest-b")

        with patch.object(index, "sfn_client", _not_started()):
            with patch.object(index.time, "time", return_value=_NOW + index._ORPHAN_SLOT_GRACE_SECONDS - 1):
                assert index._acquire_execution_slot("ingest-c") == "full"
            assert _item(table)[DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR] == {"ingest-a", "ingest-b"}

            with patch.object(index.time, "time", return_value=_NOW + index._ORPHAN_SLOT_GRACE_SECONDS):
                assert index._acquire_execution_slot("ingest-c") == "acquired"

        item = _item(table)
        assert item[DOC_INGESTION_ACTIVE_EXECUTIONS_ATTR] == {"ingest-c"}
        assert sorted(k for k in item if k.startswith("acquiredAt#")) == ["acquiredAt#ingest-c"]
