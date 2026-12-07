# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``POST /proposals/{id}/compile-constraints`` previews BOTH SHACL artifacts.

The endpoint used to compile only the constraints artifact, so a steward had no
way to see (or author) the rules artifact. It now returns ``shapes_turtle``
(-> ``constraints_shacl.ttl``) AND ``rules_turtle`` (-> ``rules_shacl.ttl``),
making the constraint<->rule independence visible before accept.

Preview-only: nothing here reaches S3 or the query path.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

_PREFIX = "https://example.org/ind#"

_VALID_RULE_TTL = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <https://example.org/ind#> .
ex:PolicyPastedShape a sh:NodeShape ;
    sh:targetClass ex:Policy ;
    sh:sparql [ sh:message "premium cap" ;
        sh:select "SELECT $this ?value WHERE { $this ex:premium ?value . FILTER (?value > 1000) }" ] .
"""

_VALID_CONSTRAINT_TTL = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ex: <https://example.org/ind#> .
ex:PastedConstraintShape a sh:NodeShape ;
    sh:targetClass ex:Policy ;
    sh:property [ sh:path ex:premium ; sh:minExclusive 0 ] .
"""


def _config_dict() -> dict:
    return {
        "classes": [
            {
                "class_uri": _PREFIX + "Policy",
                "class_name": "Policy",
                "constraints": [
                    {
                        "property_path": _PREFIX + "effectiveDate",
                        "property_name": "effectiveDate",
                        "constraint_type": "temporal",
                        "enabled": True,
                        "params": {"other_property": _PREFIX + "expirationDate", "operator": "lessThan"},
                        "source": "llm_inferred",
                        "description": "effective before expiration",
                    },
                    {
                        "property_path": _PREFIX + "status",
                        "property_name": "status",
                        "constraint_type": "enum",
                        "enabled": True,
                        "params": {"allowed_values": ["ACTIVE", "EXPIRED"]},
                        "source": "llm_inferred",
                        "description": "status set",
                    },
                ],
            }
        ]
    }


@pytest.fixture
def proposals(monkeypatch):
    from coa_ontology import proposals as mod

    monkeypatch.setattr(
        mod.dynamo_store,
        "get_proposal_by_id",
        lambda pid, namespace="default", hydrate_turtle=True: {
            "proposal_id": pid,
            "status": "pending",
            "ontology_id": _PREFIX,
            "metadata": {},
        },
    )
    return mod


class TestCompileConstraintsBothArtifacts:
    def test_returns_both_artifacts(self, proposals):
        body = proposals.CompileConstraintsRequest(constraint_config=_config_dict())
        out = proposals.compile_constraints("p1", body, namespace="ns")

        assert set(out) == {"proposal_id", "shapes_turtle", "rules_turtle"}
        # enum -> sh:in lands in CONSTRAINTS; temporal -> sh:sparql in RULES.
        assert "in" in out["shapes_turtle"] and "ACTIVE" in out["shapes_turtle"]
        assert "sparql" in out["rules_turtle"].lower()
        # Independence: the temporal rule must NOT appear in the constraints file.
        assert "sparql" not in out["shapes_turtle"].lower()

    def test_each_paste_routes_to_its_own_artifact(self, proposals):
        body = proposals.CompileConstraintsRequest(
            constraint_config=_config_dict(),
            custom_turtle=_VALID_CONSTRAINT_TTL,
            custom_rules_turtle=_VALID_RULE_TTL,
        )
        out = proposals.compile_constraints("p1", body, namespace="ns")

        assert "PastedConstraintShape" in out["shapes_turtle"]
        assert "PastedConstraintShape" not in out["rules_turtle"]
        assert "PolicyPastedShape" in out["rules_turtle"]
        assert "PolicyPastedShape" not in out["shapes_turtle"]

    def test_bad_rule_paste_400_names_the_artifact(self, proposals):
        from fastapi import HTTPException

        body = proposals.CompileConstraintsRequest(
            constraint_config=_config_dict(), custom_rules_turtle="not turtle @@@"
        )
        with pytest.raises(HTTPException) as exc:
            proposals.compile_constraints("p1", body, namespace="ns")
        assert exc.value.status_code == 400
        assert "rules" in str(exc.value.detail).lower()

    def test_bad_config_still_400(self, proposals):
        from fastapi import HTTPException

        body = proposals.CompileConstraintsRequest(constraint_config={"classes": "nope"})
        with pytest.raises(HTTPException) as exc:
            proposals.compile_constraints("p1", body, namespace="ns")
        assert exc.value.status_code == 400

    def test_rules_turtle_empty_when_nothing_to_compile(self, proposals):
        """No structured rule and no paste -> empty string, not an error."""
        cfg = {
            "classes": [
                {
                    "class_uri": _PREFIX + "Policy",
                    "class_name": "Policy",
                    "constraints": [
                        {
                            "property_path": _PREFIX + "premium",
                            "property_name": "premium",
                            "constraint_type": "required",
                            "enabled": True,
                            "params": {},
                            "source": "db_constraint",
                            "description": "required",
                        }
                    ],
                }
            ]
        }
        out = proposals.compile_constraints(
            "p1", proposals.CompileConstraintsRequest(constraint_config=cfg), namespace="ns"
        )
        assert out["rules_turtle"] == ""
        assert out["shapes_turtle"].strip()

    def test_back_compat_shapes_turtle_key_retained(self, proposals):
        """Existing clients read ``shapes_turtle``; it must keep that exact name."""
        out = proposals.compile_constraints(
            "p1", proposals.CompileConstraintsRequest(constraint_config=_config_dict()), namespace="ns"
        )
        assert isinstance(out["shapes_turtle"], str) and out["shapes_turtle"].strip()

    def test_missing_proposal_404(self, proposals, monkeypatch):
        from fastapi import HTTPException

        monkeypatch.setattr(
            proposals.dynamo_store, "get_proposal_by_id", lambda pid, namespace="default", hydrate_turtle=True: None
        )
        with pytest.raises(HTTPException) as exc:
            proposals.compile_constraints(
                "missing", proposals.CompileConstraintsRequest(constraint_config=_config_dict()), namespace="ns"
            )
        assert exc.value.status_code == 404
