# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""StopSourceIngestion.

The source item lives in a moto DynamoDB table and is written through the real
``DynamoDBDAO``, so every condition expression the handler sends is evaluated.
Step Functions is a mock: the tests assert which execution is stopped and which
cleanup execution is started.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from decimal import Decimal
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from structlog.testing import capture_logs

os.environ.setdefault("SOURCES_TABLE", "test-sources")
os.environ.setdefault("SOURCE_SCAN_JOBS_TABLE", "test-scan-jobs")
os.environ.setdefault("NAMESPACES_TABLE", "test-namespaces")
os.environ.setdefault("INGESTION_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/ingestion-queue")
os.environ.setdefault("BUCKET_NAME", "test-bucket")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("RESOURCE_PREFIX", "coa-dev-")

import coa_sources.api.sources_handler as _sh  # noqa: E402

_SH = "coa_sources.api.sources_handler"
_TABLE = "stop-test-sources"
_NAMESPACE_ID = "550e8400-e29b-41d4-a716-446655440000"
_SOURCE_ID = "11111111-2222-4333-8444-555555555555"
_RUN = "4a7c45c7-a837-4d4d-85c9-e2edc4c52f03"
_OTHER_RUN = "9d1e0c2a-6b1f-4c1e-9a55-2f7d3c0b8e41"
_EXECUTION_ARN = f"arn:aws:states:us-east-1:123:execution:sources-doc-ingestion-pipeline:{_RUN}"
_CLEANUP_ARN = "arn:aws:states:us-east-1:123:stateMachine:sources-doc-run-cleanup"
_KEY = {"PK": f"NS#{_NAMESPACE_ID}", "SK": f"SRC#{_SOURCE_ID}"}
_STOP_RESOURCE = "/namespaces/{namespaceId}/sources/{sourceId}/stop"


def _sh_module():
    """The live sources_handler module (another test file re-imports it)."""
    return sys.modules.get(_SH, _sh)


def _token() -> str:
    return str(uuid.uuid4())


def _doc_item(status="SCANNING_KG_BUILD", **extra):
    return {
        **_KEY,
        "sourceId": _SOURCE_ID,
        "namespaceId": _NAMESPACE_ID,
        "name": "manuals",
        "sourceType": "DOCUMENTS",
        "sourceSubType": "LOCAL_UPLOAD",
        "docSourceType": "upload",
        "status": status,
        "tenantId": "550e8400e29b41d4a71644665",
        "s3Prefixes": ["uploads/"],
        "currentRunId": _RUN,
        "ingestionGeneration": Decimal(3),
        "cancellationState": "NONE",
        "currentExecutionArn": _EXECUTION_ARN,
        "committedRunId": _OTHER_RUN,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
        **extra,
    }


@pytest.fixture()
def env():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        table = ddb.create_table(
            TableName=_TABLE,
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        sh = _sh_module()
        dao = sh.DynamoDBDAO(_TABLE, region="us-east-1")
        sfn = MagicMock()
        sfn.start_execution.return_value = {"executionArn": "arn:cleanup"}
        with (
            patch.object(sh, "_get_dao", return_value=dao),
            patch.object(sh, "_get_sfn", return_value=sfn),
            patch.object(sh, "_RUN_CLEANUP_STATE_MACHINE_ARN", _CLEANUP_ARN),
            patch.object(sh, "_BUCKET_NAME", "test-bucket"),
        ):
            yield {"sh": sh, "table": table, "sfn": sfn, "dao": dao}


def _put(env, item):
    env["table"].put_item(Item=item)


def _item(env):
    return env["table"].get_item(Key=_KEY, ConsistentRead=True).get("Item")


def _stop(env, *, run=_RUN, generation=3, token=None, body=None):
    result = _stop_response(env, run=run, generation=generation, token=token, body=body)
    return result["statusCode"], json.loads(result["body"]) if result.get("body") else {}


def _stop_response(env, *, run=_RUN, generation=3, token=None, body=None):
    payload = (
        body
        if body is not None
        else {
            "expectedRunId": run,
            "expectedGeneration": generation,
            "clientRequestToken": token or _token(),
        }
    )
    event = {
        "httpMethod": "POST",
        "resource": _STOP_RESOURCE,
        "pathParameters": {"namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID},
        "queryStringParameters": None,
        "body": payload if isinstance(payload, str) else json.dumps(payload),
        "requestContext": {},
    }
    return env["sh"].handler(event, None)


def _client_error(code, message="", op="Op"):
    return ClientError({"Error": {"Code": code, "Message": message}}, op)


@pytest.mark.unit
class TestAcceptedStop:
    @pytest.mark.parametrize("status", ["REGISTERED", "SCANNING", "SCANNING_ENTITY_EXTRACTION", "SCANNING_KG_BUILD"])
    def test_stop_returns_202_stopping_and_retires_the_run(self, env, status):
        _put(env, _doc_item(status))
        token = _token()

        code, body = _stop(env, token=token)

        assert code == 202
        assert body == {"sourceId": _SOURCE_ID, "status": "STOPPING", "runId": _RUN, "generation": 3}
        item = _item(env)
        assert item["status"] == "STOPPING"
        assert item["cancellationState"] == "REQUESTED"
        assert item["retiredRunIds"] == {_RUN}
        assert item["stopClientRequestToken"] == token
        assert item["stopCleanupAttempt"] == 1
        # The last committed run is untouched; only the stopped run is retired.
        assert item["committedRunId"] == _OTHER_RUN

    def test_stop_stops_the_exact_execution_then_starts_one_cleanup(self, env):
        _put(env, _doc_item())

        _stop(env)

        env["sfn"].stop_execution.assert_called_once()
        assert env["sfn"].stop_execution.call_args.kwargs["executionArn"] == _EXECUTION_ARN
        start = env["sfn"].start_execution.call_args.kwargs
        assert start["stateMachineArn"] == _CLEANUP_ARN
        assert start["name"] == f"stop-{_RUN}-g3-a1"
        cleanup_input = json.loads(start["input"])
        assert cleanup_input == {
            "namespace_id": _NAMESPACE_ID,
            "doc_source_id": _SOURCE_ID,
            "tenant_id": "550e8400e29b41d4a71644665",
            "run_id": _RUN,
            "ingestion_generation": 3,
            "cleanup_attempt": 1,
            "bucket_name": "test-bucket",
            "stop_requested_at": _item(env)["stopRequestedAt"],
        }

    def test_every_later_run_fenced_write_of_the_stopped_run_fails(self, env):
        """The run fence every workflow and KG-task write carries no longer holds."""
        _put(env, _doc_item())
        _stop(env)
        sh = env["sh"]

        with pytest.raises(ClientError) as exc:
            env["dao"].update(
                _KEY,
                {"status": "COMPLETED"},
                condition=sh.RUN_FENCE_CONDITION,
                condition_values=sh.run_fence_values(_RUN, 3),
                condition_names=sh.RUN_FENCE_NAMES,
            )
        assert exc.value.response["Error"]["Code"] == "ConditionalCheckFailedException"
        assert _item(env)["status"] == "STOPPING"

    def test_an_execution_that_already_ended_counts_as_stopped(self, env):
        _put(env, _doc_item())
        env["sfn"].stop_execution.side_effect = _client_error("ExecutionDoesNotExist")

        code, body = _stop(env)

        assert code == 202 and body["status"] == "STOPPING"


@pytest.mark.unit
class TestReplayAndRestart:
    def test_replay_with_the_same_token_returns_the_stored_response(self, env):
        _put(env, _doc_item())
        token = _token()
        first = _stop(env, token=token)

        second = _stop(env, token=token)

        assert second == first
        assert _item(env)["stopCleanupAttempt"] == 1
        # Same name and input: Step Functions returns the running cleanup.
        names = [c.kwargs["name"] for c in env["sfn"].start_execution.call_args_list]
        assert names == [f"stop-{_RUN}-g3-a1"] * 2
        inputs = {c.kwargs["input"] for c in env["sfn"].start_execution.call_args_list}
        assert len(inputs) == 1

    def test_same_token_for_a_different_run_is_idempotency_token_reused(self, env):
        _put(env, _doc_item())
        token = _token()
        _stop(env, token=token)

        result = _stop_response(env, run=_OTHER_RUN, token=token)

        assert result["statusCode"] == 409 and json.loads(result["body"])["code"] == "IDEMPOTENCY_TOKEN_REUSED"
        assert result["headers"]["X-Amzn-ErrorType"] == "ConflictError"

    def test_stop_failure_after_the_durable_request_is_retried_with_the_same_token(self, env, monkeypatch):
        _put(env, _doc_item())
        token = _token()
        env["sfn"].stop_execution.side_effect = _client_error("ServiceUnavailable")

        emitted = MagicMock()
        monkeypatch.setattr(env["sh"], "emit_metric", emitted)

        code, _ = _stop(env, token=token)

        assert code == 500
        item = _item(env)
        assert item["cancellationState"] == "REQUESTED"
        assert item["status"] == "SCANNING_KG_BUILD"
        # Nothing moves a fenced run on by itself, so this is alarmed.
        assert "StopFinalizeFailed" in [c.args[1] for c in emitted.call_args_list]

        env["sfn"].stop_execution.side_effect = None
        code, body = _stop(env, token=token)
        assert code == 202 and body["status"] == "STOPPING"
        assert _item(env)["status"] == "STOPPING"

    def test_stop_failures_name_the_source_in_the_log(self, env, monkeypatch):
        """``StopFinalizeFailed`` and ``FencedWriteRejected{Writer=StopApi}`` are triaged from these lines."""
        _put(env, _doc_item())
        env["sfn"].stop_execution.side_effect = _client_error("ServiceUnavailable")
        with capture_logs() as logs:
            _stop(env)
        env["sfn"].stop_execution.side_effect = None

        def _finalize_fails(key, fields, **kwargs):
            if fields.get("status") == "STOPPING":
                raise _client_error("InternalServerError")
            return real_update(key, fields, **kwargs)

        real_update = env["dao"].update
        monkeypatch.setattr(env["dao"], "update", _finalize_fails)
        with capture_logs() as more:
            _stop(env)

        events = {e["event"]: e for e in logs + more}
        assert events["sfn_stop_failed"]["source_id"] == _SOURCE_ID
        assert events["ddb_stop_finalize_failed"]["source_id"] == _SOURCE_ID

    def test_a_stop_whose_request_failed_part_way_is_completed_by_a_new_token(self, env):
        """The console mints a token per click; the second click must finish the first stop.

        Otherwise the source would stay active for good: every later write of
        the run is fenced off once REQUESTED is recorded.
        """
        _put(env, _doc_item())
        first = _token()
        env["sfn"].stop_execution.side_effect = _client_error("ThrottlingException")
        assert _stop(env, token=first)[0] == 500

        env["sfn"].stop_execution.side_effect = None
        code, body = _stop(env, token=_token())

        assert code == 202 and body["status"] == "STOPPING"
        item = _item(env)
        assert item["status"] == "STOPPING"
        # Recorded under the token that was accepted first.
        assert item["stopClientRequestToken"] == first
        assert env["sfn"].stop_execution.call_args.kwargs["executionArn"] == _EXECUTION_ARN
        assert env["sfn"].start_execution.call_args.kwargs["name"] == f"stop-{_RUN}-g3-a1"

    def test_a_stop_racing_another_token_completes_the_one_accepted_first(self, env, monkeypatch):
        """Two clicks race; the loser of the durable write continues the winner's stop."""
        _put(env, _doc_item())
        winner = _token()
        real_update = env["dao"].update

        def _winner_first(key, fields, **kwargs):
            if fields.get("cancellationState") == "REQUESTED" and fields["stopClientRequestToken"] != winner:
                env["table"].update_item(
                    Key=_KEY,
                    UpdateExpression="SET cancellationState = :r, stopClientRequestToken = :t, stopRequestDigest = :d",
                    ExpressionAttributeValues={":r": "REQUESTED", ":t": winner, ":d": "digest"},
                )
            return real_update(key, fields, **kwargs)

        monkeypatch.setattr(env["dao"], "update", _winner_first)

        code, body = _stop(env, token=_token())

        assert code == 202 and body["status"] == "STOPPING"
        assert _item(env)["stopClientRequestToken"] == winner

    def test_cleanup_start_failure_leaves_stopping_and_any_stop_restarts_it(self, env, monkeypatch):
        """The stop is durable, and a later stop of the same run restarts the cleanup."""
        _put(env, _doc_item())
        env["sfn"].start_execution.side_effect = _client_error("ServiceUnavailable")
        emitted = MagicMock()
        monkeypatch.setattr(env["sh"], "emit_metric", emitted)

        code, _ = _stop(env)

        assert code == 500
        assert _item(env)["status"] == "STOPPING"

        assert "RunCleanupStartFailed" in [c.args[1] for c in emitted.call_args_list]

        env["sfn"].start_execution.side_effect = None
        code, body = _stop(env, token=_token())  # a new token: a stop of the same run ignores it
        assert code == 202 and body["status"] == "STOPPING"
        assert env["sfn"].start_execution.call_args.kwargs["name"] == f"stop-{_RUN}-g3-a1"

    def test_restart_while_the_attempt_is_running_starts_nothing_new(self, env):
        _put(env, _doc_item())
        _stop(env)
        env["sfn"].start_execution.side_effect = _client_error("ExecutionAlreadyExists")
        env["sfn"].describe_execution.return_value = {"status": "RUNNING"}

        code, body = _stop(env, token=_token())

        assert code == 202 and body["status"] == "STOPPING"
        assert _item(env)["stopCleanupAttempt"] == 1
        described = env["sfn"].describe_execution.call_args.kwargs["executionArn"]
        assert described == f"arn:aws:states:us-east-1:123:execution:sources-doc-run-cleanup:stop-{_RUN}-g3-a1"

    @pytest.mark.parametrize("closed", ["FAILED", "TIMED_OUT", "ABORTED", "SUCCEEDED"])
    def test_an_attempt_that_closed_without_reaching_the_source_moves_to_the_next(self, env, closed):
        """A lost reaper event must not leave STOPPING for good (the reaper is best effort)."""
        _put(env, _doc_item())
        _stop(env)
        env["sfn"].start_execution.side_effect = [_client_error("ExecutionAlreadyExists"), {"executionArn": "a2"}]
        env["sfn"].describe_execution.return_value = {"status": closed}

        code, body = _stop(env, token=_token())

        assert code == 202 and body["status"] == "STOPPING"
        assert _item(env)["stopCleanupAttempt"] == 2
        names = [c.kwargs["name"] for c in env["sfn"].start_execution.call_args_list]
        assert names[-2:] == [f"stop-{_RUN}-g3-a1", f"stop-{_RUN}-g3-a2"]

    def test_a_closed_attempt_whose_outcome_landed_meanwhile_starts_nothing(self, env):
        _put(env, _doc_item())
        _stop(env)

        def _closed_and_recorded(**_kw):
            env["table"].update_item(
                Key=_KEY,
                UpdateExpression="SET #s = :d",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":d": "SCAN_STOPPED"},
            )
            return {"status": "SUCCEEDED"}

        env["sfn"].start_execution.side_effect = _client_error("ExecutionAlreadyExists")
        env["sfn"].describe_execution.side_effect = _closed_and_recorded

        code, _ = _stop(env, token=_token())

        assert code == 202
        assert _item(env)["status"] == "SCAN_STOPPED"
        assert _item(env)["stopCleanupAttempt"] == 1

    def test_stop_on_stop_failed_moves_to_the_next_cleanup_attempt(self, env):
        _put(env, _doc_item())
        _stop(env)
        env["table"].update_item(
            Key=_KEY,
            UpdateExpression="SET #s = :f, errorMessage = :m",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":f": "STOP_FAILED", ":m": "STOP_CLEANUP_FAILED: ..."},
        )

        code, body = _stop(env, token=_token())

        assert code == 202 and body["status"] == "STOPPING"
        item = _item(env)
        assert item["status"] == "STOPPING"
        assert item["stopCleanupAttempt"] == 2
        assert "errorMessage" not in item
        assert env["sfn"].start_execution.call_args.kwargs["name"] == f"stop-{_RUN}-g3-a2"
        assert json.loads(env["sfn"].start_execution.call_args.kwargs["input"])["cleanup_attempt"] == 2

    def test_replay_after_the_cleanup_finished_returns_the_stored_response(self, env):
        _put(env, _doc_item())
        token = _token()
        _, first = _stop(env, token=token)
        env["table"].update_item(
            Key=_KEY,
            UpdateExpression="SET #s = :d",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":d": "SCAN_STOPPED"},
        )

        assert _stop(env, token=token) == (202, first)
        # A retry of a restart sent with its own token is answered the same way.
        assert _stop(env, token=_token()) == (202, first)
        env["sfn"].start_execution.reset_mock()
        assert _stop(env, token=_token())[0] == 202
        env["sfn"].start_execution.assert_not_called()  # nothing left to remove


@pytest.mark.unit
class TestRefusedStop:
    def test_a_late_stop_for_an_earlier_run_is_run_changed(self, env):
        _put(env, _doc_item())

        code, body = _stop(env, run=_OTHER_RUN)

        assert code == 409 and body["code"] == "RUN_CHANGED"
        assert _item(env)["cancellationState"] == "NONE"
        env["sfn"].stop_execution.assert_not_called()

    def test_a_run_that_finished_while_the_stop_was_accepted_has_nothing_to_stop(self, env, monkeypatch):
        """The run's commit wins the race: the same run, ended, is not a changed run."""
        _put(env, _doc_item())
        real_update = env["dao"].update

        def _commit_first(key, fields, **kwargs):
            if fields.get("cancellationState") == "REQUESTED":
                env["table"].update_item(
                    Key=_KEY,
                    UpdateExpression="SET #s = :c",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={":c": "COMPLETED"},
                )
            return real_update(key, fields, **kwargs)

        monkeypatch.setattr(env["dao"], "update", _commit_first)
        emitted = MagicMock()
        monkeypatch.setattr(env["sh"], "emit_metric", emitted)

        code, body = _stop(env)

        assert code == 409
        assert "code" not in body
        assert body["status"] == "COMPLETED"
        assert _item(env)["cancellationState"] == "NONE"
        assert "FencedWriteRejected" not in [c.args[1] for c in emitted.call_args_list]

    def test_a_coded_conflict_names_conflict_error_for_rest_json1_clients(self, env):
        """A restJson1 client reads X-Amzn-ErrorType before the body's code: a ConflictError, code RUN_CHANGED."""
        _put(env, _doc_item())

        result = _stop_response(env, run=_OTHER_RUN)

        assert result["statusCode"] == 409 and json.loads(result["body"])["code"] == "RUN_CHANGED"
        assert result["headers"]["X-Amzn-ErrorType"] == "ConflictError"
        assert "x-amzn-errortype" in result["headers"]["Access-Control-Expose-Headers"].lower()

    def test_a_stop_for_an_older_generation_is_run_changed(self, env):
        _put(env, _doc_item())

        code, body = _stop(env, generation=2)

        assert code == 409 and body["code"] == "RUN_CHANGED"

    def test_an_unregistered_execution_is_execution_not_ready_and_writes_nothing(self, env):
        item = _doc_item("REGISTERED")
        item.pop("currentExecutionArn")
        _put(env, item)

        result = _stop_response(env)

        assert result["statusCode"] == 409 and json.loads(result["body"])["code"] == "EXECUTION_NOT_READY"
        assert result["headers"]["X-Amzn-ErrorType"] == "ConflictError"
        assert _item(env)["cancellationState"] == "NONE"

    def test_an_accepted_stop_without_an_execution_is_500_and_logged(self, env):
        item = _doc_item(cancellationState="REQUESTED", stopClientRequestToken=_token())
        item.pop("currentExecutionArn")
        _put(env, item)

        with capture_logs() as logs:
            code, _ = _stop(env)

        assert code == 500
        assert {
            "event": "stop_execution_arn_missing",
            "source_id": _SOURCE_ID,
            "run_id": _RUN,
            "generation": 3,
            "log_level": "error",
        } in logs

    @pytest.mark.parametrize("status", ["COMPLETED", "SCAN_FAILED", "SCAN_STOPPED"])
    def test_nothing_to_stop_is_409_without_a_code(self, env, status):
        _put(env, _doc_item(status))

        code, body = _stop(env)

        assert code == 409 and "code" not in body
        assert _item(env)["cancellationState"] == "NONE"

    @pytest.mark.parametrize("status", ["DELETING", "DELETE_FAILED"])
    def test_a_source_being_deleted_is_409_without_a_code(self, env, status):
        # The delete removed currentRunId, as _handle_delete does.
        item = _doc_item(status)
        item.pop("currentRunId")
        _put(env, item)

        code, body = _stop(env)

        assert code == 409 and "code" not in body and "deleted" in body["error"]

    def test_database_source_is_409(self, env):
        _put(env, {**_doc_item(), "sourceType": "DATABASE", "sourceSubType": "GLUE_DATABASE"})

        code, _ = _stop(env)

        assert code == 409

    def test_unknown_source_is_404(self, env):
        code, _ = _stop(env)

        assert code == 404

    @pytest.mark.parametrize(
        "body",
        [
            "not json",
            "[]",
            {"expectedRunId": _RUN, "expectedGeneration": 0, "clientRequestToken": str(uuid.uuid4())},
            {"expectedRunId": _RUN, "expectedGeneration": 2.5, "clientRequestToken": str(uuid.uuid4())},
            {"expectedRunId": _RUN.upper(), "expectedGeneration": 3, "clientRequestToken": str(uuid.uuid4())},
            {"expectedRunId": _RUN, "expectedGeneration": 3},
        ],
        ids=["invalid-json", "not-an-object", "generation-zero", "fractional-generation", "upper-case-run", "no-token"],
    )
    def test_invalid_requests_are_400(self, env, body):
        _put(env, _doc_item())

        code, _ = _stop(env, body=body)

        assert code == 400
        assert _item(env)["cancellationState"] == "NONE"


@pytest.mark.unit
class TestStatusesAroundStop:
    """Rescan and delete against the stop statuses."""

    def _rescan(self, env):
        sqs = MagicMock()
        with (
            patch.object(env["sh"], "_get_sqs", return_value=sqs),
            patch.object(env["sh"], "_INGESTION_QUEUE_URL", "https://sqs.example/queue"),
            # Rescan resolves the namespace language; this test has no namespace table.
            patch.object(env["sh"], "resolve_namespace_language", return_value="en"),
        ):
            result = env["sh"]._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID)
        return result["statusCode"], sqs

    def _delete(self, env):
        with patch.object(env["sh"], "adjust_namespace_source_count"):
            result = env["sh"]._handle_delete(_NAMESPACE_ID, _SOURCE_ID)
        return result["statusCode"]

    def test_rescan_from_scan_stopped_starts_a_new_run_and_clears_the_stop(self, env):
        _put(
            env,
            _doc_item(
                "SCAN_STOPPED",
                cancellationState="REQUESTED",
                stopClientRequestToken=_token(),
                stopRequestDigest="d",
                stopResponse={"status": "STOPPING"},
                stopRequestedAt="2026-10-11T00:00:00Z",
                stopCleanupAttempt=Decimal(1),
            ),
        )

        code, sqs = self._rescan(env)

        assert code == 200
        item = _item(env)
        assert item["status"] == "REGISTERED"
        assert item["cancellationState"] == "NONE"
        assert item["currentRunId"] != _RUN and item["ingestionGeneration"] == 4
        for field in ("stopClientRequestToken", "stopRequestDigest", "stopResponse", "stopRequestedAt"):
            assert field not in item
        sqs.send_message.assert_called_once()

    @pytest.mark.parametrize("status", ["STOPPING", "STOP_FAILED"])
    def test_rescan_is_refused_while_the_stopped_run_may_remain(self, env, status):
        _put(env, _doc_item(status, cancellationState="REQUESTED"))

        code, sqs = self._rescan(env)

        assert code == 409
        sqs.send_message.assert_not_called()
        assert _item(env)["status"] == status

    def test_delete_waits_for_stopping(self, env):
        _put(env, _doc_item("STOPPING", cancellationState="REQUESTED"))

        assert self._delete(env) == 409

    def test_delete_refuses_a_stop_restarted_between_its_read_and_its_write(self, env, monkeypatch):
        """The read sees STOP_FAILED; a stop moves it to STOPPING before the write."""
        _put(env, _doc_item("STOP_FAILED", cancellationState="REQUESTED"))
        real_get = env["dao"].get

        def _stale_then_restarted(key, **kwargs):
            item = real_get(key, **kwargs)
            if not kwargs.get("consistent_read"):
                env["table"].update_item(
                    Key=_KEY,
                    UpdateExpression="SET #s = :s",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={":s": "STOPPING"},
                )
            return item

        monkeypatch.setattr(env["dao"], "get", _stale_then_restarted)

        assert self._delete(env) == 409
        assert _item(env)["status"] == "STOPPING"

    def test_delete_whose_source_changed_to_idle_meanwhile_is_409_not_202(self, env, monkeypatch):
        """The read sees STOP_FAILED, the write meets a STOPPING that has ended by the re-read.

        Nothing was deleted, so the answer must not be 202 DELETING.
        """
        _put(env, _doc_item("STOP_FAILED", cancellationState="REQUESTED"))
        real_update = env["dao"].update

        def _flip_fails_then_settles(key, fields, **kwargs):
            if fields.get("status") == "DELETING":
                env["table"].update_item(
                    Key=_KEY,
                    UpdateExpression="SET #s = :s",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={":s": "STOPPING"},
                )
                try:
                    return real_update(key, fields, **kwargs)
                finally:
                    env["table"].update_item(
                        Key=_KEY,
                        UpdateExpression="SET #s = :s",
                        ExpressionAttributeNames={"#s": "status"},
                        ExpressionAttributeValues={":s": "SCAN_STOPPED"},
                    )
            return real_update(key, fields, **kwargs)

        monkeypatch.setattr(env["dao"], "update", _flip_fails_then_settles)

        assert self._delete(env) == 409
        assert _item(env)["status"] == "SCAN_STOPPED"

    @pytest.mark.parametrize("status", ["SCAN_STOPPED", "STOP_FAILED"])
    def test_delete_is_allowed_after_a_stop(self, env, status):
        _put(env, _doc_item(status, cancellationState="REQUESTED"))
        env["sfn"].start_execution.return_value = {"executionArn": "arn:delete"}
        with patch.object(env["sh"], "_DELETION_STATE_MACHINE_ARN", "arn:aws:states:us-east-1:123:stateMachine:del"):
            assert self._delete(env) == 202
        assert _item(env)["status"] == "DELETING"
