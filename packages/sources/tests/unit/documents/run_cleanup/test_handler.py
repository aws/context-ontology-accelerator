# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Run cleanup Lambda: staging delete, stop finalization, failure branch and reaper.

DynamoDB and S3 are moto, so the cleanup fence and the string-set DELETE are
evaluated as DynamoDB would evaluate them.
"""

from __future__ import annotations

import json
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

_TABLE = "run-cleanup-sources"
_BUCKET = "run-cleanup-bucket"
_NS = "550e8400-e29b-41d4-a716-446655440000"
_DS = "11111111-2222-4333-8444-555555555555"
_RUN = "4a7c45c7-a837-4d4d-85c9-e2edc4c52f03"
_OTHER_RUN = "9d1e0c2a-6b1f-4c1e-9a55-2f7d3c0b8e41"
_KEY = {"PK": f"NS#{_NS}", "SK": f"SRC#{_DS}"}


def _payload(action, **extra):
    return {
        "action": action,
        "namespace_id": _NS,
        "doc_source_id": _DS,
        "tenant_id": "550e8400e29b41d4a71644665",
        "run_id": _RUN,
        "ingestion_generation": 3,
        "cleanup_attempt": 1,
        "bucket_name": _BUCKET,
        "stop_requested_at": "2026-10-11T00:00:00Z",
        **extra,
    }


def _stopping_item(**extra):
    return {
        **_KEY,
        "sourceType": "DOCUMENTS",
        "status": "STOPPING",
        "currentRunId": _RUN,
        "ingestionGeneration": Decimal(3),
        "cancellationState": "REQUESTED",
        "stopCleanupAttempt": Decimal(1),
        "retiredRunIds": {_RUN},
        **extra,
    }


@pytest.fixture()
def env(monkeypatch):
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
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=_BUCKET)

        from coa_common.dao import DynamoDBDAO
        from coa_sources.documents.deletion import cleanup_handler
        from coa_sources.documents.run_cleanup import handler

        monkeypatch.setattr(handler, "_dao", DynamoDBDAO(_TABLE, region="us-east-1"))
        monkeypatch.setattr(cleanup_handler, "_s3", s3)
        metrics: list[tuple[str, float, dict]] = []
        monkeypatch.setattr(
            handler, "emit_metric", lambda ns, name, value, unit="None", **dims: metrics.append((name, value, dims))
        )
        yield {"handler": handler, "table": table, "s3": s3, "metrics": metrics}


def _item(env):
    return env["table"].get_item(Key=_KEY, ConsistentRead=True).get("Item")


def _metric_names(env):
    return [m[0] for m in env["metrics"]]


@pytest.mark.unit
class TestDeleteStaging:
    def test_deletes_only_the_stopped_runs_prefix(self, env):
        keep = [
            f"{_NS}/staging/{_DS}/{_OTHER_RUN}/a.txt",  # the committed run's staging
            f"{_NS}/staging/{_DS}/legacy-flat.txt",  # pre-run flat layout
            f"{_NS}/uploads/{_DS}/raw.pdf",  # raw upload
        ]
        drop = [f"{_NS}/staging/{_DS}/{_RUN}/a.txt", f"{_NS}/staging/{_DS}/{_RUN}/meta/a.json"]
        for key in keep + drop:
            env["s3"].put_object(Bucket=_BUCKET, Key=key, Body=b"x")

        result = env["handler"].handler(_payload("delete_staging"), None)

        assert result == {"deleted": 2}
        left = {o["Key"] for o in env["s3"].list_objects_v2(Bucket=_BUCKET).get("Contents", [])}
        assert left == set(keep)

    def test_a_write_after_the_delete_fails_the_step_for_a_retry(self, env, monkeypatch):
        """The stopped run's preprocessing task can still be writing staging until it exits."""
        from coa_sources.documents.deletion import cleanup_handler

        key = f"{_NS}/staging/{_DS}/{_RUN}/late.txt"
        real_delete = cleanup_handler._delete_s3_prefix

        def _delete_then_late_write(bucket, prefix):
            count = real_delete(bucket, prefix)
            env["s3"].put_object(Bucket=_BUCKET, Key=key, Body=b"late")
            return count

        monkeypatch.setattr(env["handler"], "_delete_s3_prefix", _delete_then_late_write)

        with pytest.raises(env["handler"].StagingNotEmptyError):
            env["handler"].handler(_payload("delete_staging"), None)
        # The retry then finds and removes the late object.
        monkeypatch.setattr(env["handler"], "_delete_s3_prefix", real_delete)
        assert env["handler"].handler(_payload("delete_staging"), None) == {"deleted": 1}

    @pytest.mark.parametrize(
        "override",
        [
            {"run_id": "../../other"},
            {"run_id": _RUN.upper()},
            {"namespace_id": "not-a-uuid"},
            {"doc_source_id": "a/b"},
            {"ingestion_generation": 0},
            {"cleanup_attempt": "x"},
            {"bucket_name": ""},
        ],
    )
    def test_refuses_input_that_does_not_name_one_run(self, env, override):
        with pytest.raises(ValueError):
            env["handler"].handler(_payload("delete_staging", **override), None)

    def test_unknown_action_raises(self, env):
        with pytest.raises(ValueError, match="Unknown"):
            env["handler"].handler(_payload("drop_everything"), None)


@pytest.mark.unit
class TestFinalizeStop:
    def test_marks_scan_stopped_and_removes_the_retired_run(self, env):
        env["table"].put_item(Item=_stopping_item(retiredRunIds={_RUN, _OTHER_RUN}))

        result = env["handler"].handler(_payload("finalize_stop"), None)

        assert result == {"finalized": True}
        item = _item(env)
        assert item["status"] == "SCAN_STOPPED"
        assert item["retiredRunIds"] == {_OTHER_RUN}
        assert "StopToQuiescentSeconds" in _metric_names(env)

    def test_the_last_retired_run_removes_the_attribute(self, env):
        env["table"].put_item(Item=_stopping_item())

        env["handler"].handler(_payload("finalize_stop"), None)

        assert "retiredRunIds" not in _item(env)

    def test_a_retry_after_the_update_landed_is_finalized(self, env):
        env["table"].put_item(Item=_stopping_item())
        env["handler"].handler(_payload("finalize_stop"), None)

        assert env["handler"].handler(_payload("finalize_stop"), None) == {"finalized": True}

    def test_a_later_attempt_owns_the_source(self, env):
        env["table"].put_item(Item=_stopping_item(stopCleanupAttempt=Decimal(2)))

        result = env["handler"].handler(_payload("finalize_stop", cleanup_attempt=1), None)

        assert result == {"finalized": False}
        assert _item(env)["status"] == "STOPPING"
        assert "FencedWriteRejected" in _metric_names(env)

    def test_a_deleted_source_is_left_alone(self, env):
        result = env["handler"].handler(_payload("finalize_stop"), None)

        assert result == {"finalized": False}
        assert _item(env) is None


@pytest.mark.unit
class TestFailStop:
    def test_records_stop_failed_with_a_fixed_message(self, env):
        env["table"].put_item(Item=_stopping_item())
        cause = json.dumps({"Attachments": [{"Details": [{"Name": "privateIPv4Address", "Value": "10.0.3.17"}]}]})

        result = env["handler"].handler(
            _payload("fail_stop", error={"Error": "States.TaskFailed", "Cause": cause}), None
        )

        assert result == {"recorded": True}
        item = _item(env)
        assert item["status"] == "STOP_FAILED"
        assert item["errorMessage"].startswith("STOP_CLEANUP_FAILED:")
        assert "(States.TaskFailed)" in item["errorMessage"]
        # The raw Cause stays in the execution history, never on the source.
        assert "10.0.3.17" not in item["errorMessage"]
        assert item["retiredRunIds"] == {_RUN}
        assert _metric_names(env) == ["RunCleanupFailed", "StopFailed"]

    def test_an_error_name_that_is_not_an_identifier_is_not_echoed(self, env):
        env["table"].put_item(Item=_stopping_item())

        env["handler"].handler(_payload("fail_stop", error={"Error": "<script>alert(1)</script>"}), None)

        assert "(Unknown)" in _item(env)["errorMessage"]

    def test_does_not_overwrite_a_source_that_moved_on(self, env):
        env["table"].put_item(Item=_stopping_item(status="SCAN_STOPPED"))

        result = env["handler"].handler(_payload("fail_stop", error={"Error": "States.TaskFailed"}), None)

        assert result == {"recorded": False}
        assert _item(env)["status"] == "SCAN_STOPPED"
        assert _metric_names(env) == ["RunCleanupFailed"]


def _status_event(status, input_payload, error=None):
    return {
        "source": "aws.states",
        "detail-type": "Step Functions Execution Status Change",
        "detail": {
            "executionArn": "arn:aws:states:us-east-1:123:execution:run-cleanup:stop-x",
            "status": status,
            "input": json.dumps(input_payload),
            "error": error,
        },
    }


@pytest.mark.unit
class TestReaper:
    @pytest.mark.parametrize("status", ["TIMED_OUT", "ABORTED"])
    def test_ends_a_cleanup_that_never_reached_its_failure_branch(self, env, status):
        env["table"].put_item(Item=_stopping_item())
        payload = {k: v for k, v in _payload("delete_staging").items() if k != "action"}

        result = env["handler"].handler(_status_event(status, payload), None)

        assert result == {"recorded": True}
        assert _item(env)["status"] == "STOP_FAILED"
        assert sorted(_metric_names(env)) == ["RunCleanupFailed", "StopFailed"]

    def test_a_failed_execution_already_recorded_by_the_branch_is_not_counted_twice(self, env):
        env["table"].put_item(Item=_stopping_item(status="STOP_FAILED"))
        payload = {k: v for k, v in _payload("delete_staging").items() if k != "action"}

        result = env["handler"].handler(_status_event("FAILED", payload, error="States.TaskFailed"), None)

        assert result == {"recorded": False}
        assert _metric_names(env) == []

    def test_a_late_event_of_an_earlier_attempt_cannot_fail_the_current_one(self, env):
        """A stop restarted the cleanup as attempt 2; attempt 1's FAILED event arrives late."""
        env["table"].put_item(Item=_stopping_item(stopCleanupAttempt=Decimal(2)))
        payload = {k: v for k, v in _payload("delete_staging", cleanup_attempt=1).items() if k != "action"}

        result = env["handler"].handler(_status_event("FAILED", payload, error="States.TaskFailed"), None)

        assert result == {"recorded": False}
        assert _item(env)["status"] == "STOPPING"

    def test_ignores_succeeded_and_unparseable_events(self, env):
        env["table"].put_item(Item=_stopping_item())
        payload = {k: v for k, v in _payload("delete_staging").items() if k != "action"}

        assert env["handler"].handler(_status_event("SUCCEEDED", payload), None) == {"recorded": False}
        bad = _status_event("FAILED", {})
        bad["detail"]["input"] = "{not json"
        assert env["handler"].handler(bad, None) == {"recorded": False}
        assert _item(env)["status"] == "STOPPING"


_REAPER_INPUT = {k: v for k, v in _payload("delete_staging").items() if k != "action"}


@pytest.mark.unit
class TestCleanupFenceRun:
    """Every new stop resets the attempt to 1, so run, generation and the stop itself fence a late write."""

    @pytest.mark.parametrize(
        "moved_on",
        [
            {"currentRunId": _OTHER_RUN},
            {"ingestionGeneration": Decimal(4)},
            {"cancellationState": "NONE"},
        ],
        ids=["other-run", "other-generation", "stop-not-requested"],
    )
    @pytest.mark.parametrize(
        "event",
        [
            _payload("finalize_stop"),
            _payload("fail_stop", error={"Error": "States.TaskFailed"}),
            _status_event("TIMED_OUT", _REAPER_INPUT),
        ],
        ids=["finalize", "fail", "reaper"],
    )
    def test_a_cleanup_of_another_run_leaves_the_source_unchanged(self, env, event, moved_on):
        before = _stopping_item(**moved_on)
        env["table"].put_item(Item=before)

        env["handler"].handler(event, None)

        assert _item(env) == before


@pytest.mark.unit
def test_stop_cleanup_execution_names_differ_per_attempt():
    from coa_common.constants import stop_cleanup_execution_name

    first = stop_cleanup_execution_name(_RUN, 3, 1)
    assert first == f"stop-{_RUN}-g3-a1"
    assert stop_cleanup_execution_name(_RUN, 3, 2) != first
    # Step Functions execution names: at most 80 characters.
    assert len(stop_cleanup_execution_name(_RUN, 10**9, 10**6)) <= 80


@pytest.mark.unit
def test_the_lambda_builds_its_own_dao(env, monkeypatch):
    """Every other test injects ``_dao``; the deployed Lambda builds it from its env.

    The first Tokyo run failed FinalizeStop and RecordStopFailed with
    ``DynamoDBDAO.__init__() missing 1 required keyword-only argument: 'region'``,
    which no test reached because ``_get_dao`` never ran.
    """
    handler = env["handler"]
    monkeypatch.setattr(handler, "_dao", None)
    monkeypatch.setattr(handler, "_SOURCES_TABLE", _TABLE)
    monkeypatch.setattr(handler, "_AWS_REGION", "us-east-1", raising=False)
    env["table"].put_item(Item=_stopping_item())

    handler.handler(_payload("finalize_stop"), None)

    assert _item(env)["status"] == "SCAN_STOPPED"


@pytest.mark.unit
def test_stop_statuses_match_the_generated_source_status():
    # The cleanup Lambda's bundle has no generated models, so it writes these
    # mirrors; renaming a SourceStatus member must fail here, not in a deploy.
    from coa_common import constants
    from coa_control_plane_server.models.source_status import SourceStatus

    assert SourceStatus.STOPPING.value == constants.SOURCE_STATUS_STOPPING
    assert SourceStatus.SCAN_STOPPED.value == constants.SOURCE_STATUS_SCAN_STOPPED
    assert SourceStatus.STOP_FAILED.value == constants.SOURCE_STATUS_STOP_FAILED
