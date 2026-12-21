# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Foundational ontology loader tests (async contract).

The endpoint returns 202 + an ``IngestJob`` handle and runs fetch, parse and
embedding on a background thread, because loading a large ontology can exceed
API Gateway's 29s integration timeout.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from coa_control_plane_server.models.ingest_job_state import IngestJobState
from fastapi import HTTPException

pytestmark = pytest.mark.unit


def _stub_ingest_result() -> dict:
    """Shape of ``ingest_ontology``'s return value the loader inspects."""
    return {
        "ontology_id": "https://schema.org/",
        "class_count": 800,
        "property_count": 1300,
        "axiom_count": 50_000,
        "embeddings": {
            "count": 800,
            "model_id": "stub-embed",
            "index": "ns-idx",
            "entity_uris": ["https://schema.org/Thing", "https://schema.org/name"],
        },
        "registry": {"parse_status": "ok"},
    }


class _FetchStub:
    """Mimic ``OntologyFetchResponse`` — the loader uses ``getattr`` so
    only the attribute access matters, not the model class itself."""

    def __init__(self, **fields):
        for k, v in fields.items():
            setattr(self, k, v)

    def model_dump(self):
        return {k: v for k, v in self.__dict__.items()}


@pytest.fixture
def patched_loader():
    """Patch create/fetch/ingest/stores, the cached-file read and the DynamoDB IngestJob writes."""
    with (
        patch("coa_ontology.catalog.routers.foundational.create_ontology") as create,
        patch("coa_ontology.catalog.routers.foundational.fetch_ontology_from_source") as fetch,
        patch("coa_ontology.catalog.ingest.ingest_ontology") as ingest,
        patch("coa_ontology.catalog.routers.ontologies._stores") as stores,
        patch("coa_ontology.catalog.routers.foundational.dynamo_store") as dynamo,
        patch("coa_ontology.catalog.routers.ontologies._read_namespace_file") as read_cached,
    ):
        # _stores returns (graph_store, vector_store). The worker waits for
        # the embeddings it wrote (entity_uris in the ingest result) to be
        # searchable, so the mock vector store must report them as present.
        mock_vec = MagicMock()
        mock_vec.list_searchable_entity_uris = MagicMock(
            return_value=["https://schema.org/Thing", "https://schema.org/name"]
        )
        stores.return_value = (object(), mock_vec)
        read_cached.return_value = b"@prefix ex: <http://ex/> . ex:A a <http://www.w3.org/2002/07/owl#Class> ."
        fetch.return_value = _FetchStub(
            parse_status="ok",
            file_path="/tmp/stub-ontology.ttl",
            class_count=1,
            property_count=0,
        )
        ingest.return_value = _stub_ingest_result()

        yield {
            "create": create,
            "fetch": fetch,
            "ingest": ingest,
            "stores": stores,
            "dynamo": dynamo,
            "read_cached": read_cached,
        }


def test_load_foundational_returns_202_job_and_never_blocks(patched_loader):
    """The POST endpoint registers the row + a PENDING job keyed by URI,
    spawns the worker on a thread, and returns 202 immediately."""
    from coa_ontology.catalog.routers.foundational import (
        _BY_KEY,
        load_foundational_ontology,
    )

    # Don't actually run the worker thread — assert the handshake only.
    with patch("coa_ontology.catalog.routers.foundational.Thread") as thread:
        resp = load_foundational_ontology("schema-org", namespace="ns-1")

    patched_loader["create"].assert_called_once()
    put_call = patched_loader["dynamo"].put_ingest_job.call_args
    assert put_call.args[1] == _BY_KEY["schema-org"].uri  # ontology_id == URI
    assert put_call.args[2] == IngestJobState.PENDING
    thread.assert_called_once()
    thread.return_value.start.assert_called_once()
    patched_loader["fetch"].assert_not_called()
    patched_loader["ingest"].assert_not_called()

    assert resp.result.job_id
    assert resp.result.ontology_id == _BY_KEY["schema-org"].uri
    assert resp.result.status == IngestJobState.PENDING


def test_worker_drives_job_to_completed_with_counts(patched_loader):
    """The background worker fetches + ingests once and records
    RUNNING → COMPLETED with the ingest counts on the job result."""
    from coa_ontology.catalog.routers.foundational import (
        _BY_KEY,
        _run_foundational_load,
    )

    _run_foundational_load("job-1", _BY_KEY["schema-org"], namespace="ns-1")

    patched_loader["fetch"].assert_called_once()
    patched_loader["ingest"].assert_called_once()

    dynamo = patched_loader["dynamo"]
    dynamo.start_ingest_job.assert_called_once_with("job-1", namespace="ns-1")
    states = [c.args[1] for c in dynamo.update_ingest_job.call_args_list]
    assert states[-1] == IngestJobState.COMPLETED
    final = dynamo.update_ingest_job.call_args_list[-1]
    assert final.kwargs["result"]["class_count"] == 800
    assert final.kwargs["result"]["embedding_count"] == 800
    assert final.kwargs["result"]["ontology_id"] == _BY_KEY["schema-org"].uri


def test_load_foundational_idempotent_when_registry_row_exists(patched_loader):
    """A 409 from create_ontology means the row already exists. The
    endpoint must still register the job and start the worker (refresh)."""
    from coa_ontology.catalog.routers.foundational import (
        load_foundational_ontology,
    )

    patched_loader["create"].side_effect = HTTPException(status_code=409, detail="Already exists")

    with patch("coa_ontology.catalog.routers.foundational.Thread") as thread:
        resp = load_foundational_ontology("schema-org", namespace="ns-1")

    patched_loader["dynamo"].put_ingest_job.assert_called_once()
    thread.return_value.start.assert_called_once()
    assert resp.result.status == IngestJobState.PENDING


def test_load_foundational_propagates_non_409_create_errors(patched_loader):
    """A non-conflict error during create should bubble out — it's a
    real failure, not an "already exists" we can recover from. No job
    is registered and no worker starts."""
    from coa_ontology.catalog.routers.foundational import (
        load_foundational_ontology,
    )

    patched_loader["create"].side_effect = HTTPException(status_code=500, detail="DDB unreachable")
    with pytest.raises(HTTPException) as exc:
        load_foundational_ontology("schema-org", namespace="ns-1")
    assert exc.value.status_code == 500
    patched_loader["dynamo"].put_ingest_job.assert_not_called()
    patched_loader["fetch"].assert_not_called()
    patched_loader["ingest"].assert_not_called()


def test_worker_marks_job_failed_when_fetch_fails(patched_loader):
    """If parse_status is 'parse_error' the worker must mark the job
    FAILED without ingesting — embeddings on a malformed file would
    fail anyway."""
    from coa_ontology.catalog.routers.foundational import (
        _BY_KEY,
        _run_foundational_load,
    )

    patched_loader["fetch"].return_value = _FetchStub(
        parse_status="parse_error",
        file_path=None,
    )

    _run_foundational_load("job-err", _BY_KEY["schema-org"], namespace="ns-1")

    patched_loader["ingest"].assert_not_called()
    states = [c.args[1] for c in patched_loader["dynamo"].update_ingest_job.call_args_list]
    assert IngestJobState.FAILED in states


def test_run_foundational_load_whose_job_is_no_longer_pending_loads_nothing(patched_loader):
    """The job was recorded failed for not starting in time: the worker, starting late, writes nothing."""
    from coa_ontology.catalog.routers.foundational import (
        _BY_KEY,
        _run_foundational_load,
    )

    patched_loader["dynamo"].start_ingest_job.return_value = False

    _run_foundational_load("job-late", _BY_KEY["schema-org"], namespace="ns-1")

    patched_loader["fetch"].assert_not_called()
    patched_loader["ingest"].assert_not_called()
    patched_loader["dynamo"].update_ingest_job.assert_not_called()


def test_load_foundational_unknown_key_raises_404():
    """An unknown curated key is a hard 404 — the loader doesn't
    pretend the user might have meant something else."""
    from coa_ontology.catalog.routers.foundational import (
        load_foundational_ontology,
    )

    with pytest.raises(HTTPException) as exc:
        load_foundational_ontology("not-a-real-key", namespace="ns-1")
    assert exc.value.status_code == 404


def test_load_foundational_and_wait_registers_row_before_fetch(patched_loader):
    """Sync seed path (induction grounding) must register the registry row
    BEFORE the worker calls fetch_ontology_from_source -- else a fresh
    namespace 404s and grounding matches nothing. Pins create -> fetch order."""
    from coa_ontology.catalog.routers.foundational import (
        _BY_KEY,
        _load_foundational_and_wait,
    )

    order: list[str] = []
    stub = patched_loader["fetch"].return_value

    def _rec_create(*a, **k):
        order.append("create")

    def _rec_fetch(*a, **k):
        order.append("fetch")
        return stub

    patched_loader["create"].side_effect = _rec_create
    patched_loader["fetch"].side_effect = _rec_fetch
    patched_loader["dynamo"].get_ingest_job.return_value = {"status": IngestJobState.COMPLETED}

    ok = _load_foundational_and_wait(_BY_KEY["schema-org"], namespace="ns-fresh")

    assert ok is True
    patched_loader["create"].assert_called_once()
    patched_loader["fetch"].assert_called_once()
    assert order.index("create") < order.index("fetch")  # the 404 guard


def test_load_foundational_and_wait_tolerates_existing_row(patched_loader):
    """A 409 (row already exists) from create_ontology must NOT crash the
    sync seed path -- it proceeds to load (idempotent refresh)."""
    from coa_ontology.catalog.routers.foundational import (
        _BY_KEY,
        _load_foundational_and_wait,
    )

    patched_loader["create"].side_effect = HTTPException(status_code=409, detail="Already exists")
    patched_loader["dynamo"].get_ingest_job.return_value = {"status": IngestJobState.COMPLETED}

    ok = _load_foundational_and_wait(_BY_KEY["schema-org"], namespace="ns-1")

    assert ok is True
    patched_loader["create"].assert_called_once()
    patched_loader["fetch"].assert_called_once()  # proceeded past the 409


def test_worker_marks_its_ingest_as_platform_foundational(patched_loader):
    from coa_ontology.catalog.routers.foundational import _BY_KEY, _run_foundational_load

    _run_foundational_load("job-1", _BY_KEY["schema-org"], namespace="ns-1")

    assert patched_loader["ingest"].call_args.kwargs["metadata"].platform_foundational is True


def test_worker_reads_the_fetched_file_through_the_link_safe_reader(patched_loader):
    """The cache fetch wrote is read back with the namespace and without following a link."""
    from coa_ontology.catalog.routers.foundational import (
        _BY_KEY,
        _run_foundational_load,
    )

    _run_foundational_load("job-1", _BY_KEY["schema-org"], namespace="ns-1")

    patched_loader["read_cached"].assert_called_once_with("ns-1", "/tmp/stub-ontology.ttl")


def test_worker_fails_the_job_when_the_fetched_file_is_refused(patched_loader):
    from coa_ontology.catalog.routers.foundational import (
        _BY_KEY,
        _run_foundational_load,
    )

    patched_loader["read_cached"].side_effect = ValueError("'o.ttl' is a link or not a regular file of this namespace")
    _run_foundational_load("job-1", _BY_KEY["schema-org"], namespace="ns-1")

    patched_loader["ingest"].assert_not_called()
    final = patched_loader["dynamo"].update_ingest_job.call_args_list[-1]
    assert final.args[1] == IngestJobState.FAILED
