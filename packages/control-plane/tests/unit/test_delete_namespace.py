# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the async delete_handler (mark DELETING, start SFN, 202)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from coa_common.constants import RESOURCE_PREFIX

MODULE = "coa_control_plane.namespace.delete_handler"

_NS_ITEM = {
    "PK": "NS#11111111-1111-4111-8111-111111111111",
    "SK": "METADATA",
    "namespaceId": "11111111-1111-4111-8111-111111111111",
    "name": "sales",
    "status": "ARCHIVED",
    "athenaWorkgroupName": f"{RESOURCE_PREFIX}-dev-sales",
    "dataZoneProjectId": "proj-abc",
}


def _make_event(namespace_id: str = "11111111-1111-4111-8111-111111111111") -> dict:
    return {
        "pathParameters": {"namespaceId": namespace_id},
        "httpMethod": "DELETE",
        "resource": "/namespaces/{namespaceId}",
    }


@pytest.fixture(autouse=True)
def env_vars(monkeypatch):
    monkeypatch.setenv("NAMESPACES_TABLE", "test-namespaces")
    monkeypatch.setenv("SOURCES_TABLE", "test-sources")
    monkeypatch.setenv("METRIC_IMPORT_JOBS_TABLE", "test-metric-import-jobs")
    monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", "https://ontology.internal")
    monkeypatch.setenv("DELETION_STATE_MACHINE_ARN", "arn:aws:states:us-east-1:123456789012:stateMachine:ns-delete")
    monkeypatch.setenv("AWS_REGION", "us-east-1")


@pytest.fixture(autouse=True)
def reset_singletons():
    yield
    import coa_control_plane.namespace.delete_handler as m

    m._ns_dao = None
    m._sfn_client = None


@pytest.mark.unit
class TestDeleteNamespaceAsync:
    @pytest.mark.parametrize("value", [None, "   ", " / "])
    def test_missing_teardown_endpoint_preserves_namespace(self, monkeypatch, value):
        from coa_control_plane.namespace.delete_handler import handler

        if value is None:
            monkeypatch.delenv("ONTOLOGY_ENGINE_ENDPOINT")
        else:
            monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", value)
        dao = MagicMock()
        dao.get.return_value = _NS_ITEM
        with (
            patch(f"{MODULE}._get_ns_dao", return_value=dao),
            patch(f"{MODULE}._get_sfn_client") as workflow,
            patch(f"{MODULE}._check_active_operations") as active_ops,
        ):
            response = handler(_make_event(), None)
        assert response["statusCode"] == 503
        assert "Restore the endpoint and retry" in json.loads(response["body"])["message"]
        active_ops.assert_not_called()
        workflow.assert_not_called()
        dao.update.assert_not_called()

    def test_successful_delete_starts_sfn_and_returns_202(self, monkeypatch):
        monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", " https://ontology.internal/ ")
        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_NS_ITEM, "status": "ARCHIVED"}
        mock_sfn = MagicMock()
        mock_sfn.start_execution.return_value = {"executionArn": "arn:exec:mine"}

        with (
            patch(f"{MODULE}._get_ns_dao", return_value=mock_dao),
            patch(f"{MODULE}._get_sfn_client", return_value=mock_sfn),
            patch(f"{MODULE}._check_active_operations", return_value=[]) as active_ops,
        ):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler(_make_event(), None)

        active_ops.assert_called_once_with(_NS_ITEM["namespaceId"], "https://ontology.internal")
        assert resp["statusCode"] == 202
        body = json.loads(resp["body"])
        assert body["namespaceId"] == "11111111-1111-4111-8111-111111111111"
        assert body["status"] == "DELETING"

        mock_dao.update.assert_called_once()
        update_kwargs = mock_dao.update.call_args.kwargs
        # The write records which execution owns the deletion.
        assert update_kwargs["update_fields"] == {"status": "DELETING", "deletionExecutionArn": "arn:exec:mine"}
        assert update_kwargs["condition"] == "#s = :read"
        assert update_kwargs["condition_names"] == {"#s": "status"}
        assert update_kwargs["condition_values"] == {":read": "ARCHIVED"}

        mock_sfn.start_execution.assert_called_once()
        kwargs = mock_sfn.start_execution.call_args.kwargs
        assert kwargs["name"].startswith("delete-11111111-1111-4111-8111-111111111111-")
        assert len(kwargs["name"]) == len("delete-11111111-1111-4111-8111-111111111111-") + 8
        sfn_input = json.loads(kwargs["input"])
        assert sfn_input["namespaceId"] == "11111111-1111-4111-8111-111111111111"
        assert sfn_input["namespaceName"] == "sales"
        assert sfn_input["athenaWorkgroupName"] == f"{RESOURCE_PREFIX}-dev-sales"
        assert sfn_input["dataZoneProjectId"] == "proj-abc"

    @pytest.mark.parametrize("status", ["ARCHIVED", "DELETE_FAILED"])
    def test_every_request_starts_its_own_execution(self, status):
        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_NS_ITEM, "status": status}
        mock_sfn = MagicMock()

        with (
            patch(f"{MODULE}._get_ns_dao", return_value=mock_dao),
            patch(f"{MODULE}._get_sfn_client", return_value=mock_sfn),
            patch(f"{MODULE}._check_active_operations", return_value=[]),
        ):
            from coa_control_plane.namespace.delete_handler import handler

            handler(_make_event(), None)
            handler(_make_event(), None)

        names = [c.kwargs["name"] for c in mock_sfn.start_execution.call_args_list]
        assert len(set(names)) == 2
        assert mock_dao.update.call_args.kwargs["condition_values"] == {":read": status}

    def test_blocked_by_active_operation_returns_409(self):
        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_NS_ITEM, "status": "ARCHIVED"}

        with (
            patch(f"{MODULE}._get_ns_dao", return_value=mock_dao),
            patch(f"{MODULE}._check_active_operations", return_value=["2 metric import job(s) in progress"]),
        ):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler(_make_event(), None)

        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert "2 metric import job(s) in progress" in body["message"]
        assert "2 metric import job(s) in progress" in body["blockers"]
        mock_dao.update.assert_not_called()

    def test_blocked_by_multiple_active_operations_returns_all_blockers(self):
        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_NS_ITEM, "status": "ARCHIVED"}
        blockers = [
            "1 source(s) actively scanning or enriching",
            "2 ontology induction job(s) in progress",
            "1 metric import job(s) in progress",
        ]

        with (
            patch(f"{MODULE}._get_ns_dao", return_value=mock_dao),
            patch(f"{MODULE}._check_active_operations", return_value=blockers),
        ):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler(_make_event(), None)

        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert len(body["blockers"]) == 3

    def test_not_found_returns_404(self):
        mock_dao = MagicMock()
        mock_dao.get.return_value = None

        with patch(f"{MODULE}._get_ns_dao", return_value=mock_dao):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler(_make_event(), None)

        assert resp["statusCode"] == 404

    def test_active_namespace_returns_409(self):
        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_NS_ITEM, "status": "ACTIVE"}

        with patch(f"{MODULE}._get_ns_dao", return_value=mock_dao):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler(_make_event(), None)

        assert resp["statusCode"] == 409
        assert "ARCHIVED or DELETE_FAILED" in json.loads(resp["body"])["message"]

    def test_already_deleted_returns_409(self):
        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_NS_ITEM, "status": "DELETED"}

        with patch(f"{MODULE}._get_ns_dao", return_value=mock_dao):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler(_make_event(), None)

        assert resp["statusCode"] == 409
        assert "already deleted" in json.loads(resp["body"])["message"]

    def test_already_deleting_returns_202_idempotently(self):
        """A second DELETE call while deletion is in progress is idempotent, not an error."""
        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_NS_ITEM, "status": "DELETING"}

        with patch(f"{MODULE}._get_ns_dao", return_value=mock_dao):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler(_make_event(), None)

        assert resp["statusCode"] == 202
        body = json.loads(resp["body"])
        assert body["status"] == "DELETING"
        mock_dao.update.assert_not_called()

    def test_reactivated_after_read_returns_409_and_stops_its_execution(self):
        """The losing request stops the execution it started."""
        mock_dao = MagicMock()
        mock_dao.get.side_effect = [{**_NS_ITEM, "status": "ARCHIVED"}, {**_NS_ITEM, "status": "ACTIVE"}]
        mock_dao.update.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        mock_sfn = MagicMock()
        mock_sfn.start_execution.return_value = {"executionArn": "arn:exec:1"}

        with (
            patch(f"{MODULE}._get_ns_dao", return_value=mock_dao),
            patch(f"{MODULE}._get_sfn_client", return_value=mock_sfn),
            patch(f"{MODULE}._check_active_operations", return_value=[]),
        ):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler(_make_event(), None)

        assert resp["statusCode"] == 409
        mock_sfn.stop_execution.assert_called_once()
        assert mock_sfn.stop_execution.call_args.kwargs["executionArn"] == "arn:exec:1"
        assert mock_dao.get.call_args.kwargs == {"consistent_read": True}

    def test_lost_to_a_concurrent_delete_returns_202_and_stops_its_own_execution(self):
        mock_dao = MagicMock()
        mock_dao.get.side_effect = [{**_NS_ITEM, "status": "DELETE_FAILED"}, {**_NS_ITEM, "status": "DELETING"}]
        mock_dao.update.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        mock_sfn = MagicMock()
        mock_sfn.start_execution.return_value = {"executionArn": "arn:exec:2"}

        with (
            patch(f"{MODULE}._get_ns_dao", return_value=mock_dao),
            patch(f"{MODULE}._get_sfn_client", return_value=mock_sfn),
            patch(f"{MODULE}._check_active_operations", return_value=[]),
        ):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler(_make_event(), None)

        assert resp["statusCode"] == 202
        assert json.loads(resp["body"])["status"] == "DELETING"
        assert mock_sfn.stop_execution.call_args.kwargs["executionArn"] == "arn:exec:2"

    def test_record_removed_after_read_returns_404_and_stops_its_execution(self):
        """A concurrent deletion's Finalize removed the record: the namespace is gone, not left in place."""
        mock_dao = MagicMock()
        mock_dao.get.side_effect = [{**_NS_ITEM, "status": "ARCHIVED"}, None]
        mock_dao.update.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        mock_sfn = MagicMock()
        mock_sfn.start_execution.return_value = {"executionArn": "arn:exec:3"}

        with (
            patch(f"{MODULE}._get_ns_dao", return_value=mock_dao),
            patch(f"{MODULE}._get_sfn_client", return_value=mock_sfn),
            patch(f"{MODULE}._check_active_operations", return_value=[]),
        ):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler(_make_event(), None)

        assert resp["statusCode"] == 404
        assert mock_sfn.stop_execution.call_args.kwargs["executionArn"] == "arn:exec:3"

    def test_a_failed_stop_still_returns_409(self):
        mock_dao = MagicMock()
        mock_dao.get.side_effect = [{**_NS_ITEM, "status": "ARCHIVED"}, {**_NS_ITEM, "status": "ACTIVE"}]
        mock_dao.update.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        mock_sfn = MagicMock()
        mock_sfn.stop_execution.side_effect = RuntimeError("throttled")

        with (
            patch(f"{MODULE}._get_ns_dao", return_value=mock_dao),
            patch(f"{MODULE}._get_sfn_client", return_value=mock_sfn),
            patch(f"{MODULE}._check_active_operations", return_value=[]),
        ):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler(_make_event(), None)

        assert resp["statusCode"] == 409

    def test_other_write_errors_are_raised(self):
        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_NS_ITEM, "status": "ARCHIVED"}
        mock_dao.update.side_effect = ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException"}}, "UpdateItem"
        )
        mock_sfn = MagicMock()

        with (
            patch(f"{MODULE}._get_ns_dao", return_value=mock_dao),
            patch(f"{MODULE}._get_sfn_client", return_value=mock_sfn),
            patch(f"{MODULE}._check_active_operations", return_value=[]),
        ):
            from coa_control_plane.namespace.delete_handler import handler

            with pytest.raises(ClientError):
                handler(_make_event(), None)

        mock_sfn.stop_execution.assert_not_called()

    def test_sfn_start_failure_returns_500_without_status_change(self):
        """When start_execution fails, status stays unchanged (ARCHIVED) so
        the user can retry. No DELETING or DELETE_FAILED is set."""
        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_NS_ITEM, "status": "ARCHIVED"}
        mock_sfn = MagicMock()
        mock_sfn.start_execution.side_effect = RuntimeError("SFN unavailable")

        with (
            patch(f"{MODULE}._get_ns_dao", return_value=mock_dao),
            patch(f"{MODULE}._get_sfn_client", return_value=mock_sfn),
            patch(f"{MODULE}._check_active_operations", return_value=[]),
        ):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler(_make_event(), None)

        assert resp["statusCode"] == 500
        # No status update — namespace stays ARCHIVED, user can retry.
        assert mock_dao.update.call_count == 0

    def test_missing_namespace_id_returns_400(self):
        mock_dao = MagicMock()

        with patch(f"{MODULE}._get_ns_dao", return_value=mock_dao):
            from coa_control_plane.namespace.delete_handler import handler

            resp = handler({"pathParameters": {}}, None)

        assert resp["statusCode"] == 400


@pytest.mark.unit
class TestCheckActiveOperations:
    """_check_active_operations aggregates blockers from sources, induction jobs,
    and import jobs."""

    def test_aggregates_all_three_checks(self):
        from coa_control_plane.namespace.delete_handler import _check_active_operations

        with (
            patch(f"{MODULE}._check_active_sources", return_value=["a"]),
            patch(f"{MODULE}._check_active_induction_jobs", return_value=["b"]),
            patch(f"{MODULE}._check_active_import_jobs", return_value=["c"]),
        ):
            result = _check_active_operations(_NS_ITEM["namespaceId"], "https://ontology.internal")

        assert result == ["a", "b", "c"]

    def test_empty_when_nothing_active(self):
        from coa_control_plane.namespace.delete_handler import _check_active_operations

        with (
            patch(f"{MODULE}._check_active_sources", return_value=[]),
            patch(f"{MODULE}._check_active_induction_jobs", return_value=[]),
            patch(f"{MODULE}._check_active_import_jobs", return_value=[]),
        ):
            result = _check_active_operations(_NS_ITEM["namespaceId"], "https://ontology.internal")

        assert result == []


@pytest.mark.unit
class TestCheckActiveSources:
    """Only SOURCE_ACTIVE_STATUSES (minus DELETING) should block deletion."""

    def test_no_sources_returns_empty(self):
        mock_dao = MagicMock()
        mock_dao.query.return_value = MagicMock(items=[], last_evaluated_key=None)

        with patch(f"{MODULE}.DynamoDBDAO", return_value=mock_dao):
            from coa_control_plane.namespace.delete_handler import _check_active_sources

            result = _check_active_sources("11111111-1111-4111-8111-111111111111")

        assert result == []

    def test_scanning_source_blocks(self):
        mock_dao = MagicMock()
        mock_dao.query.return_value = MagicMock(
            items=[{"status": "SCANNING"}, {"status": "COMPLETED"}],
            last_evaluated_key=None,
        )

        with patch(f"{MODULE}.DynamoDBDAO", return_value=mock_dao):
            from coa_control_plane.namespace.delete_handler import _check_active_sources

            result = _check_active_sources("11111111-1111-4111-8111-111111111111")

        assert len(result) == 1
        assert "1 source(s) actively scanning or enriching" in result[0]

    def test_deleting_source_does_not_block(self):
        """A source already being individually deleted is not a reason to block
        namespace deletion — DELETING is excluded from the blocking set."""
        mock_dao = MagicMock()
        mock_dao.query.return_value = MagicMock(
            items=[{"status": "DELETING"}],
            last_evaluated_key=None,
        )

        with patch(f"{MODULE}.DynamoDBDAO", return_value=mock_dao):
            from coa_control_plane.namespace.delete_handler import _check_active_sources

            result = _check_active_sources("11111111-1111-4111-8111-111111111111")

        assert result == []

    def test_queries_by_namespace_gsi(self):
        mock_dao = MagicMock()
        mock_dao.query.return_value = MagicMock(items=[], last_evaluated_key=None)

        with patch(f"{MODULE}.DynamoDBDAO", return_value=mock_dao):
            from coa_control_plane.namespace.delete_handler import _check_active_sources

            _check_active_sources("11111111-1111-4111-8111-111111111111")

        params = mock_dao.query.call_args[0][0]
        assert params.index_name == "ByNamespace"
        assert params.expression_values[":ns"] == "11111111-1111-4111-8111-111111111111"

    def test_no_table_configured_returns_empty(self, monkeypatch):
        monkeypatch.delenv("SOURCES_TABLE", raising=False)
        from coa_control_plane.namespace.delete_handler import _check_active_sources

        assert _check_active_sources("11111111-1111-4111-8111-111111111111") == []


@pytest.mark.unit
class TestCheckActiveInductionJobs:
    """Calls the ontology-engine's GET /induce/active-jobs endpoint."""

    def test_no_active_jobs_returns_empty(self):
        from coa_control_plane.namespace.delete_handler import _check_active_induction_jobs

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"activeJobs": 0}).encode()
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_resp

        with patch(f"{MODULE}.urllib_request.urlopen", return_value=mock_cm):
            result = _check_active_induction_jobs(_NS_ITEM["namespaceId"], "https://ontology.internal")

        assert result == []

    def test_active_jobs_block(self):
        from coa_control_plane.namespace.delete_handler import _check_active_induction_jobs

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"activeJobs": 3}).encode()
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_resp

        with patch(f"{MODULE}.urllib_request.urlopen", return_value=mock_cm):
            result = _check_active_induction_jobs(_NS_ITEM["namespaceId"], "https://ontology.internal")

        assert len(result) == 1
        assert result[0].startswith("3 ontology job(s) in progress:")
        assert "Ontology designer assistant turn" in result[0]

    def test_unreachable_endpoint_fails_open_after_retries(self, monkeypatch):
        """If the ontology-engine can't be reached after retries, deletion is allowed (fail open)."""
        from urllib.error import URLError

        from coa_control_plane.namespace.delete_handler import _check_active_induction_jobs

        monkeypatch.setenv("DELETE_ACTIVE_JOBS_CHECK_ATTEMPTS", "2")
        with (
            patch(f"{MODULE}.urllib_request.urlopen", side_effect=URLError("unreachable")),
            patch(f"{MODULE}.time.sleep"),  # don't actually sleep in tests
        ):
            result = _check_active_induction_jobs(_NS_ITEM["namespaceId"], "https://ontology.internal")

        assert result == []

    def test_transient_error_then_success_honors_endpoint(self, monkeypatch):
        """A retry that succeeds on the 2nd attempt honors the endpoint's activeJobs count."""
        from urllib.error import URLError

        from coa_control_plane.namespace.delete_handler import _check_active_induction_jobs

        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"activeJobs": 2}).encode()
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_resp

        monkeypatch.setenv("DELETE_ACTIVE_JOBS_CHECK_ATTEMPTS", "3")
        with (
            patch(f"{MODULE}.urllib_request.urlopen", side_effect=[URLError("transient"), mock_cm]),
            patch(f"{MODULE}.time.sleep"),
        ):
            result = _check_active_induction_jobs(_NS_ITEM["namespaceId"], "https://ontology.internal")

        assert len(result) == 1
        assert result[0].startswith("2 ontology job(s) in progress:")
        assert "Ontology designer assistant turn" in result[0]


@pytest.mark.unit
class TestCheckActiveImportJobs:
    """Only IN_PROGRESS metric import jobs should block deletion."""

    def test_no_jobs_returns_empty(self):
        mock_dao = MagicMock()
        mock_dao.query.return_value = MagicMock(items=[], last_evaluated_key=None)

        with patch(f"{MODULE}.DynamoDBDAO", return_value=mock_dao):
            from coa_control_plane.namespace.delete_handler import _check_active_import_jobs

            result = _check_active_import_jobs("11111111-1111-4111-8111-111111111111")

        assert result == []

    def test_completed_and_failed_jobs_do_not_block(self):
        """Terminal job records must never block deletion."""
        mock_dao = MagicMock()
        mock_dao.query.return_value = MagicMock(
            items=[
                {"status": "COMPLETED"},
                {"status": "COMPLETED"},
                {"status": "FAILED"},
            ],
            last_evaluated_key=None,
        )

        with patch(f"{MODULE}.DynamoDBDAO", return_value=mock_dao):
            from coa_control_plane.namespace.delete_handler import _check_active_import_jobs

            result = _check_active_import_jobs("11111111-1111-4111-8111-111111111111")

        assert result == []

    def test_in_progress_job_blocks(self):
        mock_dao = MagicMock()
        mock_dao.query.return_value = MagicMock(
            items=[{"status": "IN_PROGRESS"}, {"status": "COMPLETED"}],
            last_evaluated_key=None,
        )

        with patch(f"{MODULE}.DynamoDBDAO", return_value=mock_dao):
            from coa_control_plane.namespace.delete_handler import _check_active_import_jobs

            result = _check_active_import_jobs("11111111-1111-4111-8111-111111111111")

        assert len(result) == 1
        assert "1 metric import job(s) in progress" in result[0]

    def test_no_table_configured_returns_empty(self, monkeypatch):
        monkeypatch.delenv("METRIC_IMPORT_JOBS_TABLE", raising=False)
        from coa_control_plane.namespace.delete_handler import _check_active_import_jobs

        assert _check_active_import_jobs("11111111-1111-4111-8111-111111111111") == []
