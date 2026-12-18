# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""OSI admission checks every target before lookup; workers apply their owner's current authority."""

from __future__ import annotations

import hashlib
import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_common.dao.dynamodb import DynamoDBDAO
from coa_metrics import metric_grant
from coa_metrics.api.get_import_job import handler as get_import_job_handler
from coa_metrics.api.import_osi import StagedImportSource
from coa_metrics.api.import_osi import handler as import_handler
from coa_metrics.api.import_worker import _process_chunk
from coa_metrics.neptune_client import MetricDefinition, MetricDialect
from coa_metrics.source_status import PERMISSIVE_ENV

from .test_allowed_metrics import NS, ONLY_REVENUE, USER, _grants
from .test_allowed_metrics import _rrm as _rrm  # noqa: F401  (the RRM table and DAO stub, autouse)
from .test_async_import import _read_import_job, _seed_import_job
from .test_async_import import moto_import_jobs_table as moto_import_jobs_table  # noqa: F401  (fixture)

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants, pytest.mark.usefixtures("job_role_policies")]

WORKER_ROLE = {"resourceId": "ns-1", "role": "data-steward", "principalKey": f"User::{USER['userId']}"}
SECRET_AUTHOR = "secret-steward@example.com"
OSI = """\
osi_spec_version: "1.0"
metrics:
  - name: revenue
    description: "Revenue"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT SUM(amount) FROM orders"
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-1
          source_table: orders
  - name: cost
    description: "Cost"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT SUM(cost) FROM orders"
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-1
          source_table: orders
"""
CONFLICT = "a metric named '{name}' already exists in namespace '{ns}'; it was not overwritten"


def _existing(name: str, author: str) -> MetricDefinition:
    return MetricDefinition(
        name=name,
        description=f"the stored {name}, private-description",
        expression_dialects=[MetricDialect(dialect="trino", expression="SELECT private_column FROM private_table")],
        data_source_id="ds-private",
        source_table="private_table",
        defined_by=author,
        effective_from="2026-01-01",
    )


class _Store:
    def __init__(self, metrics: dict[str, MetricDefinition]) -> None:
        self.metrics = dict(metrics)
        self.writes: list[tuple[str, str]] = []
        self.tokens: dict[str, str] = {}  # the write token each stored metric still holds, as the store keeps it

    def get_metric(self, namespace: str, name: str) -> MetricDefinition | None:
        return self.metrics.get(name)

    def create_metric(
        self, namespace: str, metric: MetricDefinition, keep_token: bool = False, token: str | None = None
    ) -> str | None:
        self.writes.append(("create", metric.name))
        self.metrics[metric.name] = metric
        if keep_token and token:
            self.tokens[metric.name] = token
        return token

    def update_metric(self, namespace: str, name: str, metric: MetricDefinition) -> None:
        self.writes.append(("update", name))
        self.metrics[name] = metric
        self.tokens.pop(name, None)

    def holds_token(self, namespace: str, name: str, token: str) -> bool:
        return self.tokens.get(name) == token

    def release_token(self, namespace: str, name: str, token: str) -> None:
        self.tokens.pop(name, None)

    def resolve_class_uris(self, namespace: str, concepts: list[str]) -> list[str]:
        return concepts

    def validate_metric_definition(self, namespace: str, metric: MetricDefinition) -> None:
        return None


def _stored() -> dict[str, MetricDefinition]:
    return {"revenue": _existing("revenue", "revenue-steward@example.com"), "cost": _existing("cost", SECRET_AUTHOR)}


@pytest.fixture(autouse=True)
def _permissive_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PERMISSIVE_ENV, "true")


def _event(*, identity: bool = True, namespace: str = NS) -> dict[str, Any]:
    return {
        "httpMethod": "POST",
        "pathParameters": {"namespaceId": namespace},
        "body": json.dumps({"content": OSI}),
        "requestContext": {"authorizer": dict(USER)} if identity else {},
    }


def _sync_import(store: _Store, **kw: Any) -> tuple[int, Any]:
    with (
        patch("coa_metrics.api.import_osi._IMPORT_QUEUE_URL", ""),
        patch("coa_metrics.api.import_osi._get_neptune", return_value=store),
        patch("coa_metrics.api.import_osi._get_opensearch", return_value=MagicMock()),
    ):
        response = import_handler(_event(**kw), None)
    return response["statusCode"], json.loads(response["body"])


def _no_private_field(text: str) -> None:
    for private in (SECRET_AUTHOR, "private-description", "private_column", "private_table", "ds-private"):
        assert private not in text


def _digests(namespace: str, names: list[str]) -> list[str]:
    """What report mode logs for hidden names: a digest of each, never the name."""
    return sorted(hashlib.sha256(f"{namespace}/{n}".encode()).hexdigest()[:12] for n in names)


def _logged_would_hide(log: MagicMock, names: list[str]) -> bool:
    """A module logger replaced outright, not capture_logs or a bare patch.object: the loggers are cached on first
    use, and either would bind metric_grant's logger here and blind the captures of later test files."""
    return any(
        c.args == ("metric_grant_would_hide",)
        and c.kwargs["hidden_digests"] == _digests(c.kwargs["namespace"], names)
        and not set(names) & set(map(str, c.kwargs.values()))
        for c in log.warning.call_args_list
    )


def test_sync_import_refuses_the_whole_request_before_a_denied_target_is_looked_up() -> None:
    store = _Store(_stored())
    with _grants(ONLY_REVENUE):
        status, body = _sync_import(store)
    assert (status, body) == (403, {"message": "Access denied"})
    assert store.writes == []
    assert store.metrics["cost"].defined_by == SECRET_AUTHOR
    _no_private_field(json.dumps(body))


def test_sync_import_refuses_an_ungranted_new_name_and_an_unrestricted_caller_still_overwrites() -> None:
    store = _Store({"revenue": _existing("revenue", "revenue-steward@example.com")})
    with _grants(ONLY_REVENUE):
        assert _sync_import(store) == (403, {"message": "Access denied"})
    assert store.writes == []

    store = _Store(_stored())
    with _grants({"resourceId": NS, "role": "data-analyst"}):
        status, body = _sync_import(store)
    assert status == 200
    assert store.writes == [("update", "revenue"), ("update", "cost")]
    assert body["metricsUpdated"] == 2


def test_report_mode_overwrites_as_today_and_logs_what_strict_would_refuse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("METRIC_GRANT_MODE", "report")
    monkeypatch.setenv("METRIC_GRANT_REPORT_UNTIL", "2999-01-01T00:00:00Z")  # report mode is a window with an end
    store = _Store(_stored())
    with _grants(ONLY_REVENUE), patch.object(metric_grant, "logger", MagicMock()) as log:
        assert _sync_import(store)[0] == 200
    assert store.writes == [("update", "revenue"), ("update", "cost")]
    assert _logged_would_hide(log, ["cost"])


def test_import_without_identity_is_refused_before_anything_is_read_or_written() -> None:
    store = _Store(_stored())
    with _grants(ONLY_REVENUE):
        status, body = _sync_import(store, identity=False)
    assert (status, body) == (403, {"message": "Access denied"})
    assert store.writes == []


def _async_import(job_store: MagicMock) -> tuple[int, Any]:
    with (
        patch("coa_metrics.api.import_osi._IMPORT_QUEUE_URL", "https://sqs.example.com/queue"),
        patch("coa_metrics.api.import_osi._get_sqs", return_value=MagicMock()),
        patch(
            "coa_metrics.api.import_osi._write_to_s3",
            return_value=StagedImportSource(key=f"{NS}/imports/jobs/staged.yaml", version_id="v1"),
        ),
        patch("coa_metrics.api.import_job_store.create_job", job_store),
    ):
        response = import_handler(_event(), None)
    return response["statusCode"], json.loads(response["body"])


def test_async_import_records_the_callers_grant_on_the_job() -> None:
    job_store = MagicMock(return_value={"jobId": "j-1", "status": "IN_PROGRESS"})
    with _grants({**ONLY_REVENUE, "allowedMetrics": ["revenue", "cost"]}):
        assert _async_import(job_store)[0] == 202
    assert job_store.call_args.kwargs["metric_grant"] == {"allowedMetrics": ["cost", "revenue"], "strict": True}

    with _grants({"resourceId": NS, "role": "data-analyst"}):
        assert _async_import(job_store)[0] == 202
    assert job_store.call_args.kwargs["metric_grant"] == {"allowedMetrics": None, "strict": True}


def test_create_job_stores_the_grant() -> None:
    from coa_metrics.api.import_job_store import create_job

    table = MagicMock()
    with patch("coa_metrics.api.import_job_store._get_table", return_value=table):
        create_job(NS, "k", 2, metric_grant={"allowedMetrics": ["revenue"], "strict": True}, caller_context=dict(USER))
    assert table.put_item.call_args.kwargs["Item"]["metricGrant"] == {"allowedMetrics": ["revenue"], "strict": True}


def _definition(osi_metric: Any, document: Any, caller: str) -> MetricDefinition:
    return MetricDefinition(
        name=osi_metric.name,
        description=f"imported {osi_metric.name}",
        expression_dialects=[MetricDialect(dialect="trino", expression="SELECT 1")],
        data_source_id="ds-1",
        source_table="orders",
        defined_by=caller,
        effective_from="2026-08-24",
    )


def _run_worker(job_id: str, store: _Store) -> None:
    checkpoint = b""

    def put_object(**kwargs: Any) -> dict[str, str]:
        nonlocal checkpoint
        checkpoint = kwargs["Body"]
        return {"VersionId": "plan-version"}

    def get_object(**kwargs: Any) -> dict[str, Any]:
        body = MagicMock()
        if "/imports/checkpoints/" in kwargs["Key"]:
            body.read.return_value = checkpoint
            return {"VersionId": "plan-version", "Body": body}
        body.read.return_value = b"yaml"
        return {"VersionId": "source-version", "Body": body}

    document = MagicMock(datasets=[])
    document.metrics = [MagicMock(), MagicMock()]
    document.metrics[0].name, document.metrics[1].name = "revenue", "cost"
    s3 = MagicMock()
    s3.put_object.side_effect = put_object
    s3.get_object.side_effect = get_object
    with (
        patch("coa_metrics.api.import_worker._get_s3", return_value=s3),
        patch("coa_metrics.api.import_worker.parse_osi_yaml", return_value=MagicMock(success=True, document=document)),
        patch("coa_metrics.api.import_worker._get_neptune", return_value=store),
        patch("coa_metrics.api.import_worker._get_sqs"),
        patch("coa_metrics.api.import_worker._osi_metric_to_definition", side_effect=_definition),
    ):
        _process_chunk(
            {
                "namespaceId": "ns-1",
                "jobId": job_id,
                "s3Key": "ns-1/imports/jobs/source.yaml",
                "offset": 0,
                "chunkSize": 50,
            }
        )


def _get_import_job(job_id: str) -> dict[str, Any]:
    event = {
        "pathParameters": {"namespaceId": "ns-1", "jobId": job_id},
        "requestContext": {"authorizer": dict(USER)},
    }
    with _grants({"resourceId": "ns-1", "role": "data-steward"}):
        response = get_import_job_handler(event, None)
    assert response["statusCode"] == 200
    return json.loads(response["body"])


def test_worker_refuses_to_overwrite_a_denied_metric_and_get_import_job_names_none_of_its_fields(
    moto_import_jobs_table: Any,  # noqa: F811
) -> None:
    key = _seed_import_job(
        moto_import_jobs_table,
        "j-grant",
        metricGrant={"allowedMetrics": ["revenue"], "strict": True},
        grantCaller=dict(USER),
    )
    store = _Store(_stored())
    with _grants({**WORKER_ROLE, "allowedMetrics": ["revenue"]}):
        _run_worker("j-grant", store)

    assert store.writes == [("update", "revenue")]
    assert store.metrics["cost"].defined_by == SECRET_AUTHOR
    job = _read_import_job(moto_import_jobs_table, key)
    assert job["status"] == "COMPLETED"
    assert (job["metricsCreated"], job["metricsUpdated"]) == (0, 1)
    assert job["errors"] == ["cost: Access denied"]
    assert job["warnings"] == [
        "Metric 'revenue' overwritten (had existing metadata authored by revenue-steward@example.com)"
    ]
    reply = _get_import_job("j-grant")
    assert reply["errors"] == job["errors"]
    _no_private_field(json.dumps(reply))
    assert "metricGrant" not in reply


def test_worker_report_mode_grant_overwrites_as_today(moto_import_jobs_table: Any) -> None:  # noqa: F811
    _seed_import_job(
        moto_import_jobs_table,
        "j-report",
        metricGrant={"allowedMetrics": ["revenue"], "strict": False},
        grantCaller=dict(USER),
    )
    store = _Store(_stored())
    report_window = {"METRIC_GRANT_MODE": "report", "METRIC_GRANT_REPORT_UNTIL": "2999-01-01T00:00:00Z"}
    with (
        patch("coa_metrics.metric_grant.logger", new=MagicMock()) as log,
        patch.dict("os.environ", report_window),
        _grants({**WORKER_ROLE, "allowedMetrics": ["revenue"]}),
    ):
        _run_worker("j-report", store)
    assert store.writes == [("update", "revenue"), ("update", "cost")]
    assert _logged_would_hide(log, ["cost"])


def test_worker_rechecks_current_grant_between_applied_targets(
    moto_import_jobs_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_import_job(moto_import_jobs_table, "j-revoked", grantCaller=dict(USER))
    allowed = ["revenue", "cost"]

    def query_all(*_args: Any) -> list[dict[str, Any]]:
        return [{**WORKER_ROLE, "allowedMetrics": list(allowed)}]

    monkeypatch.setattr(DynamoDBDAO, "query_all", query_all)
    store = _Store(_stored())
    update = store.update_metric

    def revoke_after_update(namespace: str, name: str, metric: MetricDefinition) -> None:
        update(namespace, name, metric)
        allowed.clear()

    store.update_metric = revoke_after_update
    _run_worker("j-revoked", store)
    assert store.writes == [("update", "revenue")]


def test_worker_rechecks_current_grant_before_token_cleanup(
    moto_import_jobs_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coa_metrics.api import import_worker

    _seed_import_job(moto_import_jobs_table, "j-cleanup-revoked", grantCaller=dict(USER))
    allowed = ["revenue", "cost"]
    monkeypatch.setattr(
        DynamoDBDAO,
        "query_all",
        lambda *_: [{**WORKER_ROLE, "allowedMetrics": list(allowed)}],
    )
    writer = MagicMock()
    writer.governed.return_value = None
    monkeypatch.setattr(import_worker, "_writer", lambda *_: writer)
    store = _Store({})
    release = MagicMock(wraps=store.release_token)
    store.release_token = release

    def create_then_revoke(
        namespace: str,
        definition: MetricDefinition,
        _neptune: Any,
        token: str,
        _writer: Any,
        _expected_digest: str | None = None,
    ) -> bool:
        store.create_metric(namespace, definition, keep_token=True, token=token)
        if definition.name == "cost":
            allowed.clear()
        return True

    monkeypatch.setattr(import_worker, "_converge", create_then_revoke)
    _run_worker("j-cleanup-revoked", store)
    assert store.writes == [("create", "revenue"), ("create", "cost")]
    release.assert_not_called()


def test_worker_job_queued_without_a_trusted_owner_refuses_every_write(
    moto_import_jobs_table: Any,  # noqa: F811
) -> None:
    """A pre-upgrade job without an owner cannot establish current authority."""
    key = _seed_import_job(moto_import_jobs_table, "j-legacy")
    store = _Store({"cost": _existing("cost", SECRET_AUTHOR)})
    _run_worker("j-legacy", store)

    assert store.writes == []
    job = _read_import_job(moto_import_jobs_table, key)
    assert job["status"] == "COMPLETED"
    assert (job["metricsCreated"], job["metricsUpdated"]) == (0, 0)
    assert job["errors"] == ["revenue: Access denied", "cost: Access denied"]


def test_worker_job_with_a_schema_but_no_grant_refuses_every_write(
    moto_import_jobs_table: Any,  # noqa: F811
) -> None:
    """Only a job carrying neither field was written by the previous release; this one was written since."""
    key = _seed_import_job(moto_import_jobs_table, "j-schema", jobSchema=2)
    store = _Store({"cost": _existing("cost", SECRET_AUTHOR)})
    _run_worker("j-schema", store)

    assert store.writes == []
    job = _read_import_job(moto_import_jobs_table, key)
    assert job["errors"] == ["revenue: Access denied", "cost: Access denied"]


@pytest.mark.parametrize("record", ["not-a-grant", {"allowedMetrics": "revenue"}, {"strict": "yes"}])
def test_worker_job_with_a_malformed_grant_refuses_every_write(
    moto_import_jobs_table: Any,  # noqa: F811
    record: Any,
) -> None:
    key = _seed_import_job(moto_import_jobs_table, "j-malformed", metricGrant=record)
    store = _Store({"cost": _existing("cost", SECRET_AUTHOR)})
    _run_worker("j-malformed", store)

    assert store.writes == []
    job = _read_import_job(moto_import_jobs_table, key)
    assert job["errors"] == ["revenue: Access denied", "cost: Access denied"]
    _no_private_field(json.dumps(_get_import_job("j-malformed")))
