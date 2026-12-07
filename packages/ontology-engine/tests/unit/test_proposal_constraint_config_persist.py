# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Steward-reviewed constraint config + pasted rules TTL must PERSIST on the proposal.

Before this change only *induction* ever wrote a ``constraint_config`` artifact:
``POST /proposals/update`` accepted no config field, so a steward's edits (toggled
constraints, edited enum values, pasted SHACL rules) lived only in React state and
were silently dropped — accept then re-compiled the original induced config.

These tests pin the write side (``update_proposal``) of the Steward-review-only
gate: persisting the reviewed config to the proposal's own ``constraints`` S3
artifact is NOT enforcing. Publication of the SHACL runtime artifacts
(``latest/*_shacl.ttl``) happens ONLY via ``rules_store.publish`` after a
human reviews the Rules store — accept itself no longer publishes SHACL (the
accept-time writer ``_compile_and_persist_shacl`` was removed (single publisher); see
test_s3_persistence.TestAcceptDoesNotPublishShacl).
"""

from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.unit

_PREFIX = "https://example.org/ind#"

_VALID_RULE_TTL = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <https://example.org/ind#> .
ex:PolicyPastedShape a sh:NodeShape ;
    sh:targetClass ex:Policy ;
    sh:sparql [ sh:message "premium must not exceed cap" ;
        sh:select "SELECT $this ?value WHERE { $this ex:premium ?value . FILTER (?value > 1000) }" ] .
"""


def _config_dict(prop: str = "effectiveDate") -> dict:
    """A minimal but valid ConstraintConfig payload."""
    return {
        "classes": [
            {
                "class_uri": _PREFIX + "Policy",
                "class_name": "Policy",
                "constraints": [
                    {
                        "property_path": _PREFIX + prop,
                        "property_name": prop,
                        "constraint_type": "temporal",
                        "enabled": True,
                        "params": {"other_property": _PREFIX + "expirationDate", "operator": "lessThan"},
                        "source": "llm_inferred",
                        "description": "effective before expiration",
                    }
                ],
            }
        ]
    }


def _stub_store(monkeypatch, *, stored_meta: dict | None = None):
    """Stub the proposal store; return the captured writes."""
    from coa_ontology import proposals

    captured: dict = {"constraints": None, "update": {}}

    monkeypatch.setattr(
        proposals.dynamo_store,
        "get_proposal_by_id",
        lambda pid, namespace="default", hydrate_turtle=True: {
            "proposal_id": pid,
            "status": "pending",
            "metadata": stored_meta if stored_meta is not None else {},
        },
    )
    monkeypatch.setattr(
        proposals.dynamo_store,
        "put_proposal_constraints",
        lambda namespace, pid, payload: (
            captured.__setitem__("constraints", payload) or f"proposals/{namespace}/{pid}/latest/constraints.json"
        ),
    )

    def _capture_update(proposal_id, namespace="default", **fields):
        captured["update"].update(fields)

    monkeypatch.setattr(proposals.dynamo_store, "update_proposal", _capture_update)
    return proposals, captured


class TestUpdatePersistsConstraintConfig:
    """``POST /proposals/update`` writes the reviewed config to the S3 artifact."""

    def test_reviewed_config_written_to_s3_artifact(self, monkeypatch):
        proposals, captured = _stub_store(monkeypatch)

        body = proposals.UpdateProposalRequest(proposal_id="p1", constraint_config=_config_dict())
        resp = proposals.update_proposal(body, namespace="ns")

        assert resp == {"proposal_id": "p1", "status": "updated"}
        stored = json.loads(captured["constraints"])
        assert stored["classes"][0]["class_name"] == "Policy"
        # Flag-driven hydration must be switched on, and the bulky config must NOT
        # be written inline into the DynamoDB item.
        assert captured["update"]["metadata"]["has_constraint_config"] is True
        assert "constraint_config" not in captured["update"]["metadata"]

    def test_pasted_rules_turtle_stored_as_sibling_key(self, monkeypatch):
        proposals, captured = _stub_store(monkeypatch)

        body = proposals.UpdateProposalRequest(
            proposal_id="p1",
            constraint_config=_config_dict(),
            custom_rules_turtle=_VALID_RULE_TTL,
        )
        proposals.update_proposal(body, namespace="ns")

        stored = json.loads(captured["constraints"])
        assert "PolicyPastedShape" in stored["custom_rules_turtle"]
        # Sibling key, NOT a ConstraintConfig field — the model must still load it.
        from coa_ontology.validation.shapes.config import ConstraintConfig

        assert ConstraintConfig(**stored).classes[0].class_name == "Policy"

    def test_invalid_config_rejected_422(self, monkeypatch):
        from fastapi import HTTPException

        proposals, captured = _stub_store(monkeypatch)

        body = proposals.UpdateProposalRequest(proposal_id="p1", constraint_config={"classes": "not-a-list"})
        with pytest.raises(HTTPException) as exc:
            proposals.update_proposal(body, namespace="ns")
        assert exc.value.status_code == 422
        assert captured["constraints"] is None  # nothing persisted

    def test_invalid_pasted_rule_rejected_422_not_swallowed(self, monkeypatch):
        """A bad paste must fail at the WRITE boundary, where the steward sees it.

        Accept-time persistence is best-effort (errors swallowed so a bad paste
        can't strand an accept), so if the write path also swallowed it the
        steward would get silence and no published rule.
        """
        from fastapi import HTTPException

        proposals, captured = _stub_store(monkeypatch)

        body = proposals.UpdateProposalRequest(
            proposal_id="p1",
            constraint_config=_config_dict(),
            custom_rules_turtle="this is not turtle @@@",
        )
        with pytest.raises(HTTPException) as exc:
            proposals.update_proposal(body, namespace="ns")
        assert exc.value.status_code == 422
        assert captured["constraints"] is None

    def test_paste_alone_carries_forward_stored_config(self, monkeypatch):
        """Sending only a paste must not wipe the already-stored config."""
        proposals, captured = _stub_store(
            monkeypatch, stored_meta={"constraint_config": _config_dict(), "has_constraint_config": True}
        )

        body = proposals.UpdateProposalRequest(proposal_id="p1", custom_rules_turtle=_VALID_RULE_TTL)
        proposals.update_proposal(body, namespace="ns")

        stored = json.loads(captured["constraints"])
        assert stored["classes"][0]["class_name"] == "Policy"  # preserved
        assert "PolicyPastedShape" in stored["custom_rules_turtle"]

    def test_config_update_preserves_existing_paste(self, monkeypatch):
        """Editing the config without resending the paste keeps the paste."""
        cfg = _config_dict()
        cfg["custom_rules_turtle"] = _VALID_RULE_TTL
        proposals, captured = _stub_store(
            monkeypatch, stored_meta={"constraint_config": cfg, "has_constraint_config": True}
        )

        body = proposals.UpdateProposalRequest(proposal_id="p1", constraint_config=_config_dict("filedDate"))
        proposals.update_proposal(body, namespace="ns")

        stored = json.loads(captured["constraints"])
        assert stored["classes"][0]["constraints"][0]["property_name"] == "filedDate"
        assert "PolicyPastedShape" in stored["custom_rules_turtle"]

    def test_no_fields_at_all_still_400(self, monkeypatch):
        from fastapi import HTTPException

        proposals, _ = _stub_store(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            proposals.update_proposal(proposals.UpdateProposalRequest(proposal_id="p1"), namespace="ns")
        assert exc.value.status_code == 400


# NOTE: the former TestAcceptPublishesPastedRules and
# TestMergeReadsEveryAcceptedProposalPastTheCap classes were removed with the
# accept-time SHACL writer (``_compile_and_persist_shacl``). Accept no longer
# compiles/publishes ``latest/*_shacl.ttl`` — that is the sole responsibility of
# ``rules_store.publish`` after steward review. Coverage that accept writes NO
# SHACL artifact now lives in
# test_s3_persistence.TestAcceptDoesNotPublishShacl. Steward-authored paste
# persistence (``update_proposal`` → proposal ``constraints`` artifact) remains
# covered by TestUpdatePersistsConstraintConfig above, and the compiler's
# custom_turtle/custom_rules handling by test_shacl_compiler / the config suite.
