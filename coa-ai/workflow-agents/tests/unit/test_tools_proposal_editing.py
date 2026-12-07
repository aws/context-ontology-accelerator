# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Proposal editing and constraint tools (COA 0.3.7 ontology-induction.smithy + ontology engine).

update_proposal, infer_constraints, compile_constraints, repair_proposal_datatypes,
validate_proposal's SHACL input and get_proposal(include_constraints). Several COA handlers read snake_case
fields that the Smithy model names in camelCase (dry_run, shacl_shapes_turtle):
sending the Smithy name is silently ignored, so these tests pin what is sent.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from coa_workflow_agents.clients.coa_api_client import CoaApiError
from coa_workflow_agents.tools.acceptance import build_acceptance_tools
from coa_workflow_agents.tools.polling import PollFailureError

from tests.unit.conftest import FakeProposalClient

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("instant_polls")]

_URL = "https://b.s3.amazonaws.com/k?X-Amz-Credential=x&X-Amz-Signature=s"


def _client() -> FakeProposalClient:
    client = FakeProposalClient()
    client.upload_grant = {"revisionId": "rev-1", "ontologyPutUrl": _URL, "r2rmlPutUrl": _URL + "2"}
    return client


def _acc(client, name: str):
    return next(t for t in build_acceptance_tools(client, "ns1") if t.tool_name == name)


# ── update_proposal ─────────────────────────────────────────────────────


def test_update_proposal_sends_inline_turtle():
    client = _client()
    result = _acc(client, "update_proposal")(proposal_id="p1", ontology_turtle="@prefix : <x#> .\n")

    assert result == {"proposal_id": "p1", "status": "updated"}
    assert client.calls == [
        ("get_proposal", ("ns1", "p1"), {}),
        ("update_proposal", ("ns1", {"proposalId": "p1", "ontologyTurtle": "@prefix : <x#> .\n"}), {}),
    ]


def test_update_proposal_uploads_a_file_through_the_create_only_link(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "fix.ttl").write_bytes(b"@prefix : <x#> .\n")
    client = _client()

    _acc(client, "update_proposal")(proposal_id="p1", ontology_file="fix.ttl")

    assert client.names() == ["get_proposal", "get_proposal_upload_urls", "put_presigned", "update_proposal"]
    put = client.calls[2]
    assert put[1] == (_URL, b"@prefix : <x#> .\n", "text/turtle")
    assert put[2] == {"extra_headers": {"If-None-Match": "*"}}
    assert client.calls[3][1][1] == {"proposalId": "p1", "ontologyUploaded": True, "uploadRevisionId": "rev-1"}
    assert _URL not in json.dumps(client.calls[3][1][1])


def test_update_proposal_sends_grounding_choices():
    client = _client()
    _acc(client, "update_proposal")(
        proposal_id="p1", grounding_overrides={"db.orders": "https://schema.org/Order"}, novel_tables=["db.audit"]
    )

    assert client.calls[1][1][1] == {
        "proposalId": "p1",
        "groundingOverrides": {"db.orders": "https://schema.org/Order"},
        "novelTables": ["db.audit"],
    }


def test_update_proposal_uploads_both_files_and_marks_both(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "o.ttl").write_bytes(b"o")
    (tmp_path / "m.ttl").write_bytes(b"m")
    client = _client()

    _acc(client, "update_proposal")(proposal_id="p1", ontology_file="o.ttl", r2rml_file="m.ttl")

    puts = [(c[1][0], c[1][1]) for c in client.calls if c[0] == "put_presigned"]
    assert puts == [(_URL, b"o"), (_URL + "2", b"m")]
    assert client.calls[-1][1][1] == {
        "proposalId": "p1",
        "ontologyUploaded": True,
        "r2rmlUploaded": True,
        "uploadRevisionId": "rev-1",
    }


def test_update_proposal_does_not_update_when_an_upload_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "o.ttl").write_bytes(b"o")

    client = _client()
    client.errors["put_presigned"] = CoaApiError("PUT", "<presigned upload URL>", 412, "PreconditionFailed")
    with pytest.raises(CoaApiError) as exc:
        _acc(client, "update_proposal")(proposal_id="p1", ontology_file="o.ttl")

    assert "update_proposal" not in client.names()
    assert "X-Amz-Signature" not in str(exc.value)


def test_update_proposal_raises_without_a_revision_id_and_names_only_the_keys(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "o.ttl").write_bytes(b"o")
    client = _client()
    client.upload_grant = {"ontologyPutUrl": _URL}

    with pytest.raises(RuntimeError, match="no revisionId") as exc:
        _acc(client, "update_proposal")(proposal_id="p1", ontology_file="o.ttl")

    assert _URL not in str(exc.value)
    assert "put_presigned" not in client.names()


def test_update_proposal_measures_the_inline_request_in_json_bytes():
    """Quotes and newlines escape in JSON: 3M of them is ~6M+ bytes on the wire."""
    client = _client()
    with pytest.raises(ValueError, match="pass it as ontology_file"):
        _acc(client, "update_proposal")(proposal_id="p1", ontology_turtle='"\n' * 1_500_000)
    assert client.calls == []


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "nothing to update"),
        ({"ontology_turtle": "x", "novel_tables": ["t"]}, "Turtle and grounding changes in one update"),
        ({"ontology_turtle": "x", "ontology_file": "f.ttl"}, "inline or as a file, not both"),
        ({"ontology_turtle": "x" * 5_600_000}, "pass it as ontology_file"),
        ({"grounding_overrides": {"t": "https://u"}, "novel_tables": ["t"]}, "both grounded and novel"),
        ({"ontology_file": "../escape.ttl"}, "escapes the working directory"),
        ({"ontology_file": ".env"}, "not hidden"),
        ({"ontology_file": ".git/config"}, "not hidden"),
        ({"r2rml_file": "notes.txt"}, "not hidden"),
        ({"ontology_file": "sub/.hidden/f.ttl"}, "not hidden"),
    ],
)
def test_update_proposal_rejects_bad_input_before_calling_coa(kwargs, message):
    client = _client()
    with pytest.raises(ValueError, match=message):
        _acc(client, "update_proposal")(proposal_id="p1", **kwargs)
    assert client.calls == []


@pytest.mark.parametrize(
    "link_to",
    [".secret.ttl", ".hidden/x.ttl", ".env", "notes.txt"],
)
def test_update_proposal_refuses_a_visible_link_to_a_hidden_or_non_turtle_file(link_to, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / link_to
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(b"SECRET=1")
    (tmp_path / "fix.ttl").symlink_to(target)
    client = _client()

    with pytest.raises(ValueError):
        _acc(client, "update_proposal")(proposal_id="p1", ontology_file="fix.ttl")

    assert client.calls == []


def test_update_proposal_refuses_an_absolute_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "fix.ttl").write_bytes(b"o")
    client = _client()

    with pytest.raises(ValueError, match="relative"):
        _acc(client, "update_proposal")(proposal_id="p1", ontology_file=str(tmp_path / "fix.ttl"))

    assert client.calls == []


def test_update_proposal_reads_every_file_before_asking_for_the_upload_links(tmp_path, monkeypatch):
    """The links expire in 600 s, so a missing second file must not cost a grant."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "o.ttl").write_bytes(b"o")
    client = _client()

    with pytest.raises(OSError):
        _acc(client, "update_proposal")(proposal_id="p1", ontology_file="o.ttl", r2rml_file="missing.ttl")

    assert client.calls == []


# ── infer / compile / validate ──────────────────────────────────────────

_CONFIG = {"classes": [{"class_uri": "x#Order", "class_name": "Order", "constraints": []}]}


def test_infer_constraints_polls_the_job_and_returns_the_nested_config():
    client = _client()
    client.infer_jobs = [
        {"job_id": "j1", "status": "running", "result": None},
        {"job_id": "j1", "status": "completed", "result": {"inferred_constraints": _CONFIG}},
    ]

    result = _acc(client, "infer_constraints")(proposal_id="p1", timeout_seconds=5)

    assert result["job_id"] == "j1" and result["status"] == "completed"
    assert result["inferred_constraints"] == _CONFIG
    # The proposal has no config of its own here: the merge is just the new rules.
    assert result["merged_constraints"] == _CONFIG
    assert result["constraintConfigError"] == "the proposal has no constraint config"
    assert client.names()[:2] == ["get_proposal", "infer_constraints"]  # base config read BEFORE the billed job
    token = client.calls[1][2]["client_token"]
    assert token and isinstance(token, str)


def test_infer_constraints_keeps_the_billed_result_when_reading_the_proposal_fails():
    client = _client()
    client.errors["get_proposal"] = CoaApiError("GET", "/namespaces/ns1/proposals/p1", 503, "Service Unavailable")
    client.infer_jobs = [{"job_id": "j1", "status": "completed", "result": {"inferred_constraints": _CONFIG}}]

    result = _acc(client, "infer_constraints")(proposal_id="p1", timeout_seconds=5)

    assert result["inferred_constraints"] == _CONFIG
    assert result["merged_constraints"] is None  # the existing rules are unknown, so no merge to compile
    assert "503" in result["constraintConfigError"]


@pytest.mark.parametrize("status_code", [400, 403, 404, 422])
def test_infer_constraints_starts_no_job_for_a_proposal_it_cannot_read(status_code):
    client = _client()
    client.errors["get_proposal"] = CoaApiError("GET", "/p", status_code, "refused")

    with pytest.raises(CoaApiError):
        _acc(client, "infer_constraints")(proposal_id="p1", timeout_seconds=5)

    assert "infer_constraints" not in client.names()


def test_infer_constraints_withholds_the_merge_when_the_stored_config_cannot_be_read():
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": "pending", "metadata": {}, "constraints_url": _URL}
    client.presigned = {_URL: CoaApiError("GET", "<presigned download URL>", 403, "AccessDenied")}
    client.infer_jobs = [{"job_id": "j1", "status": "completed", "result": {"inferred_constraints": _CONFIG}}]

    result = _acc(client, "infer_constraints")(proposal_id="p1", timeout_seconds=5)

    assert result["merged_constraints"] is None and "403" in result["constraintConfigError"]
    assert result["inferred_constraints"] == _CONFIG


@pytest.mark.parametrize("job_result", [None, {}, {"inferred_constraints": None}, {"inferred_constraints": []}])
def test_infer_constraints_raises_when_the_job_completes_without_constraints(job_result):
    client = _client()
    client.infer_jobs = [{"job_id": "j1", "status": "completed", "result": job_result}]

    with pytest.raises(RuntimeError, match="completed without inferred_constraints"):
        _acc(client, "infer_constraints")(proposal_id="p1", timeout_seconds=5)


def test_infer_constraints_merges_an_offloaded_config_read_from_the_raw_url():
    """Live COA 0.3.7 always offloads the config to constraints_url; reading the
    redacted proposal instead would silently drop every database-seeded rule."""
    seed = {
        "classes": [
            {"class_uri": "x#Orders", "constraints": [{"property_path": "x#id", "constraint_type": "required"}]}
        ]
    }
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": "pending", "metadata": {}, "constraints_url": _URL}
    client.presigned = {_URL: json.dumps(seed).encode()}
    client.infer_jobs = [{"job_id": "j1", "status": "completed", "result": {"inferred_constraints": {"classes": []}}}]

    result = _acc(client, "infer_constraints")(proposal_id="p1", timeout_seconds=5)

    assert result["merged_constraints"] == seed
    assert "X-Amz-Signature" not in repr(result)


def test_infer_constraints_treats_an_early_404_as_pending():
    client = _client()
    client.infer_jobs = [
        CoaApiError("GET", "/j", 404, "Infer-constraints job not found"),
        {"job_id": "j1", "status": "completed", "result": {"inferred_constraints": _CONFIG}},
    ]

    result = _acc(client, "infer_constraints")(proposal_id="p1", timeout_seconds=5)

    assert result["status"] == "completed"
    assert client.names().count("get_infer_constraints_job") == 2


def _c(path: str, ctype: str, **params: Any) -> dict[str, Any]:
    return {"property_path": path, "constraint_type": ctype, "params": params, "enabled": True}


def test_infer_constraints_merges_the_new_rules_into_the_proposals_own_config():
    """Live on COA 0.3.7 the job returns ONLY the new llm_inferred rules; compiling
    that alone would drop every rule seeded from the database's keys."""
    seed = {
        "classes": [
            {"class_uri": "x#Orders", "class_name": "orders", "constraints": [_c("x#id", "required")]},
            {"class_uri": "x#Customers", "class_name": "customers", "constraints": [_c("x#cid", "unique")]},
        ]
    }
    new = {
        "classes": [
            {
                "class_uri": "x#Orders",
                "class_name": "Orders",
                "constraints": [_c("x#total", "positive"), _c("x#id", "required")],
            },
            {"class_uri": "x#Audit", "class_name": "Audit", "constraints": [_c("x#at", "temporal")]},
        ]
    }
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": "pending", "metadata": {"constraint_config": seed}}
    client.infer_jobs = [{"job_id": "j1", "status": "completed", "result": {"inferred_constraints": new}}]

    result = _acc(client, "infer_constraints")(proposal_id="p1", timeout_seconds=5)

    merged = {
        c["class_uri"]: [(x["property_path"], x["constraint_type"]) for x in c["constraints"]]
        for c in result["merged_constraints"]["classes"]
    }
    assert merged == {
        "x#Orders": [("x#id", "required"), ("x#total", "positive")],  # the duplicate required is dropped
        "x#Customers": [("x#cid", "unique")],
        "x#Audit": [("x#at", "temporal")],
    }
    assert seed["classes"][0]["constraints"] == [_c("x#id", "required")]  # inputs not mutated
    assert "constraintConfigError" not in result


def _merged(base: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
    """``merged_constraints`` of ``infer_constraints`` for a proposal holding ``base`` and a job returning ``new``."""
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": "pending", "metadata": {"constraint_config": base}}
    client.infer_jobs = [{"job_id": "j1", "status": "completed", "result": {"inferred_constraints": new}}]
    return _acc(client, "infer_constraints")(proposal_id="p1", timeout_seconds=5)["merged_constraints"]


def test_merge_keeps_same_type_constraints_with_different_params():
    base = {"classes": [{"class_uri": "u", "constraints": [_c("p", "pattern", regex="a")]}]}
    new = {"classes": [{"class_uri": "u", "constraints": [_c("p", "pattern", regex="b")]}]}

    merged = _merged(base, new)

    assert [c["params"] for c in merged["classes"][0]["constraints"]] == [{"regex": "a"}, {"regex": "b"}]


def test_infer_constraints_raises_when_the_job_fails():
    client = _client()
    client.infer_jobs = [{"job_id": "j1", "status": "failed", "error": "Constraint inference failed: X"}]
    with pytest.raises(PollFailureError):
        _acc(client, "infer_constraints")(proposal_id="p1", timeout_seconds=5)


def test_compile_constraints_sends_the_config():
    client = _client()
    result = _acc(client, "compile_constraints")(proposal_id="p1", constraint_config=_CONFIG)

    assert result["shapes_turtle"].startswith("@prefix sh:")
    assert client.calls == [("compile_constraints", ("ns1", "p1", _CONFIG, None), {})]


@pytest.mark.parametrize(
    "config",
    [
        {"classes": "not a list"},
        {"uri": "x"},  # the Smithy example's shape, which COA's handler rejects with a 500
        {"classes": [{"class_uri": "x" * 70_000}]},  # over 64 KiB
    ],
)
def test_compile_constraints_rejects_a_bad_config_before_calling_coa(config):
    client = _client()
    with pytest.raises(ValueError):
        _acc(client, "compile_constraints")(proposal_id="p1", constraint_config=config)
    assert client.calls == []


def test_compile_constraints_measures_non_ascii_like_coa():
    """COA counts UTF-8 bytes of compact JSON with ensure_ascii=False: 25k "é" is
    ~50 KB there (accepted), but ~150 KB with Python's default \\u escapes."""
    client = _client()
    config = {"classes": [{"class_uri": "x#C", "class_name": "é" * 25_000, "constraints": []}]}
    _acc(client, "compile_constraints")(proposal_id="p1", constraint_config=config)

    assert client.names() == ["compile_constraints"]


def test_validate_proposal_passes_shacl_shapes():
    client = _client()
    _acc(client, "validate_proposal")(proposal_id="p1", shacl_shapes_turtle="@prefix sh: <x#> .")

    assert client.calls[0][2]["shacl_shapes_turtle"] == "@prefix sh: <x#> ."


@pytest.mark.parametrize("status", ["accepting", "embeddings_sync"])
@pytest.mark.parametrize(
    "kwargs",
    [{"ontology_turtle": "@prefix : <x#> .\n"}, {"novel_tables": ["db.audit"]}],
    ids=["inline-turtle", "grounding"],
)
def test_update_proposal_is_refused_while_an_accept_is_running(status, kwargs):
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": status}
    with pytest.raises(RuntimeError, match="accept is running"):
        _acc(client, "update_proposal")(proposal_id="p1", **kwargs)
    assert client.names() == ["get_proposal"]


def test_update_proposal_with_a_file_is_refused_before_any_upload_while_an_accept_is_running(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "fix.ttl").write_bytes(b"@prefix : <x#> .\n")
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": "accepting"}
    with pytest.raises(RuntimeError, match="accept is running"):
        _acc(client, "update_proposal")(proposal_id="p1", ontology_file="fix.ttl")
    assert client.names() == ["get_proposal"]


@pytest.mark.parametrize("status", ["pending", "updated", "accept_failed"])
def test_update_proposal_goes_ahead_when_no_accept_is_running(status):
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": status}
    _acc(client, "update_proposal")(proposal_id="p1", novel_tables=["db.audit"])
    assert client.names() == ["get_proposal", "update_proposal"]


# ── repair_proposal_datatypes ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("tool", "dry_run", "calls"),
    [
        ("preview_datatype_repair", True, ["repair_proposal_datatypes"]),
        ("repair_proposal_datatypes", False, ["get_proposal", "repair_proposal_datatypes"]),
    ],
)
def test_the_preview_never_writes_and_the_repair_always_applies(tool, dry_run, calls):
    """Two tools so the gate can tell them apart: authorizing a preview must
    not also authorize rewriting the proposal."""
    client = _client()
    _acc(client, tool)(proposal_id="p1")

    assert client.names() == calls
    assert client.calls[-1] == ("repair_proposal_datatypes", ("ns1", "p1"), {"dry_run": dry_run})


# ── get_proposal(include_constraints) ───────────────────────────────────


def test_get_proposal_returns_an_inline_constraint_config():
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": "pending", "metadata": {"constraint_config": _CONFIG}}

    result = _acc(client, "get_proposal")(proposal_id="p1", include_constraints=True)

    assert result["constraint_config"] == _CONFIG


def test_get_proposal_fetches_an_offloaded_constraint_config():
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": "pending", "metadata": {}, "constraints_url": _URL}
    client.presigned = {_URL: json.dumps(_CONFIG).encode()}

    result = _acc(client, "get_proposal")(proposal_id="p1", include_constraints=True)

    assert result["constraint_config"] == _CONFIG
    assert "X-Amz-Signature" not in repr(result)


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"x" * 1_000_001, "exceeds the 1000000-byte read limit"),
        (b"not json", "not valid JSON"),
        (b"[1, 2]", "not a JSON object"),
        (CoaApiError("GET", "<presigned download URL>", 403, "AccessDenied"), "403"),
    ],
)
def test_get_proposal_reports_an_unreadable_constraint_config_and_keeps_the_rest(body, error):
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": "pending", "metadata": {}, "constraints_url": _URL}
    client.presigned = {_URL: body}

    result = _acc(client, "get_proposal")(proposal_id="p1", include_constraints=True)

    assert result["constraint_config"] is None and error in result["constraintConfigError"]
    assert result["status"] == "pending"
    assert "X-Amz-Signature" not in repr(result)


def test_get_proposal_skips_constraints_unless_asked():
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": "pending", "metadata": {}, "constraints_url": _URL}

    result = _acc(client, "get_proposal")(proposal_id="p1")

    assert "constraint_config" not in result
    assert "download_presigned_prefix" not in client.names()


@pytest.mark.parametrize("status", ["accepting", "embeddings_sync"])
def test_repair_proposal_datatypes_is_refused_while_an_accept_is_running(status):
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": status}
    with pytest.raises(RuntimeError, match="accept is running"):
        _acc(client, "repair_proposal_datatypes")(proposal_id="p1")
    assert client.names() == ["get_proposal"]


def test_preview_datatype_repair_is_not_refused_while_an_accept_is_running():
    client = _client()
    client.proposal = {"proposal_id": "p1", "status": "accepting"}
    _acc(client, "preview_datatype_repair")(proposal_id="p1")
    assert client.names() == ["repair_proposal_datatypes"]
