# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Deleting the domain ontology interacts with versions: blocked mid-deploy, then stops serving."""

from __future__ import annotations

import contextlib
import importlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from coa_ontology import dynamo_store, induce_catalog
from coa_ontology.catalog.routers import ontologies
from coa_ontology.versions import deploy as version_deploy
from coa_ontology.versions import registry, storage
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

NS = "ns-1"
ONTO = "https://example.com/onto"
OTHER = "https://example.com/other"
EMIT = "coa_ontology.versions.deploy.emit_ontology_deployed"


class _InlineThread:
    """Run the delete worker inline, so the test observes the lock after the worker finished."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target, self._args, self._kwargs = target, args, kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


def _stores(graph=None, vector=None):
    graph = graph or MagicMock()
    vector = vector or MagicMock()
    vector.list_searchable_entity_uris.return_value = []
    return patch.object(ontologies, "_stores", return_value=(graph, vector))


def _http() -> TestClient:
    app = FastAPI()
    app.include_router(ontologies.router, prefix="/ontologies")
    return TestClient(app)


def _delete(**params):
    return _http().delete("/ontologies/", params={"namespace": NS, **params})


def _graph_with(uri: str) -> MagicMock:
    graph = MagicMock()
    graph.get_ontology_by_uri.return_value = {"uri": uri}
    return graph


def _induced(*ontology_ids: str) -> None:
    for oid in ontology_ids:
        dynamo_store.put_ontology_registry(NS, oid, {"uri": oid, "ontology_type": "induced"})


def _serve_v1(aws) -> None:
    """v1 of ONTO is published, ACTIVE and copied to ``latest/``."""
    registry.reserve_next_version(NS, ontology_id=ONTO, source="PROPOSAL", source_proposal_id="p", created_by="a")
    registry.mark_published(NS, 1, files={}, diff_summary={}, source_proposals=[])
    registry.set_active(NS, version=1, deployment_id="d", deployed_by="a")
    _put_latest(aws)


def _put_latest(aws) -> None:
    aws.s3.put_object(Bucket=aws.bucket, Key=f"ontologies/{NS}/latest/ontology.ttl", Body=b"x")


def _publish_v2_of_other(*, deploy: bool = False, aws=None) -> None:
    registry.reserve_next_version(NS, ontology_id=OTHER, source="PROPOSAL", source_proposal_id="p2", created_by="a")
    registry.mark_published(NS, 2, files={}, diff_summary={}, source_proposals=[])
    if deploy:
        registry.set_active(NS, version=2, deployment_id="d-2", deployed_by="a")
        aws.s3.put_object(Bucket=aws.bucket, Key=f"ontologies/{NS}/latest/ontology.ttl", Body=b"y")


def _first_delete_leaves_latest(aws, monkeypatch) -> None:
    """Delete ONTO (served as v1) while ``clear_latest`` keeps failing: ACTIVE is reset, ``latest/`` is not."""
    monkeypatch.setattr(version_deploy, "_STEP_BACKOFF_SECONDS", 0)
    _serve_v1(aws)
    _induced(ONTO)
    with (
        _stores(_graph_with(ONTO)),
        patch.object(ontologies, "Thread", _InlineThread),
        patch(EMIT),
        patch.object(storage, "clear_latest", side_effect=RuntimeError("S3 down")),
    ):
        assert _delete(ontology_id=ONTO).status_code == 202
    assert dynamo_store.get_ontology_registry(NS, ONTO)["delete_error"].startswith("Version reset failed")
    active = registry.get_active(NS)
    assert active["version"] is None and active["reset_after_version"] == 1
    assert active["reset_by_ontology_id"] == ONTO
    assert storage.read_latest(NS, "ontology.ttl") == "x"


def _retry_delete(ontology_id: str = ONTO):
    with _stores(_graph_with(ontology_id)), patch.object(ontologies, "Thread", _InlineThread), patch(EMIT) as emit:
        assert _delete(ontology_id=ontology_id).status_code == 202
    return emit


def _age_version(aws, version: int, seconds: int) -> None:
    old = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    aws.table.update_item(
        Key={"PK": f"NAMESPACE#{NS}", "SK": f"VERSION#{version:06d}"},
        UpdateExpression="SET updated_at = :t",
        ExpressionAttributeValues={":t": old},
    )


# ── Single-ontology delete holds the deploy lock ──────────────────────────


def test_delete_is_refused_while_a_deployment_runs(versions_aws):
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "induced"})
    registry.acquire_deploy_lock(NS, "d-1")
    graph = _graph_with(ONTO)
    with _stores(graph):
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 409 and "d-1" in r.json()["detail"]
    assert registry.deploy_lock_holder(NS) == "d-1"
    assert dynamo_store.get_ontology_registry(NS, ONTO).get("status") is None
    graph.delete_ontology.assert_not_called()


def test_delete_holds_the_deploy_lock_until_the_worker_finishes(versions_aws):
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "induced"})
    graph = _graph_with(ONTO)
    holders: list[str | None] = []
    graph.delete_ontology.side_effect = lambda _id: holders.append(registry.deploy_lock_holder(NS))
    with (
        _stores(graph),
        patch.object(ontologies, "Thread", _InlineThread),
        patch("coa_ontology.versions.deploy.emit_ontology_deployed"),
    ):
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 202
    assert len(holders) == 1 and (holders[0] or "").startswith("delete-")
    assert registry.deploy_lock_holder(NS) is None
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None


def test_induced_guard_refusal_releases_the_lock(versions_aws):
    uploaded = "https://example.com/uploaded"
    dynamo_store.put_ontology_registry(NS, uploaded, {"uri": uploaded, "ontology_type": "user_uploaded"})
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "induced"})
    graph = _graph_with(uploaded)
    with _stores(graph):
        r = _delete(ontology_id=uploaded)
    assert r.status_code == 409 and "induced ontologies exist" in r.json()["detail"]
    assert registry.deploy_lock_holder(NS) is None
    graph.delete_ontology.assert_not_called()


def test_status_flip_failure_releases_the_lock(versions_aws):
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "induced"})
    graph = _graph_with(ONTO)
    with _stores(graph), patch.object(dynamo_store, "update_ontology_registry", side_effect=RuntimeError("throttled")):
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 500
    assert registry.deploy_lock_holder(NS) is None
    graph.delete_ontology.assert_not_called()


def test_worker_releases_the_lock_when_the_graph_drop_fails(versions_aws):
    registry.acquire_deploy_lock(NS, "delete-1")
    graph = MagicMock()
    graph.delete_ontology.side_effect = RuntimeError("Neptune throttled")
    with _stores(graph):
        ontologies._delete_ontology_backend(NS, ONTO, [], version_reset="reset", lock_id="delete-1")
    assert registry.deploy_lock_holder(NS) is None


def test_worker_heartbeats_the_lock_after_the_graph_drop_the_embedding_teardown_and_the_proposals(versions_aws):
    registry.acquire_deploy_lock(NS, "delete-1")
    graph, vector = MagicMock(), MagicMock()
    with patch.object(registry, "heartbeat_deploy_lock", wraps=registry.heartbeat_deploy_lock) as beat:
        beats_seen: list[int] = []
        graph.delete_ontology.side_effect = lambda _id: beats_seen.append(beat.call_count)
        vector.delete_embeddings_for_ontology.side_effect = lambda *_a, **_k: beats_seen.append(beat.call_count)
        with _stores(graph, vector):
            ontologies._delete_ontology_backend(NS, ONTO, [], lock_id="delete-1")
    assert beats_seen == [1, 2]  # it also refreshes the lock just before the drop
    assert beat.call_count == 4
    beat.assert_called_with(NS, "delete-1")
    assert registry.deploy_lock_holder(NS) is None


# ── Single-ontology delete vs. other holders of the lock ─────────────────


def test_reissued_delete_while_its_own_delete_runs_is_accepted_without_a_second_worker(versions_aws):
    _induced(ONTO)
    graph = _graph_with(ONTO)
    with _stores(graph), patch.object(ontologies, "Thread") as thread:
        first = _delete(ontology_id=ONTO)
        holder = registry.deploy_lock_holder(NS)
        again = _delete(ontology_id=ONTO)
    assert first.status_code == 202 and again.status_code == 202
    assert thread.call_count == 1
    row = dynamo_store.get_ontology_registry(NS, ONTO)
    assert row["status"] == "deleting" and row["delete_lock_id"] == holder
    assert registry.deploy_lock_holder(NS) == holder


@pytest.mark.parametrize(
    "row",
    [
        {},
        {"status": "deleting", "delete_lock_id": "delete-dead"},
        {"status": "deleting", "delete_error": "Graph delete failed: throttled", "delete_lock_id": "delete-dead"},
        {"status": "deleting"},
    ],
    ids=["live", "own-dead", "own-failed-earlier", "legacy"],
)
def test_delete_while_another_delete_runs_is_refused(versions_aws, row):
    dynamo_store.put_ontology_registry(NS, OTHER, {"uri": OTHER, "ontology_type": "induced", **row})
    registry.acquire_deploy_lock(NS, "delete-running")
    graph = _graph_with(OTHER)
    with _stores(graph), patch.object(ontologies, "Thread") as thread:
        r = _delete(ontology_id=OTHER)
    assert r.status_code == 409
    assert r.json()["detail"] == "Another ontology delete is in progress in this namespace; retry shortly."
    thread.assert_not_called()
    assert registry.deploy_lock_holder(NS) == "delete-running"


def test_reissued_delete_while_its_own_failed_worker_is_finishing_is_refused(versions_aws):
    dynamo_store.put_ontology_registry(
        NS,
        ONTO,
        {
            "uri": ONTO,
            "ontology_type": "induced",
            "status": "deleting",
            "delete_error": "Graph delete failed: throttled",
            "delete_lock_id": "delete-running",
        },
    )
    registry.acquire_deploy_lock(NS, "delete-running")
    with _stores(_graph_with(ONTO)), patch.object(ontologies, "Thread") as thread:
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 409
    assert r.json()["detail"] == "This ontology's previous delete is still finishing; retry shortly."
    thread.assert_not_called()


def test_a_lock_holder_that_vanished_is_reported_generically(versions_aws):
    _induced(ONTO)
    with (
        _stores(_graph_with(ONTO)),
        patch.object(registry, "acquire_delete_lock", side_effect=registry.DeployLockHeldError("")),
        patch.object(ontologies, "Thread") as thread,
    ):
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 409
    assert r.json()["detail"] == "Another deployment or delete is in progress in this namespace; retry shortly."
    thread.assert_not_called()


def test_the_registry_row_is_read_again_once_the_lock_is_held(versions_aws: Any) -> None:
    acquire = registry.acquire_delete_lock

    def acquire_after_a_deployment_wrote_the_row(namespace: str, holder: str, ontology_id: str) -> None:
        _induced(ONTO)  # the deployment that held the lock wrote the row before releasing it
        acquire(namespace, holder, ontology_id)

    with (
        _stores(_graph_with(ONTO)),
        patch.object(registry, "acquire_delete_lock", side_effect=acquire_after_a_deployment_wrote_the_row),
        patch.object(ontologies, "Thread"),
    ):
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 202
    assert dynamo_store.get_ontology_registry(NS, ONTO)["status"] == "deleting"


def test_delete_is_refused_while_a_version_of_the_ontology_publishes(versions_aws):
    registry.reserve_next_version(NS, ontology_id=ONTO, source="PROPOSAL", source_proposal_id="p", created_by="a")
    _induced(ONTO)
    graph = _graph_with(ONTO)
    with _stores(graph), patch.object(ontologies, "Thread") as thread:
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 409
    assert r.json()["detail"] == "A version publish is in progress; retry after it finishes."
    thread.assert_not_called()
    assert registry.deploy_lock_holder(NS) is None
    assert dynamo_store.get_ontology_registry(NS, ONTO).get("status") is None


def test_a_publish_of_the_domain_ontology_does_not_block_deleting_another_one(versions_aws):
    registry.reserve_next_version(NS, ontology_id=ONTO, source="PROPOSAL", source_proposal_id="p", created_by="a")
    _induced(ONTO, OTHER)
    with _stores(_graph_with(OTHER)), patch.object(ontologies, "Thread", _InlineThread), patch(EMIT) as emit:
        r = _delete(ontology_id=OTHER)
    assert r.status_code == 202
    assert dynamo_store.get_ontology_registry(NS, OTHER) is None
    assert registry.get_version(NS, 1)["status"] == registry.PUBLISHING
    emit.assert_not_called()


@pytest.mark.parametrize("deleted", [OTHER, ONTO], ids=["the-publishing-one", "the-served-one"])
def test_a_publish_blocks_deleting_its_ontology_and_a_delete_that_resets_serving(versions_aws, deleted):
    # Each condition alone: v2 publishes OTHER (deleting OTHER does not reset ACTIVE = v1 of ONTO),
    # and deleting ONTO resets serving while another ontology's version publishes.
    _serve_v1(versions_aws)
    registry.reserve_next_version(NS, ontology_id=OTHER, source="PROPOSAL", source_proposal_id="p2", created_by="a")
    _induced(ONTO, OTHER)
    graph = _graph_with(deleted)
    with _stores(graph), patch.object(ontologies, "Thread") as thread:
        r = _delete(ontology_id=deleted)
    assert r.status_code == 409
    assert r.json()["detail"] == "A version publish is in progress; retry after it finishes."
    thread.assert_not_called()
    assert registry.deploy_lock_holder(NS) is None


def test_a_publish_blocks_resuming_a_partial_reset(versions_aws, monkeypatch):
    _first_delete_leaves_latest(versions_aws, monkeypatch)
    registry.reserve_next_version(NS, ontology_id=OTHER, source="PROPOSAL", source_proposal_id="p2", created_by="a")
    with _stores(_graph_with(ONTO)), patch.object(ontologies, "Thread") as thread:
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 409
    assert r.json()["detail"] == "A version publish is in progress; retry after it finishes."
    thread.assert_not_called()


def test_a_stale_publish_does_not_block_the_delete(versions_aws):
    registry.reserve_next_version(NS, ontology_id=ONTO, source="PROPOSAL", source_proposal_id="p", created_by="a")
    _age_version(versions_aws, 1, registry.PUBLISH_STALE_SECONDS + 60)
    _induced(ONTO)
    with _stores(_graph_with(ONTO)), patch.object(ontologies, "Thread", _InlineThread), patch(EMIT):
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 202
    assert registry.get_version(NS, 1)["status"] == registry.PUBLISH_FAILED
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None


# ── After the delete: stop serving ────────────────────────────────────────


def test_deleting_the_domain_ontology_stops_serving_it(versions_aws):
    _serve_v1(versions_aws)
    _induced(ONTO)
    with _stores(_graph_with(ONTO)), patch.object(ontologies, "Thread", _InlineThread), patch(EMIT) as emit:
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 202
    active = registry.get_active(NS)
    assert active["version"] is None and active["reset_after_version"] == 1
    assert storage.read_latest(NS, "ontology.ttl") is None
    emit.assert_called_once_with(NS, None, None)
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None
    assert registry.deploy_lock_holder(NS) is None


def test_deleting_the_domain_ontology_empties_latest_before_it_tells_vkg(versions_aws):
    _serve_v1(versions_aws)
    _induced(ONTO)
    calls: list[str] = []
    clear_latest = storage.clear_latest

    def recording_clear_latest(namespace):
        calls.append("clear_latest")
        clear_latest(namespace)

    with (
        _stores(_graph_with(ONTO)),
        patch.object(ontologies, "Thread", _InlineThread),
        patch.object(storage, "clear_latest", side_effect=recording_clear_latest),
        patch(EMIT, side_effect=lambda *_a, **_k: calls.append("emit")) as emit,
    ):
        assert _delete(ontology_id=ONTO).status_code == 202
    emit.assert_called_once_with(NS, None, None)
    assert calls == ["clear_latest", "emit"]
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None


def test_before_any_version_deleting_the_only_induced_ontology_stops_serving_it(versions_aws):
    _put_latest(versions_aws)
    _induced(ONTO)
    with _stores(_graph_with(ONTO)), patch.object(ontologies, "Thread", _InlineThread), patch(EMIT) as emit:
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 202
    active = registry.get_active(NS)
    assert active["version"] is None and active["reset_after_version"] == 0
    assert storage.read_latest(NS, "ontology.ttl") is None
    emit.assert_called_once_with(NS, None, None)


@pytest.mark.parametrize("with_versions", [True, False], ids=["versions", "no-versions"])
def test_deleting_an_induced_ontology_that_is_not_the_domain_one_leaves_serving_alone(versions_aws, with_versions):
    if with_versions:
        _serve_v1(versions_aws)
    else:
        _put_latest(versions_aws)
    _induced(ONTO, OTHER)
    with _stores(_graph_with(OTHER)), patch.object(ontologies, "Thread", _InlineThread), patch(EMIT) as emit:
        r = _delete(ontology_id=OTHER)
    assert r.status_code == 202
    assert dynamo_store.get_ontology_registry(NS, OTHER) is None
    active = registry.get_active(NS)
    if with_versions:
        assert active["version"] == 1
    else:
        assert active is None
    assert storage.read_latest(NS, "ontology.ttl") == "x"
    emit.assert_not_called()


def test_deleting_the_ontology_that_took_over_resets_serving_again(versions_aws):
    # ONTO was deleted; OTHER's v2 was then published and deployed.
    _serve_v1(versions_aws)
    registry.reset_active(NS, ontology_id=ONTO)
    _publish_v2_of_other(deploy=True, aws=versions_aws)
    _induced(OTHER)
    emit = _retry_delete(OTHER)
    active = registry.get_active(NS)
    assert active["version"] is None and active["reset_after_version"] == 2
    assert active["reset_by_ontology_id"] == OTHER
    assert storage.read_latest(NS, "ontology.ttl") is None
    emit.assert_called_once_with(NS, None, None)


def test_deleting_a_foundational_ontology_leaves_serving_alone(versions_aws):
    fibo = "https://fibo.example/onto"
    _put_latest(versions_aws)
    dynamo_store.put_ontology_registry(NS, fibo, {"uri": fibo, "ontology_type": "foundational"})
    with _stores(_graph_with(fibo)), patch.object(ontologies, "Thread", _InlineThread), patch(EMIT) as emit:
        r = _delete(ontology_id=fibo)
    assert r.status_code == 202
    assert registry.get_active(NS) is None
    assert storage.read_latest(NS, "ontology.ttl") == "x"
    emit.assert_not_called()


def test_the_version_reset_runs_between_the_graph_drop_and_the_embedding_teardown(versions_aws):
    _serve_v1(versions_aws)
    graph, vector = MagicMock(), MagicMock()
    seen: list[tuple[str, int | None]] = []
    graph.delete_ontology.side_effect = lambda _id: seen.append(("drop", registry.get_active(NS)["version"]))
    vector.delete_embeddings_for_ontology.side_effect = lambda *_a, **_k: seen.append(
        ("embeddings", registry.get_active(NS)["version"])
    )
    with _stores(graph, vector), patch(EMIT):
        ontologies._delete_ontology_backend(NS, ONTO, [], version_reset="reset")
    assert seen == [("drop", 1), ("embeddings", None)]


def test_a_failed_version_reset_keeps_the_row_for_a_reissued_delete(versions_aws, monkeypatch):
    monkeypatch.setattr(version_deploy, "_STEP_BACKOFF_SECONDS", 0)
    _serve_v1(versions_aws)
    _induced(ONTO)
    graph, vector = _graph_with(ONTO), MagicMock()
    with (
        _stores(graph, vector),
        patch.object(ontologies, "Thread", _InlineThread),
        patch(EMIT, side_effect=RuntimeError("EventBridge down")) as emit,
    ):
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 202
    assert emit.call_count == version_deploy._STEP_MAX_ATTEMPTS
    row = dynamo_store.get_ontology_registry(NS, ONTO)
    assert row["status"] == "deleting" and row["delete_error"].startswith("Version reset failed: RuntimeError")
    vector.delete_embeddings_for_ontology.assert_not_called()
    assert registry.deploy_lock_holder(NS) is None

    with _stores(graph, vector), patch.object(ontologies, "Thread", _InlineThread), patch(EMIT) as emit:
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 202
    emit.assert_called_once_with(NS, None, None)
    assert registry.get_active(NS)["version"] is None
    assert storage.read_latest(NS, "ontology.ttl") is None
    vector.delete_embeddings_for_ontology.assert_called_once_with(ONTO, namespace=NS)
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None
    assert registry.deploy_lock_holder(NS) is None


def test_a_retry_resumes_a_partial_reset_without_touching_active(versions_aws, monkeypatch):
    _first_delete_leaves_latest(versions_aws, monkeypatch)
    active = registry.get_active(NS)
    emit = _retry_delete()
    assert storage.read_latest(NS, "ontology.ttl") is None
    emit.assert_called_once_with(NS, None, None)
    assert registry.get_active(NS) == active
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None


def test_a_retry_after_another_ontology_was_deployed_leaves_its_serving_alone(versions_aws, monkeypatch):
    _first_delete_leaves_latest(versions_aws, monkeypatch)
    _publish_v2_of_other(deploy=True, aws=versions_aws)
    active = registry.get_active(NS)
    emit = _retry_delete()
    assert registry.get_active(NS) == active and active["version"] == 2
    assert storage.read_latest(NS, "ontology.ttl") == "y"
    emit.assert_not_called()
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None


def test_a_retry_after_another_ontology_was_only_published_keeps_its_lineage(versions_aws, monkeypatch):
    _first_delete_leaves_latest(versions_aws, monkeypatch)
    _publish_v2_of_other()
    emit = _retry_delete()
    assert storage.read_latest(NS, "ontology.ttl") is None
    emit.assert_called_once_with(NS, None, None)
    assert registry.get_active(NS)["reset_after_version"] == 1
    version, parent = registry.reserve_next_version(
        NS, ontology_id=OTHER, source="PROPOSAL", source_proposal_id="p3", created_by="a"
    )
    assert (version, parent) == (3, 2)


def test_deleting_a_recreated_ontology_that_was_only_published_moves_the_floor_again(versions_aws):
    # ONTO was deleted, then induced again under the same id and published (not deployed) as v2.
    _serve_v1(versions_aws)
    registry.reset_active(NS, ontology_id=ONTO)
    registry.reserve_next_version(NS, ontology_id=ONTO, source="PROPOSAL", source_proposal_id="p2", created_by="a")
    registry.mark_published(NS, 2, files={}, diff_summary={}, source_proposals=[])
    _induced(ONTO)
    emit = _retry_delete()
    active = registry.get_active(NS)
    assert active["reset_after_version"] == 2 and active["reset_by_ontology_id"] == ONTO
    emit.assert_called_once_with(NS, None, None)
    assert registry.head_version(NS) is None


def _version(number: int, ontology_id: str, *, published: bool) -> None:
    registry.reserve_next_version(
        NS, ontology_id=ontology_id, source="PROPOSAL", source_proposal_id=f"p{number}", created_by="a"
    )
    if published:
        registry.mark_published(NS, number, files={}, diff_summary={}, source_proposals=[])
    else:
        registry.mark_publish_failed(NS, number, "snapshot write failed")


def test_a_failed_publish_of_another_ontology_on_top_does_not_hide_the_lineage_head(versions_aws):
    _version(1, ONTO, published=True)
    _version(2, OTHER, published=False)
    _induced(ONTO)
    emit = _retry_delete()
    active = registry.get_active(NS)
    assert active["version"] is None and active["reset_by_ontology_id"] == ONTO
    assert active["reset_after_version"] == 2
    emit.assert_called_once_with(NS, None, None)


def test_a_failed_publish_of_the_deleted_ontology_on_top_leaves_the_lineage_deployable(versions_aws):
    _version(1, OTHER, published=True)
    _version(2, ONTO, published=False)
    _induced(ONTO)
    emit = _retry_delete()
    emit.assert_not_called()
    assert registry.get_active(NS) is None
    # Past the reset-floor check: the deploy only fails on the (absent) snapshot.
    with pytest.raises(version_deploy.DeployConflictError, match="no complete snapshot"):
        version_deploy.start_deployment(NS, 1, requested_by="a")


def test_a_resumed_reset_is_fenced_on_the_delete_lock(versions_aws, monkeypatch):
    _first_delete_leaves_latest(versions_aws, monkeypatch)
    registry.acquire_deploy_lock(NS, "d-2")  # the delete lost its lock to a deployment
    with patch(EMIT) as emit, pytest.raises(registry.DeployLockLostError):
        ontologies._reset_versions_after_delete(NS, ONTO, "delete-1", resume=True)
    assert storage.read_latest(NS, "ontology.ttl") == "x"
    emit.assert_not_called()


def test_a_superseded_worker_cannot_stamp_the_new_delete(versions_aws):
    # A re-issued delete took the stale lock over and re-flipped the row; the old worker fails late.
    dynamo_store.put_ontology_registry(
        NS,
        ONTO,
        {
            "uri": ONTO,
            "ontology_type": "induced",
            "status": "deleting",
            "delete_error": "",
            "delete_lock_id": "delete-new",
        },
    )
    registry.acquire_deploy_lock(NS, "delete-new")
    graph = MagicMock()
    graph.delete_ontology.side_effect = RuntimeError("Neptune throttled")
    with _stores(graph):
        ontologies._delete_ontology_backend(NS, ONTO, [], lock_id="delete-old")
    row = dynamo_store.get_ontology_registry(NS, ONTO)
    assert row["delete_error"] == "" and row["delete_lock_id"] == "delete-new"
    assert registry.deploy_lock_holder(NS) == "delete-new"


def test_a_graph_only_delete_that_lost_its_lock_keeps_the_graph_and_the_row_made_again_at_its_uri(versions_aws):
    """Its proposals took so long that the lock went stale, a re-issued delete took it over and finished, and the
    URI was created again, graph and registry row: the first worker drops no graph and deletes no row."""
    registry.acquire_deploy_lock(NS, "delete-old")
    graph, vector = MagicMock(), MagicMock()

    def taken_over_meanwhile(namespace, proposal_id, **kwargs):
        registry.release_deploy_lock(NS, "delete-old")  # stale, and taken over
        registry.acquire_deploy_lock(NS, "delete-new")
        registry.release_deploy_lock(NS, "delete-new")  # that delete finished
        dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "induced"})

    with (
        _stores(graph, vector),
        patch.object(dynamo_store, "delete_proposal", side_effect=taken_over_meanwhile),
        patch.object(dynamo_store, "delete_ontology_registry", wraps=dynamo_store.delete_ontology_registry) as delete,
    ):
        ontologies._delete_ontology_backend(NS, ONTO, ["p-1"], lock_id="delete-old", has_row=False)
    graph.delete_ontology.assert_not_called()
    delete.assert_not_called()
    assert dynamo_store.get_ontology_registry(NS, ONTO)["uri"] == ONTO


def test_a_graph_only_delete_keeps_the_graph_of_an_ontology_registered_at_its_uri_meanwhile(versions_aws: Any) -> None:
    """A registry row appeared at the URI while the delete ran, as an upload's can once the lock has gone stale: the
    graph there is that ontology's now, and stays as it is."""
    registry.acquire_deploy_lock(NS, "delete-1")
    graphs = _Graphs({ONTO: {A}})

    def registered_meanwhile(namespace: str, proposal_id: str, **kwargs: Any) -> None:
        dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})

    with _stores(graphs), patch.object(dynamo_store, "delete_proposal", side_effect=registered_meanwhile):
        ontologies._delete_ontology_backend(NS, ONTO, ["p-1"], lock_id="delete-1", has_row=False)
    assert graphs.classes(ONTO) == {A}
    assert dynamo_store.get_ontology_registry(NS, ONTO)["uri"] == ONTO


def test_a_graph_only_delete_checks_its_lock_again_through_a_transient_error(versions_aws, monkeypatch):
    monkeypatch.setattr(version_deploy, "_STEP_BACKOFF_SECONDS", 0)
    registry.acquire_deploy_lock(NS, "delete-1")
    graph = MagicMock()
    real, calls = registry.heartbeat_deploy_lock, []

    def throttled_last(namespace, deployment_id):
        calls.append(deployment_id)
        if len(calls) == 3:  # the check before the drop, after the heartbeats past the embeddings and proposals
            raise RuntimeError("DynamoDB throttled")
        return real(namespace, deployment_id)

    with _stores(graph), patch.object(registry, "heartbeat_deploy_lock", side_effect=throttled_last):
        ontologies._delete_ontology_backend(NS, ONTO, [], lock_id="delete-1", has_row=False)
    graph.delete_ontology.assert_called_once_with(ONTO)


def test_a_graph_only_delete_drops_the_graph_and_deletes_no_registry_row(versions_aws):
    """It began with no registry row, so a row at its URI at the end is another ontology's."""
    registry.acquire_deploy_lock(NS, "delete-1")
    graph = MagicMock()
    with _stores(graph), patch.object(dynamo_store, "delete_ontology_registry") as delete_row:
        ontologies._delete_ontology_backend(NS, ONTO, [], lock_id="delete-1", has_row=False)
    graph.delete_ontology.assert_called_once_with(ONTO)
    delete_row.assert_not_called()


A = "https://example.com/onto#A"
B = "https://example.com/onto#B"
_UPLOAD_KEY = f"ontology-uploads/{NS}/u-1/onto.ttl"
_B_TURTLE = b"""@prefix owl: <http://www.w3.org/2002/07/owl#> .
<https://example.com/onto> a owl:Ontology .
<https://example.com/onto#B> a owl:Class ."""


class _Graphs:
    """A graph store that holds, per named graph, the classes in it: what a delete and an upload leave there."""

    def __init__(self, graphs: dict[str, set[str]]) -> None:
        self._graphs = {uri: set(classes) for uri, classes in graphs.items()}
        self.before_drop: list = []  # called, once each, as a DROP begins

    def classes(self, uri: str) -> set[str] | None:
        return self._graphs.get(uri)

    def get_ontology_by_uri(self, uri: str) -> dict | None:
        return {"uri": uri} if uri in self._graphs else None

    def delete_ontology(self, uri: str) -> bool:
        while self.before_drop:
            self.before_drop.pop(0)()
        importlib.import_module("coa_ontology.stores.drop_deadline").check_drop_deadline()
        return self._graphs.pop(uri, None) is not None

    def create_ontology(self, data: dict) -> None:
        self._graphs.setdefault(data["uri"], set())

    def store_classes_batch(self, ontology_uri: str, classes: list[dict]) -> None:
        self._graphs.setdefault(ontology_uri, set()).update(c["class_uri"] for c in classes)

    def store_properties_batch(self, ontology_uri: str, properties: list[dict]) -> None:
        self._graphs.setdefault(ontology_uri, set())

    def load_turtle(self, ontology_uri: str, turtle: str) -> dict:
        from rdflib import OWL, RDF, Graph

        parsed = Graph().parse(data=turtle, format="turtle")
        self._graphs.setdefault(ontology_uri, set()).update(str(c) for c in parsed.subjects(RDF.type, OWL.Class))
        return {"status": "ok"}

    def update_ontology(self, uri: str, data: dict) -> None:
        pass


class _Embedder:
    model_id = "fake-embed"

    def __init__(self, **kwargs: Any) -> None:
        pass

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [[0.0, 1.0] for _ in texts]


@contextlib.contextmanager
def _graph_only_onto(aws: Any, graphs: _Graphs) -> Iterator[None]:
    """ONTO is a graph holding class A, with no registry row but an accepted proposal p-1; its upload reads B."""
    aws.table.put_item(
        Item={
            "PK": dynamo_store._proposal_pk(NS, "p-1"),
            "SK": "META",
            "proposal_id": "p-1",
            "namespace": NS,
            "ontology_id": ONTO,
            "status": "accepted",
        }
    )
    with _upload_world(aws, graphs):
        yield


@contextlib.contextmanager
def _upload_world(aws: Any, graphs: _Graphs) -> Iterator[None]:
    """An upload of ONTO reads B's Turtle; the graph store, the threads and the embeddings are the test's."""
    aws.s3.put_object(Bucket=aws.bucket, Key=_UPLOAD_KEY, Body=_B_TURTLE)
    vector = MagicMock()
    vector.list_searchable_entity_uris.return_value = []
    vector._index_for_namespace.return_value = "ontology-embeddings"
    with (
        patch.object(ontologies, "_stores", return_value=(graphs, vector)),
        patch.object(ontologies, "Thread", _InlineThread),
        patch.object(ontologies, "_ONTOLOGY_BUCKET", aws.bucket),
        patch("coa_ontology.bedrock_embeddings.BedrockEmbeddingClient", _Embedder),
        patch("coa_ontology.catalog.ingest.wait_for_embeddings_searchable", return_value=True),
        patch("coa_ontology.catalog.ingest.wait_for_embeddings_deleted", return_value=True),
    ):
        yield


def _upload() -> Any:
    return _http().post(f"/ontologies/{ONTO}/ingest-from-s3", params={"namespace": NS}, json={"s3Key": _UPLOAD_KEY})


def _ingest_jobs() -> list[dict]:
    items = dynamo_store._get_table().scan()["Items"]
    return [i for i in items if "INGEST" in str(i.get("SK", "")) or "INGEST" in str(i.get("PK", ""))]


def test_a_graph_only_delete_of_the_last_ontology_stops_applying_the_published_rules(versions_aws: Any) -> None:
    """As a listed ontology's delete does: the rules were compiled against the classes its drop removed."""
    graphs = _Graphs({ONTO: {A}})
    with (
        _graph_only_onto(versions_aws, graphs),
        patch.object(ontologies.rules_store, "clear_published_rules") as clear,
    ):
        assert _delete(ontology_id=ONTO).status_code == 202
    assert graphs.classes(ONTO) is None
    clear.assert_called_once_with(NS)


def test_an_upload_while_a_graph_only_delete_runs_is_refused_and_the_graph_ends_with_only_the_upload(
    versions_aws: Any,
) -> None:
    """The upload comes while the delete deletes the ontology's proposals: refused, it writes no row and starts no
    job, the delete drops the graph, and an upload after it leaves exactly what it loaded."""
    graphs = _Graphs({ONTO: {A}})
    refused = []

    def upload_meanwhile(namespace: str, proposal_id: str, **kwargs: Any) -> None:
        refused.append(_upload())

    with (
        _graph_only_onto(versions_aws, graphs),
        patch.object(dynamo_store, "delete_proposal", side_effect=upload_meanwhile),
    ):
        assert _delete(ontology_id=ONTO).status_code == 202
        assert [r.status_code for r in refused] == [409]
        assert "delete is in progress" in refused[0].json()["detail"]
        assert graphs.classes(ONTO) is None and dynamo_store.get_ontology_registry(NS, ONTO) is None
        assert _ingest_jobs() == []
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}
    assert dynamo_store.get_ontology_registry(NS, ONTO)["class_count"] == 1


def test_an_upload_just_before_a_graph_only_delete_drops_the_graph_is_refused(versions_aws: Any) -> None:
    """The upload comes after the delete read that no registry row is there and before its DROP."""
    graphs = _Graphs({ONTO: {A}})
    refused = []
    graphs.before_drop.append(lambda: refused.append(_upload()))

    with _graph_only_onto(versions_aws, graphs):
        assert _delete(ontology_id=ONTO).status_code == 202
        assert [r.status_code for r in refused] == [409]
        assert graphs.classes(ONTO) is None and dynamo_store.get_ontology_registry(NS, ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_an_upload_s_stub_row_waits_for_a_live_ontology_delete_only(versions_aws: Any) -> None:
    fields = {"uri": ONTO, "status": "ingesting"}
    registry.acquire_deploy_lock(NS, "delete-1")
    with pytest.raises(registry.OntologyDeleteInProgress):
        registry.put_ingest_stub(NS, ONTO, fields)
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None
    registry.release_deploy_lock(NS, "delete-1")
    registry.acquire_deploy_lock(NS, "d-1")  # a deployment
    assert registry.put_ingest_stub(NS, ONTO, fields) is True
    assert dynamo_store.get_ontology_registry(NS, ONTO)["status"] == "ingesting"


def test_an_upload_s_stub_row_goes_past_a_stale_ontology_delete_lock(versions_aws: Any) -> None:
    registry.acquire_deploy_lock(NS, "delete-1")
    stale = int(datetime.now(UTC).timestamp()) - registry.STALE_SECONDS - 5
    versions_aws.table.update_item(
        Key={"PK": dynamo_store._namespace_pk(NS), "SK": "DEPLOYLOCK"},
        UpdateExpression="SET heartbeat_ts = :ts",
        ExpressionAttributeValues={":ts": stale},
    )
    assert registry.put_ingest_stub(NS, ONTO, {"uri": ONTO}) is True


def test_an_upload_s_stub_row_never_replaces_a_row(versions_aws: Any) -> None:
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "induced", "class_count": 3})
    assert registry.put_ingest_stub(NS, ONTO, {"uri": ONTO, "status": "ingesting"}) is False
    assert dynamo_store.get_ontology_registry(NS, ONTO)["class_count"] == 3


def test_an_upload_that_could_not_record_its_job_can_be_sent_again(versions_aws: Any) -> None:
    """The stub row was written and the job could not be: the request takes its own stub back, so the same upload
    sent again goes through."""
    graphs = _Graphs({})
    with _upload_world(versions_aws, graphs):
        with (
            patch.object(dynamo_store, "put_ingest_job", side_effect=RuntimeError("DynamoDB throttled")),
            pytest.raises(RuntimeError),
        ):
            _upload()
        assert dynamo_store.get_ontology_registry(NS, ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}
    assert dynamo_store.get_ontology_registry(NS, ONTO)["class_count"] == 1


class _Unstartable:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def start(self) -> None:
        raise RuntimeError("can't start new thread")


def test_an_upload_whose_worker_cannot_start_leaves_no_pending_job_and_no_stub_row(versions_aws: Any) -> None:
    with patch.object(ontologies, "Thread", _Unstartable), pytest.raises(RuntimeError):
        _upload()
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None
    assert [job["status"] for job in _ingest_jobs()] == ["failed"]


def _throttled(operation: str) -> ClientError:
    return ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, operation)


def test_an_upload_whose_worker_cannot_start_records_its_job_failed_through_a_transient_error(
    versions_aws: Any,
) -> None:
    real_update, throttled = dynamo_store.update_ingest_job, []

    def throttled_once(*args: Any, **kwargs: Any) -> None:
        if not throttled:
            throttled.append(True)
            raise _throttled("UpdateItem")
        real_update(*args, **kwargs)

    with (
        patch.object(ontologies, "Thread", _Unstartable),
        patch.object(dynamo_store, "update_ingest_job", side_effect=throttled_once),
        pytest.raises(RuntimeError),
    ):
        _upload()
    assert [job["status"] for job in _ingest_jobs()] == ["failed"]


def _age_ingest_job(job_id: str, seconds: int) -> None:
    old = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    dynamo_store._get_table().update_item(
        Key={"PK": dynamo_store._ingest_job_pk(NS, job_id), "SK": "STATUS"},
        UpdateExpression="SET updated_at = :t, created_at = :t",
        ExpressionAttributeValues={":t": old},
    )


def _ingest_status(job_id: str) -> str:
    resp = _http().get(f"/ontologies/{ONTO}/ingest-status/{job_id}", params={"namespace": NS})
    return resp.json()["result"]["status"]


def test_an_ingest_job_that_never_started_counts_as_failed_once_it_is_old_and_not_before(versions_aws: Any) -> None:
    """Not even its failure could be recorded: the job stays pending, and blocks a namespace delete, only until it is
    old enough that its worker would have started."""
    with (
        patch.object(ontologies, "Thread", _Unstartable),
        patch.object(dynamo_store, "update_ingest_job", side_effect=_throttled("UpdateItem")),
        pytest.raises(RuntimeError),
    ):
        _upload()
    [job] = _ingest_jobs()
    _age_ingest_job(job["job_id"], dynamo_store.INGEST_START_SECONDS - 30)
    assert _ingest_status(job["job_id"]) == "pending"
    assert induce_catalog.count_active_jobs(NS) == {"activeJobs": 1}
    _age_ingest_job(job["job_id"], dynamo_store.INGEST_START_SECONDS + 30)
    assert induce_catalog.count_active_jobs(NS) == {"activeJobs": 0}
    assert _ingest_status(job["job_id"]) == "failed"


def test_the_sweep_of_an_unstarted_ingest_job_that_lost_a_race_returns_the_job_as_stored(versions_aws: Any) -> None:
    dynamo_store.put_ingest_job("job-late", ONTO, "pending", namespace=NS)
    _age_ingest_job("job-late", dynamo_store.INGEST_START_SECONDS + 30)
    read = dynamo_store.get_ingest_job("job-late", namespace=NS)
    dynamo_store.update_ingest_job("job-late", "running", namespace=NS)
    assert dynamo_store.sweep_stale_ingest_job(read, NS)["status"] == "running"


@pytest.mark.parametrize("written", ["2026-12-03T09:00:00", "not a time"], ids=["no-offset", "unreadable"])
def test_the_sweep_leaves_an_ingest_job_whose_time_it_cannot_read(versions_aws: Any, written: str) -> None:
    job = {"job_id": "job-odd", "status": "pending", "updated_at": written}
    assert dynamo_store.sweep_stale_ingest_job(job, NS) == job


def test_a_started_ingest_job_counts_as_failed_only_once_its_worker_has_been_silent_for_hours(
    versions_aws: Any,
) -> None:
    """Its worker writes the job as it moves on; one silent for INGEST_RUN_SECONDS stopped with its task. The job
    and its stub are then recorded failed, as a failed ingest's are, and the stub's ontology is deleted before it is
    uploaded again."""
    registry.put_ingest_stub(NS, ONTO, {"uri": ONTO, "status": "ingesting", "ingest_job_id": "job-running"})
    dynamo_store.put_ingest_job("job-running", ONTO, "running", namespace=NS)
    _age_ingest_job("job-running", dynamo_store.INGEST_RUN_SECONDS - 60)
    assert induce_catalog.count_active_jobs(NS) == {"activeJobs": 1}
    assert _ingest_status("job-running") == "running"
    _age_ingest_job("job-running", dynamo_store.INGEST_RUN_SECONDS + 60)
    assert induce_catalog.count_active_jobs(NS) == {"activeJobs": 0}
    assert _ingest_status("job-running") == "failed"
    assert dynamo_store.get_ontology_registry(NS, ONTO)["status"] == "failed"


def test_an_upload_over_a_stub_whose_worker_stopped_is_refused_as_in_progress_only_while_it_may_still_run(
    versions_aws: Any,
) -> None:
    """Upload 1's worker stopped with its task while it ran. Upload 2 is refused while upload 1 may still be running;
    once its job has been silent for INGEST_RUN_SECONDS, upload 2 records it failed with its stub, as a failed upload's
    are, and is refused no longer: the stub's ontology is deleted before it is uploaded again."""
    registry.put_ingest_stub(NS, ONTO, {"uri": ONTO, "status": "ingesting", "ingest_job_id": "job-running"})
    dynamo_store.put_ingest_job("job-running", ONTO, "running", namespace=NS)
    with _upload_world(versions_aws, _Graphs({})):
        _age_ingest_job("job-running", dynamo_store.INGEST_RUN_SECONDS - 60)
        refused = _upload()
        assert refused.status_code == 409 and "in progress" in refused.json()["detail"]
        _age_ingest_job("job-running", dynamo_store.INGEST_RUN_SECONDS + 60)
        assert _upload().status_code == 202
    stopped = dynamo_store.get_ingest_job("job-running", namespace=NS)
    assert (stopped["status"], stopped["error"]) == ("failed", dynamo_store._STOPPED_INGEST_ERROR)
    assert dynamo_store.get_ontology_registry(NS, ONTO)["status"] == "failed"


def _lands_then_sent_again(real: Any, wanted: Any) -> tuple[Any, list[bool]]:
    """``real`` for one write ``wanted`` picks: it lands, its answer is lost and it is sent again, as botocore does."""
    sent: list[bool] = []

    def write(**kwargs: Any) -> Any:
        if not sent and wanted(kwargs):
            sent.append(True)
            real(**kwargs)
        return real(**kwargs)

    return write, sent


def test_a_worker_whose_start_was_sent_again_after_it_landed_still_ingests(versions_aws: Any) -> None:
    graphs, table = _Graphs({}), versions_aws.table
    write, sent = _lands_then_sent_again(table.update_item, lambda kw: "started_by" in kw.get("UpdateExpression", ""))
    with _upload_world(versions_aws, graphs), patch.object(table, "update_item", side_effect=write):
        assert _upload().status_code == 202
    assert sent == [True]
    assert graphs.classes(ONTO) == {B}
    assert [job["status"] for job in _ingest_jobs()] == ["completed"]


def test_an_upload_whose_job_record_was_sent_again_after_it_landed_goes_on(versions_aws: Any) -> None:
    graphs, dao = _Graphs({}), dynamo_store._get_dao()
    write, sent = _lands_then_sent_again(dao._table.put_item, lambda kw: "write_token" in kw.get("Item", {}))
    with _upload_world(versions_aws, graphs), patch.object(dao._table, "put_item", side_effect=write):
        assert _upload().status_code == 202
    assert sent == [True]
    assert graphs.classes(ONTO) == {B}


def test_the_sweep_of_a_job_whose_failed_write_was_sent_again_still_takes_its_stub_back(versions_aws: Any) -> None:
    registry.put_ingest_stub(NS, ONTO, {"uri": ONTO, "status": "ingesting", "ingest_job_id": "job-late"})
    dynamo_store.put_ingest_job("job-late", ONTO, "pending", namespace=NS)
    _age_ingest_job("job-late", dynamo_store.INGEST_START_SECONDS + 30)
    table = versions_aws.table
    write, sent = _lands_then_sent_again(
        table.update_item, lambda kw: ":written" in kw.get("ExpressionAttributeValues", {})
    )
    with patch.object(table, "update_item", side_effect=write):
        assert _ingest_status("job-late") == "failed"
    assert sent == [True]
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None


def test_an_upload_does_not_take_back_the_stub_row_of_another_upload(versions_aws: Any) -> None:
    """Between its stub and its failed job write, a delete removed the stub and another upload wrote its own."""

    def replaced_then_fails(*args: Any, **kwargs: Any) -> None:
        dynamo_store.delete_ontology_registry(NS, ONTO)
        registry.put_ingest_stub(NS, ONTO, {"uri": ONTO, "status": "ingesting", "ingest_job_id": "job-other"})
        raise RuntimeError("DynamoDB throttled")

    with (
        patch.object(dynamo_store, "put_ingest_job", side_effect=replaced_then_fails),
        patch.object(ontologies, "Thread", _InlineThread),
        pytest.raises(RuntimeError),
    ):
        _upload()
    row = dynamo_store.get_ontology_registry(NS, ONTO)
    assert (row["status"], row["ingest_job_id"]) == ("ingesting", "job-other")


def test_an_upload_does_not_bring_back_its_stub_row_deleted_meanwhile(versions_aws: Any) -> None:
    """A delete removed the stub before the request took it back, and a read can still return it."""
    real_get, stale = dynamo_store.get_ontology_registry, {}

    def read_lags(namespace: str, ontology_id: str, **kwargs: Any) -> Any:
        return stale.get("row") or real_get(namespace, ontology_id, **kwargs)

    def deleted_then_fails(*args: Any, **kwargs: Any) -> None:
        stale["row"] = real_get(NS, ONTO)
        dynamo_store.delete_ontology_registry(NS, ONTO)
        raise RuntimeError("DynamoDB throttled")

    with (
        patch.object(dynamo_store, "put_ingest_job", side_effect=deleted_then_fails),
        patch.object(dynamo_store, "get_ontology_registry", side_effect=read_lags),
        patch.object(ontologies, "Thread", _InlineThread),
        pytest.raises(RuntimeError),
    ):
        _upload()
    assert real_get(NS, ONTO) is None


def _upload_unparsable(aws: Any) -> Any:
    aws.s3.put_object(Bucket=aws.bucket, Key=_UPLOAD_KEY, Body=b"<https://example.com/onto> a")
    return _upload()


@pytest.mark.parametrize("left_by", ["job-stopped", None], ids=["its-job-named", "written-before-stubs-named-a-job"])
def test_a_failed_upload_marks_failed_the_stub_a_stopped_upload_left(versions_aws: Any, left_by: str | None) -> None:
    """An upload's worker stopped with its stub still ingesting: an upload over it that fails marks it failed, as one
    that succeeds takes it over."""
    stub = {"uri": ONTO, "status": "ingesting", "parse_status": "pending"}
    registry.put_ingest_stub(NS, ONTO, {**stub, **({"ingest_job_id": left_by} if left_by else {})})
    _age_stub(dynamo_store.INGEST_START_SECONDS + 30)
    with _upload_world(versions_aws, _Graphs({})):
        assert _upload_unparsable(versions_aws).status_code == 202
    row = dynamo_store.get_ontology_registry(NS, ONTO)
    assert (row["status"], row["parse_status"]) == ("failed", "parse_error")
    assert row["ingest_error"].startswith("Parse error")


def test_a_failed_upload_marks_failed_its_own_stub_row_and_not_one_written_after_it(versions_aws: Any) -> None:
    """A delete removed the stub while the worker ran and another upload wrote its own: that one stays as it is."""
    real_start = dynamo_store.start_ingest_job

    def replaced_once_started(job_id: str, **kwargs: Any) -> bool:
        started = real_start(job_id, **kwargs)
        dynamo_store.delete_ontology_registry(NS, ONTO)
        registry.put_ingest_stub(NS, ONTO, {"uri": ONTO, "status": "ingesting", "ingest_job_id": "job-other"})
        return started

    with _upload_world(versions_aws, _Graphs({})):
        assert _upload_unparsable(versions_aws).status_code == 202
        assert dynamo_store.get_ontology_registry(NS, ONTO)["status"] == "failed"
        dynamo_store.delete_ontology_registry(NS, ONTO)
        with patch.object(dynamo_store, "start_ingest_job", side_effect=replaced_once_started):
            assert _upload().status_code == 202
    row = dynamo_store.get_ontology_registry(NS, ONTO)
    assert (row["status"], row["ingest_job_id"]) == ("ingesting", "job-other")


def test_a_delete_whose_stub_row_was_taken_back_before_it_marked_it_deleting_makes_no_row(versions_aws: Any) -> None:
    """The upload that wrote the stub took it back after the delete read it under the lock: the delete writes no row
    of its own, starts no worker and releases the lock. (A delete waits for an upload that may still start, so this
    upload's stub is old enough that its worker never will.)"""
    registry.put_ingest_stub(NS, ONTO, {"uri": ONTO, "status": "ingesting", "ingest_job_id": "job-1"})
    _age_stub(dynamo_store.INGEST_START_SECONDS + 30)
    real_ids = ontologies._proposal_ids_to_delete_with_ontology

    def taken_back_meanwhile(*args: Any) -> list[str]:
        assert dynamo_store.take_back_ingest_stub(NS, ONTO, "job-1")
        return real_ids(*args)

    worker = MagicMock()
    with (
        _stores(),
        patch.object(ontologies, "_proposal_ids_to_delete_with_ontology", side_effect=taken_back_meanwhile),
        patch.object(ontologies, "_delete_ontology_backend", worker),
        patch.object(ontologies, "Thread", _InlineThread),
    ):
        assert _delete(ontology_id=ONTO).status_code == 409
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None
    worker.assert_not_called()
    registry.acquire_deploy_lock(NS, "d-after")


@pytest.mark.parametrize("job", ["running", "pending", "not-recorded"])
def test_a_delete_while_an_upload_of_the_ontology_runs_or_may_still_start_is_refused(
    versions_aws: Any, job: str
) -> None:
    """An upload whose stub is written may be writing the graph, and its last registry write would bring the row back
    after the delete: the delete is refused, leaves the stub as it was, and releases the lock and the mark."""
    registry.put_ingest_stub(NS, ONTO, {"uri": ONTO, "status": "ingesting", "ingest_job_id": "job-1"})
    if job != "not-recorded":
        dynamo_store.put_ingest_job("job-1", ONTO, job, namespace=NS)
    worker = MagicMock()
    with (
        _stores(_graph_with(ONTO)),
        patch.object(ontologies, "_delete_ontology_backend", worker),
        patch.object(ontologies, "Thread", _InlineThread),
    ):
        refused = _delete(ontology_id=ONTO)
    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        "An upload of this ontology is in progress; retry the delete once it finishes.",
    )
    assert dynamo_store.get_ontology_registry(NS, ONTO)["status"] == "ingesting"
    worker.assert_not_called()
    assert registry.delete_mark(NS, ONTO) is None
    registry.acquire_deploy_lock(NS, "d-after")


@pytest.mark.parametrize("job", ["completed", "failed"])
def test_a_delete_over_the_stub_of_an_upload_that_ended_goes_ahead(versions_aws: Any, job: str) -> None:
    registry.put_ingest_stub(NS, ONTO, {"uri": ONTO, "status": "ingesting", "ingest_job_id": "job-1"})
    dynamo_store.put_ingest_job("job-1", ONTO, job, namespace=NS)
    worker = MagicMock()
    with (
        _stores(_graph_with(ONTO)),
        patch.object(ontologies, "_delete_ontology_backend", worker),
        patch.object(ontologies, "Thread", _InlineThread),
    ):
        assert _delete(ontology_id=ONTO).status_code == 202
    worker.assert_called_once()
    assert dynamo_store.get_ontology_registry(NS, ONTO)["status"] == "deleting"


_A_KEY = f"ontology-uploads/{NS}/u-2/onto.ttl"
_A_TURTLE = b"""@prefix owl: <http://www.w3.org/2002/07/owl#> .
<https://example.com/onto> a owl:Ontology .
<https://example.com/onto#A> a owl:Class ."""


def _upload_file(key: str) -> Any:
    return _http().post(f"/ontologies/{ONTO}/ingest-from-s3", params={"namespace": NS}, json={"s3Key": key})


def test_an_upload_while_another_upload_of_the_ontology_may_still_start_is_refused(versions_aws: Any) -> None:
    """Upload 1 wrote the stub and is still recording its job when upload 2 comes: upload 2 is refused, upload 1's job
    then cannot be recorded and it takes its stub back, and the upload sent again is all there is."""
    graphs = _Graphs({})
    refused = []

    def second_upload_meanwhile(*args: Any, **kwargs: Any) -> None:
        refused.append(_upload_file(_A_KEY))
        raise RuntimeError("DynamoDB throttled")

    with _upload_world(versions_aws, graphs):
        versions_aws.s3.put_object(Bucket=versions_aws.bucket, Key=_A_KEY, Body=_A_TURTLE)
        with (
            patch.object(dynamo_store, "put_ingest_job", side_effect=second_upload_meanwhile),
            pytest.raises(RuntimeError),
        ):
            _upload()
        assert [r.status_code for r in refused] == [409]
        assert "in progress" in refused[0].json()["detail"]
        assert dynamo_store.get_ontology_registry(NS, ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_a_stub_its_upload_could_neither_start_nor_take_back_is_taken_over(versions_aws: Any) -> None:
    """The worker of upload 1 could not start and its stub could not be taken back, its job recorded failed: the next
    upload takes the stub over, and is all there is."""
    graphs = _Graphs({})
    with _upload_world(versions_aws, graphs):
        with (
            patch.object(ontologies, "Thread", _Unstartable),
            patch.object(dynamo_store, "take_back_ingest_stub", side_effect=_throttled("DeleteItem")),
            pytest.raises(RuntimeError),
        ):
            _upload()
        assert dynamo_store.get_ontology_registry(NS, ONTO)["status"] == "ingesting"
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def _age_stub(seconds: int) -> None:
    old = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    dynamo_store._get_table().update_item(
        Key={"PK": dynamo_store._namespace_pk(NS), "SK": dynamo_store._ontology_sk(ONTO)},
        UpdateExpression="SET created_at = :t",
        ExpressionAttributeValues={":t": old},
    )


def test_a_stub_whose_upload_never_started_is_taken_over_only_once_it_is_old_and_never_starts_after(
    versions_aws: Any,
) -> None:
    """Upload 1 recorded its job and its worker has not started: the stub is upload 1's until it is old enough that
    the worker would have started, then the next upload takes it over, and upload 1's worker, starting late, writes
    nothing."""
    graphs = _Graphs({})
    held: list[Any] = []

    class _Held:
        def __init__(self, target: Any = None, args: tuple = (), kwargs: dict | None = None, daemon: Any = None):
            self._run = lambda: target(*args, **(kwargs or {}))

        def start(self) -> None:
            held.append(self._run)

    with _upload_world(versions_aws, graphs):
        with patch.object(ontologies, "Thread", _Held):
            assert _upload().status_code == 202
        [first] = _ingest_jobs()
        assert _upload().status_code == 409
        _age_stub(dynamo_store.INGEST_START_SECONDS + 30)
        assert _upload().status_code == 202
        held[0]()
    assert _ingest_status(first["job_id"]) == "failed"
    assert graphs.classes(ONTO) == {B}
    assert dynamo_store.get_ontology_registry(NS, ONTO)["class_count"] == 1


def test_a_request_that_records_its_job_after_its_stub_was_taken_over_starts_nothing(versions_aws: Any) -> None:
    """Upload 1 stopped after it wrote its stub, past the time its worker would have started; upload 2 took the stub
    over, which records upload 1's job failed. Upload 1 then cannot record its job, and leaves upload 2's stub."""
    graphs = _Graphs({})
    real_put_job, late = dynamo_store.put_ingest_job, []

    def taken_over_first(job_id: str, *args: Any, **kwargs: Any) -> None:
        if not late:
            late.append(job_id)
            _age_stub(dynamo_store.INGEST_START_SECONDS + 30)
            assert _upload().status_code == 202
        return real_put_job(job_id, *args, **kwargs)

    with (
        _upload_world(versions_aws, graphs),
        patch.object(dynamo_store, "put_ingest_job", side_effect=taken_over_first),
        pytest.raises(ClientError),
    ):
        _upload()
    assert _ingest_status(late[0]) == "failed"
    assert graphs.classes(ONTO) == {B}
    assert dynamo_store.get_ontology_registry(NS, ONTO)["class_count"] == 1


def test_a_worker_that_starts_after_its_job_was_recorded_failed_writes_nothing(versions_aws: Any) -> None:
    """The job was swept as never started while its worker was late: the worker then ingests nothing, and the stub
    is gone with the job."""
    graphs = _Graphs({})
    held: list[Any] = []

    class _Held:
        def __init__(self, target: Any = None, args: tuple = (), kwargs: dict | None = None, daemon: Any = None):
            self._run = lambda: target(*args, **(kwargs or {}))

        def start(self) -> None:
            held.append(self._run)

    with _upload_world(versions_aws, graphs):
        with patch.object(ontologies, "Thread", _Held):
            assert _upload().status_code == 202
        [job] = _ingest_jobs()
        _age_ingest_job(job["job_id"], dynamo_store.INGEST_START_SECONDS + 30)
        assert induce_catalog.count_active_jobs(NS) == {"activeJobs": 0}
        assert dynamo_store.get_ontology_registry(NS, ONTO) is None
        held[0]()
    assert _ingest_status(job["job_id"]) == "failed"
    assert graphs.classes(ONTO) is None
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None


def test_an_upload_whose_stub_keeps_changing_starts_nothing(versions_aws: Any) -> None:
    with (
        patch.object(registry, "put_ingest_stub", return_value=False),
        patch.object(dynamo_store, "get_ontology_registry", return_value={"status": "ingesting", "ingest_job_id": "j"}),
        patch.object(ontologies, "_ingest_has_ended", return_value=True),
        patch.object(registry, "take_over_ingest_stub", return_value=False),
    ):
        refused = _upload()
    assert refused.status_code == 409 and "starting" in refused.json()["detail"]
    assert _ingest_jobs() == []


@pytest.mark.parametrize(
    "reasons",
    [[{"Code": "ConditionalCheckFailed"}], [{"Code": "ConditionalCheckFailed"}, {}, {"Code": "None"}]],
    ids=["too-few", "one-without-a-code"],
)
def test_an_upload_whose_transaction_answer_is_incomplete_starts_nothing(versions_aws: Any, reasons: list) -> None:
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})
    cancelled = ClientError(
        {"Error": {"Code": "TransactionCanceledException", "Message": "cancelled"}, "CancellationReasons": reasons},
        "TransactWriteItems",
    )
    with (
        patch.object(versions_aws.table.meta.client, "transact_write_items", side_effect=cancelled),
        patch.object(ontologies, "Thread", _InlineThread),
        pytest.raises(ClientError),
    ):
        _upload()
    assert _ingest_jobs() == []


def test_an_edit_whose_stub_row_was_taken_back_after_it_was_read_leaves_the_graph_as_it_was(
    versions_aws: Any,
) -> None:
    registry.put_ingest_stub(NS, ONTO, {"uri": ONTO, "status": "ingesting", "ingest_job_id": "job-1"})
    real_get = dynamo_store.get_ontology_registry

    def read_then_taken_back(namespace: str, ontology_id: str, **kwargs: Any) -> Any:
        row = real_get(namespace, ontology_id, **kwargs)
        dynamo_store.take_back_ingest_stub(NS, ONTO, "job-1")
        return row

    graph = MagicMock()
    graph.get_ontology.return_value = {"uri": ONTO, "title": "Old title"}
    with _stores(graph), patch.object(dynamo_store, "get_ontology_registry", side_effect=read_then_taken_back):
        resp = _http().patch(f"/ontologies/{ONTO}", params={"namespace": NS}, json={"title": "New title"})
    assert resp.status_code == 409
    graph.update_ontology.assert_not_called()


def test_an_edit_the_graph_refuses_leaves_the_registry_row_as_it_was(versions_aws: Any) -> None:
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded", "title": "Old title"})
    graph = MagicMock()
    graph.get_ontology.return_value = {"uri": ONTO, "title": "Old title"}
    graph.update_ontology.side_effect = RuntimeError("Neptune throttled")
    with _stores(graph), pytest.raises(RuntimeError):
        _http().patch(f"/ontologies/{ONTO}", params={"namespace": NS}, json={"title": "New title"})
    assert dynamo_store.get_ontology_registry(NS, ONTO)["title"] == "Old title"


def test_an_edit_the_graph_refuses_removes_the_fields_the_row_did_not_have(versions_aws: Any) -> None:
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded", "title": "Old title"})
    before = dynamo_store.get_ontology_registry(NS, ONTO)
    graph = MagicMock()
    graph.get_ontology.return_value = {"uri": ONTO, "title": "Old title"}
    graph.update_ontology.side_effect = RuntimeError("Neptune throttled")
    with _stores(graph), pytest.raises(RuntimeError):
        _http().patch(
            f"/ontologies/{ONTO}", params={"namespace": NS}, json={"title": "New title", "description": "Added"}
        )
    assert dynamo_store.get_ontology_registry(NS, ONTO) == before


def test_an_edit_the_graph_refuses_keeps_an_edit_another_request_made_meanwhile(versions_aws: Any, caplog) -> None:
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded", "title": "Old title"})
    graph = MagicMock()
    graph.get_ontology.return_value = {"uri": ONTO, "title": "Old title"}

    def edited_meanwhile(*args: Any, **kwargs: Any) -> None:
        versions_aws.table.update_item(
            Key={"PK": dynamo_store._namespace_pk(NS), "SK": dynamo_store._ontology_sk(ONTO)},
            UpdateExpression="SET title = :title, updated_at = :at",
            ExpressionAttributeValues={":title": "Their title", ":at": "2000-01-01T00:00:00+00:00"},
        )
        raise RuntimeError("Neptune throttled")

    graph.update_ontology.side_effect = edited_meanwhile
    with _stores(graph), caplog.at_level("WARNING"), pytest.raises(RuntimeError):
        _http().patch(f"/ontologies/{ONTO}", params={"namespace": NS}, json={"title": "New title"})
    assert dynamo_store.get_ontology_registry(NS, ONTO)["title"] == "Their title"
    assert any(r.levelname == "WARNING" and "changed by another write" in r.getMessage() for r in caplog.records)


def test_an_edit_whose_registry_restore_fails_logs_it_and_raises_the_graph_s_error(versions_aws: Any, caplog) -> None:
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded", "title": "Old title"})
    graph = MagicMock()
    graph.get_ontology.return_value = {"uri": ONTO, "title": "Old title"}
    graph.update_ontology.side_effect = RuntimeError("Neptune throttled")
    with (
        _stores(graph),
        patch.object(dynamo_store, "restore_ontology_registry", side_effect=RuntimeError("DynamoDB throttled")),
        caplog.at_level("ERROR"),
        pytest.raises(RuntimeError, match="Neptune throttled"),
    ):
        _http().patch(f"/ontologies/{ONTO}", params={"namespace": NS}, json={"title": "New title"})
    [record] = [r for r in caplog.records if "Could not restore the registry fields" in r.getMessage()]
    assert record.levelname == "ERROR" and record.exc_info is not None


def test_an_edit_whose_stub_row_was_taken_back_after_it_was_read_writes_no_row(versions_aws: Any) -> None:
    registry.put_ingest_stub(NS, ONTO, {"uri": ONTO, "status": "ingesting", "ingest_job_id": "job-1"})
    real_get = dynamo_store.get_ontology_registry

    def read_then_taken_back(namespace: str, ontology_id: str, **kwargs: Any) -> Any:
        row = real_get(namespace, ontology_id, **kwargs)
        dynamo_store.take_back_ingest_stub(NS, ONTO, "job-1")
        return row

    graph = MagicMock()
    graph.get_ontology.return_value = None
    with _stores(graph), patch.object(dynamo_store, "get_ontology_registry", side_effect=read_then_taken_back):
        resp = _http().patch(f"/ontologies/{ONTO}", params={"namespace": NS}, json={"title": "New title"})
    assert resp.status_code == 409
    assert real_get(NS, ONTO) is None


@pytest.mark.parametrize("lock_reason", ["TransactionConflict", "ThrottlingError"])
def test_an_upload_whose_lock_check_was_not_decided_starts_nothing(versions_aws: Any, lock_reason: str) -> None:
    """The row is there (its put failed its condition), but the lock check was cancelled for another reason: what
    the lock says is not known, so no job starts."""
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})
    reasons = [{"Code": "ConditionalCheckFailed"}, {"Code": lock_reason}, {"Code": "None"}]
    cancelled = ClientError(
        {"Error": {"Code": "TransactionCanceledException", "Message": "cancelled"}, "CancellationReasons": reasons},
        "TransactWriteItems",
    )
    client = versions_aws.table.meta.client
    with (
        patch.object(client, "transact_write_items", side_effect=cancelled) as sent,
        patch.object(dynamo_store, "_sleep") as slept,
        patch.object(ontologies, "Thread", _InlineThread),
        pytest.raises(ClientError),
    ):
        _upload()
    assert _ingest_jobs() == []
    assert (sent.call_count, slept.call_count) == (dynamo_store.CONFLICT_ATTEMPTS, dynamo_store.CONFLICT_ATTEMPTS - 1)


def _age_lock() -> None:
    stale = int(datetime.now(UTC).timestamp()) - registry.STALE_SECONDS - 5
    dynamo_store._get_table().update_item(
        Key={"PK": dynamo_store._namespace_pk(NS), "SK": "DEPLOYLOCK"},
        UpdateExpression="SET heartbeat_ts = :ts",
        ExpressionAttributeValues={":ts": stale},
    )


def test_an_upload_after_a_graph_only_delete_stopped_short_runs_that_delete_again(versions_aws: Any) -> None:
    """The delete's worker stopped before its drop, and its lock went stale: the old classes are still in the graph,
    and nothing lists the ontology to delete it again. An upload of it runs the delete again and is refused; once
    that delete has finished, the upload is all there is."""
    graphs = _Graphs({ONTO: {A}})
    with _graph_only_onto(versions_aws, graphs):
        with patch.object(ontologies, "_delete_ontology_backend"):  # the worker stops at once
            assert _delete(ontology_id=ONTO).status_code == 202
        _age_lock()
        refused = _upload()
        assert refused.status_code == 409 and "it runs again now" in refused.json()["detail"]
        assert graphs.classes(ONTO) is None and registry.delete_mark(NS, ONTO) is None
        assert _ingest_jobs() == []
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_an_upload_whose_unlisted_delete_cannot_run_again_now_says_why(versions_aws: Any) -> None:
    """A deployment holds the namespace: the delete run again for the upload is refused, and the upload with it."""
    graphs = _Graphs({ONTO: {A}})
    with _graph_only_onto(versions_aws, graphs):
        with patch.object(ontologies, "_delete_ontology_backend"):
            assert _delete(ontology_id=ONTO).status_code == 202
        _age_lock()
        registry.acquire_deploy_lock(NS, "d-1")
        refused = _upload()
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert "Deployment d-1 is in progress" in detail and "retry the upload" in detail
    assert graphs.classes(ONTO) == {A} and registry.delete_mark(NS, ONTO) is not None


def test_an_upload_of_a_listed_ontology_whose_delete_did_not_finish_runs_no_delete(versions_aws: Any) -> None:
    """The row says the delete failed and offers it again, so the upload is refused and starts nothing."""
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})
    with _upload_world(versions_aws, _Graphs({ONTO: {A}})):
        with patch.object(ontologies, "_delete_proposals", return_value=["p-1"]):
            assert _delete(ontology_id=ONTO).status_code == 202
        refused = _upload()
    assert refused.status_code == 409 and refused.json()["detail"] == ontologies._DELETE_UNFINISHED
    assert dynamo_store.get_ontology_registry(NS, ONTO)["delete_error"] == "Proposal delete failed: p-1"
    assert _ingest_jobs() == []


def test_a_delete_refused_after_it_took_a_stale_lock_over_leaves_the_mark_to_the_delete_that_runs(
    versions_aws: Any,
) -> None:
    """Delete 1 passed its checks and its lock went stale before its drop; delete 2 took the lock over and was refused
    (an induced ontology appeared, and the graph was still there). Delete 1 then finishes and removes its mark: the
    ontology can be uploaded again."""
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})
    graphs = _Graphs({ONTO: {A}})
    refused = []

    def retried_and_refused() -> None:
        _age_lock()
        _induced(OTHER)
        refused.append(_delete(ontology_id=ONTO))

    graphs.before_drop.append(retried_and_refused)
    with _upload_world(versions_aws, graphs):
        assert _delete(ontology_id=ONTO).status_code == 202
        assert [r.status_code for r in refused] == [409]
        assert dynamo_store.get_ontology_registry(NS, ONTO) is None
        assert registry.delete_mark(NS, ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_a_listed_delete_that_cannot_finish_keeps_its_row_and_its_mark(versions_aws: Any) -> None:
    """The row and the mark go in one transaction: a delete that cannot send it stops with the row still listed and
    the mark there, and a delete run again finishes."""
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})
    graphs = _Graphs({ONTO: {A}})
    with _upload_world(versions_aws, graphs):
        with patch.object(registry, "finish_registered_delete", side_effect=_throttled("TransactWriteItems")):
            assert _delete(ontology_id=ONTO).status_code == 202
        row = dynamo_store.get_ontology_registry(NS, ONTO)
        assert row["status"] == "deleting" and row["delete_error"].startswith("Registry row delete failed")
        assert registry.delete_mark(NS, ONTO) is not None
        assert _delete(ontology_id=ONTO).status_code == 202
        assert dynamo_store.get_ontology_registry(NS, ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_a_listed_delete_back_after_its_lock_was_taken_over_keeps_the_row_uploaded_since(versions_aws: Any) -> None:
    """It stopped before it removed its row; a delete run again took the stale lock over and finished, and B was
    uploaded. Back, the first one finds no mark of its own and leaves B's row."""
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})
    graphs = _Graphs({ONTO: {A}})
    real_finish, stalled = registry.finish_registered_delete, []

    def taken_over_before_finishing(*args: Any) -> bool:
        if not stalled:
            stalled.append(True)
            _age_lock()
            assert _delete(ontology_id=ONTO).status_code == 202
            assert _upload().status_code == 202
        return real_finish(*args)

    with (
        _upload_world(versions_aws, graphs),
        patch.object(registry, "finish_registered_delete", side_effect=taken_over_before_finishing),
    ):
        assert _delete(ontology_id=ONTO).status_code == 202
    assert stalled == [True] and graphs.classes(ONTO) == {B}
    assert dynamo_store.get_ontology_registry(NS, ONTO)["class_count"] == 1


def test_a_listed_delete_whose_finishing_answer_was_lost_is_not_taken_for_a_takeover(versions_aws: Any) -> None:
    """The write that removes the row and the mark landed, its answer was lost and it was sent again: that one finds
    them gone. The delete counts as done, so the upload after it is all there is."""
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})
    graphs = _Graphs({ONTO: {A}})
    table, lost = versions_aws.table, []

    def finishes_the_mark(kwargs: dict[str, Any]) -> bool:
        keys = [next(iter(i.values())).get("Key", {}) for i in kwargs.get("TransactItems", [])] or [kwargs.get("Key")]
        return any(str((k or {}).get("SK", "")).startswith("DELETING#") for k in keys) and (
            "TransactItems" not in kwargs
            or any("Delete" in i and "ONTOLOGY#" in str(i) for i in kwargs["TransactItems"])
        )

    def lands_then_sent_again(real: Any) -> Any:
        def write(**kwargs: Any) -> Any:
            if not lost and finishes_the_mark(kwargs):
                lost.append(True)
                real(**kwargs)
            return real(**kwargs)

        return write

    with (
        _upload_world(versions_aws, graphs),
        patch.object(table, "delete_item", side_effect=lands_then_sent_again(table.delete_item)),
        patch.object(
            table.meta.client,
            "transact_write_items",
            side_effect=lands_then_sent_again(table.meta.client.transact_write_items),
        ),
    ):
        assert _delete(ontology_id=ONTO).status_code == 202
        assert lost == [True]
        assert dynamo_store.get_ontology_registry(NS, ONTO) is None
        assert registry.delete_mark(NS, ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_a_refused_delete_s_withdraw_and_the_finish_of_the_one_that_passed_leave_no_mark(versions_aws: Any) -> None:
    """Delete 1 checks while delete 0, which passed, finishes between delete 1's two withdraw writes: the mark goes,
    rather than staying with no delete named on it."""
    registry.acquire_delete_lock(NS, "delete-0", ONTO)
    assert registry.pass_delete_checks(NS, ONTO, "delete-0")
    registry.release_deploy_lock(NS, "delete-0")
    registry.acquire_delete_lock(NS, "delete-1", ONTO)
    real_send, sent = registry._send_decided, []

    def finish_after_the_first_withdraw_write(operations: Any, decide: Any) -> bool:
        written = real_send(operations, decide)
        sent.append(written)
        if len(sent) == 1:
            assert registry.finish_delete_mark(NS, ONTO, "delete-0")
        return written

    with patch.object(registry, "_send_decided", side_effect=finish_after_the_first_withdraw_write):
        registry.withdraw_delete_mark(NS, ONTO, "delete-1")
    assert sent[0] is False
    assert registry.delete_mark(NS, ONTO) is None


def test_a_listed_delete_finishes_after_one_that_took_its_lock_over_flipped_its_row_and_was_refused(
    versions_aws: Any,
) -> None:
    """Delete 1 passed and outlasted its lock in its embedding teardown; delete 2 took the lock over, flipped the row
    and was refused before it passed. Delete 1, which the mark still names, removes the row and the mark."""
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})
    graphs, refused = _Graphs({ONTO: {A}}), []

    def retried_and_refused_after_its_flip(*args: Any, **kwargs: Any) -> None:
        _age_lock()
        with patch.object(registry, "pass_delete_checks", return_value=False):
            refused.append(_delete(ontology_id=ONTO))

    with _upload_world(versions_aws, graphs):
        ontologies._stores(NS)[1].delete_embeddings_for_ontology.side_effect = retried_and_refused_after_its_flip
        assert _delete(ontology_id=ONTO).status_code == 202
        assert [r.status_code for r in refused] == [409]
        assert dynamo_store.get_ontology_registry(NS, ONTO) is None
        assert registry.delete_mark(NS, ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_a_listed_delete_finishes_after_an_upload_rewrote_its_row(versions_aws: Any) -> None:
    """An upload's worker, running when the delete began, wrote its ontology's row over the delete's: the delete
    still removes the row and its mark."""
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})
    graphs = _Graphs({ONTO: {A}})

    def upload_finishes_meanwhile(*args: Any, **kwargs: Any) -> None:
        dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded", "class_count": 1})

    with _upload_world(versions_aws, graphs):
        ontologies._stores(NS)[1].delete_embeddings_for_ontology.side_effect = upload_finishes_meanwhile
        assert _delete(ontology_id=ONTO).status_code == 202
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None
    assert registry.delete_mark(NS, ONTO) is None


def test_a_delete_that_finishes_while_the_next_one_checks_leaves_the_mark_to_it(versions_aws: Any) -> None:
    """Delete 1 dropped the graph and stopped before it recorded that; delete 2 took its stale lock over and was
    listing proposals when delete 1 finished. Delete 2 passes its checks and finishes, and an upload while it listed
    was refused."""
    graphs = _Graphs({ONTO: {A}})
    real_finish = importlib.import_module("coa_ontology.versions.registry").finish_delete_mark
    real_ids = ontologies._proposal_ids_to_delete_with_ontology
    seen: list[Any] = []

    def next_one_checks_meanwhile(*args: Any) -> bool:
        if seen:
            return real_finish(*args)
        seen.append("delete 1 stopped")
        _age_lock()

        def delete_1_finishes_while_listing(*ids_args: Any) -> list[str]:
            seen.append(real_finish(*args))
            seen.append(_upload().status_code)
            return real_ids(*ids_args)

        with patch.object(
            ontologies, "_proposal_ids_to_delete_with_ontology", side_effect=delete_1_finishes_while_listing
        ):
            seen.append(_delete(ontology_id=ONTO).status_code)
        return True

    with (
        _graph_only_onto(versions_aws, graphs),
        patch.object(registry, "finish_delete_mark", side_effect=next_one_checks_meanwhile),
    ):
        assert _delete(ontology_id=ONTO).status_code == 202
        assert seen == ["delete 1 stopped", True, 409, 202]
        assert registry.delete_mark(NS, ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_a_graph_only_delete_that_stopped_inside_its_drop_drops_no_graph_uploaded_after_a_takeover(
    versions_aws: Any, monkeypatch: Any
) -> None:
    """It had refreshed its lock and stopped just before its drop went out; a delete run again took the stale lock
    over and finished, and B was uploaded. Back, past its drop's deadline, the first one drops nothing."""
    drop_deadline = importlib.import_module("coa_ontology.stores.drop_deadline")
    graphs = _Graphs({ONTO: {A}})
    real_clock, stalled = drop_deadline.drop_clock, []

    def taken_over_inside_the_drop() -> None:
        stalled.append(True)
        monkeypatch.setattr(drop_deadline, "drop_clock", lambda: real_clock() + registry.STALE_SECONDS + 5)
        _age_lock()
        assert _delete(ontology_id=ONTO).status_code == 202
        assert _upload().status_code == 202

    graphs.before_drop.append(taken_over_inside_the_drop)
    with _graph_only_onto(versions_aws, graphs):
        assert _delete(ontology_id=ONTO).status_code == 202
    assert stalled == [True]
    assert graphs.classes(ONTO) == {B}
    assert dynamo_store.get_ontology_registry(NS, ONTO)["class_count"] == 1


def test_a_graph_drop_that_outlasts_its_deadline_with_no_takeover_runs_again(
    versions_aws: Any, monkeypatch: Any
) -> None:
    """A large ontology's drop outlasted the deadline its lock refresh set, with no other delete about: the delete
    refreshes the lock and drops the graph again."""
    drop_deadline = importlib.import_module("coa_ontology.stores.drop_deadline")
    graphs, real_clock = _Graphs({ONTO: {A}}), drop_deadline.drop_clock
    graphs.before_drop.append(
        lambda: monkeypatch.setattr(
            drop_deadline, "drop_clock", lambda: real_clock() + ontologies._DROP_DEADLINE_SECONDS + 5
        )
    )
    with _graph_only_onto(versions_aws, graphs):
        assert _delete(ontology_id=ONTO).status_code == 202
    assert graphs.classes(ONTO) is None
    assert registry.delete_mark(NS, ONTO) is None


def test_a_graph_drop_that_misses_its_deadline_on_every_attempt_keeps_the_graph_and_the_row(
    versions_aws: Any, monkeypatch: Any
) -> None:
    """Each attempt of the drop comes after the deadline its lock refresh set: the delete gives up after the last
    one, keeps the graph and the row, which stays deleting with the error, and releases the lock."""
    drop_deadline = importlib.import_module("coa_ontology.stores.drop_deadline")
    graphs, real_clock, late = _Graphs({ONTO: {A}}), drop_deadline.drop_clock, [0.0]
    monkeypatch.setattr(drop_deadline, "drop_clock", lambda: real_clock() + late[0])
    real_drop = graphs.delete_ontology

    def late_drop(uri: str) -> bool:
        late[0] += ontologies._DROP_DEADLINE_SECONDS + 5
        return real_drop(uri)

    drops = MagicMock(side_effect=late_drop)
    monkeypatch.setattr(graphs, "delete_ontology", drops)
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})
    with _upload_world(versions_aws, graphs):
        assert _delete(ontology_id=ONTO).status_code == 202
    assert drops.call_count == ontologies._DROP_ATTEMPTS
    assert graphs.classes(ONTO) == {A}
    row = dynamo_store.get_ontology_registry(NS, ONTO)
    assert (row["status"], row["delete_error"]) == ("deleting", "Graph delete failed: DropDeadlinePassed")
    registry.acquire_deploy_lock(NS, "d-after")


def test_a_graph_only_delete_that_dropped_the_graph_but_did_not_finish_can_be_run_again(versions_aws: Any) -> None:
    """Its worker stopped after the drop and before it was done: the graph is gone, and the delete still runs."""
    graphs = _Graphs({ONTO: {A}})
    with _graph_only_onto(versions_aws, graphs):
        with patch.object(registry, "finish_delete_mark"):
            assert _delete(ontology_id=ONTO).status_code == 202
        assert graphs.classes(ONTO) is None
        assert _delete(ontology_id=ONTO).status_code == 202
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_a_graph_only_delete_that_dropped_the_graph_but_did_not_finish_runs_again_for_an_upload(
    versions_aws: Any,
) -> None:
    """Its worker could not record that it finished after the drop: nothing lists the ontology, so an upload of it
    runs the delete again, which finishes, and is refused; the upload sent again goes through."""
    graphs = _Graphs({ONTO: {A}})
    with _graph_only_onto(versions_aws, graphs):
        with patch.object(registry, "finish_delete_mark", side_effect=_throttled("DeleteItem")):
            assert _delete(ontology_id=ONTO).status_code == 202
        assert graphs.classes(ONTO) is None and registry.delete_mark(NS, ONTO) is not None
        refused = _upload()
        assert refused.status_code == 409 and "it runs again now" in refused.json()["detail"]
        assert registry.delete_mark(NS, ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_an_upload_while_a_graph_only_delete_still_checks_runs_it_again_once_its_lock_is_stale(
    versions_aws: Any,
) -> None:
    """The delete stopped while it listed the ontology's proposals, long enough for its lock to go stale: an upload
    runs it again, which takes the stale lock over and finishes, and is refused. Back, the first delete starts
    nothing, and the upload after them is all there is."""
    graphs = _Graphs({ONTO: {A}})
    real_ids, stalled, refused = ontologies._proposal_ids_to_delete_with_ontology, [], []

    def stale_while_listing(*args: Any) -> list[str]:
        if not stalled:
            stalled.append(True)
            _age_lock()
            refused.append(_upload())
        return real_ids(*args)

    with _graph_only_onto(versions_aws, graphs):
        with patch.object(ontologies, "_proposal_ids_to_delete_with_ontology", side_effect=stale_while_listing):
            assert _delete(ontology_id=ONTO).status_code == 409
        assert [r.status_code for r in refused] == [409]
        assert graphs.classes(ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_a_graph_only_delete_taken_over_while_it_checked_starts_no_worker(versions_aws: Any) -> None:
    """While it listed the proposals its lock went stale and a delete run again took it over and finished: the
    first one then starts nothing, and the upload after them is all there is."""
    graphs = _Graphs({ONTO: {A}})
    real_ids, again = ontologies._proposal_ids_to_delete_with_ontology, []

    def taken_over_while_listing(*args: Any) -> list[str]:
        if not again:
            again.append(None)
            _age_lock()
            again[0] = _delete(ontology_id=ONTO)
        return real_ids(*args)

    with _graph_only_onto(versions_aws, graphs):
        with patch.object(ontologies, "_proposal_ids_to_delete_with_ontology", side_effect=taken_over_while_listing):
            assert _delete(ontology_id=ONTO).status_code == 409
        assert again[0].status_code == 202
        assert graphs.classes(ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_a_graph_only_delete_back_after_its_lock_was_taken_over_drops_no_graph_uploaded_since(
    versions_aws: Any,
) -> None:
    """It stopped after it checked its lock and before its drop; a delete run again took the stale lock over and
    finished, and B was uploaded. Back, the first one drops nothing."""
    graphs = _Graphs({ONTO: {A}})
    real_drop, stalled = ontologies._drop_graph, []

    def taken_over_before_the_drop(*args: Any) -> bool:
        if not stalled:
            stalled.append(True)
            _age_lock()
            assert _delete(ontology_id=ONTO).status_code == 202
            assert _upload().status_code == 202
        return real_drop(*args)

    with (
        _graph_only_onto(versions_aws, graphs),
        patch.object(ontologies, "_drop_graph", side_effect=taken_over_before_the_drop),
    ):
        assert _delete(ontology_id=ONTO).status_code == 202
    assert graphs.classes(ONTO) == {B}
    assert dynamo_store.get_ontology_registry(NS, ONTO)["class_count"] == 1


def test_a_graph_only_delete_back_after_its_lock_was_taken_over_leaves_the_mark_of_the_one_that_took_it(
    versions_aws: Any,
) -> None:
    """It dropped the graph and stopped before it recorded that it finished; a delete run again took the stale lock
    over and stopped before its drop. Back, the first one leaves the second one's mark, so an upload still waits."""
    graphs = _Graphs({ONTO: {A}})
    real_finish, stalled = registry.finish_delete_mark, []

    def taken_over_before_finishing(*args: Any, **kwargs: Any) -> None:
        if not stalled:
            stalled.append(True)
            _age_lock()
            with patch.object(ontologies, "_delete_ontology_backend"):
                assert _delete(ontology_id=ONTO).status_code == 202
            _age_lock()
        real_finish(*args, **kwargs)

    with (
        _graph_only_onto(versions_aws, graphs),
        patch.object(registry, "finish_delete_mark", side_effect=taken_over_before_finishing),
    ):
        assert _delete(ontology_id=ONTO).status_code == 202
        refused = _upload()
    assert refused.status_code == 409 and "did not finish" in refused.json()["detail"]


def test_a_graph_only_delete_that_stopped_short_runs_again_once_an_induced_ontology_is_there(versions_aws: Any) -> None:
    """The first run passed the guard that keeps a non-induced ontology while induced ones exist; the second, run
    after an induced ontology appeared, finishes it."""
    graphs = _Graphs({ONTO: {A}})
    with _graph_only_onto(versions_aws, graphs):
        with patch.object(ontologies, "_delete_ontology_backend"):
            assert _delete(ontology_id=ONTO).status_code == 202
        _age_lock()
        _induced(OTHER)
        assert _delete(ontology_id=ONTO).status_code == 202
        assert graphs.classes(ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_a_listed_delete_that_stopped_after_its_drop_runs_again_once_an_induced_ontology_is_there(
    versions_aws: Any,
) -> None:
    """The first run passed the guard, dropped the graph and stopped at a proposal it could not delete; the second,
    run after an induced ontology appeared, finishes it, and the ontology can be uploaded again."""
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})
    graphs = _Graphs({ONTO: {A}})
    with _upload_world(versions_aws, graphs):
        with patch.object(ontologies, "_delete_proposals", return_value=["p-1"]):
            assert _delete(ontology_id=ONTO).status_code == 202
        assert dynamo_store.get_ontology_registry(NS, ONTO)["status"] == "deleting"
        assert graphs.classes(ONTO) is None
        _induced(OTHER)
        assert _delete(ontology_id=ONTO).status_code == 202
        assert dynamo_store.get_ontology_registry(NS, ONTO) is None and registry.delete_mark(NS, ONTO) is None
        assert _upload().status_code == 202
    assert graphs.classes(ONTO) == {B}


def test_a_listed_delete_whose_drop_failed_still_waits_for_the_induced_ontologies(versions_aws: Any) -> None:
    """Its drop failed, so nothing was deleted: run again after an induced ontology appeared, it is refused as a
    first delete is, and the graph stays."""
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded"})
    graphs = _Graphs({ONTO: {A}})

    def neptune_down() -> None:
        raise RuntimeError("Neptune down")

    graphs.before_drop.append(neptune_down)
    with _upload_world(versions_aws, graphs):
        assert _delete(ontology_id=ONTO).status_code == 202
        assert dynamo_store.get_ontology_registry(NS, ONTO)["delete_error"] == "Graph delete failed: RuntimeError"
        _induced(OTHER)
        refused = _delete(ontology_id=ONTO)
    assert refused.status_code == 409 and "induced ontologies exist" in refused.json()["detail"]
    assert graphs.classes(ONTO) == {A}


def test_an_ontology_id_as_long_as_its_registry_row_allows_is_marked_and_uploaded(versions_aws: Any) -> None:
    """DynamoDB caps a sort key at 1024 bytes; the marker's is no longer than the registry row's."""
    long_id = "https://example.com/" + "a" * (1024 - len("ONTOLOGY#https://example.com/"))
    registry.acquire_delete_lock(NS, "delete-1", long_id)
    assert registry.delete_mark(NS, long_id) is not None
    registry.withdraw_delete_mark(NS, long_id, "delete-1")
    assert registry.delete_mark(NS, long_id) is None
    registry.release_deploy_lock(NS, "delete-1")
    assert registry.put_ingest_stub(NS, long_id, {"uri": long_id, "status": "ingesting"}) is True


def _held_once(write: Any) -> tuple[Any, list[dict[str, Any]]]:
    """``write`` meets an upload's transaction once (it checks the lock item), then goes through."""
    calls = []

    def held(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if len(calls) == 1:
            raise ClientError({"Error": {"Code": "TransactionConflictException", "Message": "busy"}}, "PutItem")
        return write(**kwargs)

    return held, calls


@pytest.mark.parametrize("operation", ["put_item", "update_item", "delete_item"])
def test_the_lock_s_own_writes_go_again_while_an_upload_s_transaction_holds_its_item(
    versions_aws: Any, operation: str
) -> None:
    table = versions_aws.table
    if operation != "put_item":
        registry.acquire_deploy_lock(NS, "delete-1")
    held, calls = _held_once(getattr(table, operation))
    with patch.object(table, operation, side_effect=held), patch.object(dynamo_store, "_sleep"):
        if operation == "put_item":
            registry.acquire_deploy_lock(NS, "delete-1")
        elif operation == "update_item":
            assert registry.heartbeat_deploy_lock(NS, "delete-1")
        else:
            registry.release_deploy_lock(NS, "delete-1")
    assert len(calls) == 2
    assert registry.deploy_lock_holder(NS) == (None if operation == "delete_item" else "delete-1")


@pytest.mark.parametrize("operation", ["put_item", "update_item", "delete_item"])
def test_the_registry_row_s_writes_go_again_while_an_upload_s_transaction_holds_it(
    versions_aws: Any, operation: str
) -> None:
    table = versions_aws.table
    dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "ontology_type": "user_uploaded", "class_count": 1})
    held, calls = _held_once(getattr(table, operation))
    with patch.object(table, operation, side_effect=held), patch.object(dynamo_store, "_sleep"):
        if operation == "put_item":
            dynamo_store.put_ontology_registry(NS, ONTO, {"uri": ONTO, "class_count": 2})
        elif operation == "update_item":
            dynamo_store.update_ontology_registry(NS, ONTO, must_exist=True, class_count=2)
        else:
            assert dynamo_store.delete_ontology_registry(NS, ONTO)
    assert len(calls) == 2
    row = dynamo_store.get_ontology_registry(NS, ONTO)
    assert (row or {}).get("class_count") == (None if operation == "delete_item" else 2)


def test_a_lost_lock_stops_the_teardown_before_the_graph_drop(versions_aws: Any) -> None:
    _serve_v1(versions_aws)
    dynamo_store.put_ontology_registry(
        NS, ONTO, {"uri": ONTO, "ontology_type": "induced", "status": "deleting", "delete_lock_id": "delete-1"}
    )
    registry.acquire_deploy_lock(NS, "d-2")  # a deployment took the lock over from the delete
    graph, vector = MagicMock(), MagicMock()
    with _stores(graph, vector), patch(EMIT) as emit:
        ontologies._delete_ontology_backend(NS, ONTO, [], version_reset="reset", lock_id="delete-1")
    graph.delete_ontology.assert_not_called()
    row = dynamo_store.get_ontology_registry(NS, ONTO)
    assert row["status"] == "deleting"
    vector.delete_embeddings_for_ontology.assert_not_called()
    emit.assert_not_called()
    assert registry.get_active(NS)["version"] == 1
    assert registry.deploy_lock_holder(NS) == "d-2"


def test_a_failed_registry_row_delete_is_recorded_on_the_row(versions_aws):
    _induced(ONTO)
    with (
        _stores(_graph_with(ONTO)),
        patch.object(ontologies, "Thread", _InlineThread),
        patch(EMIT),
        patch.object(registry, "finish_registered_delete", side_effect=RuntimeError("throttled")),
    ):
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 202
    row = dynamo_store.get_ontology_registry(NS, ONTO)
    assert row["status"] == "deleting"
    # The exception type only: deleteError is returned by ListOntologies.
    assert row["delete_error"] == "Registry row delete failed: RuntimeError"
    assert registry.deploy_lock_holder(NS) is None


def test_a_delete_error_never_recreates_a_removed_row(versions_aws):
    ontologies._mark_delete_error(NS, ONTO, "Graph delete failed: late")
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None


def test_the_reset_is_fenced_on_the_delete_lock(versions_aws):
    _serve_v1(versions_aws)
    registry.acquire_deploy_lock(NS, "d-2")  # the delete lost its lock to a deployment
    with patch(EMIT) as emit, pytest.raises(registry.DeployLockLostError):
        ontologies._reset_versions_after_delete(NS, ONTO, "delete-1")
    assert registry.get_active(NS)["version"] == 1
    assert storage.read_latest(NS, "ontology.ttl") == "x"
    emit.assert_not_called()


# ── Reading a delete whose worker died ────────────────────────────────────

DEAD = "Delete worker did not complete; retry the delete."


def _deleting(lock_id: str | None = "delete-dead", **extra) -> None:
    data = {"uri": ONTO, "ontology_type": "induced", "status": "deleting", "delete_error": "", **extra}
    if lock_id:
        data["delete_lock_id"] = lock_id
    dynamo_store.put_ontology_registry(NS, ONTO, data)


def _listed_delete_error() -> str | None:
    (row,) = _http().get("/ontologies/", params={"namespace": NS}).json()["ontologies"]
    return row["deleteError"]


@pytest.mark.parametrize(
    "lock_id, holder, stale",
    [
        ("delete-dead", None, False),
        ("delete-dead", "delete-dead", True),
        ("delete-dead", "delete-other", False),
        (None, "delete-other", False),
    ],
    ids=["lock-free", "lock-stale", "other-holder", "legacy-row"],
)
def test_reading_a_delete_whose_worker_is_gone_stamps_a_retryable_error(versions_aws, lock_id, holder, stale):
    _deleting(lock_id)
    if holder:
        registry.acquire_deploy_lock(NS, holder)
        if stale:
            versions_aws.table.update_item(
                Key={"PK": f"NAMESPACE#{NS}", "SK": "DEPLOYLOCK"},
                UpdateExpression="SET heartbeat_ts = :ts",
                ExpressionAttributeValues={":ts": 0},
            )
    assert _listed_delete_error() == DEAD
    assert dynamo_store.get_ontology_registry(NS, ONTO)["delete_error"] == DEAD


def test_reading_a_delete_whose_worker_holds_the_lock_leaves_it_in_progress(versions_aws):
    _deleting("delete-live")
    registry.acquire_deploy_lock(NS, "delete-live")
    assert not _listed_delete_error()
    with _stores(_graph_with(ONTO)):
        assert not _http().get(f"/ontologies/{ONTO}", params={"namespace": NS}).json()["delete_error"]
    assert not dynamo_store.get_ontology_registry(NS, ONTO)["delete_error"]


def test_reading_one_ontology_also_stamps_a_dead_delete(versions_aws):
    _deleting()
    with _stores(_graph_with(ONTO)):
        body = _http().get(f"/ontologies/{ONTO}", params={"namespace": NS}).json()
    assert body["delete_error"] == DEAD


def test_a_dead_delete_can_be_reissued_after_the_stamp(versions_aws):
    _deleting()
    assert _listed_delete_error() == DEAD
    with _stores(_graph_with(ONTO)), patch.object(ontologies, "Thread", _InlineThread), patch(EMIT):
        r = _delete(ontology_id=ONTO)
    assert r.status_code == 202
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None


def test_the_stamp_loses_to_a_worker_that_finished_meanwhile(versions_aws, caplog):
    _deleting()
    listed = dynamo_store.list_ontologies_registry(NS)
    dynamo_store.delete_ontology_registry(NS, ONTO)  # the worker removed the row after the listing read it
    with (
        patch.object(dynamo_store, "list_ontologies_registry_page", return_value=(listed, None)),
        caplog.at_level("INFO"),
    ):
        assert not _listed_delete_error()
    assert dynamo_store.get_ontology_registry(NS, ONTO) is None
    assert any(r.levelname == "INFO" and "changed" in r.getMessage() for r in caplog.records)


def test_the_stamp_loses_to_a_reissued_delete(versions_aws):
    _deleting("delete-dead")
    listed = dynamo_store.list_ontologies_registry(NS)
    _deleting("delete-new")  # a re-issued delete flipped the row after the listing read it
    registry.acquire_deploy_lock(NS, "delete-other")
    with patch.object(dynamo_store, "list_ontologies_registry_page", return_value=(listed, None)):
        _listed_delete_error()
    row = dynamo_store.get_ontology_registry(NS, ONTO)
    assert row["delete_lock_id"] == "delete-new" and not row["delete_error"]


# ── Namespace-wide delete ─────────────────────────────────────────────────


def test_namespace_delete_drops_leftover_staging_graphs_before_the_purge(versions_aws):
    calls = MagicMock()
    calls.purge.return_value = 0
    vector = MagicMock()
    vector.delete_index.return_value = True
    with (
        _stores(vector=vector),
        patch("coa_ontology.versions.deploy.drop_staging_graphs", calls.drop),
        patch.object(dynamo_store, "delete_all_namespace_items", calls.purge),
    ):
        r = _delete()
    assert r.status_code == 200
    assert [c[0] for c in calls.mock_calls] == ["drop", "purge"]
    calls.drop.assert_called_once_with(NS)


def test_namespace_delete_survives_a_staging_cleanup_failure(versions_aws):
    vector = MagicMock()
    vector.delete_index.return_value = True
    with (
        _stores(vector=vector),
        patch("coa_ontology.versions.deploy.drop_staging_graphs", side_effect=RuntimeError("Neptune down")),
        patch.object(dynamo_store, "delete_all_namespace_items", return_value=0) as purge,
    ):
        r = _delete()
    assert r.status_code == 200
    purge.assert_called_once_with(NS)
