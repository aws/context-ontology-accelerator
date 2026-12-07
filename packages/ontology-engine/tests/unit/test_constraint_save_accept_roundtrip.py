# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""End-to-end round trip: steward Save → persisted artifact → accept publishes it.

The per-layer tests each mock their neighbour, so they cannot catch a CONTRACT
mismatch between the layers — the exact failure mode where the UI "saves", the
store writes, and accept still compiles the ORIGINAL induced config because it
read a different key than the writer wrote.

This test drives the real ``update_proposal`` handler and the real accept-time
compile against ONE shared fake store, so the write key and the read key must
agree. Layers exercised:

  1. ``UpdateProposalRequest`` (what the TS ``saveConstraintConfig`` PUTs)
  2. ``update_proposal`` — validation + S3 artifact write + metadata flag
  3. ``get_proposal_by_id`` hydration (the shape ProposalDetail reads back)
  4. accept-time ``compile_rules_to_shacl`` — what lands in rules_shacl.ttl
"""

from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.unit

_RULE = """@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <http://ex/> .
ex:HighValueShape a sh:NodeShape ;
    sh:targetClass ex:Claim ;
    sh:rule [ a sh:SPARQLRule ;
        sh:construct "CONSTRUCT { $this ex:band \\"HIGH\\" } WHERE { $this ex:amount ?a . FILTER (?a > 100) }" ] .
"""

_SHAPES = """@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <http://ex/> .
ex:ClaimIdShape a sh:NodeShape ;
    sh:targetClass ex:Claim ;
    sh:property [ sh:path ex:claim_id ; sh:minCount 1 ] .
"""


_CONFIG = {
    "classes": [
        {
            "class_uri": "http://ex/Claim",
            "class_name": "Claim",
            "constraints": [
                {
                    "property_path": "http://ex/amount",
                    "property_name": "amount",
                    "constraint_type": "positive",
                    "enabled": True,
                    "params": {},
                    "source": "db_constraint",
                    "description": "amount must be positive",
                }
            ],
        }
    ]
}


class _FakeStore:
    """One shared store so the writer and the reader must agree on the key."""

    def __init__(self, status: str = "pending") -> None:
        self.s3: dict[str, str] = {}
        self.item: dict = {"proposal_id": "p1", "status": status, "metadata": {}}

    # --- write side (exercised by update_proposal) ---
    def get_proposal_by_id(self, proposal_id, namespace=None):
        item = json.loads(json.dumps(self.item))
        # Mirror the real hydration: constraint_config is rehydrated from S3 only
        # when the metadata flag is set.
        if item["metadata"].get("has_constraint_config"):
            raw = self.s3.get("constraints")
            if raw:
                item["metadata"]["constraint_config"] = json.loads(raw)
        return item

    def put_proposal_constraints(self, namespace, proposal_id, constraint_config_json):
        self.s3["constraints"] = constraint_config_json
        return "s3://bucket/constraints.json"

    def _put_artifact_s3(self, namespace, proposal_id, kind, body):
        self.s3[kind] = body
        return f"s3://bucket/{kind}"

    def _get_artifact_s3(self, namespace, proposal_id, kind):
        return self.s3.get(kind)

    def _proposal_s3_key(self, namespace, proposal_id, kind):
        return f"key/{kind}"

    def update_proposal(self, proposal_id, namespace=None, **fields):
        """Mirror dynamo_store.update_proposal(proposal_id, namespace=..., **fields)."""
        md = fields.pop("metadata", None)
        if md is not None:
            self.item["metadata"] = md
        self.item.update(fields)
        return None


def _save(store, *, config=None, rules=None, shapes=None, status_ok=True):
    """Drive the real update_proposal handler the way the TS client does."""
    from coa_ontology import proposals as mod

    body = mod.UpdateProposalRequest(
        proposal_id="p1",
        constraint_config=config,
        custom_rules_turtle=rules,
        custom_turtle=shapes,
    )
    orig = mod.dynamo_store
    mod.dynamo_store = store  # type: ignore[assignment]
    try:
        return mod.update_proposal(body, namespace="ns")
    finally:
        mod.dynamo_store = orig  # type: ignore[assignment]


class TestSaveThenAcceptRoundTrip:
    def test_saved_rule_reaches_the_compiled_rules_artifact(self):
        """The whole point: what the steward pasted must end up in rules_shacl.ttl."""
        from coa_ontology.validation.shapes.config import ConstraintConfig, compile_rules_to_shacl

        store = _FakeStore()
        _save(store, config=_CONFIG, rules=_RULE)

        # (a) the write actually happened, under the key the reader uses
        assert "constraints" in store.s3
        assert store.item["metadata"].get("has_constraint_config") is True

        # (b) read back through the same hydration path the UI uses
        hydrated = store.get_proposal_by_id("p1")["metadata"]["constraint_config"]
        assert hydrated["custom_rules_turtle"].strip() == _RULE.strip()

        # (c) accept-time compile — ConstraintConfig must tolerate the sibling key
        cfg = ConstraintConfig(**hydrated)
        rules_ttl = compile_rules_to_shacl(cfg, "http://ex/", custom_rules_turtle=hydrated["custom_rules_turtle"])
        assert "sh:rule" in rules_ttl
        assert "HighValueShape" in rules_ttl

    def test_structured_edits_survive_the_round_trip(self):
        """The pre-existing bug: steward toggles were discarded."""
        from coa_ontology.validation.shapes.config import ConstraintConfig

        store = _FakeStore()
        edited = json.loads(json.dumps(_CONFIG))
        edited["classes"][0]["constraints"][0]["enabled"] = False
        _save(store, config=edited)

        hydrated = store.get_proposal_by_id("p1")["metadata"]["constraint_config"]
        cfg = ConstraintConfig(**hydrated)
        assert cfg.classes[0].constraints[0].enabled is False

    def test_rules_only_save_without_structured_config(self):
        """A rules-only review must not require any structured constraint."""
        store = _FakeStore()
        _save(store, rules=_RULE)
        hydrated = store.get_proposal_by_id("p1")["metadata"]["constraint_config"]
        assert hydrated["custom_rules_turtle"].strip() == _RULE.strip()

    def test_saving_config_preserves_an_existing_rules_paste(self):
        """Editing toggles must not silently wipe a previously saved paste."""
        store = _FakeStore()
        _save(store, rules=_RULE)
        _save(store, config=_CONFIG)  # no rules in this request
        hydrated = store.get_proposal_by_id("p1")["metadata"]["constraint_config"]
        assert hydrated["custom_rules_turtle"].strip() == _RULE.strip()

    def test_invalid_paste_is_rejected_before_persisting(self):
        """A bad paste must 422 and leave NO artifact behind."""
        from fastapi import HTTPException

        store = _FakeStore()
        with pytest.raises(HTTPException) as ei:
            _save(store, rules="@prefix sh: <http://www.w3.org/ns/shacl#> . this is not turtle {{{")
        assert ei.value.status_code == 422
        assert "constraints" not in store.s3

    def test_accepted_proposal_cannot_be_mutated(self):
        """Backend guard behind the disabled UI Save button (409, not cosmetic)."""
        from fastapi import HTTPException

        store = _FakeStore(status="accepted")
        with pytest.raises(HTTPException) as ei:
            _save(store, config=_CONFIG, rules=_RULE)
        assert ei.value.status_code == 409
        assert "constraints" not in store.s3


class TestConstraintsPasteSymmetry:
    """A pasted SHAPES TTL must survive the SAME chain as a pasted RULES TTL.

    The two boxes look identical to a steward, so an asymmetry here is a silent
    data-loss trap: the shapes paste previewed correctly and was then dropped at
    accept, while the rules paste survived.
    """

    def test_shapes_paste_is_persisted_and_hydrated(self):
        store = _FakeStore()
        _save(store, config=_CONFIG, shapes=_SHAPES)

        hydrated = store.get_proposal_by_id("p1")["metadata"]["constraint_config"]
        assert hydrated["custom_turtle"].strip() == _SHAPES.strip()

    def test_shapes_paste_reaches_the_compiled_constraints_artifact(self):
        """The link: paste -> store -> serve-side artifact."""
        from coa_ontology.validation.shapes.config import ConstraintConfig, compile_to_shacl

        store = _FakeStore()
        _save(store, config=_CONFIG, shapes=_SHAPES)
        hydrated = store.get_proposal_by_id("p1")["metadata"]["constraint_config"]

        cfg = ConstraintConfig(**hydrated)
        shapes_ttl = compile_to_shacl(cfg, "http://ex/", custom_turtle=hydrated["custom_turtle"])
        assert "ClaimIdShape" in shapes_ttl
        # and the generated half is still there — the paste APPENDS, never replaces
        assert "sh:NodeShape" in shapes_ttl

    def test_shapes_only_save_without_structured_config(self):
        store = _FakeStore()
        _save(store, shapes=_SHAPES)
        hydrated = store.get_proposal_by_id("p1")["metadata"]["constraint_config"]
        assert hydrated["custom_turtle"].strip() == _SHAPES.strip()

    def test_both_pastes_coexist_independently(self):
        """Saving one must never clobber the other — they are separate artifacts."""
        store = _FakeStore()
        _save(store, config=_CONFIG, shapes=_SHAPES, rules=_RULE)
        hydrated = store.get_proposal_by_id("p1")["metadata"]["constraint_config"]
        assert hydrated["custom_turtle"].strip() == _SHAPES.strip()
        assert hydrated["custom_rules_turtle"].strip() == _RULE.strip()

        # a later shapes-only save must preserve the rules paste
        _save(store, shapes=_SHAPES + "\n")
        hydrated = store.get_proposal_by_id("p1")["metadata"]["constraint_config"]
        assert hydrated["custom_rules_turtle"].strip() == _RULE.strip()

    def test_malformed_shapes_paste_is_rejected_before_persisting(self):
        """Parity with the rules path: 422 now, not a broken published artifact."""
        from fastapi import HTTPException

        store = _FakeStore()
        with pytest.raises(HTTPException) as ei:
            _save(store, config=_CONFIG, shapes="@prefix sh: <http://x#> . not turtle {{{")
        assert ei.value.status_code == 422
        assert "constraints" not in store.s3

    def test_accept_merge_publishes_the_shapes_paste(self):
        """Guards the compiler merge that originally dropped custom_turtle.

        This exercises ``compile_to_shacl``'s collect-then-compile shape directly
        (the same compiler ``rules_store.publish`` uses); accept itself no longer
        publishes SHACL.
        """
        from coa_ontology.validation.shapes.config import ConstraintConfig, compile_to_shacl

        cfg_dict = json.loads(json.dumps(_CONFIG))
        cfg_dict["custom_turtle"] = _SHAPES
        custom_shapes = [cfg_dict["custom_turtle"].strip()]

        ttl = compile_to_shacl(
            ConstraintConfig(**cfg_dict),
            "http://ex/",
            custom_turtle="\n\n".join(custom_shapes) if custom_shapes else None,
        )
        assert "ClaimIdShape" in ttl
