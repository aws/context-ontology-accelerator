# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bounded proposal validation.

``POST /ontology/proposals/{id}/validate`` used to start one unbounded daemon
thread per request and ran a tier once per occurrence in ``tiers``. These tests
pin the per-process concurrency cap (429 + ``Retry-After``), slot release on
every exit path, and tier de-duplication. DynamoDB is stubbed and ``Thread`` is
replaced, so no AWS traffic and no background threads.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest
from coa_ontology import proposals
from coa_ontology.validation.job_slots import JobSlots
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

pytestmark = pytest.mark.unit

_TURTLE = """
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ex: <http://ex.org/> .
ex:Agreement a owl:Class ; rdfs:label "Agreement" ; rdfs:comment "A deal" .
"""


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch):
    proposals._validation_jobs.clear()
    monkeypatch.setattr(
        proposals,
        "_proposal_validation_slots",
        JobSlots(proposals.MAX_CONCURRENT_PROPOSAL_VALIDATIONS),
    )
    yield
    proposals._validation_jobs.clear()


@pytest.fixture()
def stub_store():
    """A proposal with Turtle and no R2RML; async-job writes are swallowed."""
    with patch.object(proposals, "dynamo_store") as ds:
        ds.get_proposal_by_id.return_value = {"proposal_id": "p-1", "ontology_turtle": _TURTLE, "r2rml_turtle": ""}
        yield ds


def _inline_thread(target, args, kwargs, daemon):
    """``Thread`` stand-in whose ``start()`` runs the target synchronously."""
    return MagicMock(start=lambda: target(*args, **kwargs))


def _free_slots() -> int:
    """The number of slots that a request could take now."""
    slots = proposals._proposal_validation_slots
    return slots.limit - slots.in_use()


class TestConcurrencyLimit:
    def test_validate_proposal_over_limit_returns_429_with_retry_after(self, stub_store):
        with patch.object(proposals, "Thread"):
            for _ in range(proposals.MAX_CONCURRENT_PROPOSAL_VALIDATIONS):
                proposals.validate_proposal("p-1", namespace="ns1")
            with pytest.raises(HTTPException) as exc:
                proposals.validate_proposal("p-1", namespace="ns1")

        assert exc.value.status_code == 429
        assert exc.value.headers == {"Retry-After": str(proposals.PROPOSAL_VALIDATION_RETRY_AFTER_SECONDS)}
        # The shed request created no job row.
        assert len(proposals._validation_jobs) == proposals.MAX_CONCURRENT_PROPOSAL_VALIDATIONS

    def test_validate_proposal_unknown_proposal_still_404s_when_full(self, stub_store):
        """The 404/409 checks run before the slot is taken."""
        with patch.object(proposals, "Thread"):
            for _ in range(proposals.MAX_CONCURRENT_PROPOSAL_VALIDATIONS):
                proposals.validate_proposal("p-1", namespace="ns1")
        stub_store.get_proposal_by_id.return_value = None
        with pytest.raises(HTTPException) as exc:
            proposals.validate_proposal("ghost", namespace="ns1")
        assert exc.value.status_code == 404

    def test_validate_proposal_failed_job_returns_its_slot(self, stub_store):
        stub_store.get_proposal_by_id.return_value = {"proposal_id": "p-1", "ontology_turtle": "not turtle {"}
        with patch.object(proposals, "Thread", side_effect=_inline_thread):
            for _ in range(proposals.MAX_CONCURRENT_PROPOSAL_VALIDATIONS + 2):
                proposals.validate_proposal("p-1", namespace="ns1")

        jobs = list(proposals._validation_jobs.values())
        assert len(jobs) == proposals.MAX_CONCURRENT_PROPOSAL_VALIDATIONS + 2
        assert {job["status"] for job in jobs} == {"failed"}
        assert _free_slots() == proposals.MAX_CONCURRENT_PROPOSAL_VALIDATIONS

    def test_guarded_worker_returns_its_slot_when_it_raises(self):
        slots = JobSlots(1)
        assert slots.try_acquire("j1")  # as validate_proposal does

        def crash(*_args) -> None:
            # The slot is held while the job runs, so the cap bounds the work.
            assert slots.in_use() == 1
            raise RuntimeError("worker crashed")

        with (
            patch.object(proposals, "_run_proposal_validation", side_effect=crash) as run,
            pytest.raises(RuntimeError, match="worker crashed"),
        ):
            proposals._run_proposal_validation_guarded(slots, "j1", _TURTLE, None, "p-1", "ns1")
        assert run.call_args.args == ("j1", _TURTLE, None, "p-1", "ns1")
        assert slots.in_use() == 0

    def test_refusal_logs_how_long_the_oldest_job_has_run(self, stub_store, caplog):
        """A pool held by a job that is not finishing shows as an old age, not just as busy."""
        with patch.object(proposals, "Thread"), patch("coa_ontology.validation.job_slots.time") as fake_time:
            fake_time.monotonic.return_value = 1000.0
            for _ in range(proposals.MAX_CONCURRENT_PROPOSAL_VALIDATIONS):
                proposals.validate_proposal("p-1", namespace="ns1")
            fake_time.monotonic.return_value = 1000.0 + 3600
            with caplog.at_level(logging.WARNING, logger=proposals.__name__), pytest.raises(HTTPException):
                proposals.validate_proposal("p-1", namespace="ns1")

        messages = [r.getMessage() for r in caplog.records]
        assert any("proposal_validation_rejected" in m and "oldest_job_age_s=3600" in m for m in messages), messages

    def test_thread_start_failure_returns_its_slot(self, stub_store):
        failing = MagicMock()
        failing.return_value.start.side_effect = RuntimeError("can't start new thread")
        with patch.object(proposals, "Thread", failing):
            for _ in range(proposals.MAX_CONCURRENT_PROPOSAL_VALIDATIONS + 1):
                with pytest.raises(RuntimeError):
                    proposals.validate_proposal("p-1", namespace="ns1")
        assert _free_slots() == proposals.MAX_CONCURRENT_PROPOSAL_VALIDATIONS


class TestTierDeduplication:
    def test_request_repeated_tiers_are_deduped_in_order(self):
        body = proposals.ValidateProposalRequest(tiers=["tier3_review"] * 50 + ["tier1_blocking", "tier3_review"])
        assert body.tiers == ["tier3_review", "tier1_blocking"]

    def test_request_default_tiers_unchanged(self):
        assert proposals.ValidateProposalRequest().tiers == ["tier1_blocking", "tier2_scoring", "tier3_review"]

    def test_request_more_distinct_tiers_than_exist_rejected(self):
        with pytest.raises(ValidationError, match="at most 3"):
            proposals.ValidateProposalRequest(tiers=["tier1_blocking", "tier2_scoring", "tier3_review", "tier9_none"])

    def test_request_unknown_tier_rejected(self):
        with pytest.raises(ValidationError, match="tier1_blocking"):
            proposals.ValidateProposalRequest(tiers=["tier1_blocking", "tier9_none"])

    def test_unknown_tier_is_a_422_before_a_slot_is_taken(self, stub_store):
        """Like ``POST /validate``: the request is refused when submitted, so it
        never takes a slot or creates a job that fails later in the worker."""
        app = FastAPI()
        app.include_router(proposals.router, prefix="/ontology/proposals")
        with patch.object(proposals, "Thread") as thread:
            response = TestClient(app).post(
                "/ontology/proposals/p-1/validate", params={"namespace": "ns1"}, json={"tiers": ["tier9_none"]}
            )

        assert response.status_code == 422
        thread.assert_not_called()
        assert proposals._validation_jobs == {}
        assert _free_slots() == proposals.MAX_CONCURRENT_PROPOSAL_VALIDATIONS

    def test_worker_runs_each_tier_once_and_reports_deduped_tiers(self):
        """``model_construct`` skips the schema, so this proves the worker's own guard."""
        counting = MagicMock()
        counting.return_value.validate.return_value = []
        body = proposals.ValidateProposalRequest.model_construct(
            tiers=["tier2_scoring"] * 7, shacl_shapes_turtle=None, competency_questions=None
        )
        proposals._validation_jobs["j1"] = {"job_id": "j1", "status": "pending", "created_at": "t"}

        with (
            patch.object(proposals, "dynamo_store"),
            patch("coa_ontology.validation.validators.tier2.StructuralMetricsValidator", counting),
        ):
            proposals._run_proposal_validation("j1", _TURTLE, body, "p-1", "ns1")

        job = proposals._validation_jobs["j1"]
        assert job["status"] == "completed"
        assert counting.return_value.validate.call_count == 1
        assert job["report"]["tiers_run"] == ["tier2_scoring"]
