# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the OntologyAgent's tools (``tools/ontology.py``) against a scripted client.

``delete_ontology`` is covered most heavily: each guard (dry run, exact-id match, foundational refusal,
confirmation code, rejoin and retry, stale error) is pinned.
"""

from __future__ import annotations

import itertools
import os
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

import pytest
from coa_control_plane_server.models.graph_vertex_kind import GraphVertexKind as GeneratedGraphVertexKind
from coa_control_plane_server.models.ontology_file_format import OntologyFileFormat
from coa_control_plane_server.models.ontology_type import OntologyType
from coa_workflow_agents.clients.coa_api_client import CoaApiError
from coa_workflow_agents.tools import ontology
from coa_workflow_agents.tools.ontology import MUTATING_TOOL_NAMES, build_ontology_tools
from coa_workflow_agents.tools.polling import PollFailureError, PollTimeoutError

from tests.unit.conftest import FakeOntologyClient

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("instant_polls")]

_INDUCED = "http://coa.amazon.com/namespace/ns1/ontology/induced#"


def _tool(client, name):
    return next(t for t in build_ontology_tools(client, "ns1") if t.tool_name == name)


def _row(**kw) -> dict[str, Any]:
    return {"ontologyId": _INDUCED, "uri": _INDUCED, "ontologyType": "induced", **kw}


# ── delete_ontology ──────────────────────────────────────────────────────


def _preview_code(client) -> str:
    return _tool(client, "delete_ontology")(ontology_id=_INDUCED)["confirmationCode"]


def test_delete_ontology_is_a_dry_run_by_default_and_previews_what_coa_deletes():
    """The preview mirrors COA's delete set: accepted proposals FOR the
    ontology plus any proposal grounded AGAINST it, not a pending proposal
    for it, and not an unrelated one."""
    client = FakeOntologyClient()
    client.listings = [[_row(title="Sales")]]
    client.proposals = [
        {"proposal_id": "p1", "status": "accepted", "ontology_id": _INDUCED, "metadata": {"datasource_ids": ["s1"]}},
        {"proposal_id": "p2", "status": "pending", "ontology_id": _INDUCED},
        {"proposal_id": "p3", "status": "pending", "metadata": {"grounding_ontologies_used": [_INDUCED]}},
        {"proposal_id": "p4", "status": "accepted", "ontology_id": "urn:other"},
    ]

    out = _tool(client, "delete_ontology")(ontology_id=_INDUCED)

    assert out["dryRun"] is True
    assert out["ontology"]["title"] == "Sales"
    assert out["proposalsToDelete"] == [
        {"proposalId": "p1", "status": "accepted"},
        {"proposalId": "p3", "status": "pending"},
    ]
    assert out["datasourceIds"] == ["s1"]
    assert len(out["confirmationCode"]) == 12
    assert "delete_ontology" not in client.names()  # nothing deleted


@pytest.mark.parametrize(("ontology_type", "says_it"), [("induced", True), ("user_uploaded", False)])
def test_delete_ontology_preview_says_the_induced_ontologys_versions_are_retired(ontology_type, says_it):
    """Deleting the induced ontology stops serving it and retires its versions; the preview says so."""
    client = FakeOntologyClient()
    client.listings = [[_row(ontologyType=ontology_type)]]

    note = _tool(client, "delete_ontology")(ontology_id=_INDUCED)["note"]

    assert note.startswith("Nothing was deleted.")
    assert ("retired and can no longer be deployed" in note) is says_it


@pytest.mark.parametrize("ontology_type", ["induced", "user_uploaded"])
@pytest.mark.parametrize("code", [None, "", "0" * 12])
def test_delete_ontology_apply_is_refused_without_the_previews_confirmation_code(code, ontology_type):
    client = FakeOntologyClient()
    client.listings = [[_row(ontologyType=ontology_type)]]
    out = _tool(client, "delete_ontology")(ontology_id=_INDUCED, apply=True, confirmation_code=code)
    assert out["error"] == "confirmation"
    assert "delete_ontology" not in client.names()


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            lambda c: setattr(c, "proposals", [{"proposal_id": "p9", "status": "accepted", "ontology_id": _INDUCED}]),
            id="new-proposal",
        ),
        pytest.param(lambda c: c.relist([_row(classCount=7)]), id="class-count"),
        pytest.param(lambda c: c.relist([_row(title="Renamed")]), id="title"),
        pytest.param(lambda c: c.relist([_row(status="deleting")]), id="status"),
    ],
)
def test_delete_ontology_code_goes_stale_when_the_previewed_state_changes(change):
    client = FakeOntologyClient()
    client.listings = [[_row(classCount=3)]]
    client.proposals = [{"proposal_id": "p1", "status": "accepted", "ontology_id": _INDUCED}]
    code = _preview_code(client)
    change(client)
    out = _tool(client, "delete_ontology")(ontology_id=_INDUCED, apply=True, confirmation_code=code)
    assert out["error"] == "confirmation"
    assert "delete_ontology" not in client.names()


def test_delete_ontology_code_changes_with_the_proposal_status():
    client = FakeOntologyClient()
    client.listings = [[_row()]]
    grounded = {"proposal_id": "p1", "metadata": {"grounding_ontologies_used": [_INDUCED]}}
    client.proposals = [{**grounded, "status": "pending"}]
    pending = _preview_code(client)
    client.proposals = [{**grounded, "status": "updated"}]
    assert _preview_code(client) != pending


def test_delete_ontology_code_is_for_the_namespace_it_was_previewed_in():
    client = FakeOntologyClient()
    client.listings = [[_row()]]
    code = _preview_code(client)
    out = next(t for t in build_ontology_tools(client, "ns2") if t.tool_name == "delete_ontology")(
        ontology_id=_INDUCED, apply=True, confirmation_code=code
    )
    assert out["error"] == "confirmation"


def test_delete_ontology_apply_replayed_after_the_delete_is_not_found():
    client = FakeOntologyClient()
    client.listings = [[_row()]]
    code = _preview_code(client)
    client.relist([_row()], [])
    delete = _tool(client, "delete_ontology")
    assert delete(ontology_id=_INDUCED, apply=True, confirmation_code=code, timeout_seconds=5)["deleted"] is True
    client.relist([])
    replay = delete(ontology_id=_INDUCED, apply=True, confirmation_code=code, timeout_seconds=5)
    assert replay["error"] == "not_found"
    assert client.names().count("delete_ontology") == 1


def test_delete_ontology_refuses_an_id_that_is_not_an_exact_listed_match():
    client = FakeOntologyClient()
    client.listings = [[_row()]]

    out = _tool(client, "delete_ontology")(ontology_id=_INDUCED.rstrip("#"), apply=True)  # near miss

    assert out["error"] == "not_found"
    assert out["knownOntologyIds"] == [_INDUCED]
    assert "delete_ontology" not in client.names()


@pytest.mark.parametrize("ontology_type", ["foundational", None, "weird"])
def test_delete_ontology_refuses_foundational_and_untyped_ontologies(ontology_type):
    client = FakeOntologyClient()
    client.listings = [[{"ontologyId": "https://schema.org/", "ontologyType": ontology_type}]]

    out = _tool(client, "delete_ontology")(ontology_id="https://schema.org/", apply=True, confirmation_code="x")

    assert out["error"] == "refused"
    assert "delete_ontology" not in client.names()


@pytest.mark.parametrize("blank", ["", "   "])
def test_delete_ontology_rejects_a_blank_id_before_any_call(blank):
    """A blank id never reaches COA."""
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match="non-blank"):
        _tool(client, "delete_ontology")(ontology_id=blank, apply=True)
    assert client.calls == []


def test_delete_ontology_apply_deletes_and_polls_until_the_ontology_is_gone():
    client = FakeOntologyClient()
    client.listings = [[_row()]]
    code = _preview_code(client)
    client.relist([_row()], [_row(status="deleting")], [])

    out = _tool(client, "delete_ontology")(ontology_id=_INDUCED, apply=True, confirmation_code=code, timeout_seconds=5)

    assert out == {"dryRun": False, "deleted": True, "ontologyId": _INDUCED, "proposalsToDelete": []}
    assert client.names().count("delete_ontology") == 1
    delete_call = next(c for c in client.calls if c[0] == "delete_ontology")
    assert delete_call[1] == ("ns1", _INDUCED)
    # The poll uses the exact-uri filter; only the final "gone?" check is an
    # unfiltered confirmation scan.
    list_calls = [c for c in client.calls if c[0] == "list_ontologies"]
    assert list_calls[-3][2]["uri"] == _INDUCED and list_calls[-2][2]["uri"] == _INDUCED
    assert "uri" not in list_calls[-1][2] or list_calls[-1][2]["uri"] is None


def test_delete_ontology_rejoins_a_delete_already_in_progress_without_resending():
    client = FakeOntologyClient()
    client.listings = [[_row(status="deleting")]]
    code = _preview_code(client)
    client.relist([_row(status="deleting")], [])

    _tool(client, "delete_ontology")(ontology_id=_INDUCED, apply=True, confirmation_code=code, timeout_seconds=5)

    assert "delete_ontology" not in client.names()


def test_delete_ontology_resend_sends_again_for_a_delete_stuck_without_an_error():
    client = FakeOntologyClient()
    client.listings = [[_row(status="deleting")]]
    code = _preview_code(client)
    client.relist([_row(status="deleting")], [])

    _tool(client, "delete_ontology")(
        ontology_id=_INDUCED, apply=True, confirmation_code=code, resend=True, timeout_seconds=5
    )

    assert client.names().count("delete_ontology") == 1


def test_delete_ontology_retries_a_stuck_delete_and_ignores_a_stale_old_error():
    client = FakeOntologyClient()
    stuck = _row(status="deleting", deleteError="graph drop failed")
    client.listings = [[stuck]]
    code = _preview_code(client)
    client.relist([stuck], [stuck], [_row(status="deleting")], [])

    out = _tool(client, "delete_ontology")(ontology_id=_INDUCED, apply=True, confirmation_code=code, timeout_seconds=5)

    assert out["deleted"] is True
    assert client.names().count("delete_ontology") == 1


def test_delete_ontology_raises_when_the_teardown_fails():
    client = FakeOntologyClient()
    client.listings = [[_row()]]
    code = _preview_code(client)
    client.relist([_row()], [_row(status="deleting")], [_row(status="deleting", deleteError="boom")])

    with pytest.raises(PollFailureError):
        _tool(client, "delete_ontology")(ontology_id=_INDUCED, apply=True, confirmation_code=code, timeout_seconds=5)


# ── upload / load / fetch ────────────────────────────────────────────────


def test_upload_ontology_uploads_the_file_ingests_with_a_token_and_waits(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "onto.ttl").write_bytes(b"@prefix ex: <http://example.org/> .")
    client = FakeOntologyClient()
    client.ingest_jobs = [{"jobId": "job1", "status": "running"}, {"jobId": "job1", "status": "completed"}]

    out = _tool(client, "upload_ontology")(file_path="onto.ttl", title="Mine", timeout_seconds=5)

    assert out["status"] == "completed" and out["ontologyId"] == "urn:ontology:upload-1"
    assert client.names()[:3] == ["get_ontology_upload_url", "put_presigned", "ingest_ontology_from_s3"]
    grant_call = client.calls[0]
    assert grant_call[2] == {
        "filename": "onto.ttl",
        "content_type": "text/turtle",
        "ontology_id": None,
        "title": "Mine",
    }
    put_call = client.calls[1]
    assert put_call[1] == (
        "https://bucket.s3.amazonaws.com/k?sig",  # the URL COA granted
        b"@prefix ex: <http://example.org/> .",  # the file's bytes
        "text/turtle",  # the content type the URL was signed for
    )
    ingest_call = client.calls[2]
    assert ingest_call[1][1] == "urn:ontology:upload-1"  # the id COA assigned
    assert ingest_call[1][2] == {
        "s3Key": "ontology-uploads/ns1/u1/x.ttl",
        "format": "turtle",
        "ontologyType": "user_uploaded",
        "title": "Mine",
    }
    assert ingest_call[2]["client_token"]


def test_upload_ontology_raises_when_the_ingest_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "onto.owl").write_bytes(b"<rdf:RDF/>")
    client = FakeOntologyClient()
    client.ingest_jobs = [{"jobId": "job1", "status": "failed", "error": "parse error"}]

    with pytest.raises(PollFailureError):
        _tool(client, "upload_ontology")(file_path="onto.owl", timeout_seconds=5)


@pytest.mark.parametrize("bad", ["../outside.ttl", "/etc/passwd.ttl", "onto.txt"])
def test_upload_ontology_rejects_paths_outside_the_working_dir_and_unknown_formats(bad, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "onto.txt").write_bytes(b"x")
    client = FakeOntologyClient()
    with pytest.raises(ValueError):
        _tool(client, "upload_ontology")(file_path=bad)
    assert client.calls == []


def test_load_foundational_ontology_sends_a_token_and_polls_the_snake_case_job_handle():
    """COA's load route answers {result: {job_id, ontology_id, status}} in snake_case."""
    client = FakeOntologyClient()
    client.ingest_jobs = [{"job_id": "job2", "status": "embeddings_sync"}, {"job_id": "job2", "status": "completed"}]

    out = _tool(client, "load_foundational_ontology")(key="schema-org", timeout_seconds=5)

    assert out["status"] == "completed" and out["ontologyId"] == "https://schema.org/"
    load_call = next(c for c in client.calls if c[0] == "load_foundational_ontology")
    assert load_call[2]["client_token"]
    status_call = next(c for c in client.calls if c[0] == "get_ingest_status")
    assert status_call[1] == ("ns1", "https://schema.org/", "job2")


def test_fetch_ontology_requires_https_source_url():
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match="https"):
        _tool(client, "fetch_ontology")(ontology_id=_INDUCED, source_url="http://example.org/x.ttl")
    assert client.calls == []


# ── read-only ────────────────────────────────────────────────────────────


def test_list_ontologies_pages_and_passes_filters():
    client = FakeOntologyClient()
    client.listings = [[_row()]]
    out = _tool(client, "list_ontologies")(ontology_type="induced")
    assert out == {"ontologies": [_row()], "count": 1}
    assert client.calls[0][2]["ontology_type"] == "induced"
    assert client.calls[0][2]["max_results"] == 1000


def test_download_ontology_writes_the_file_and_never_returns_the_presigned_url(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeOntologyClient()

    out = _tool(client, "download_ontology")(ontology_id=_INDUCED, out_path="sales")

    assert out["bytes"] == len(client.download)
    assert out["path"].endswith("sales.ttl")
    assert (tmp_path / "sales.ttl").read_bytes() == client.download
    assert "sig" not in str(out)


def test_download_ontology_rejects_a_path_outside_the_working_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match="escapes"):
        _tool(client, "download_ontology")(ontology_id=_INDUCED, out_path="../x.ttl")
    assert client.calls == []


@pytest.mark.parametrize(
    ("tool_name", "kind"),
    [
        ("get_graph_class", "class"),
        ("get_graph_object_property", "object-property"),
        ("get_graph_datatype_property", "datatype-property"),
    ],
)
def test_graph_vertex_lookups_route_by_kind_and_validate_the_iri(tool_name, kind):
    client = FakeOntologyClient()
    _tool(client, tool_name)(uri="http://example.org/ont#Order")
    assert client.calls[-1][1] == ("ns1", kind, "http://example.org/ont#Order")
    with pytest.raises(ValueError):
        _tool(client, tool_name)(uri="not an iri")


def test_graph_search_clamps_paging():
    client = FakeOntologyClient()
    _tool(client, "graph_search")(query="order", limit=9999, offset=-3)
    assert client.calls[-1][2]["limit"] == 500 and client.calls[-1][2]["offset"] == 0


def test_the_write_tools_are_gated_and_the_reads_are_not():
    names = {t.tool_name for t in build_ontology_tools(FakeOntologyClient(), "ns1")}
    reads = {
        "list_ontologies",
        "get_ontology",
        "download_ontology",
        "list_foundational_ontologies",
        "get_ingest_status",
        "graph_search",
        "get_graph_class",
        "get_graph_object_property",
        "get_graph_datatype_property",
        "get_ontology_overview",
        "describe_schema",
    }
    assert names - reads == MUTATING_TOOL_NAMES


def test_every_upload_format_is_a_generated_ontology_file_format():
    allowed = {member.value for member in OntologyFileFormat}
    assert {fmt for _, fmt in ontology._UPLOAD_FORMATS.values()} <= allowed


@pytest.mark.parametrize(
    ("literal", "enum"),
    [(ontology.GraphVertexKind, GeneratedGraphVertexKind), (ontology.OntologyTypeName, OntologyType)],
)
def test_each_tool_literal_equals_its_generated_enum(literal, enum):
    assert set(get_args(literal)) == {member.value for member in enum}


@pytest.mark.parametrize(
    ("name", "content_type", "file_format"),
    [
        ("o.rdf", "application/rdf+xml", "rdf-xml"),
        ("o.owl", "application/rdf+xml", "owl-xml"),
        ("o.xml", "application/rdf+xml", "xml"),
        ("o.jsonld", "application/ld+json", "json-ld"),
        ("o.JSON", "application/ld+json", "json-ld"),
    ],
)
def test_upload_ontology_maps_each_extension_to_its_content_type_and_format(
    name, content_type, file_format, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / name).write_bytes(b"x")
    client = FakeOntologyClient()
    client.ingest_jobs = [{"jobId": "job1", "status": "completed"}]

    _tool(client, "upload_ontology")(
        file_path=name, ontology_id="urn:mine", ontology_type="user_created", timeout_seconds=5
    )

    assert client.calls[0][2]["content_type"] == content_type
    assert client.calls[0][2]["ontology_id"] == "urn:mine"
    assert client.calls[1][1][2] == content_type
    assert client.calls[2][1][2]["format"] == file_format
    assert client.calls[2][1][2]["ontologyType"] == "user_created"


def test_upload_ontology_rejects_an_empty_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "empty.ttl").write_bytes(b"")
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match="1 byte"):
        _tool(client, "upload_ontology")(file_path="empty.ttl")
    assert client.calls == []


def test_ingest_poll_treats_an_early_404_as_not_yet_visible():
    """COA reads ingest jobs without a consistent read: the first status call right after the 202 can 404."""
    client = FakeOntologyClient()
    client.ingest_jobs = [
        CoaApiError("GET", "/ingest-status", 404, "not found"),
        {"job_id": "job2", "status": "completed"},
    ]
    out = _tool(client, "load_foundational_ontology")(key="schema-org", timeout_seconds=5)
    assert out["status"] == "completed"
    assert client.names().count("get_ingest_status") == 2


def test_list_ontologies_follows_every_page():
    client = FakeOntologyClient()
    client.paged = {
        None: {"ontologies": [_row()], "nextToken": "p2"},
        "p2": {"ontologies": [], "nextToken": "p3"},  # an empty page with more to come
        "p3": {"ontologies": [{"ontologyId": "urn:b"}]},
    }
    out = _tool(client, "list_ontologies")()
    assert out["count"] == 2
    assert [c[2]["next_token"] for c in client.calls] == [None, "p2", "p3"]


def test_get_ontology_overview_and_describe_schema_clamp_their_sizes():
    client = FakeOntologyClient()
    _tool(client, "get_ontology_overview")(ontology_id=_INDUCED, limit=99999, offset=-1, sample=True)
    assert client.calls[-1][2] == {"limit": 10000, "offset": 0, "sample": True}
    _tool(client, "get_ontology_overview")(ontology_id=_INDUCED)
    assert client.calls[-1][2]["limit"] is None
    _tool(client, "describe_schema")(include_properties=True, max_results=5000)
    assert client.calls[-1][2] == {"include_properties": True, "max_results": 1000}


@pytest.mark.parametrize(
    "bad", ["http://example.org/x\n", "ftp://x", "http:///nohost", "", "http://example.org/" + "a" * 2100]
)
def test_graph_vertex_lookups_reject_malformed_iris(bad):
    client = FakeOntologyClient()
    with pytest.raises(ValueError):
        _tool(client, "get_graph_class")(uri=bad)
    assert client.calls == []


def test_delete_ontology_does_not_report_gone_when_the_uri_filter_misses_a_uri_less_row():
    """A row with no stored uri is still deleting: the filtered scan misses it,
    and the unfiltered confirmation must find it rather than report GONE."""
    plain = {"ontologyId": _INDUCED, "ontologyType": "induced"}
    uri_less_deleting = {**plain, "status": "deleting"}
    client = FakeOntologyClient()
    client.stored_uri_filter = True
    client.relist([plain])
    code = _preview_code(client)
    client.relist(
        [plain],  # apply pre-check
        [uri_less_deleting],  # poll: filtered scan misses ...
        [uri_less_deleting],  # ... unfiltered confirmation finds it -> keep polling
        [],
        [],
    )

    out = _tool(client, "delete_ontology")(ontology_id=_INDUCED, apply=True, confirmation_code=code, timeout_seconds=5)

    assert out["deleted"] is True
    unfiltered_scans = [c for c in client.calls if c[0] == "list_ontologies" and c[2].get("uri") is None]
    assert len(unfiltered_scans) >= 3  # preview, pre-check, and the confirmations


def test_delete_ontology_code_is_independent_of_proposal_order():
    client = FakeOntologyClient()
    client.listings = [[_row()]]
    client.proposals = [
        {"proposal_id": "a", "status": "accepted", "ontology_id": _INDUCED},
        {"proposal_id": "b", "status": "accepted", "ontology_id": _INDUCED},
    ]
    first = _preview_code(client)
    client.proposals.reverse()
    assert _preview_code(client) == first


def test_ingest_poll_raises_a_404_once_the_visibility_grace_has_passed(monkeypatch):
    clock = iter([0.0, 100.0, 200.0, 300.0])
    monkeypatch.setattr("coa_workflow_agents.tools._shared.time.monotonic", lambda: next(clock, 400.0))
    client = FakeOntologyClient()
    client.ingest_jobs = [CoaApiError("GET", "/ingest-status", 404, "not found")]
    with pytest.raises(CoaApiError) as excinfo:
        _tool(client, "load_foundational_ontology")(key="schema-org", timeout_seconds=5)
    assert excinfo.value.status_code == 404


@pytest.mark.parametrize("timeout_seconds", [600, 1, 0, -5])  # the wait the model picks must not switch it off
def test_delete_ontology_refuses_resend_while_the_delete_is_recent(timeout_seconds):
    recent = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
    client = FakeOntologyClient()
    client.listings = [[_row(status="deleting", updatedAt=recent)]]
    code = _preview_code(client)
    out = _tool(client, "delete_ontology")(
        ontology_id=_INDUCED, apply=True, confirmation_code=code, resend=True, timeout_seconds=timeout_seconds
    )
    assert out["error"] == "refused" and "second teardown" in out["errors"][0]
    assert "delete_ontology" not in client.names()


def test_delete_ontology_not_found_lists_known_ids_from_a_single_scan():
    client = FakeOntologyClient()
    client.listings = [[_row()], [{"ontologyId": "urn:different-on-second-scan", "ontologyType": "induced"}]]
    out = _tool(client, "delete_ontology")(ontology_id="urn:missing")
    assert out["knownOntologyIds"] == [_INDUCED]
    assert client.names().count("list_ontologies") == 1


# ── file paths the model supplies ────────────────────────────────────────


@pytest.mark.parametrize(
    "out_path",
    [".env", ".hidden/out.ttl", "notes.md", "pyproject.toml", "deploy.sh", "a/.git/config.ttl", "dir/out.TXT"],
)
def test_download_ontology_refuses_hidden_and_non_turtle_paths_before_calling_coa(out_path, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("keep")
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match="not hidden"):
        _tool(client, "download_ontology")(ontology_id=_INDUCED, out_path=out_path)
    assert client.calls == []
    assert (tmp_path / "pyproject.toml").read_text() == "keep"


def test_download_ontology_refuses_a_symlink_to_a_file_that_is_not_turtle(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text("keep")
    os.symlink(tmp_path / "config.yaml", tmp_path / "backup.ttl")
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match="not hidden"):
        _tool(client, "download_ontology")(ontology_id=_INDUCED, out_path="backup.ttl")
    assert (tmp_path / "config.yaml").read_text() == "keep"


def test_download_ontology_accepts_a_new_turtle_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeOntologyClient()
    out = _tool(client, "download_ontology")(ontology_id=_INDUCED, out_path="sales.turtle")
    assert (tmp_path / "sales.turtle").read_bytes() == client.download
    assert out["bytes"] == len(client.download)


def test_download_ontology_never_replaces_an_existing_file_and_asks_coa_for_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "backup.ttl").write_bytes(b"my earlier backup")
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match="already exists"):
        _tool(client, "download_ontology")(ontology_id=_INDUCED, out_path="backup.ttl")
    assert (tmp_path / "backup.ttl").read_bytes() == b"my earlier backup"
    assert client.calls == []


def test_download_ontology_refuses_a_file_created_between_the_check_and_the_write(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "backup.ttl").write_bytes(b"mine")
    monkeypatch.setattr(ontology, "refuse_existing", lambda path, label: None)  # the early check saw nothing
    with pytest.raises(ValueError, match="already exists"):
        _tool(FakeOntologyClient(), "download_ontology")(ontology_id=_INDUCED, out_path="backup.ttl")
    assert (tmp_path / "backup.ttl").read_bytes() == b"mine"


def test_download_ontology_writes_nothing_for_an_empty_body(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeOntologyClient()
    client.download = b""
    with pytest.raises(RuntimeError, match="empty file"):
        _tool(client, "download_ontology")(ontology_id=_INDUCED, out_path="new.ttl")
    assert not (tmp_path / "new.ttl").exists()


def test_download_ontology_refuses_a_response_without_a_download_url(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeOntologyClient()
    client.download_link = {"expiresInSeconds": 60}
    with pytest.raises(RuntimeError, match="no download URL"):
        _tool(client, "download_ontology")(ontology_id=_INDUCED, out_path="x.ttl")
    assert "download_presigned" not in client.names()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("path", [".onto.ttl", ".secrets/onto.json", "sub/.hidden/onto.owl"])
def test_upload_ontology_refuses_hidden_files_before_calling_coa(path, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"{}")
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match="hidden"):
        _tool(client, "upload_ontology")(file_path=path)
    assert client.calls == []


def test_upload_ontology_refuses_a_symlink_to_a_file_that_is_not_an_ontology(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "settings.yaml").write_text("token: x")
    os.symlink(tmp_path / "settings.yaml", tmp_path / "onto.ttl")
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match="unsupported ontology file extension"):
        _tool(client, "upload_ontology")(file_path="onto.ttl")
    assert client.calls == []


# ── a malformed answer from COA is an error, never a success ─────────────


@pytest.mark.parametrize(
    ("script", "match", "puts_the_file"),
    [
        ({"upload_grant": {"s3Key": "k", "ontologyId": "urn:x"}}, "incomplete", False),
        (
            {"upload_grant": {"uploadUrl": "https://b.s3.amazonaws.com/k?sig", "ontologyId": "urn:x"}},
            "incomplete",
            False,
        ),
        ({"ingest_start": {"result": {"ontologyId": "urn:x"}}}, "no job id", True),
    ],
)
def test_upload_ontology_raises_on_an_incomplete_upload_grant_or_ingest_start(
    script, match, puts_the_file, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "onto.ttl").write_bytes(b"x")
    client = FakeOntologyClient()
    for name, value in script.items():
        setattr(client, name, value)
    client.ingest_jobs = [{"jobId": "job1", "status": "completed"}]
    with pytest.raises(RuntimeError, match=match):
        _tool(client, "upload_ontology")(file_path="onto.ttl", timeout_seconds=5)
    assert ("put_presigned" in client.names()) is puts_the_file
    assert "get_ingest_status" not in client.names()


@pytest.mark.parametrize(
    "started", [{"result": {"job_id": "job2"}}, {"result": {"ontology_id": "https://schema.org/"}}, {}]
)
def test_load_foundational_ontology_raises_without_a_job_handle(started):
    client = FakeOntologyClient()
    client.load_start = started
    with pytest.raises(RuntimeError, match="no job handle"):
        _tool(client, "load_foundational_ontology")(key="schema-org", timeout_seconds=5)
    assert "get_ingest_status" not in client.names()


@pytest.mark.parametrize("key", ["", "  ", "k" * 129])
def test_load_foundational_ontology_refuses_a_bad_catalog_key_before_calling_coa(key):
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match="catalog key"):
        _tool(client, "load_foundational_ontology")(key=key)
    assert client.calls == []


@pytest.mark.parametrize("response", [{}, {"result": None}, {"result": "ok"}, {"items": []}])
def test_fetch_ontology_raises_when_coa_returns_no_result(response):
    client = FakeOntologyClient()
    client.fetch_response = response
    with pytest.raises(RuntimeError, match="no result"):
        _tool(client, "fetch_ontology")(ontology_id=_INDUCED)


def test_fetch_ontology_returns_the_flat_summary_the_deployed_api_sends():
    client = FakeOntologyClient()
    client.fetch_response = {"ontology_id": _INDUCED, "parse_status": "ok", "class_count": 3, "last_fetched": "t"}
    assert _tool(client, "fetch_ontology")(ontology_id=_INDUCED) == client.fetch_response


@pytest.mark.parametrize("key", ["file_path", "filePath"])
def test_fetch_ontology_does_not_return_the_path_where_coa_cached_the_file(key):
    client = FakeOntologyClient()
    client.fetch_response = {"parse_status": "ok", "class_count": 3, key: "/srv/ontologies/ns/o.ttl"}
    assert _tool(client, "fetch_ontology")(ontology_id=_INDUCED) == {"parse_status": "ok", "class_count": 3}


def test_fetch_ontology_returns_the_parse_error_it_is_given():
    client = FakeOntologyClient()
    client.fetch_response = {"result": {"parse_status": "parse_error", "error": "bad"}}
    out = _tool(client, "fetch_ontology")(ontology_id=_INDUCED, source_url="https://example.org/o.ttl")
    assert out == client.fetch_response
    assert client.calls[-1][2]["source_url"] == "https://example.org/o.ttl"


def test_get_ontology_and_the_catalog_read_forward_to_coa():
    client = FakeOntologyClient()
    assert _tool(client, "get_ontology")(ontology_id=_INDUCED) == {"ontologyId": _INDUCED}
    assert _tool(client, "list_foundational_ontologies")() == {"items": [{"key": "schema-org"}]}
    with pytest.raises(ValueError, match="non-blank"):
        _tool(client, "get_ontology")(ontology_id="  ")
    assert client.names() == ["get_ontology", "list_foundational_ontologies"]


def test_get_ingest_status_returns_the_job_not_its_envelope():
    client = FakeOntologyClient()
    client.ingest_jobs = [{"jobId": "job1", "status": "running"}]
    assert _tool(client, "get_ingest_status")(ontology_id=_INDUCED, job_id="job1") == {
        "jobId": "job1",
        "status": "running",
    }
    assert client.calls[-1][1] == ("ns1", _INDUCED, "job1")


def _fast_clock(monkeypatch) -> None:
    """A monotonic clock that jumps 10,000 s per read, so a poll that never finishes times out at once."""
    ticks = itertools.count(0, 10_000)
    monkeypatch.setattr("coa_workflow_agents.tools.polling.time.monotonic", lambda: float(next(ticks)))


def test_the_ingest_tools_time_out_when_the_job_never_finishes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "onto.ttl").write_bytes(b"x")
    _fast_clock(monkeypatch)
    client = FakeOntologyClient()
    client.ingest_jobs = [{"jobId": "job1", "job_id": "job1", "status": "running"}]
    for name, kwargs in (("upload_ontology", {"file_path": "onto.ttl"}), ("load_foundational_ontology", {"key": "k"})):
        with pytest.raises(PollTimeoutError):
            _tool(client, name)(**kwargs, timeout_seconds=5)


def test_delete_ontology_times_out_when_the_teardown_never_finishes_and_sends_the_delete_once(monkeypatch):
    client = FakeOntologyClient()
    client.listings = [[_row()]]
    code = _preview_code(client)
    client.relist([_row()], [_row(status="deleting")])
    _fast_clock(monkeypatch)
    with pytest.raises(PollTimeoutError):
        _tool(client, "delete_ontology")(ontology_id=_INDUCED, apply=True, confirmation_code=code, timeout_seconds=5)
    assert client.names().count("delete_ontology") == 1


@pytest.mark.parametrize(
    ("tool_name", "kwargs"),
    [("upload_ontology", {"file_path": "onto.ttl"}), ("load_foundational_ontology", {"key": "schema-org"})],
)
def test_a_huge_timeout_is_clamped_instead_of_overflowing(tool_name, kwargs, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "onto.ttl").write_bytes(b"x")
    client = FakeOntologyClient()
    client.ingest_jobs = [{"jobId": "job1", "job_id": "job1", "status": "completed"}]
    assert _tool(client, tool_name)(**kwargs, timeout_seconds=10**400)["status"] == "completed"


@pytest.mark.parametrize("updated_at", ["2020-01-01T00:00:00Z", "2020-01-01T00:00:00", "not a time", 5])
def test_delete_ontology_resend_goes_ahead_when_the_row_is_old_or_its_age_is_unreadable(updated_at):
    client = FakeOntologyClient()
    client.listings = [[_row(status="deleting", updatedAt=updated_at)]]
    code = _preview_code(client)
    client.relist([_row(status="deleting", updatedAt=updated_at)], [])
    out = _tool(client, "delete_ontology")(
        ontology_id=_INDUCED, apply=True, confirmation_code=code, resend=True, timeout_seconds=600
    )
    assert out["deleted"] is True
    assert client.names().count("delete_ontology") == 1


@pytest.mark.parametrize(
    ("age_s", "zulu", "goes_ahead"), [(1700, False, False), (1900, False, True), (1700, True, False)]
)
def test_delete_ontology_resend_waits_thirty_minutes_after_the_delete_started(age_s, zulu, goes_ahead):
    updated = (datetime.now(UTC) - timedelta(seconds=age_s)).isoformat()
    if zulu:  # COA writes +00:00, but a trailing Z must read as the same instant
        updated = updated.replace("+00:00", "Z")
    client = FakeOntologyClient()
    client.listings = [[_row(status="deleting", updatedAt=updated)]]
    code = _preview_code(client)
    client.relist([_row(status="deleting", updatedAt=updated)], [])
    out = _tool(client, "delete_ontology")(ontology_id=_INDUCED, apply=True, confirmation_code=code, resend=True)
    assert out.get("deleted", False) is goes_ahead
    if not goes_ahead:
        assert out["error"] == "refused"
    assert client.names().count("delete_ontology") == int(goes_ahead)


def test_delete_ontology_resend_after_a_failed_teardown_needs_no_wait():
    recent = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
    failed = _row(status="deleting", updatedAt=recent, deleteError="teardown failed")
    client = FakeOntologyClient()
    client.listings = [[failed]]
    code = _preview_code(client)
    client.relist([failed], [])
    out = _tool(client, "delete_ontology")(ontology_id=_INDUCED, apply=True, confirmation_code=code, resend=True)
    assert out["deleted"] is True
    assert client.names().count("delete_ontology") == 1


def test_delete_ontology_selects_proposals_by_exact_id_in_either_key_style():
    client = FakeOntologyClient()
    client.listings = [[_row()]]
    client.proposals = [
        {"proposal_id": "s1", "status": "pending", "metadata": {"grounding_ontologies_used": _INDUCED + "-more"}},
        {"proposal_id": "s2", "status": "pending", "metadata": {"grounding_ontologies_used": _INDUCED}},
        {"proposal_id": "s3", "status": "pending", "metadata": "oops"},
        {"proposalId": "c1", "status": "accepted", "ontologyId": _INDUCED},
        {"proposal_id": "c2", "status": "pending", "metadata": {"groundingOntologiesUsed": [_INDUCED]}},
    ]
    out = _tool(client, "delete_ontology")(ontology_id=_INDUCED)
    assert [p["proposalId"] for p in out["proposalsToDelete"]] == ["c1", "c2"]


@pytest.mark.parametrize(
    ("tool_name", "kwargs", "match"),
    [
        ("upload_ontology", {"file_path": "onto.ttl", "ontology_id": "  "}, "ontology_id"),
        ("upload_ontology", {"file_path": "onto.ttl", "ontology_id": "u" * 2049}, "ontology_id"),
        ("fetch_ontology", {"ontology_id": " "}, "ontology_id"),
        ("fetch_ontology", {"ontology_id": _INDUCED, "source_url": "https://e.org/" + "a" * 2100}, "source_url"),
        ("get_ingest_status", {"ontology_id": "", "job_id": "j"}, "ontology_id"),
    ],
)
def test_the_write_and_status_tools_refuse_bad_arguments_before_calling_coa(
    tool_name, kwargs, match, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "onto.ttl").write_bytes(b"x")
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match=match):
        _tool(client, tool_name)(**kwargs)
    assert client.calls == []


def test_upload_ontology_falls_back_to_the_given_id_and_omits_a_missing_title(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "onto.ttl").write_bytes(b"x")
    client = FakeOntologyClient()
    client.upload_grant = {"uploadUrl": "https://b.s3.amazonaws.com/k?sig", "s3Key": "k"}
    client.ingest_jobs = [{"jobId": "job1", "status": "completed"}]

    out = _tool(client, "upload_ontology")(file_path="onto.ttl", ontology_id="urn:mine", timeout_seconds=5)

    assert out["ontologyId"] == "urn:mine"
    ingest_call = next(c for c in client.calls if c[0] == "ingest_ontology_from_s3")
    assert ingest_call[1][1] == "urn:mine"
    assert "title" not in ingest_call[1][2]


def test_download_ontology_needs_an_existing_directory_and_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(OSError):
        _tool(FakeOntologyClient(), "download_ontology")(ontology_id=_INDUCED, out_path="missing/out.ttl")
    assert list(tmp_path.iterdir()) == []
