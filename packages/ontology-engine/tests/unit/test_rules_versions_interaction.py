# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Rules published from the Rules page and ontology versions share ``latest/``.

Deploying a version replaces only the three VKG files there, so the published
rules stay applied and an older version never brings old rules back. Deleting
the namespace's last ontology, which also empties the VKG files, clears the
rules and records why, so the Rules page can say so.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES
from coa_ontology import dynamo_store, rules_store
from coa_ontology.catalog.routers import ontologies
from coa_ontology.versions import registry, storage
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

NS = "ns-1"
ONTO = "https://example.com/onto"
OTHER = "https://example.com/other"
EMIT = "coa_ontology.versions.deploy.emit_ontology_deployed"
RULES = {ONTOLOGY_ARTIFACT_SHACL: "# constraints from the Rules page\n", ONTOLOGY_ARTIFACT_SHACL_RULES: "# rules\n"}


class _InlineThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target, self._args, self._kwargs = target, args, kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


def _key(name: str) -> str:
    return f"ontologies/{NS}/latest/{name}"


def _publish_rules(aws) -> None:
    for name, body in RULES.items():
        aws.s3.put_object(
            Bucket=aws.bucket,
            Key=_key(name),
            Body=body.encode(),
            Metadata={rules_store._PUBLISHED_BY: rules_store._PUBLISHED_BY_RULES},
        )


def _rules_in_latest() -> dict[str, str | None]:
    return {name: storage.read_latest(NS, name) for name in RULES}


def _snapshot(version: int, ontology_id: str, marker: str) -> None:
    registry.reserve_next_version(
        NS, ontology_id=ontology_id, source="PROPOSAL", source_proposal_id=f"p{version}", created_by="a"
    )
    files = {
        "ontology.ttl": f"# {marker}\n",
        "vkg/ontology.ttl": f"# vkg {marker}\n",
        "mappings.r2rml": f"# r2rml {marker}\n",
        # A version's own compiled shapes stay in the snapshot; serve never reads them.
        "shapes.ttl": f"# shapes {marker}\n",
    }
    storage.write_snapshot(NS, version, files, json.dumps({"files": {n: {} for n in files}}))
    registry.mark_published(NS, version, files={}, diff_summary={}, source_proposals=[])


def _deploy(version: int) -> None:
    storage.publish_to_latest(NS, version)
    registry.set_active(NS, version=version, deployment_id=f"d{version}", deployed_by="a")


def _delete(ontology_id: str, graph=None):
    app = FastAPI()
    app.include_router(ontologies.router, prefix="/ontologies")
    graph = graph or MagicMock()
    graph.get_ontology_by_uri.return_value = {"uri": ontology_id}
    vector = MagicMock()
    vector.list_searchable_entity_uris.return_value = []
    with (
        patch.object(ontologies, "_stores", return_value=(graph, vector)),
        patch.object(ontologies, "Thread", _InlineThread),
        patch(EMIT),
    ):
        return TestClient(app).delete("/ontologies/", params={"namespace": NS, "ontology_id": ontology_id})


def _register(ontology_id: str, ontology_type: str = "induced") -> None:
    dynamo_store.put_ontology_registry(NS, ontology_id, {"uri": ontology_id, "ontology_type": ontology_type})


def test_deploying_versions_keeps_the_published_rules_applied(versions_aws):
    _snapshot(1, ONTO, "v1")
    _deploy(1)
    _publish_rules(versions_aws)
    _snapshot(2, ONTO, "v2")

    _deploy(2)
    assert storage.read_latest(NS, "ontology.ttl") == "# vkg v2\n"
    assert _rules_in_latest() == RULES

    # Rolling back to v1 neither drops nor replaces the rules published since.
    _deploy(1)
    assert storage.read_latest(NS, "ontology.ttl") == "# vkg v1\n"
    assert _rules_in_latest() == RULES
    assert storage.read_latest(NS, "shapes.ttl") is None
    assert rules_store.published_rules_state(NS) == {"publishedOutsideRules": False, "ontologyRemoved": False}


def test_deleting_the_last_ontology_after_a_deploy_clears_the_rules_and_says_why(versions_aws):
    _register(ONTO)
    _snapshot(1, ONTO, "v1")
    _deploy(1)
    _publish_rules(versions_aws)

    assert _delete(ONTO).status_code == 202

    assert dynamo_store.get_ontology_registry(NS, ONTO) is None
    assert storage.read_latest(NS, "ontology.ttl") is None
    assert _rules_in_latest() == dict.fromkeys(RULES, rules_store._EMPTY_RULES_ARTIFACT)
    assert rules_store.published_rules_state(NS)["ontologyRemoved"] is True


def test_deleting_one_of_two_ontologies_keeps_the_rules(versions_aws):
    _register(ONTO)
    _register(OTHER, ontology_type="foundational")
    _snapshot(1, ONTO, "v1")
    _deploy(1)
    _publish_rules(versions_aws)

    assert _delete(ONTO).status_code == 202

    assert dynamo_store.get_ontology_registry(NS, ONTO) is None
    assert _rules_in_latest() == RULES
    assert rules_store.published_rules_state(NS)["ontologyRemoved"] is False


def test_a_failed_delete_keeps_the_rules(versions_aws):
    _register(ONTO)
    _snapshot(1, ONTO, "v1")
    _deploy(1)
    _publish_rules(versions_aws)
    graph = MagicMock()
    graph.delete_ontology.side_effect = RuntimeError("Neptune down")

    assert _delete(ONTO, graph=graph).status_code == 202

    assert dynamo_store.get_ontology_registry(NS, ONTO)["delete_error"].startswith("Graph delete failed")
    assert _rules_in_latest() == RULES
