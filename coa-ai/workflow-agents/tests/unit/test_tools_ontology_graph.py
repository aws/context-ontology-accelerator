# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Ontology tool checks that follow the Smithy constraints: list-all graph search, the empty-graph download 404,
query-parameter validation, and deleting user-uploaded and user-created ontologies. Scripted fake, no network."""

from __future__ import annotations

import pytest
from coa_workflow_agents.clients.coa_api_client import CoaApiError
from coa_workflow_agents.tools.ontology import build_ontology_tools

from tests.unit.conftest import FakeOntologyClient

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("instant_polls")]

_UPLOADED = "urn:ontology:upload-1a2b"


def _tool(client, name):
    return next(t for t in build_ontology_tools(client, "ns1") if t.tool_name == name)


# ── graph_search: list-all ──────────────────────────────────────────────


@pytest.mark.parametrize("query", ["", "   ", "*"])
def test_graph_search_lists_everything_for_an_empty_or_star_query(query):
    client = FakeOntologyClient()
    _tool(client, "graph_search")(query=query, kind="class")
    assert client.calls[0][1] == ("ns1", "*")


def test_graph_search_defaults_to_listing():
    client = FakeOntologyClient()
    _tool(client, "graph_search")()
    assert client.calls[0][1] == ("ns1", "*")


def test_graph_search_refuses_an_over_long_query():
    with pytest.raises(ValueError, match="4000"):
        _tool(FakeOntologyClient(), "graph_search")(query="x" * 4001)


# ── Smithy query-parameter constraints ──────────────────────────────────


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"ontology_id": ""}, "ontology_id"),
        ({"exclude_ontology_id": "x" * 2049}, "exclude_ontology_id"),
    ],
)
def test_graph_search_validates_its_ontology_filters(kwargs, match):
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match=match):
        _tool(client, "graph_search")(query="order", **kwargs)
    assert client.calls == []


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"domain_tag": ""}, "domain_tag"),
        ({"source_registry": " "}, "source_registry"),
        ({"license_tier": "x" * 257}, "license_tier"),
        ({"uri": ""}, "uri"),
    ],
)
def test_list_ontologies_refuses_filters_coa_would_reject_or_silently_drop(kwargs, match):
    client = FakeOntologyClient()
    with pytest.raises(ValueError, match=match):
        _tool(client, "list_ontologies")(**kwargs)
    assert client.calls == []


def test_list_ontologies_passes_in_contract_filters():
    client = FakeOntologyClient()
    _tool(client, "list_ontologies")(domain_tag="finance", uri="https://schema.org/", license_tier="x" * 256)
    kwargs = client.calls[0][2]
    assert (kwargs["domain_tag"], kwargs["uri"]) == ("finance", "https://schema.org/")


# ── download_ontology: empty graph ──────────────────────────────────────


def test_download_ontology_explains_a_404_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeOntologyClient()
    client.errors["get_ontology_download_url"] = CoaApiError("GET", "/download", 404, "not found")

    with pytest.raises(RuntimeError, match="holds no triples"):
        _tool(client, "download_ontology")(ontology_id=_UPLOADED, out_path="onto")
    assert list(tmp_path.iterdir()) == []


def test_download_ontology_propagates_other_errors(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    client = FakeOntologyClient()
    client.errors["get_ontology_download_url"] = CoaApiError("GET", "/download", 500, "boom")
    with pytest.raises(CoaApiError):
        _tool(client, "download_ontology")(ontology_id=_UPLOADED, out_path="onto")


# ── delete_ontology: user ontologies ────────────────────────────────────


@pytest.mark.parametrize("ontology_type", ["user_uploaded", "user_created"])
def test_delete_ontology_previews_then_deletes_a_user_ontology(ontology_type):
    row = {"ontologyId": _UPLOADED, "uri": _UPLOADED, "ontologyType": ontology_type}
    client = FakeOntologyClient(listings=[[row], [row], [row], []])
    client.proposals = [
        {"proposal_id": "p1", "status": "pending", "metadata": {"grounding_ontologies_used": [_UPLOADED]}}
    ]
    delete = _tool(client, "delete_ontology")

    preview = delete(ontology_id=_UPLOADED)
    assert preview["dryRun"] is True and "delete_ontology" not in client.names()
    # A proposal grounded against the uploaded ontology goes with it.
    assert preview["proposalsToDelete"] == [{"proposalId": "p1", "status": "pending"}]

    applied = delete(ontology_id=_UPLOADED, apply=True, confirmation_code=preview["confirmationCode"])
    assert applied["deleted"] is True and client.names().count("delete_ontology") == 1


def test_delete_ontology_refuses_a_user_ontology_while_an_induced_one_exists():
    """COA answers 409 for this; the preview must not issue a code that apply cannot use."""
    induced = "http://coa.example/ns1/induced#"
    rows = [
        {"ontologyId": _UPLOADED, "uri": _UPLOADED, "ontologyType": "user_uploaded"},
        {"ontologyId": induced, "uri": induced, "ontologyType": "induced"},
    ]
    client = FakeOntologyClient(listings=[rows])
    out = _tool(client, "delete_ontology")(ontology_id=_UPLOADED)
    assert out["error"] == "refused"
    assert out["inducedOntologyIds"] == [induced]
    # COA refuses whether or not the induced ontology grounded against this one.
    assert "while the namespace holds any induced ontology; delete these first" in out["errors"][0]
    assert "grounded" not in out["errors"][0]
    assert "confirmationCode" not in out and "delete_ontology" not in client.names()


def test_delete_ontology_sends_a_failed_delete_of_a_user_ontology_again_while_an_induced_one_exists():
    """That delete passed COA's check when it began; COA finishes it once its graph is gone, or answers 409."""
    induced = "http://coa.example/ns1/induced#"
    failed = {
        "ontologyId": _UPLOADED,
        "uri": _UPLOADED,
        "ontologyType": "user_uploaded",
        "status": "deleting",
        "deleteError": "Proposal delete failed: p1",
    }
    rows = [failed, {"ontologyId": induced, "uri": induced, "ontologyType": "induced"}]
    client = FakeOntologyClient(listings=[rows, rows, [failed], []])
    delete = _tool(client, "delete_ontology")

    preview = delete(ontology_id=_UPLOADED)
    assert "error" not in preview and preview["confirmationCode"]

    applied = delete(ontology_id=_UPLOADED, apply=True, confirmation_code=preview["confirmationCode"])
    assert applied["deleted"] is True and client.names().count("delete_ontology") == 1


def test_delete_ontology_of_an_induced_target_while_another_induced_exists_previews_and_applies():
    """COA excludes the target from its induced-ontology check, so refusing
    here would deadlock a namespace holding two induced ontologies."""
    first = "http://coa.example/ns1/induced-1#"
    second = "http://coa.example/ns1/induced-2#"
    rows = [
        {"ontologyId": first, "uri": first, "ontologyType": "induced"},
        {"ontologyId": second, "uri": second, "ontologyType": "induced"},
    ]
    client = FakeOntologyClient(listings=[rows, rows, rows, [rows[1]]])
    delete = _tool(client, "delete_ontology")

    preview = delete(ontology_id=first)
    assert "error" not in preview and "inducedOntologyIds" not in preview
    assert preview["confirmationCode"]

    applied = delete(ontology_id=first, apply=True, confirmation_code=preview["confirmationCode"])
    assert applied["deleted"] is True and client.names().count("delete_ontology") == 1
