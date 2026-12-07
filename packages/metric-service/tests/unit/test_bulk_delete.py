# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for bulk delete metrics handler.

These mock main's store, so they delete through ``view=metrics``, the v0.3.11 path that reaches it alone; deletes of
every kind run on the local engine in ``test_metric_view_model``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics import metric_grant
from coa_metrics.metric_grant import MetricGrant

LEGACY = {"view": "metrics"}

pytestmark = pytest.mark.unit


class TestBulkDeleteByNames:
    """Tests for delete by explicit name list."""

    @patch("coa_metrics.api.bulk_delete_metrics._get_opensearch")
    @patch("coa_metrics.api.bulk_delete_metrics._get_neptune")
    def test_deletes_existing_metrics(self, mock_neptune, mock_opensearch):
        from coa_metrics.api.bulk_delete_metrics import handler

        neptune = MagicMock()
        neptune.delete_metric.return_value = True
        mock_neptune.return_value = neptune

        event = {
            "pathParameters": {"namespaceId": "ns-1"},
            "queryStringParameters": LEGACY,
            "body": json.dumps({"names": ["metric_a", "metric_b", "metric_c"]}),
        }
        result = handler(event, None)

        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["deleted"] == 3
        assert "notFound" not in body

    @patch("coa_metrics.api.bulk_delete_metrics._get_opensearch")
    @patch("coa_metrics.api.bulk_delete_metrics._get_neptune")
    def test_reports_not_found(self, mock_neptune, mock_opensearch):
        from coa_metrics.api.bulk_delete_metrics import handler

        neptune = MagicMock()
        neptune.delete_metric.side_effect = [True, False, True]
        mock_neptune.return_value = neptune

        event = {
            "pathParameters": {"namespaceId": "ns-1"},
            "queryStringParameters": LEGACY,
            "body": json.dumps({"names": ["exists_1", "missing", "exists_2"]}),
        }
        result = handler(event, None)

        body = json.loads(result["body"])
        assert body["deleted"] == 2
        assert body["notFound"] == ["missing"]


class TestBulkDeleteByFilter:
    """Tests for delete by filter criteria."""

    @patch("coa_metrics.api.bulk_delete_metrics._get_opensearch")
    @patch("coa_metrics.api.bulk_delete_metrics._get_neptune")
    def test_deletes_by_name_prefix(self, mock_neptune, mock_opensearch):
        from coa_metrics.api.bulk_delete_metrics import handler

        neptune = MagicMock()
        metric_a = MagicMock()
        metric_a.name = "bulk_001"
        metric_b = MagicMock()
        metric_b.name = "bulk_002"
        metric_c = MagicMock()
        metric_c.name = "other_001"
        neptune.list_metrics.return_value = [metric_a, metric_b, metric_c]
        neptune.delete_metric.return_value = True
        mock_neptune.return_value = neptune

        event = {
            "pathParameters": {"namespaceId": "ns-1"},
            "queryStringParameters": LEGACY,
            "body": json.dumps({"filter": {"namePrefix": "bulk_"}}),
        }
        result = handler(event, None)

        body = json.loads(result["body"])
        assert body["deleted"] == 2  # only bulk_ prefix matches

    def test_rejects_empty_filter(self):
        from coa_metrics.api.bulk_delete_metrics import handler

        event = {
            "pathParameters": {"namespaceId": "ns-1"},
            "queryStringParameters": LEGACY,
            "body": json.dumps({"filter": {}}),
        }
        result = handler(event, None)

        assert result["statusCode"] == 400


class TestBulkDeleteAll:
    @pytest.mark.parametrize(
        "record",
        [None, {}, {"status": "ACTIVE"}, {"status": "ARCHIVED"}, {"status": "DELETE_FAILED"}, {"status": "DELETING"}],
    )
    def test_direct_delete_requires_durable_deleting_state(self, record, monkeypatch):
        from coa_common.dao import DynamoDBDAO
        from coa_metrics.api import bulk_delete_metrics

        monkeypatch.setenv("NAMESPACES_TABLE", "namespaces")
        monkeypatch.setattr(DynamoDBDAO, "__init__", lambda *_args, **_kwargs: None)
        read = MagicMock(return_value=record)
        monkeypatch.setattr(DynamoDBDAO, "get", read)
        neptune = MagicMock()
        neptune.delete_all_metrics_for_namespace.return_value = 5
        monkeypatch.setattr(bulk_delete_metrics, "_get_neptune", lambda: neptune)
        monkeypatch.setattr(bulk_delete_metrics, "_get_opensearch", MagicMock())
        event = {"pathParameters": {"namespaceId": "test-ns"}, "body": json.dumps({"deleteAll": True})}
        result = bulk_delete_metrics.handler(event, None)
        read.assert_called_once_with({"PK": "NS#test-ns", "SK": "METADATA"}, consistent_read=True)
        if record == {"status": "DELETING"}:
            assert result["statusCode"] == 200 and json.loads(result["body"]) == {"deleted": 5}
            neptune.drop_namespace_graph.assert_called_once_with("test-ns")
        else:
            assert result["statusCode"] == 403
            assert not neptune.mock_calls


class TestBulkDeleteValidation:
    """Tests for input validation."""

    def test_rejects_both_names_and_filter(self):
        from coa_metrics.api.bulk_delete_metrics import handler

        event = {
            "pathParameters": {"namespaceId": "ns-1"},
            "queryStringParameters": LEGACY,
            "body": json.dumps({"names": ["a"], "filter": {"namePrefix": "b"}}),
        }
        result = handler(event, None)

        assert result["statusCode"] == 400

    def test_rejects_names_and_delete_all(self):
        from coa_metrics.api.bulk_delete_metrics import handler

        event = {
            "pathParameters": {"namespaceId": "ns-1"},
            "queryStringParameters": LEGACY,
            "body": json.dumps({"names": ["a"], "deleteAll": True}),
        }
        result = handler(event, None)

        assert result["statusCode"] == 400
        body = json.loads(result["body"])
        assert "mutually exclusive" in body["message"]

    def test_rejects_filter_and_delete_all(self):
        from coa_metrics.api.bulk_delete_metrics import handler

        event = {
            "pathParameters": {"namespaceId": "ns-1"},
            "queryStringParameters": LEGACY,
            "body": json.dumps({"filter": {"namePrefix": "x"}, "deleteAll": True}),
        }
        result = handler(event, None)

        assert result["statusCode"] == 400

    def test_rejects_empty_body(self):
        from coa_metrics.api.bulk_delete_metrics import handler

        event = {
            "pathParameters": {"namespaceId": "ns-1"},
            "queryStringParameters": LEGACY,
            "body": json.dumps({}),
        }
        result = handler(event, None)

        assert result["statusCode"] == 400


class TestBulkDeleteReportsWhatHappened:
    """A legacy delete that fails is a failure, never a missing metric, and each name counts once."""

    @staticmethod
    def _send(body: dict, neptune: MagicMock, api: bool = False) -> dict:
        from coa_metrics.api.bulk_delete_metrics import handler

        event = {"pathParameters": {"namespaceId": "ns-1"}, "queryStringParameters": LEGACY, "body": json.dumps(body)}
        if api:
            event["requestContext"] = {"authorizer": {"principalId": "caller", "email": "caller@example.com"}}
        with (
            patch("coa_metrics.api.bulk_delete_metrics._get_neptune", return_value=neptune),
            patch("coa_metrics.api.bulk_delete_metrics._get_opensearch", return_value=MagicMock()),
        ):
            return handler(event, None)

    def test_a_failed_legacy_delete_is_not_reported_not_found(self) -> None:
        neptune = MagicMock()
        neptune.delete_metric.side_effect = [True, RuntimeError("Neptune timed out")]
        result = self._send({"names": ["kept_going", "failed_one"]}, neptune)
        assert result["statusCode"] == 503
        assert "notFound" not in json.loads(result["body"])

    def test_a_name_listed_twice_counts_once(self) -> None:
        neptune = MagicMock()
        neptune.delete_metric.return_value = True
        result = self._send({"names": ["revenue", "revenue"]}, neptune)
        assert json.loads(result["body"])["deleted"] == 1
        neptune.delete_metric.assert_called_once_with("ns-1", "revenue")

    @staticmethod
    def _two_stored(neptune: MagicMock) -> None:
        stored = [SimpleNamespace(name=n, data_source_id="ds", source_table="t") for n in ("kept_going", "failed_one")]
        neptune.list_metrics.return_value = stored
        neptune.get_metrics_bulk.return_value = stored
        neptune.delete_metric.side_effect = [True, RuntimeError("Neptune timed out")]

    def test_a_failed_legacy_delete_in_a_filtered_delete_answers_503(self) -> None:
        neptune = MagicMock()
        self._two_stored(neptune)
        result = self._send({"filter": {"dataSourceId": "ds"}}, neptune, api=True)
        assert result["statusCode"] == 503, result

    def test_a_failed_legacy_delete_in_a_grant_scoped_delete_all_answers_503(self) -> None:
        neptune = MagicMock()
        self._two_stored(neptune)
        grant = MetricGrant(
            surface="BulkDeleteMetrics", namespace="ns-1", allowed=frozenset({"kept_going", "failed_one"}), strict=True
        )
        with patch.object(metric_grant, "for_caller", return_value=grant):
            result = self._send({"deleteAll": True}, neptune, api=True)
        assert result["statusCode"] == 503, result

    def test_a_failed_delete_all_answers_503(self) -> None:
        neptune = MagicMock()
        neptune.list_metric_names.return_value = ["revenue"]
        neptune.delete_metrics_named.side_effect = RuntimeError("Neptune timed out")
        result = self._send({"deleteAll": True}, neptune, api=True)
        assert result["statusCode"] == 503
