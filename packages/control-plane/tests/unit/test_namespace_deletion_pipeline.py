# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the namespace deletion Step Functions pipeline Lambda tasks."""

from __future__ import annotations

import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from coa_common.constants import RESOURCE_PREFIX
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def env_vars(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("SOURCES_API_FN_NAME", f"{RESOURCE_PREFIX}-dev-sources-api")
    monkeypatch.setenv("METRIC_API_FN_NAME", f"{RESOURCE_PREFIX}-dev-metric-api")
    monkeypatch.setenv("NAMESPACES_TABLE", "test-namespaces")


@pytest.fixture(autouse=True)
def reset_singletons():
    yield
    import coa_control_plane.namespace.deletion_pipeline.delete_metrics as dm
    import coa_control_plane.namespace.deletion_pipeline.delete_platform as dp
    import coa_control_plane.namespace.deletion_pipeline.delete_sources as ds
    import coa_control_plane.namespace.deletion_pipeline.mark_failed as mf

    ds._lambda_client = None
    ds._ns_dao = None
    dm._lambda_client = None
    mf._ns_dao = None
    dp._ns_dao = None


def _lambda_payload(status_code: int, body: dict) -> dict:
    return {
        "Payload": MagicMock(read=lambda: json.dumps({"statusCode": status_code, "body": json.dumps(body)}).encode())
    }


@pytest.mark.usefixtures("sources_table")
class TestDeleteSources:
    @pytest.fixture(autouse=True)
    def ns_record(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        dao = MagicMock()
        dao.get.return_value = {"PK": "NS#ns-123", "SK": "METADATA", "status": "DELETING"}
        with patch.object(delete_sources, "_get_ns_dao", return_value=dao):
            yield dao

    @pytest.mark.parametrize("record", [{"status": "ACTIVE"}, {"status": "ARCHIVED"}, None])
    def test_a_namespace_not_deleting_is_left_alone(self, ns_record, record):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        ns_record.get.return_value = record
        mock_client = MagicMock()

        with (
            patch.object(delete_sources, "_get_lambda_client", return_value=mock_client),
            patch.object(delete_sources, "delete_graphrag_indexes") as mock_graphrag,
            pytest.raises(RuntimeError, match="not DELETING"),
        ):
            delete_sources.handler({"namespaceId": "ns-123"}, None)

        assert ns_record.get.call_args.kwargs == {"consistent_read": True}
        mock_client.invoke.assert_not_called()
        mock_graphrag.assert_not_called()

    def test_deletes_all_sources_across_pages(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        mock_client = MagicMock()
        mock_client.invoke.side_effect = [
            _lambda_payload(200, {"items": [{"sourceId": "src-1"}], "nextToken": "page2"}),
            _lambda_payload(200, {"sourceId": "src-1"}),
            _lambda_payload(200, {"items": [{"sourceId": "src-2"}]}),
            _lambda_payload(200, {"sourceId": "src-2"}),
        ]

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client):
            result = delete_sources.handler({"namespaceId": "ns-123"}, None)

        assert result["sourcesDeleted"] == 2
        assert mock_client.invoke.call_count == 4

    def test_no_sources_returns_zero(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        mock_client = MagicMock()
        mock_client.invoke.return_value = _lambda_payload(200, {"items": []})

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client):
            result = delete_sources.handler({"namespaceId": "ns-123"}, None)

        assert result["sourcesDeleted"] == 0

    def test_delete_404_is_treated_as_success(self):
        """A source deleted by a concurrent request (race) must not fail the step."""
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        mock_client = MagicMock()
        mock_client.invoke.side_effect = [
            _lambda_payload(200, {"items": [{"sourceId": "src-1"}]}),
            _lambda_payload(404, {"error": "not found"}),
        ]

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client):
            result = delete_sources.handler({"namespaceId": "ns-123"}, None)

        assert result["sourcesDeleted"] == 1

    def test_delete_failure_raises(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        mock_client = MagicMock()
        mock_client.invoke.side_effect = [
            _lambda_payload(200, {"items": [{"sourceId": "src-1"}]}),
            _lambda_payload(500, {"error": "boom"}),
        ]

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client), pytest.raises(RuntimeError):
            delete_sources.handler({"namespaceId": "ns-123"}, None)

    def test_lambda_function_error_raises(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        mock_client = MagicMock()
        mock_client.invoke.return_value = {
            "Payload": MagicMock(read=lambda: json.dumps({"errorMessage": "boom"}).encode()),
            "FunctionError": "Unhandled",
        }

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client), pytest.raises(RuntimeError):
            delete_sources.handler({"namespaceId": "ns-123"}, None)

    def test_deletes_the_namespace_rows_no_source_delete_removes(self, sources_table):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        mock_client = MagicMock()
        mock_client.invoke.return_value = _lambda_payload(200, {"items": []})

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client):
            delete_sources.handler({"namespaceId": "ns-123"}, None)

        assert _source_table_keys(sources_table) == _OTHER_NAMESPACE_ROWS

    def test_rerun_with_the_namespace_rows_already_gone_succeeds(self, sources_table):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        mock_client = MagicMock()
        mock_client.invoke.return_value = _lambda_payload(200, {"items": []})

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client):
            delete_sources.handler({"namespaceId": "ns-123"}, None)
            result = delete_sources.handler({"namespaceId": "ns-123"}, None)

        assert result["sourcesDeleted"] == 0
        assert _source_table_keys(sources_table) == _OTHER_NAMESPACE_ROWS

    def test_failed_source_delete_keeps_the_namespace_rows(self, sources_table):
        from coa_control_plane.namespace.deletion_pipeline import delete_sources

        before = _source_table_keys(sources_table)
        mock_client = MagicMock()
        mock_client.invoke.side_effect = [
            _lambda_payload(200, {"items": [{"sourceId": "src-1"}]}),
            _lambda_payload(500, {"error": "boom"}),
        ]

        with patch.object(delete_sources, "_get_lambda_client", return_value=mock_client), pytest.raises(RuntimeError):
            delete_sources.handler({"namespaceId": "ns-123"}, None)

        assert _source_table_keys(sources_table) == before


_OTHER_NAMESPACE_ROWS = {
    ("NS#ns-other", "XSRC_LOCK"),
    ("SECRETDEST#ns-other", "secret-a"),
}


@pytest.fixture
def sources_table(monkeypatch):
    from moto import mock_aws

    monkeypatch.setenv("SOURCES_TABLE", "test-sources")
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="test-sources",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        rows = {("NS#ns-123", "XSRC_LOCK"), *_OTHER_NAMESPACE_ROWS}
        # More than one BatchWriteItem's worth of bindings.
        rows |= {("SECRETDEST#ns-123", f"secret-{i:02d}") for i in range(30)}
        for pk, sk in rows:
            table.put_item(Item={"PK": pk, "SK": sk})
        yield table


def _source_table_keys(table) -> set[tuple[str, str]]:
    return {(item["PK"], item["SK"]) for item in table.scan()["Items"]}


class TestDeleteMetrics:
    def test_bulk_deletes_all_with_delete_all_flag(self):
        """Uses deleteAll: true for authoritative namespace-scoped deletion."""
        from coa_control_plane.namespace.deletion_pipeline import delete_metrics

        mock_client = MagicMock()
        mock_client.invoke.return_value = _lambda_payload(200, {"deleted": 5})

        with patch.object(delete_metrics, "_get_lambda_client", return_value=mock_client):
            result = delete_metrics.handler({"namespaceId": "ns-123"}, None)

        assert result == {"metricsDeleted": 5}
        assert mock_client.invoke.call_count == 1  # single bulk-delete call, no list

        delete_event = json.loads(mock_client.invoke.call_args.kwargs["Payload"])
        assert delete_event["resource"] == "/namespaces/{namespaceId}/bulk-delete-metrics"
        body = json.loads(delete_event["body"])
        assert body == {"deleteAll": True}

    def test_returns_zero_when_no_metrics_deleted(self):
        """Idempotent: works even when namespace has no metrics."""
        from coa_control_plane.namespace.deletion_pipeline import delete_metrics

        mock_client = MagicMock()
        mock_client.invoke.return_value = _lambda_payload(200, {"deleted": 0})

        with patch.object(delete_metrics, "_get_lambda_client", return_value=mock_client):
            result = delete_metrics.handler({"namespaceId": "empty-ns"}, None)

        assert result == {"metricsDeleted": 0}

    def test_delete_failure_raises(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_metrics

        mock_client = MagicMock()
        mock_client.invoke.return_value = _lambda_payload(500, {"error": "boom"})

        with patch.object(delete_metrics, "_get_lambda_client", return_value=mock_client), pytest.raises(RuntimeError):
            delete_metrics.handler({"namespaceId": "ns-123"}, None)


class TestDeleteOntology:
    def test_calls_both_cleanup_functions(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_ontology

        with (
            patch.object(delete_ontology, "delete_all_ontologies") as mock_ont,
            patch.object(delete_ontology, "delete_ontology_artifacts") as mock_s3,
        ):
            result = delete_ontology.handler({"namespaceId": "ns-123"}, None)

        mock_ont.assert_called_once_with("ns-123")
        mock_s3.assert_called_once_with("ns-123")
        assert result == {"namespaceId": "ns-123"}


_PLATFORM_CALLS = (
    "teardown_vkg_service",
    "delete_athena_workgroup",
    "delete_smu_project",
    "delete_role_mappings",
    "delete_roles",
)


class TestDeletePlatform:
    @pytest.fixture(autouse=True)
    def ns_record(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_platform

        dao = MagicMock()
        dao.get.return_value = {
            "PK": "NS#ns-123",
            "SK": "METADATA",
            "status": "DELETING",
            "athenaWorkgroupName": "wg-1",
            "dataZoneProjectId": "proj-1",
        }
        with patch.object(delete_platform, "_get_ns_dao", return_value=dao):
            yield dao

    def _run(self, event):
        from coa_control_plane.namespace.deletion_pipeline import delete_platform

        with ExitStack() as stack:
            mocks = {name: stack.enter_context(patch.object(delete_platform, name)) for name in _PLATFORM_CALLS}
            try:
                return delete_platform.handler(event, None), mocks
            except Exception as exc:  # noqa: BLE001 - surfaced to the test with the mocks
                return exc, mocks

    @pytest.mark.parametrize("status", ["ACTIVE", "ARCHIVED", "DELETED", "DELETE_FAILED"])
    def test_a_namespace_not_deleting_is_left_alone(self, ns_record, status):
        ns_record.get.return_value = {**ns_record.get.return_value, "status": status}

        result, mocks = self._run({"namespaceId": "ns-123"})

        assert isinstance(result, RuntimeError)
        for mock in mocks.values():
            mock.assert_not_called()

    def test_another_executions_deletion_is_left_alone(self, ns_record):
        ns_record.get.return_value = {**ns_record.get.return_value, "deletionExecutionArn": "arn:exec:theirs"}

        result, mocks = self._run({"namespaceId": "ns-123", "execution": {"arn": "arn:exec:mine"}})

        assert isinstance(result, RuntimeError)
        for mock in mocks.values():
            mock.assert_not_called()

    def test_a_missing_namespace_is_already_finalized(self, ns_record):
        ns_record.get.return_value = None

        result, mocks = self._run({"namespaceId": "ns-123"})

        assert result == {"namespaceId": "ns-123"}
        for mock in mocks.values():
            mock.assert_not_called()

    def test_resource_ids_come_from_the_record_not_the_input(self, ns_record):
        result, mocks = self._run(
            {"namespaceId": "ns-123", "athenaWorkgroupName": "other-wg", "dataZoneProjectId": "x"}
        )

        assert result == {"namespaceId": "ns-123"}
        mocks["delete_athena_workgroup"].assert_called_once_with("wg-1")
        mocks["delete_smu_project"].assert_called_once_with("ns-123", {"dataZoneProjectId": "proj-1"})
        ns_record.get.assert_called_once_with({"PK": "NS#ns-123", "SK": "METADATA"}, consistent_read=True)

    def test_calls_all_platform_cleanup_steps(self):
        from coa_control_plane.namespace.deletion_pipeline import delete_platform

        with (
            patch.object(delete_platform, "teardown_vkg_service") as mock_vkg,
            patch.object(delete_platform, "delete_athena_workgroup") as mock_athena,
            patch.object(delete_platform, "delete_smu_project") as mock_smu,
            patch.object(delete_platform, "delete_role_mappings") as mock_rrm,
            patch.object(delete_platform, "delete_roles") as mock_roles,
        ):
            result = delete_platform.handler(
                {"namespaceId": "ns-123", "athenaWorkgroupName": "wg-1", "dataZoneProjectId": "proj-1"}, None
            )

        mock_vkg.assert_called_once_with("ns-123")
        mock_athena.assert_called_once_with("wg-1")
        mock_smu.assert_called_once_with("ns-123", {"dataZoneProjectId": "proj-1"})
        mock_rrm.assert_called_once_with("ns-123")
        mock_roles.assert_called_once_with("ns-123")
        assert result == {"namespaceId": "ns-123"}

    def test_delete_platform_vkg_delete_denied_fails_step(self, monkeypatch):
        from coa_control_plane.namespace import cleanup
        from coa_control_plane.namespace.deletion_pipeline import delete_platform

        monkeypatch.delenv("AWS_PROFILE", raising=False)
        monkeypatch.setenv("VKG_CLUSTER_ARN", "arn:aws:ecs:us-east-1:111111111111:cluster/vkg")
        ecs = boto3.session.Session(
            aws_access_key_id="testing", aws_secret_access_key="testing", region_name="us-east-1"
        ).client("ecs")
        monkeypatch.setattr(cleanup, "boto3", SimpleNamespace(client=lambda name, **_: ecs))
        # Role deletion now runs first and builds its own IAM client; it has its
        # own coverage (test_vkg_lifecycle.TestDeleteVkgTaskRole). This test keeps
        # its focus on the ECS-service delete being denied.
        monkeypatch.setattr(cleanup, "_delete_vkg_task_role", lambda *_args, **_kwargs: None)

        with (
            Stubber(ecs) as ecs_stub,
            patch.object(delete_platform, "delete_athena_workgroup"),
            patch.object(delete_platform, "delete_smu_project"),
            patch.object(delete_platform, "delete_role_mappings"),
            patch.object(delete_platform, "delete_roles"),
            pytest.raises(ClientError),
        ):
            ecs_stub.add_client_error("delete_service", service_error_code="AccessDeniedException")
            delete_platform.handler({"namespaceId": "ns-123"}, None)


class TestFinalize:
    def test_deletes_namespace_records_and_returns_deleted(self):
        from coa_control_plane.namespace.deletion_pipeline import finalize

        dao = MagicMock()
        dao.get.return_value = {"PK": "NS#ns-123", "SK": "METADATA", "status": "DELETING"}
        with (
            patch.object(finalize, "_get_ns_dao", return_value=dao),
            patch.object(finalize, "delete_namespace_records") as mock_delete,
        ):
            result = finalize.handler({"namespaceId": "ns-123", "namespaceName": "sales"}, None)

        # No execution in the event: the delete still runs under the DELETING condition, with no owner to match.
        mock_delete.assert_called_once_with("ns-123", "sales", "")
        assert result == {"namespaceId": "ns-123", "status": "DELETED"}


class TestMarkFailed:
    def test_sets_delete_failed_status(self):
        from coa_control_plane.namespace.deletion_pipeline import mark_failed

        mock_dao = MagicMock()

        event = {"namespaceId": "ns-123", "execution": {"arn": "arn:exec:1"}, "error": {"Error": "States.TaskFailed"}}
        with patch.object(mark_failed, "_get_ns_dao", return_value=mock_dao), capture_logs() as logs:
            result = mark_failed.handler(event, None)

        mock_dao.update.assert_called_once_with(
            key={"PK": "NS#ns-123", "SK": "METADATA"},
            update_fields={"status": "DELETE_FAILED"},
            condition="#s = :deleting AND (#e = :me OR attribute_not_exists(#e))",
            condition_names={"#s": "status", "#e": "deletionExecutionArn"},
            condition_values={":deleting": "DELETING", ":me": "arn:exec:1"},
        )
        assert result == {"namespaceId": "ns-123", "status": "DELETE_FAILED"}
        assert [(e["event"], e["log_level"]) for e in logs] == [("namespace_deletion_failed", "error")]

    def test_a_namespace_no_longer_deleting_keeps_its_status(self):
        """An execution that lost the race to a reactivation must not overwrite ACTIVE."""
        from coa_control_plane.namespace.deletion_pipeline import mark_failed

        mock_dao = MagicMock()
        mock_dao.update.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")

        with patch.object(mark_failed, "_get_ns_dao", return_value=mock_dao), capture_logs() as logs:
            result = mark_failed.handler({"namespaceId": "ns-123", "error": {"Error": "States.TaskFailed"}}, None)

        assert result == {"namespaceId": "ns-123", "status": None}
        # A lost race is not a failure anyone needs paging for.
        assert [(e["event"], e["log_level"]) for e in logs] == [
            ("namespace_deletion_failed_status_left_unchanged", "warning")
        ]

    def test_other_write_errors_are_raised(self):
        """Only a lost condition is swallowed; anything else fails the task so Step Functions shows it."""
        from coa_control_plane.namespace.deletion_pipeline import mark_failed

        mock_dao = MagicMock()
        mock_dao.update.side_effect = ClientError({"Error": {"Code": "InternalServerError"}}, "UpdateItem")

        with patch.object(mark_failed, "_get_ns_dao", return_value=mock_dao), pytest.raises(ClientError):
            mark_failed.handler({"namespaceId": "ns-123", "error": {"Error": "States.TaskFailed"}}, None)
