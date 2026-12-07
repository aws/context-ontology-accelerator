# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The acceptance tools against a scripted client: accept and its idempotency, validate, get_proposal
(presigned URLs never reach the model), list, reject and cancel."""

from __future__ import annotations

from typing import Any, get_args

import pytest
from coa_control_plane_server.models.induction_source_type import InductionSourceType
from coa_control_plane_server.models.proposal_validation_tier import ProposalValidationTier
from coa_workflow_agents.clients.coa_api_client import CoaApiError
from coa_workflow_agents.tools import acceptance
from coa_workflow_agents.tools.acceptance import build_acceptance_tools
from coa_workflow_agents.tools.polling import PollFailureError, PollTimeoutError
from structlog.testing import capture_logs

from tests.unit.conftest import FakeProposalClient

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("instant_polls")]


def _acceptance_tool(client, name: str):
    return next(t for t in build_acceptance_tools(client, "ns1") if t.tool_name == name)


def _paged(pages: list[Any]) -> FakeProposalClient:
    client = FakeProposalClient()
    client.pages = pages
    return client


# An accepted proposal once the deployment of the version its accept published has ended.
_DEPLOYED = {"publishedVersion": 1, "autoDeployId": "d1", "autoDeployStatus": "DEPLOYED"}
# The same proposal while that deployment still runs.
_STILL_DEPLOYING = {"publishedVersion": 1, "autoDeployId": "d1", "autoDeployStatus": "DEPLOYING"}


# ── accept_proposal idempotency ─────────────────────────────────────────


def test_accept_proposal_short_circuits_without_mutating_when_already_accepted():
    client = FakeProposalClient()
    client.proposals = [{"status": "accepted", "proposalId": "prop1"}]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    result = accept_proposal(proposal_id="prop1")

    assert result == {"status": "accepted", "proposalId": "prop1"}
    assert client.names() == ["get_proposal"]


def test_accept_proposal_proceeds_and_polls_from_pending():
    client = FakeProposalClient()
    client.proposals = [
        {"status": "pending", "proposalId": "prop1"},  # pre-check
        {"status": "accepting", "proposalId": "prop1"},  # poll: not terminal yet
        {"status": "accepted", "proposalId": "prop1"},  # poll: terminal
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    result = accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert result["status"] == "accepted"
    assert client.names() == ["get_proposal", "accept_proposal", "get_proposal", "get_proposal"]


def test_accept_proposal_rejoins_an_in_flight_accept_without_a_second_mutating_call():
    """COA refuses a second AcceptProposal while one runs (409), so a re-call while 'accepting' only polls."""
    client = FakeProposalClient()
    client.proposals = [
        {"status": "accepting", "proposalId": "prop1"},  # pre-check: already in flight
        {"status": "accepted", "proposalId": "prop1"},  # poll: terminal
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    result = accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert result["status"] == "accepted"
    # No accept_proposal POST at all — only the two status-check GETs.
    assert client.names() == ["get_proposal", "get_proposal"]


def test_accept_proposal_accepts_an_updated_proposal():
    """A proposal revised after induction is "updated"; COA accepts it like
    "pending", so the tool must not refuse it."""
    client = FakeProposalClient()
    client.proposals = [
        {"status": "updated", "proposalId": "prop1"},
        {"status": "accepted", "proposalId": "prop1"},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    result = accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert result["status"] == "accepted"
    assert client.names() == ["get_proposal", "accept_proposal", "get_proposal"]


def test_accept_proposal_rejoins_during_embeddings_sync_without_a_second_mutating_call():
    """embeddings_sync, a state left by accepts from before ontology versions, still counts as in
    progress; a re-call then must poll, not raise or re-POST (COA would 409)."""
    client = FakeProposalClient()
    client.proposals = [
        {"status": "embeddings_sync", "proposalId": "prop1"},
        {"status": "accepted", "proposalId": "prop1"},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    result = accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert result["status"] == "accepted"
    assert client.names() == ["get_proposal", "get_proposal"]


def test_accept_proposal_raises_before_mutating_when_not_in_an_acceptable_state():
    client = FakeProposalClient()
    client.proposals = [{"status": "rejected", "proposalId": "prop1"}]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    with pytest.raises(RuntimeError, match="requires pending, updated or accept_failed"):
        accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert client.names() == ["get_proposal"]


def test_accept_proposal_poll_raises_on_accept_failed():
    client = FakeProposalClient()
    client.proposals = [
        {"status": "pending", "proposalId": "prop1"},
        {"status": "accept_failed", "proposalId": "prop1", "acceptError": "boom"},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    with pytest.raises(PollFailureError):
        accept_proposal(proposal_id="prop1", timeout_seconds=5)


@pytest.mark.parametrize("transient", ["rejected", "cancelled", "failed"])
def test_accept_proposal_follows_the_accept_through_a_transient_status(transient):
    """COA 0.3.7's accept worker overwrites a rejected, cancelled or failed status read mid-accept.

    The poll must follow it to accepted, not report a failure for an ontology that went live.
    """
    client = FakeProposalClient()
    client.proposals = [
        {"status": "pending", "proposalId": "prop1"},  # pre-check
        {"status": "accepting", "proposalId": "prop1"},
        {"status": transient, "proposalId": "prop1"},
        {"status": "embeddings_sync", "proposalId": "prop1"},
        {"status": "accepted", "proposalId": "prop1"},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    result = accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert result["status"] == "accepted"
    assert client.names() == ["get_proposal", "accept_proposal"] + ["get_proposal"] * 4


@pytest.mark.parametrize("transient", ["rejected", "cancelled", "failed"])
def test_accept_proposal_reports_accept_failed_after_a_transient_status(transient):
    """A failed accept step overwrites a transient status with accept_failed,
    which is the real outcome and still ends the poll as a failure."""

    client = FakeProposalClient()
    client.proposals = [
        {"status": "pending", "proposalId": "prop1"},  # pre-check
        {"status": "accepting", "proposalId": "prop1"},
        {"status": transient, "proposalId": "prop1"},
        {"status": "accept_failed", "proposalId": "prop1", "acceptError": "boom"},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    with pytest.raises(PollFailureError) as excinfo:
        accept_proposal(proposal_id="prop1", timeout_seconds=5)
    assert excinfo.value.last_seen["status"] == "accept_failed"


def test_accept_proposal_times_out_when_a_transient_status_sticks(monkeypatch):
    """A status that never moves on (a dead accept worker) runs the poll to its timeout."""

    client = FakeProposalClient()
    reads = iter([{"status": "pending", "proposalId": "prop1"}])
    monkeypatch.setattr(client, "get_proposal", lambda ns, pid: next(reads, {"status": "rejected", "proposalId": pid}))
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    with pytest.raises(PollTimeoutError) as excinfo:
        accept_proposal(proposal_id="prop1", timeout_seconds=0)
    assert excinfo.value.last_seen["status"] == "rejected"


def test_accept_proposal_passes_through_the_ontology_id_argument():
    client = FakeProposalClient()
    client.proposals = [
        {"status": "pending", "proposalId": "prop1"},
        {"status": "accepted", "proposalId": "prop1"},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    accept_proposal(proposal_id="prop1", ontology_id="onto-xyz", timeout_seconds=5)

    accept_call = next(c for c in client.calls if c[0] == "accept_proposal")
    assert accept_call[2]["ontology_id"] == "onto-xyz"


# ── accept_proposal and the deployment of the published version ─────────


def test_accept_proposal_waits_until_the_published_version_is_deployed():
    """accepted only means published: the poll follows the deployment the accept records to DEPLOYED."""
    client = FakeProposalClient()
    client.proposals = [
        {"status": "pending", "proposalId": "prop1"},
        {"status": "accepting", "proposalId": "prop1"},
        {"status": "accepted", "proposalId": "prop1", "publishedVersion": 3},  # deployment not recorded yet
        {"status": "accepted", "proposalId": "prop1", "publishedVersion": 3, "autoDeployId": "d1"},
        {"status": "accepted", "publishedVersion": 3, "autoDeployId": "d1", "autoDeployStatus": "DEPLOYING"},
        {"status": "accepted", "publishedVersion": 3, "autoDeployId": "d1", "autoDeployStatus": "DEPLOYED"},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    result = accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert (result["publishedVersion"], result["autoDeployStatus"]) == (3, "DEPLOYED")
    assert client.names() == ["get_proposal", "accept_proposal"] + ["get_proposal"] * 5


@pytest.mark.parametrize(
    "outcome",
    [
        {"autoDeployId": "d1", "autoDeployStatus": "DEPLOY_FAILED"},
        {"autoDeployHeld": {"reason": "BREAKING_METRICS", "metrics": [{"metricId": "m1"}]}},
        {"autoDeployHeld": {"reason": "DEPLOY_IN_PROGRESS"}},
    ],
)
def test_accept_proposal_returns_a_failed_or_held_deployment_as_its_result(outcome):
    """The accept itself succeeded (the version is published), so the deployment's outcome is returned, not raised."""
    client = FakeProposalClient()
    client.proposals = [
        {"status": "pending", "proposalId": "prop1"},
        {"status": "accepted", "proposalId": "prop1", "publishedVersion": 2, **outcome},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    result = accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert result["status"] == "accepted" and result["publishedVersion"] == 2
    assert {k: result[k] for k in outcome} == outcome


def test_accept_proposal_returns_without_a_deployment_once_none_is_recorded_in_time(monkeypatch):
    """An accept that starts no deployment (an accept with deploy false, rejoined) ends after the grace."""
    monkeypatch.setattr(acceptance, "_DEPLOY_RECORD_GRACE_S", 0.0)
    client = FakeProposalClient()
    client.proposals = [
        {"status": "accepting", "proposalId": "prop1"},
        {"status": "accepted", "proposalId": "prop1", "publishedVersion": 4},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    result = accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert result == {"status": "accepted", "proposalId": "prop1", "publishedVersion": 4}
    assert client.names() == ["get_proposal", "get_proposal"]


def test_accept_proposal_ends_at_accepted_on_a_coa_without_ontology_versions(monkeypatch):
    """No publishedVersion: that COA serves what it accepted, so there is no deployment to wait for."""
    monkeypatch.setattr(acceptance, "_DEPLOY_RECORD_GRACE_S", 3600.0)
    client = FakeProposalClient()
    client.proposals = [{"status": "pending", "proposalId": "prop1"}, {"status": "accepted", "proposalId": "prop1"}]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    assert accept_proposal(proposal_id="prop1", timeout_seconds=5) == {"status": "accepted", "proposalId": "prop1"}
    assert client.names() == ["get_proposal", "accept_proposal", "get_proposal"]


def test_accept_proposal_on_an_accepted_proposal_waits_for_its_deployment_still_running():
    """A re-call after a call that timed out during the deployment rejoins it, with no second POST."""
    client = FakeProposalClient()
    client.proposals = [
        {"status": "accepted", "proposalId": "prop1", **_STILL_DEPLOYING},
        {"status": "accepted", "proposalId": "prop1", **_DEPLOYED},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    result = accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert result["autoDeployStatus"] == "DEPLOYED"
    assert client.names() == ["get_proposal", "get_proposal"]


def test_accept_proposal_times_out_while_the_deployment_still_runs():
    client = FakeProposalClient()
    client.proposals = [
        {"status": "pending", "proposalId": "prop1"},
        {"status": "accepted", "proposalId": "prop1", **_STILL_DEPLOYING},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    with pytest.raises(PollTimeoutError) as excinfo:
        accept_proposal(proposal_id="prop1", timeout_seconds=0)
    assert excinfo.value.last_seen["autoDeployStatus"] == "DEPLOYING"


def test_accept_proposal_progress_names_the_deployment_once_the_proposal_is_accepted(monkeypatch):
    """Progress shows the state of what the tool waits on, which after accepted is the version's deployment."""
    reported: list[str] = []
    monkeypatch.setattr("coa_workflow_agents.tools.polling.report_progress", reported.append)
    client = FakeProposalClient()
    client.proposals = [
        {"status": "pending", "proposalId": "prop1"},
        {"status": "accepting", "proposalId": "prop1"},
        {"status": "accepted", "proposalId": "prop1", "publishedVersion": 1},
        {"status": "accepted", "proposalId": "prop1", **_STILL_DEPLOYING},
        {"status": "accepted", "proposalId": "prop1", **_DEPLOYED},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert reported == [
        "proposal prop1 accept: accepting",
        "proposal prop1 accept: accepted, waiting for its deployment",
        "proposal prop1 accept: accepted, deployment DEPLOYING",
    ]


# ── accept_proposal and the Ontology designer ───────────────────────────


@pytest.mark.parametrize("status", ["pending", "updated", "accept_failed"])
def test_accept_proposal_refuses_a_proposal_open_in_the_designer_before_calling_coa(status):
    """Its accept publishes the designer's draft, which no tool shows (and COA wants the revision reviewed)."""
    client = FakeProposalClient()
    client.proposals = [{"status": status, "proposalId": "prop1", "studio": {"revision": 5, "base_version": 2}}]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    with pytest.raises(RuntimeError, match="open in the Ontology designer"):
        accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert client.names() == ["get_proposal"]


def test_accept_proposal_rejoins_an_accept_the_designer_started():
    studio = {"revision": 5, "base_version": 2}
    client = FakeProposalClient()
    client.proposals = [
        {"status": "accepting", "proposalId": "prop1", "studio": studio},
        {"status": "accepted", "proposalId": "prop1", "studio": studio, **_DEPLOYED},
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    assert accept_proposal(proposal_id="prop1", timeout_seconds=5)["autoDeployStatus"] == "DEPLOYED"
    assert "accept_proposal" not in client.names()


# ── validate_proposal ───────────────────────────────────────────────────


@pytest.mark.parametrize("response", [{"status": "completed"}, {"job_id": "", "status": "running"}])
def test_validate_proposal_without_a_job_id_raises_instead_of_returning_a_non_terminal_job(response):
    client = FakeProposalClient()
    client.validate_response = response
    validate_proposal = _acceptance_tool(client, "validate_proposal")

    with pytest.raises(RuntimeError, match="no job id"):
        validate_proposal(proposal_id="prop1")

    assert client.names() == ["validate_proposal"]


def test_validate_proposal_polls_to_a_terminal_status_when_a_job_id_is_present():
    client = FakeProposalClient()
    client.validate_response = {"jobId": "job1"}
    client.validation_jobs = [
        {"jobId": "job1", "status": "running"},
        {"jobId": "job1", "status": "completed", "report": {"passed": True}},
    ]
    validate_proposal = _acceptance_tool(client, "validate_proposal")

    result = validate_proposal(proposal_id="prop1", timeout_seconds=5)

    assert result["status"] == "completed"
    assert result["report"]["passed"] is True
    assert client.names() == [
        "validate_proposal",
        "get_proposal_validation_job",
        "get_proposal_validation_job",
    ]


def test_validate_proposal_raises_poll_failure_error_when_the_job_itself_failed():
    client = FakeProposalClient()
    client.validate_response = {"jobId": "job1"}
    client.validation_jobs = [{"jobId": "job1", "status": "failed"}]
    validate_proposal = _acceptance_tool(client, "validate_proposal")

    with pytest.raises(PollFailureError):
        validate_proposal(proposal_id="prop1", timeout_seconds=5)


def test_validate_proposal_recognizes_snake_case_job_id_from_the_live_contract():
    """The deployed COA API returns the job id as snake_case ``job_id``; it is polled to ``completed``."""
    client = FakeProposalClient()
    client.validate_response = {"job_id": "job1", "status": "running", "report": None, "error": None}
    client.validation_jobs = [
        {"job_id": "job1", "status": "running", "report": None, "error": None},
        {"job_id": "job1", "status": "completed", "report": {"passed": True, "findings": []}, "error": None},
    ]
    validate_proposal = _acceptance_tool(client, "validate_proposal")

    result = validate_proposal(proposal_id="prop1", timeout_seconds=5)

    assert result["status"] == "completed"
    assert result["report"]["passed"] is True
    # it actually polled — did not short-circuit on the initial 'running'
    assert client.names() == [
        "validate_proposal",
        "get_proposal_validation_job",
        "get_proposal_validation_job",
    ]


def test_validate_proposal_a_passed_false_report_is_terminal_not_a_failure():
    """A job that RAN and returned ``report.passed: false`` (e.g. a blocking
    warning) is a terminal SUCCESS here — the caller reads the verdict. Only
    a job that fails to run is a PollFailureError."""
    client = FakeProposalClient()
    client.validate_response = {"job_id": "job1"}
    client.validation_jobs = [
        {
            "job_id": "job1",
            "status": "completed",
            "report": {"passed": False, "findings": [{"code": "X"}]},
            "error": None,
        }
    ]
    validate_proposal = _acceptance_tool(client, "validate_proposal")

    result = validate_proposal(proposal_id="prop1", timeout_seconds=5)

    assert result["status"] == "completed"
    assert result["report"]["passed"] is False


def test_validate_proposal_raises_when_the_job_reports_a_non_null_error():
    """The live failure signal is a non-null ``error`` field on the job, not
    only a ``failed`` status."""

    client = FakeProposalClient()
    client.validate_response = {"job_id": "job1"}
    client.validation_jobs = [{"job_id": "job1", "status": "running", "report": None, "error": "validator crashed"}]
    validate_proposal = _acceptance_tool(client, "validate_proposal")

    with pytest.raises(PollFailureError):
        validate_proposal(proposal_id="prop1", timeout_seconds=5)


def test_validate_proposal_error_field_wins_even_when_status_looks_terminal():
    """is_failure is evaluated before is_terminal: a contradictory job that
    reports both a terminal-looking status AND a non-null error must RAISE,
    not be returned as a success."""

    client = FakeProposalClient()
    client.validate_response = {"job_id": "job1"}
    client.validation_jobs = [{"job_id": "job1", "status": "completed", "report": None, "error": "validator crashed"}]
    validate_proposal = _acceptance_tool(client, "validate_proposal")

    with pytest.raises(PollFailureError):
        validate_proposal(proposal_id="prop1", timeout_seconds=5)


def test_get_proposal_passes_through_the_response():
    client = FakeProposalClient()
    client.proposals = [{"proposalId": "prop1", "status": "pending"}]
    get_proposal = _acceptance_tool(client, "get_proposal")

    result = get_proposal(proposal_id="prop1")

    assert result == {"proposalId": "prop1", "status": "pending"}
    assert client.names() == ["get_proposal"]


# COA 0.3.7's GetProposal returns presigned S3 GET URLs, top-level, next to the S3 keys.
_PRESIGNED = (
    "https://coa-dev-ontology-artifacts-123456789012.s3.amazonaws.com/proposals/ns1/prop1/latest/ontology.ttl"
    "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=ASIAEXAMPLE%2F20261025%2Fus-east-1%2Fs3%2Faws4_request"
    "&X-Amz-Date=20261025T164128Z&X-Amz-Expires=3600&X-Amz-SignedHeaders=host&X-Amz-Security-Token=tok"
    "&X-Amz-Signature=deadbeef"
)


def _proposal_with_urls(status: str, **extra: Any) -> dict[str, Any]:
    return {
        "proposal_id": "prop1",
        "status": status,
        "ontology_s3_key": "proposals/ns1/prop1/latest/ontology.ttl",
        "ontology_url": _PRESIGNED,
        "r2rml_url": _PRESIGNED.replace("ontology.ttl", "r2rml.ttl"),
        "matches_url": _PRESIGNED.replace("ontology.ttl", "matches.json"),
        "constraints_url": _PRESIGNED.replace("ontology.ttl", "constraints.json"),
        "metadata": {"label": "x", "tables_processed": 2},
        **extra,
    }


def test_get_proposal_omits_presigned_urls():
    client = FakeProposalClient()
    client.proposals = [_proposal_with_urls("pending")]
    client.presigned = {_PRESIGNED: b"@prefix : <x#> .\n"}
    get_proposal = _acceptance_tool(client, "get_proposal")

    result = get_proposal(proposal_id="prop1")

    assert "X-Amz-Signature" not in repr(result)
    for key in ("ontology_url", "r2rml_url", "matches_url", "constraints_url"):
        assert result[key] == "<presigned URL omitted>"
    assert result["metadata"] == {"label": "x", "tables_processed": 2}
    assert result["ontology_s3_key"] == "proposals/ns1/prop1/latest/ontology.ttl"  # not a credential: kept


_R2RML_URL = _PRESIGNED.replace("ontology.ttl", "r2rml.ttl")
_TTL = b"@prefix : <http://example.org/x#> .\n:Customer a owl:Class .\n"


def test_get_proposal_returns_the_ontology_turtle_and_not_the_mapping_by_default():
    client = FakeProposalClient()
    client.proposals = [_proposal_with_urls("pending")]
    client.presigned = {_PRESIGNED: _TTL}
    get_proposal = _acceptance_tool(client, "get_proposal")

    result = get_proposal(proposal_id="prop1")

    assert result["ontology_turtle"] == _TTL.decode()
    assert result["ontologyTurtleTruncated"] is False
    assert "r2rml_turtle" not in result
    fetched = [c[1][0] for c in client.calls if c[0] == "download_presigned_prefix"]
    assert fetched == [_PRESIGNED]
    assert "X-Amz-Signature" not in repr(result)


def test_get_proposal_returns_the_mapping_when_asked():
    client = FakeProposalClient()
    client.proposals = [_proposal_with_urls("pending")]
    client.presigned = {_PRESIGNED: _TTL, _R2RML_URL: b"<#Map> a rr:TriplesMap .\n"}
    get_proposal = _acceptance_tool(client, "get_proposal")

    result = get_proposal(proposal_id="prop1", include_mapping=True)

    assert result["r2rml_turtle"] == "<#Map> a rr:TriplesMap .\n"
    assert result["r2rmlTurtleTruncated"] is False
    assert result["ontology_turtle"] == _TTL.decode()


def test_get_proposal_cuts_a_long_turtle_at_a_line_and_flags_it(monkeypatch):
    monkeypatch.setattr("coa_workflow_agents.tools.acceptance._PROPOSAL_TURTLE_MAX_BYTES", 30)
    client = FakeProposalClient()
    client.proposals = [_proposal_with_urls("pending")]
    client.presigned = {_PRESIGNED: b"line one is here .\nline two is here .\nline three .\n"}
    get_proposal = _acceptance_tool(client, "get_proposal")

    result = get_proposal(proposal_id="prop1")

    assert result["ontologyTurtleTruncated"] is True
    assert result["ontology_turtle"] == "line one is here .\n"  # the partial second line is dropped
    assert next(c for c in client.calls if c[0] == "download_presigned_prefix")[2]["max_bytes"] == 30


def test_get_proposal_still_returns_the_proposal_when_the_turtle_fetch_fails():
    client = FakeProposalClient()
    client.proposals = [_proposal_with_urls("pending")]
    client.presigned = {_PRESIGNED: CoaApiError("GET", "<presigned download URL>", 403, "AccessDenied")}
    get_proposal = _acceptance_tool(client, "get_proposal")

    result = get_proposal(proposal_id="prop1")

    assert result["status"] == "pending" and result["metadata"]["tables_processed"] == 2
    assert result["ontology_turtle"] is None
    assert "403" in result["ontologyTurtleError"] and "AccessDenied" in result["ontologyTurtleError"]
    assert "X-Amz-Signature" not in repr(result)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ValueError("presigned URL must be https"), "presigned URL must be https"),
        # Anything unexpected: only the type name, since its message could embed the URL.
        (RuntimeError(f"boom {_PRESIGNED}"), "RuntimeError"),
    ],
)
def test_get_proposal_degrades_on_other_fetch_errors_without_echoing_the_url(error, expected):
    client = FakeProposalClient()
    client.proposals = [_proposal_with_urls("pending")]
    client.presigned = {_PRESIGNED: error}
    get_proposal = _acceptance_tool(client, "get_proposal")

    with capture_logs() as logs:
        result = get_proposal(proposal_id="prop1")

    unexpected = [e for e in logs if e["event"] == "presigned_fetch_failed"]
    assert [e["error_type"] for e in unexpected] == (["RuntimeError"] if expected == "RuntimeError" else [])
    assert _PRESIGNED not in repr(unexpected)

    assert result["ontology_turtle"] is None
    assert result["ontologyTurtleError"] == expected
    assert result["status"] == "pending"
    assert "X-Amz-Signature" not in repr(result)


def test_get_proposal_reports_a_first_line_longer_than_the_cap_as_an_error(monkeypatch):
    """No whole line fits: an empty text would read as an empty ontology."""
    monkeypatch.setattr("coa_workflow_agents.tools.acceptance._PROPOSAL_TURTLE_MAX_BYTES", 10)
    client = FakeProposalClient()
    client.proposals = [_proposal_with_urls("pending")]
    client.presigned = {_PRESIGNED: b"x" * 50}
    get_proposal = _acceptance_tool(client, "get_proposal")

    result = get_proposal(proposal_id="prop1")

    assert result["ontology_turtle"] is None
    assert result["ontologyTurtleError"] == "first line exceeds the 10-byte limit"
    assert "ontologyTurtleTruncated" not in result


def test_get_proposal_fetches_nothing_when_coa_gives_no_url():
    client = FakeProposalClient()
    client.proposals = [{"proposal_id": "prop1", "status": "pending", "ontology_url": None}]
    get_proposal = _acceptance_tool(client, "get_proposal")

    result = get_proposal(proposal_id="prop1", include_mapping=True)

    assert "ontology_turtle" not in result and "r2rml_turtle" not in result
    assert client.names() == ["get_proposal"]


@pytest.mark.parametrize("start", ["pending", "accepted"])
def test_accept_proposal_result_omits_presigned_urls(start):
    """Both the polled terminal state and the already-accepted short-circuit."""
    client = FakeProposalClient()
    client.proposals = [_proposal_with_urls(start), _proposal_with_urls("accepted")]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    result = accept_proposal(proposal_id="prop1", timeout_seconds=5)

    assert result["status"] == "accepted"
    assert "X-Amz-Signature" not in repr(result)


def test_accept_proposal_failure_error_omits_presigned_urls():
    """The poll error embeds the last-seen proposal; it must not carry a URL."""

    client = FakeProposalClient()
    client.proposals = [
        _proposal_with_urls("pending"),
        _proposal_with_urls("accept_failed", acceptError="boom"),
    ]
    accept_proposal = _acceptance_tool(client, "accept_proposal")

    with pytest.raises(PollFailureError) as exc:
        accept_proposal(proposal_id="prop1", timeout_seconds=5)
    assert "X-Amz-Signature" not in str(exc.value)
    assert "boom" in str(exc.value)


def test_list_proposals_passes_through_status_and_ontology_id_filters():
    client = FakeProposalClient()
    client.pages = [{"proposals": [{"proposalId": "prop1"}]}]
    list_proposals = _acceptance_tool(client, "list_proposals")

    result = list_proposals(status="pending", ontology_id="onto-1")

    assert result == {"proposals": [{"proposalId": "prop1"}], "count": 1}
    call = next(c for c in client.calls if c[0] == "list_proposals")
    assert call[2] == {"status": "pending", "ontology_id": "onto-1", "next_token": None, "max_results": 50}


def test_list_proposals_pages_through_all_proposals_and_keeps_the_filters():
    client = _paged(
        [
            {"items": [{"proposalId": "p1"}], "nextToken": "t2"},
            {"items": [{"proposalId": "p2"}]},
        ]
    )
    out = _acceptance_tool(client, "list_proposals")(status="pending", ontology_id="onto-1")

    assert out == {"proposals": [{"proposalId": "p1"}, {"proposalId": "p2"}], "count": 2}
    assert client.tokens == [None, "t2"]
    # Both filters kept on every page.
    assert [(c[2]["status"], c[2]["ontology_id"]) for c in client.calls] == [("pending", "onto-1")] * 2


def test_list_proposals_terminates_on_a_repeated_pagination_token():
    client = _paged([{"items": [{"proposalId": "p1"}], "nextToken": "STUCK"}])
    out = _acceptance_tool(client, "list_proposals")()
    assert client.tokens == [None, "STUCK"]
    assert out["count"] == 2


@pytest.mark.parametrize(("requested", "sent"), [(0, 1), (-5, 1), (500, 200), (75, 75)])
def test_list_proposals_clamps_max_results_to_coa_range(requested, sent):
    client = _paged([{"items": []}])
    _acceptance_tool(client, "list_proposals")(max_results=requested)
    assert client.page_sizes == [sent]


def test_reject_proposals_passes_through_ids_and_reason():
    client = FakeProposalClient()
    client.proposals = [{"status": "pending"}, CoaApiError("GET", "/p", 404, "not found")]
    results = [{"proposal_id": "prop1", "status": "rejected"}, {"proposal_id": "prop2", "error": "not found"}]
    client.reject_response = {"results": results}
    reject_proposals = _acceptance_tool(client, "reject_proposals")

    result = reject_proposals(proposal_ids=["prop1", "prop2"], reason="bad data")

    assert result == {"results": results}
    call = next(c for c in client.calls if c[0] == "reject_proposals")
    assert call[1] == ("ns1", ["prop1", "prop2"], "bad data")


def test_reject_proposals_skips_a_proposal_whose_accept_is_in_progress():
    """COA would flip an accepting proposal to rejected under the running accept."""
    client = FakeProposalClient()
    client.proposals = [{"status": "accepting"}, {"status": "pending"}, {"status": "embeddings_sync"}]
    client.reject_response = {"results": [{"proposal_id": "p2", "status": "rejected"}]}

    result = _acceptance_tool(client, "reject_proposals")(proposal_ids=["p1", "p2", "p3"], reason="r")

    call = next(c for c in client.calls if c[0] == "reject_proposals")
    assert call[1] == ("ns1", ["p2"], "r")
    assert result["results"] == [
        {"proposal_id": "p1", "error": "accept in progress"},
        {"proposal_id": "p2", "status": "rejected"},
        {"proposal_id": "p3", "error": "accept in progress"},
    ]  # in the order asked for


def test_reject_proposals_lists_a_repeated_id_at_its_first_position():
    client = FakeProposalClient()
    client.reject_response = {"results": [{"proposal_id": pid, "status": "rejected"} for pid in ("a", "b", "a")]}

    result = _acceptance_tool(client, "reject_proposals")(proposal_ids=["a", "b", "a"], reason="r")

    assert [r["proposal_id"] for r in result["results"]] == ["a", "a", "b"]


def test_reject_proposals_with_every_accept_in_progress_does_not_call_coa():
    client = FakeProposalClient()
    client.proposals = [{"status": "accepting"}]

    result = _acceptance_tool(client, "reject_proposals")(proposal_ids=["p1"], reason="r")

    assert result == {"results": [{"proposal_id": "p1", "error": "accept in progress"}]}
    assert client.names() == ["get_proposal"]


@pytest.mark.parametrize("status_code", [403, 429, 500, 503])
def test_reject_proposals_a_read_error_not_about_the_id_propagates(status_code):
    """Auth, throttling and server errors say nothing about the id: stop before rejecting anything."""
    client = FakeProposalClient()
    client.proposals = [{"status": "pending"}, CoaApiError("GET", "/p", status_code, "boom")]

    with pytest.raises(CoaApiError, match="boom"):
        _acceptance_tool(client, "reject_proposals")(proposal_ids=["p1", "p2"], reason="r")
    assert client.names() == ["get_proposal", "get_proposal"]


@pytest.mark.parametrize("status_code", [400, 404, 422])
def test_reject_proposals_a_read_error_about_one_id_lets_coa_answer_for_it(status_code):
    """One unreadable id must not stop the rest of the batch from being rejected."""
    client = FakeProposalClient()
    client.proposals = [{"status": "pending"}, CoaApiError("GET", "/p", status_code, "bad id")]
    client.reject_response = {
        "results": [{"proposal_id": "bad", "error": "not found"}, {"proposal_id": "p1", "status": "rejected"}]
    }

    result = _acceptance_tool(client, "reject_proposals")(proposal_ids=["p1", "bad"], reason="r")

    call = next(c for c in client.calls if c[0] == "reject_proposals")
    assert call[1] == ("ns1", ["p1", "bad"], "r")
    assert result == {
        "results": [{"proposal_id": "p1", "status": "rejected"}, {"proposal_id": "bad", "error": "not found"}]
    }


def test_validate_proposal_sends_a_fresh_client_token_per_call():
    client = FakeProposalClient()
    validate_proposal = _acceptance_tool(client, "validate_proposal")

    validate_proposal(proposal_id="prop1")
    validate_proposal(proposal_id="prop1")

    tokens = [c[2]["client_token"] for c in client.calls if c[0] == "validate_proposal"]
    assert len(tokens) == 2 and all(tokens) and tokens[0] != tokens[1]


def test_accept_proposal_retry_from_accept_failed_ignores_a_stale_first_read():
    client = FakeProposalClient()
    client.proposals = [
        {"status": "accept_failed"},  # pre-check
        {"status": "accept_failed"},  # stale first poll
        {"status": "accepting"},
        {"status": "accepted"},
    ]
    result = _acceptance_tool(client, "accept_proposal")(proposal_id="prop1", timeout_seconds=5)
    assert result["status"] == "accepted"


# ── cancel_proposal ──────────────────────────────────────────────────────


@pytest.mark.parametrize("status", ["pending", "updated", "accept_failed"])
def test_cancel_proposal_cancels_a_cancellable_proposal(status):
    client = FakeProposalClient()
    client.proposals = [{"status": status}]
    out = _acceptance_tool(client, "cancel_proposal")(proposal_id="p1")
    assert out == {"proposalId": "p1", "status": "cancelled"}
    assert client.names() == ["get_proposal", "cancel_proposal"]


def test_cancel_proposal_on_an_already_cancelled_proposal_is_a_no_op():
    client = FakeProposalClient()
    client.proposals = [{"status": "cancelled"}]
    out = _acceptance_tool(client, "cancel_proposal")(proposal_id="p1")
    assert out == {"proposalId": "p1", "status": "cancelled"}
    assert client.names() == ["get_proposal"]


@pytest.mark.parametrize("status", ["accepted", "rejected", "accepting", "embeddings_sync", "inducing"])
def test_cancel_proposal_raises_before_calling_coa_when_not_cancellable(status):
    client = FakeProposalClient()
    client.proposals = [{"status": status}]
    with pytest.raises(RuntimeError, match="requires pending, updated or accept_failed"):
        _acceptance_tool(client, "cancel_proposal")(proposal_id="p1")
    assert client.names() == ["get_proposal"]


# --- the tool constants match the generated enums ---------------------------------


@pytest.mark.parametrize(
    ("literal", "enum"),
    [(acceptance.ProposalSourceType, InductionSourceType), (acceptance.ValidationTier, ProposalValidationTier)],
)
def test_each_tool_literal_equals_its_generated_enum(literal, enum):
    assert set(get_args(literal)) == {member.value for member in enum}
