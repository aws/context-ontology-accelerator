# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The acceptance tools' ListProposals filters, grounding candidates summarized from the match list,
paging through a proposal's Turtle past the per-call cap, and ValidateProposal tiers and competency
questions.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from coa_workflow_agents.tools import acceptance
from coa_workflow_agents.tools.acceptance import build_acceptance_tools

from tests.unit.conftest import FakeProposalClient

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("instant_polls")]

_ONTOLOGY_URL = "https://b.s3.amazonaws.com/onto.ttl?X-Amz-Signature=s1"
_MATCHES_URL = "https://b.s3.amazonaws.com/matches.json?X-Amz-Signature=s2"


def _client(proposal: dict[str, Any] | None = None, bodies: dict[str, bytes] | None = None) -> FakeProposalClient:
    client = FakeProposalClient()
    if proposal:
        client.proposal = proposal
    client.presigned = bodies or {}
    return client


def _tool(client, name):
    return next(t for t in build_acceptance_tools(client, "ns1") if t.tool_name == name)


# ── ListProposals filters ───────────────────────────────────────────────


def test_list_proposals_passes_source_type_and_proposal_type():
    client = _client()
    out = _tool(client, "list_proposals")(source_type="BRIDGE", proposal_type="bridge")

    assert out["count"] == 1
    kwargs = client.calls[0][2]
    assert (kwargs["source_type"], kwargs["proposal_type"]) == ("BRIDGE", "bridge")


def test_list_proposals_omits_unset_filters():
    client = _client()
    _tool(client, "list_proposals")()
    assert "source_type" not in client.calls[0][2] and "proposal_type" not in client.calls[0][2]


@pytest.mark.parametrize("bad", ["", "x" * 65])
def test_list_proposals_refuses_an_out_of_contract_proposal_type(bad):
    with pytest.raises(ValueError, match="proposal_type"):
        _tool(_client(), "list_proposals")(proposal_type=bad)


# ── get_proposal: proposal type and grounding candidates ────────────────


def test_get_proposal_surfaces_proposal_and_source_type():
    client = _client({"proposal_id": "p1", "status": "pending", "proposalType": "bridge", "source_type": "BRIDGE"})
    out = _tool(client, "get_proposal")(proposal_id="p1")
    assert (out["proposal_type"], out["source_type"]) == ("bridge", "BRIDGE")


def _match(table, identity=None, column="", candidates=3):
    return {
        "source_table": table,
        "source_table_identity": identity,
        "source_column": column,
        "match_type": "ambiguous",
        "matched_class_uri": "https://schema.org/Order",
        "candidates": [
            {
                "entity_uri": f"https://schema.org/C{i}",
                "ontology_id": "https://schema.org/",
                "lexical_sim": 0.5,
                "fused_score": 0.9 - i / 100,
                "definition": "d" * 500,
            }
            for i in range(candidates)
        ],
    }


def test_get_proposal_summarizes_grounding_candidates_without_returning_the_url():
    matches = [_match("orders", "glue:db.orders"), _match("orders", "glue:db.orders", column="id"), _match("items")]
    client = _client(
        {"proposal_id": "p1", "status": "pending", "matches_url": _MATCHES_URL},
        {_MATCHES_URL: json.dumps({"matches": matches}).encode()},
    )

    out = _tool(client, "get_proposal")(proposal_id="p1", include_grounding_candidates=True)

    choices = out["groundingChoices"]
    # Column-level matches are not overridable and are left out.
    assert [c["overrideKey"] for c in choices] == ["glue:db.orders", "items"]
    first = choices[0]
    assert first["matchedClassUri"] == "https://schema.org/Order" and first["candidateCount"] == 3
    assert first["candidates"][0] == {
        "classUri": "https://schema.org/C0",
        "ontologyId": "https://schema.org/",
        "score": 0.9,
        "definition": "d" * acceptance._CANDIDATE_DEFINITION_MAX_CHARS,
    }
    assert out["groundingChoicesTotal"] == 2 and out["groundingChoicesTruncated"] is False
    assert _MATCHES_URL not in json.dumps(out)
    assert "X-Amz-Signature" not in json.dumps(out)


def test_grounding_candidates_are_capped_and_filterable(monkeypatch):
    monkeypatch.setattr(acceptance, "_GROUNDING_TABLES_MAX", 2)
    monkeypatch.setattr(acceptance, "_GROUNDING_CANDIDATES_PER_TABLE", 1)
    matches = [_match(f"t{i}") for i in range(5)]
    client = _client(
        {"proposal_id": "p1", "status": "pending", "matches_url": _MATCHES_URL},
        {_MATCHES_URL: json.dumps(matches).encode()},  # a bare list is accepted too
    )
    tool = _tool(client, "get_proposal")

    capped = tool(proposal_id="p1", include_grounding_candidates=True)
    picked = tool(proposal_id="p1", include_grounding_candidates=True, grounding_tables=["t4"])

    assert len(capped["groundingChoices"]) == 2 and capped["groundingChoicesTruncated"] is True
    assert capped["groundingChoicesTotal"] == 5
    assert len(capped["groundingChoices"][0]["candidates"]) == 1
    assert [c["sourceTable"] for c in picked["groundingChoices"]] == ["t4"]


def test_grounding_candidates_fall_back_to_a_legacy_inline_match_list():
    client = _client({"proposal_id": "p1", "status": "pending", "metadata": {"matches": [_match("orders")]}})
    out = _tool(client, "get_proposal")(proposal_id="p1", include_grounding_candidates=True)
    assert out["groundingChoices"][0]["overrideKey"] == "orders"
    assert "matches" not in out["metadata"]  # moved into groundingChoices, not duplicated


@pytest.mark.parametrize(
    ("body", "error"),
    [(b"{not json", "not valid JSON"), (b'{"other": 1}', "no grounding matches")],
)
def test_unreadable_grounding_matches_degrade_to_an_error_field(body, error):
    client = _client({"proposal_id": "p1", "status": "pending", "matches_url": _MATCHES_URL}, {_MATCHES_URL: body})
    out = _tool(client, "get_proposal")(proposal_id="p1", include_grounding_candidates=True)
    assert out["groundingChoices"] is None and error in out["groundingChoicesError"]


def test_an_oversized_match_list_is_refused_not_half_parsed(monkeypatch):
    monkeypatch.setattr(acceptance, "_MATCHES_MAX_BYTES", 10)
    client = _client(
        {"proposal_id": "p1", "status": "pending", "matches_url": _MATCHES_URL},
        {_MATCHES_URL: json.dumps([_match("t")]).encode()},
    )
    out = _tool(client, "get_proposal")(proposal_id="p1", include_grounding_candidates=True)
    assert out["groundingChoices"] is None and "read limit" in out["groundingChoicesError"]


def test_a_proposal_without_matches_reports_none():
    out = _tool(_client(), "get_proposal")(proposal_id="p1", include_grounding_candidates=True)
    assert out["groundingChoices"] is None


# ── get_proposal: Turtle paging ─────────────────────────────────────────


def test_turtle_pages_follow_next_offset_to_the_end(monkeypatch):
    monkeypatch.setattr(acceptance, "_PROPOSAL_TURTLE_MAX_BYTES", 12)
    turtle = b"line-one .\nline-two .\nline-3 .\n"
    client = _client({"proposal_id": "p1", "status": "pending", "ontology_url": _ONTOLOGY_URL}, {_ONTOLOGY_URL: turtle})
    tool = _tool(client, "get_proposal")

    pages, offset = [], 0
    while True:
        out = tool(proposal_id="p1", turtle_offset=offset)
        pages.append(out["ontology_turtle"])
        if not out["ontologyTurtleTruncated"]:
            assert "ontologyTurtleNextOffset" not in out
            break
        offset = out["ontologyTurtleNextOffset"]

    assert "".join(pages).encode() == turtle
    reads = [c[2] for c in client.calls if c[0] == "download_presigned_prefix"]
    assert reads[0]["offset"] == 0 and reads[1]["offset"] == 11


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [({"turtle_offset": -1}, ">= 0"), ({"mapping_offset": 5}, "include_mapping")],
)
def test_bad_turtle_offsets_are_refused(kwargs, match):
    with pytest.raises(ValueError, match=match):
        _tool(_client(), "get_proposal")(proposal_id="p1", **kwargs)


# ── ValidateProposal tiers and competency questions ─────────────────────


def test_validate_proposal_passes_tiers_and_competency_questions():
    client = _client()
    out = _tool(client, "validate_proposal")(
        proposal_id="p1", tiers=["tier1_blocking"], competency_questions=["Which customers ordered in Q3?"]
    )
    assert out["report"]["passed"] is True
    kwargs = client.calls[0][2]
    assert kwargs["tiers"] == ["tier1_blocking"]
    assert kwargs["competency_questions"] == ["Which customers ordered in Q3?"]


def test_validate_proposal_omits_unset_options():
    client = _client()
    _tool(client, "validate_proposal")(proposal_id="p1")
    assert "tiers" not in client.calls[0][2] and "competency_questions" not in client.calls[0][2]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tiers": []},
        {"tiers": ["tier1_blocking"] * 11},
        {"competency_questions": [" "]},
        {"competency_questions": ["q" * 4097]},
    ],
)
def test_validate_proposal_refuses_out_of_contract_options(kwargs):
    client = _client()
    with pytest.raises(ValueError):
        _tool(client, "validate_proposal")(proposal_id="p1", **kwargs)
    assert client.calls == []
