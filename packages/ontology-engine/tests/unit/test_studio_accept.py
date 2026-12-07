# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Accepting a proposal open in the Ontology designer publishes its draft (replace mode)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from coa_common.constants import VOCAB_URI
from coa_ontology import dynamo_store, proposals
from coa_ontology.studio import changes, ops, rebase
from coa_ontology.studio import draft as store
from coa_ontology.versions import deploy, publish, registry, snapshot, storage
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rdflib import URIRef
from rdflib.namespace import SH

from .studio_fakes import (
    CUSTOMER,
    EMAIL,
    NS,
    ONTO,
    R2RML,
    SCHEME,
    TBOX,
    InlineThread,
    draft,
    lagging_reads,
    opened_draft,
    publish_base,
    seed_proposal,
    stored_row,
    stored_state,
)
from .test_versions_replace import CLIENT, CONTACT, REINDUCED_SHAPES, _reinduced_customer

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _no_source_ddl():
    """The sample mapping makes a publish build source DDL, which needs a source catalog."""
    with patch("coa_ontology.proposals._generate_schema_sql", return_value=None):
        yield


@pytest.fixture
def client(versions_aws):
    """A proposal open in the designer at revision 1 (Customer deleted) on top of v1."""
    store.clear_cache()
    app = FastAPI()
    app.include_router(proposals.router, prefix="/ontology/proposals")
    with (
        patch.object(proposals, "Thread", InlineThread),
        patch.object(deploy, "start_deployment", MagicMock(return_value="d-1")),
    ):
        opened_draft()
        changes.apply_change_set(NS, "p-1", [{"op": "delete_class", "iri": CUSTOMER}], 0, author="alice")
        yield TestClient(app)
    store.clear_cache()


def _accept(http, body: dict | None):
    return http.post(f"/ontology/proposals/p-1/accept?namespace={NS}", json=body)


def test_accept_publishes_the_reviewed_revision_as_the_whole_next_version(client):
    r = _accept(client, {"expectedRevision": 1, "deploy": False})
    assert r.status_code == 202, r.text
    row = stored_row()
    assert row["status"] == "accepted" and int(row["published_version"]) == 2
    diff = json.loads(storage.require_version_file(NS, 2, "diff.json"))
    assert CUSTOMER in diff["classes"]["removed"]
    assert CUSTOMER not in storage.require_version_file(NS, 2, "ontology.ttl")


def test_an_accept_right_after_an_edit_reads_the_revision_the_edit_made(client, versions_aws):
    """The review's: a plain read could still show the row before the edit, so the accept was a DraftConflict."""
    with lagging_reads(versions_aws.table):
        changes.apply_change_set(NS, "p-1", [{"op": "add_class", "label": "Late"}], 1, author="alice")  # 2
        r = _accept(client, {"expectedRevision": 2, "deploy": False})
    assert r.status_code == 202, r.text
    assert stored_row()["status"] == "accepted" and int(stored_row()["published_version"]) == 2


def test_accept_needs_the_revision_the_user_reviewed(client):
    missing = _accept(client, {"deploy": False})
    assert missing.status_code == 422 and missing.json()["detail"]["code"] == "ExpectedRevisionRequired"
    stale = _accept(client, {"expectedRevision": 0})
    assert stale.status_code == 409 and stale.json()["detail"] == {
        "code": "DraftConflict",
        "message": "Another change was applied first; the draft is now at revision 1.",
        "revision": 1,
    }
    assert stored_row()["status"] == "updated"
    assert registry.head_version(NS)["version"] == 1


VIEW_R2RML = f"""@prefix rr: <http://www.w3.org/ns/r2rml#> .
<{ONTO}TriplesMap_Row> a rr:TriplesMap ;
    rr:logicalTable [ rr:sqlQuery "SELECT FILE_READ('/etc/hostname') AS leaked" ] ;
    rr:subjectMap [ rr:template "r/{{id}}" ; rr:class <{CUSTOMER}> ] .
"""


def test_accept_checks_the_draft_for_a_view_not_the_proposals_own_mapping(client):
    """A draft opened before views were refused can be clean while its proposal still holds one."""
    real = proposals.proposal_turtle
    with patch.object(proposals, "proposal_turtle", side_effect=lambda item, ns: (real(item, ns)[0], VIEW_R2RML)):
        r = _accept(client, {"expectedRevision": 1, "deploy": False})
    assert r.status_code == 202, r.text
    assert stored_row()["status"] == "accepted" and int(stored_row()["published_version"]) == 2
    assert "sqlQuery" not in storage.require_version_file(NS, 2, "mappings.r2rml")


def test_accept_refuses_a_draft_that_holds_a_view(client):
    """The draft is what an accept of a proposal open in the designer publishes."""
    tbox_nt, _ = store.revision_text(NS, "p-1", 1)
    view_nt = snapshot.canonical_nt(snapshot.parse_turtle(VIEW_R2RML))
    with patch.object(store, "revision_text", return_value=(tbox_nt, view_nt)):
        r = _accept(client, {"expectedRevision": 1, "deploy": False})
    assert r.status_code == 422 and "rr:sqlQuery" in r.json()["detail"]
    # Refused before the flip: the proposal stays in review and nothing more was published.
    assert stored_row()["status"] == "updated"
    assert registry.head_version(NS)["version"] == 1


def test_accept_after_a_newer_version_requires_a_rebase(client):
    publish_base(proposal="p-other")
    r = _accept(client, {"expectedRevision": 1})
    assert r.status_code == 409
    assert r.json()["detail"] == {
        "code": "RebaseRequired",
        "message": "The draft was built on v1, but the newest version is v2; update it to the latest version first.",
        "baseVersion": 1,
        "headVersion": 2,
    }
    # Refused before the flip: the proposal stays in review and nothing more was published.
    assert stored_row()["status"] == "updated"
    assert registry.head_version(NS)["version"] == 2


def test_a_change_landing_after_the_check_loses_to_the_conditional_flip(client):
    real = dynamo_store.update_proposal

    def change_first(*args, **kwargs):
        if kwargs.get("status") == "accepting":
            changes.apply_change_set(NS, "p-1", [{"op": "add_class", "label": "Late"}], 1, author="bob")
        return real(*args, **kwargs)

    with patch.object(dynamo_store, "update_proposal", side_effect=change_first):
        r = _accept(client, {"expectedRevision": 1})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "DraftConflict" and r.json()["detail"]["revision"] == 2
    assert stored_row()["status"] == "updated" and stored_state().revision == 2
    assert registry.head_version(NS)["version"] == 1


def test_an_accept_that_loses_its_flip_to_another_accept_hears_that_the_draft_can_no_longer_change(client):
    """C4: the losing tab heard DraftConflict at the very revision it sent, as if another change had landed."""
    real = dynamo_store.update_proposal

    def other_accept_first(*args, **kwargs):
        if kwargs.get("status") == "accepting":
            real("p-1", namespace=NS, status="accepting")  # the other tab's flip lands first
        return real(*args, **kwargs)

    with patch.object(dynamo_store, "update_proposal", side_effect=other_accept_first):
        r = _accept(client, {"expectedRevision": 1})
    assert r.status_code == 409
    assert r.json()["detail"] == {
        "code": "ProposalNotEditable",
        "message": "The proposal is accepting; its draft can no longer change",
        "status": "accepting",
    }
    assert stored_row()["status"] == "accepting" and stored_state().revision == 1
    assert registry.head_version(NS)["version"] == 1  # this accept published nothing


def test_an_accept_that_loses_its_flip_to_a_cancel_hears_the_status_too(client):
    real = dynamo_store.update_proposal

    def cancel_first(*args, **kwargs):
        if kwargs.get("status") == "accepting":
            real("p-1", namespace=NS, status="cancelled")
        return real(*args, **kwargs)

    with patch.object(dynamo_store, "update_proposal", side_effect=cancel_first):
        r = _accept(client, {"expectedRevision": 1})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "ProposalNotEditable" and r.json()["detail"]["status"] == "cancelled"


def test_an_accept_that_read_no_draft_loses_to_an_open_that_landed_since(versions_aws):
    """The accept read no draft, so its flip needs there to be none still, or the Turtle would go out past the draft."""
    store.clear_cache()
    app = FastAPI()
    app.include_router(proposals.router, prefix="/ontology/proposals")
    publish_base()
    seed_proposal()
    real = dynamo_store.update_proposal

    def open_first(*args, **kwargs):
        if kwargs.get("status") == "accepting":
            store.open_draft(NS, "p-1", "bob")
        return real(*args, **kwargs)

    with (
        patch.object(proposals, "Thread", InlineThread),
        patch.object(dynamo_store, "update_proposal", side_effect=open_first),
    ):
        r = _accept(TestClient(app), {"deploy": False})
    store.clear_cache()
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "ExpectedRevisionRequired"
    assert stored_row()["status"] == "pending" and stored_state().revision == 0
    assert registry.head_version(NS)["version"] == 1


def test_a_proposal_without_a_status_is_still_accepted(versions_aws):
    """A row without ``status`` cannot be opened in the designer, so its flip takes no draft guard."""
    store.clear_cache()
    app = FastAPI()
    app.include_router(proposals.router, prefix="/ontology/proposals")
    publish_base()
    seed_proposal()
    dynamo_store._get_table().update_item(
        Key={"PK": dynamo_store._proposal_pk(NS, "p-1"), "SK": "META"},
        UpdateExpression="REMOVE #s",
        ExpressionAttributeNames={"#s": "status"},
    )
    with patch.object(proposals, "Thread", InlineThread):
        r = _accept(TestClient(app), {"deploy": False})
    store.clear_cache()
    assert r.status_code == 202, r.text
    assert registry.head_version(NS)["version"] == 2


def test_a_repeated_accept_is_idempotent_only_for_the_revision_that_was_accepted(client):
    """A tab announces a 202 as the publish of the revision it sent, so a stale one hears DraftConflict."""
    changes.apply_change_set(NS, "p-1", [{"op": "add_class", "label": "Late"}], 1, author="bob")
    assert _accept(client, {"expectedRevision": 2, "deploy": False}).status_code == 202
    assert stored_row()["status"] == "accepted"
    stale = _accept(client, {"expectedRevision": 1, "deploy": True})
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "DraftConflict" and stale.json()["detail"]["revision"] == 2
    missing = _accept(client, {"deploy": True})
    assert missing.status_code == 422 and missing.json()["detail"]["code"] == "ExpectedRevisionRequired"
    retried = _accept(client, {"expectedRevision": 2, "deploy": False})
    assert retried.status_code == 202 and retried.json() == {"proposal_id": "p-1", "status": "accepted"}
    assert registry.head_version(NS)["version"] == 2


def test_an_accept_in_progress_locks_the_draft_against_changes(client):
    class _NeverRuns(InlineThread):
        def start(self):
            pass

    with patch.object(proposals, "Thread", _NeverRuns):
        assert _accept(client, {"expectedRevision": 1}).status_code == 202
    assert stored_row()["status"] == "accepting"
    with pytest.raises(store.NotEditable):
        changes.apply_change_set(NS, "p-1", [{"op": "add_class", "label": "Late"}], 1, author="bob")
    again = _accept(client, {"expectedRevision": 1})
    assert again.status_code == 409 and again.json()["detail"] == "Accept already in progress for this proposal"


def test_a_publish_that_finds_a_newer_head_fails_the_accept_with_rebase_advice(client):
    stale = registry.head_version(NS)
    publish_base(proposal="p-other")  # v2 lands; the accept's own checks below still read v1
    with patch.object(registry, "head_version", return_value=stale):
        r = _accept(client, {"expectedRevision": 1})
    assert r.status_code == 202
    row = stored_row()
    assert row["status"] == "accept_failed" and "update the draft to the latest version" in row["accept_error"]
    # The client tells this failure from any other by the code on accept_progress.
    assert row["accept_progress"] == {"step": "publish", "state": "failed", "code": "RebaseRequired"}
    assert registry.get_version(NS, 3)["status"] == registry.PUBLISH_FAILED


def test_a_draft_rebased_after_a_failed_accept_is_accepted_again(client):
    stale = registry.head_version(NS)
    publish_base(proposal="p-other")
    with patch.object(registry, "head_version", return_value=stale):
        assert _accept(client, {"expectedRevision": 1}).status_code == 202
    assert stored_row()["status"] == "accept_failed"

    rebased = rebase.rebase(NS, "p-1", 1, [], author="alice")  # an accept_failed draft is editable
    assert stored_row()["status"] == "updated" and rebased["baseVersion"] == 2

    r = _accept(client, {"expectedRevision": rebased["revision"], "deploy": False})
    assert r.status_code == 202, r.text
    row = stored_row()
    assert row["status"] == "accepted" and int(row["published_version"]) == 4
    assert row["accept_progress"] == {"step": "publish", "state": "done"}
    assert CUSTOMER not in storage.require_version_file(NS, 4, "ontology.ttl")


def test_an_accept_that_a_deleted_source_fails_goes_through_once_the_designer_deletes_its_classes(versions_aws):
    """The remedy the publish error gives: open the failed proposal in the designer, delete the classes, accept."""
    store.clear_cache()
    app = FastAPI()
    app.include_router(proposals.router, prefix="/ontology/proposals")
    http = TestClient(app)
    datasource_id = URIRef(f"{VOCAB_URI}datasourceId")
    gone: set[str] = set()
    asked: list[set[str]] = []

    def lookup(datasource_ids, *, namespace):
        asked.append(set(datasource_ids))
        return sorted(set(datasource_ids) & gone)

    sourced = R2RML + (
        f'<{ONTO}TriplesMap_Customer> <{datasource_id}> "ds-gone" .\n'
        f'<{ONTO}TriplesMap_Order> <{datasource_id}> "ds-live" .\n'
    )
    with (
        patch.object(proposals, "Thread", InlineThread),
        patch("coa_ontology.induce_catalog.deleted_datasources", side_effect=lookup),
    ):
        assert publish_base(r2rml=sourced) == 1
        gone.add("ds-gone")  # the source of the customer table is deleted after v1
        seed_proposal()
        assert _accept(http, {"deploy": False}).status_code == 202
        failed = stored_row()
        assert failed["status"] == "accept_failed"
        assert failed["accept_error"].startswith(
            "Data source(s) ds-gone are deleted or being deleted from this namespace"
        )

        store.open_draft(NS, "p-1", "alice")  # a proposal whose accept failed can be opened
        changes.apply_change_set(NS, "p-1", [{"op": "delete_class", "iri": CUSTOMER}], 0, author="alice")
        r2rml = snapshot.parse_turtle(store.revision_text(NS, "p-1", 1)[1])
        assert {str(o) for o in r2rml.objects(None, datasource_id)} == {"ds-live"}
        assert not list(r2rml.objects(None, snapshot.RR.parentTriplesMap))  # the order's join into it went too

        assert _accept(http, {"expectedRevision": 1, "deploy": False}).status_code == 202
    store.clear_cache()
    row = stored_row()
    assert row["status"] == "accepted" and asked[-1] == {"ds-live"}
    assert "ds-gone" not in storage.require_version_file(NS, int(row["published_version"]), "mappings.r2rml")


def test_a_failed_accept_of_a_draft_is_retried_at_the_same_revision(client):
    real = publish.publish_version
    calls: list[int] = []

    def busy_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise publish.PublishBusyError("another publish is running")
        return real(*args, **kwargs)

    with patch.object(publish, "publish_version", side_effect=busy_once):
        assert _accept(client, {"expectedRevision": 1, "deploy": False}).status_code == 202
        failed = stored_row()
        assert failed["status"] == "accept_failed" and "another publish is running" in failed["accept_error"]
        assert failed["accept_progress"] == {"step": "publish", "state": "failed"}
        assert stored_state().revision == 1
        assert _accept(client, {"expectedRevision": 1, "deploy": False}).status_code == 202
    row = stored_row()
    assert row["status"] == "accepted" and int(row["published_version"]) == 2 and row["accept_error"] == ""


def test_the_conditional_flip_needs_the_expected_studio_revision(client):
    with pytest.raises(ValueError, match="expected_status"):
        dynamo_store.update_proposal("p-1", namespace=NS, status="accepting", expected_studio_revision=1)
    with pytest.raises(ClientError) as stale:
        dynamo_store.update_proposal(
            "p-1", namespace=NS, status="accepting", expected_status="updated", expected_studio_revision=0
        )
    assert stale.value.response["Error"]["Code"] == "ConditionalCheckFailedException"
    assert stored_row()["status"] == "updated"
    dynamo_store.update_proposal(
        "p-1", namespace=NS, status="accepting", expected_status="updated", expected_studio_revision=1
    )
    assert stored_row()["status"] == "accepting"


# ── An unedited draft of a re-induction publishes what a plain accept does ────

OTHER_NS = "22222222-3333-4444-5555-666666666666"


def _renamed_and_reinduced(namespace: str) -> None:
    """In ``namespace``: v1 the sample, v2 a designer accept that renamed Customer and its email attribute,
    and ``p-reinduce`` pending, a re-induction of the customer table that names the inducer's IRIs again."""

    def request(tbox: str, r2rml: str, **kwargs) -> publish.PublishRequest:
        return publish.PublishRequest(
            namespace=namespace,
            ontology_id=ONTO,
            ontology_turtle=tbox,
            r2rml_turtle=r2rml,
            source_proposal_id="p-earlier",
            created_by="alice",
            **kwargs,
        )

    assert publish.publish_version(request(TBOX, R2RML)) == 1
    renames = [
        {"op": "change_iri", "iri": CUSTOMER, "newIri": CLIENT},
        {"op": "change_iri", "iri": EMAIL, "newIri": CONTACT},
    ]
    renamed, _ = ops.apply_ops(draft(), ops.USER_OPS.validate_python(renames), SCHEME)
    tbox, r2rml = snapshot.canonical_nt(renamed.tbox), snapshot.canonical_nt(renamed.r2rml)
    assert publish.publish_version(request(tbox, r2rml, mode=publish.REPLACE, expected_parent_version=1)) == 2
    reinduced = _reinduced_customer()
    dynamo_store.create_proposal(
        proposal_id="p-reinduce",
        job_id="p-reinduce",
        namespace=namespace,
        ontology_id=ONTO,
        proposal_type="induction",
        ontology_turtle=reinduced.ontology_turtle,
        r2rml_turtle=reinduced.r2rml_turtle,
        source_type="STRUCTURED",
        metadata={"label": "Customers", "datasource_ids": [], "constraint_config": {"classes": []}},
    )


def _published_files(namespace: str, version: int) -> dict[str, str]:
    """Every file of the version but its manifest, which records who published it and when."""
    names = storage.read_manifest(namespace, version)["files"]
    return {name: storage.require_version_file(namespace, version, name) for name in names if name != "manifest.json"}


def test_an_unedited_draft_of_a_reinduction_publishes_the_shapes_a_plain_accept_does(versions_aws):
    """The proposal's compiled shapes name the inducer's IRIs; the version keeps the designer's renames of them.

    A plain accept renames the shapes as it renames the proposal. A designer accept publishes the draft, which
    holds the renamed terms already, so it needs the proposal's own Turtle to rename the shapes the same way;
    without it the shapes about the renamed class are pruned as shapes about terms the draft does not have.
    """
    store.clear_cache()
    app = FastAPI()
    app.include_router(proposals.router, prefix="/ontology/proposals")
    with (
        patch.object(proposals, "Thread", InlineThread),
        patch("coa_ontology.validation.shapes.config.ConstraintConfig", side_effect=lambda **kw: kw),
        patch("coa_ontology.validation.shapes.config.compile_to_shacl", return_value=REINDUCED_SHAPES),
    ):
        http = TestClient(app)
        for namespace in (NS, OTHER_NS):
            _renamed_and_reinduced(namespace)
        plain = http.post(f"/ontology/proposals/p-reinduce/accept?namespace={OTHER_NS}", json={"deploy": False})
        store.open_draft(NS, "p-reinduce", "alice")
        designer = http.post(
            f"/ontology/proposals/p-reinduce/accept?namespace={NS}", json={"expectedRevision": 0, "deploy": False}
        )
    store.clear_cache()

    assert plain.status_code == designer.status_code == 202, (plain.text, designer.text)
    assert stored_row("p-reinduce")["status"] == "accepted" and int(stored_row("p-reinduce")["published_version"]) == 3
    shapes = snapshot.parse_turtle(storage.require_version_file(NS, 3, "shapes.ttl"))
    assert set(shapes.objects(URIRef(f"{ONTO}CustomerShape"), SH.targetClass)) == {URIRef(CLIENT)}
    assert _published_files(NS, 3) == _published_files(OTHER_NS, 3)
