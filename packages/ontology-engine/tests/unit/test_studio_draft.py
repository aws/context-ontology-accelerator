# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from coa_common.constants import IMPORT_VOCAB_URI
from coa_ontology import dynamo_store, proposals
from coa_ontology.studio import draft as store
from coa_ontology.studio.ops import parse_nt
from coa_ontology.versions import publish, snapshot
from fastapi import HTTPException
from rdflib import OWL, RDF, URIRef

from .studio_fakes import (
    CUSTOMER,
    NS,
    ONTO,
    PROPOSAL_TBOX,
    SCHEME,
    SHIPMENT,
    lagging_reads,
    opened_draft,
    publish_base,
    seed_proposal,
    stored_row,
    stored_state,
)

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _env(versions_aws):
    store.clear_cache()
    with patch("coa_ontology.proposals._generate_schema_sql", return_value=None):
        yield versions_aws
    store.clear_cache()


def _accept_would_publish(base: int | None) -> tuple[str, str]:
    """Canonical text of the ontology and mapping a plain accept of ``p-1`` onto ``base`` publishes."""
    req = proposals.publish_request_for(dynamo_store.get_proposal_by_id("p-1", namespace=NS), NS, "p-1", ONTO, "alice")
    tbox, r2rml = publish.union_candidate(req, base)
    return snapshot.canonical_nt(tbox), snapshot.canonical_nt(r2rml)


@contextlib.contextmanager
def _first_update_reported_lost(table):
    """The first ``update_item`` is applied, yet its caller sees a failed condition (botocore retried it)."""
    real_update = table.update_item
    calls = []

    def applied_then_failed(**kwargs):
        result = real_update(**kwargs)
        if not calls:
            calls.append(1)
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": "retried"}}, "UpdateItem"
            )
        return result

    with patch.object(table, "update_item", side_effect=applied_then_failed):
        yield


def _claim(start: int = 1) -> int:
    return store.claim_and_write(NS, "p-1", start, {"kind": "change"}, "", "")


def _commit(expected: int, revision: int, **kwargs) -> None:
    store.commit(
        NS,
        "p-1",
        expected=expected,
        revision=revision,
        applied=(revision,),
        redo=(),
        counts_={"classes": 7},
        author="bob",
        **kwargs,
    )


def test_keys_live_under_the_proposals_prefix():
    assert store.revision_key(NS, "p-1", 7, "ontology.nt") == f"proposals/{NS}/p-1/studio/rev-000007/ontology.nt"
    assert store.record_key(NS, "p-1", 7) == f"proposals/{NS}/p-1/studio/ops/000007.json"
    with pytest.raises(ValueError):
        store.revision_key(NS, "../x", 1, "ontology.nt")
    with pytest.raises(ValueError):
        store.revision_key(NS, "p-1", 1, "shapes.nt")


def test_open_builds_revision_zero_as_the_union_accept_would():
    publish_base()
    seed_proposal()
    state = store.open_draft(NS, "p-1", "alice")
    assert (state.revision, state.base_version, state.ontology_id, state.style) == (0, 1, ONTO, "structured")
    assert state.applied == () and state.redo == ()
    assert state.counts == {"classes": 6, "objectProperties": 1, "datatypeProperties": 2, "triplesMaps": 2}
    assert stored_state() == state
    tbox_nt, r2rml_nt = store.revision_text(NS, "p-1", 0)
    tbox = parse_nt(tbox_nt)
    assert (URIRef(SHIPMENT), RDF.type, OWL.Class) in tbox and (URIRef(CUSTOMER), RDF.type, OWL.Class) in tbox
    assert (tbox_nt, r2rml_nt) == _accept_would_publish(1)
    record = store.get_record(NS, "p-1", 0)
    assert record["kind"] == "open" and record["baseVersion"] == 1 and record["revision"] == 0
    assert stored_row()["status"] == "pending"


def test_an_unstructured_proposal_opens_in_the_document_style():
    publish_base()
    seed_proposal(source_type="UNSTRUCTURED")
    state = store.open_draft(NS, "p-1", "alice")
    assert state.style == "document"
    assert store.scheme(NS, state).style == "document"


def test_scheme_follows_the_states_ontology_and_style():
    state = opened_draft()
    assert store.scheme(NS, state) == SCHEME


def test_open_is_idempotent():
    publish_base()
    seed_proposal()
    first = store.open_draft(NS, "p-1", "alice")
    again = store.open_draft(NS, "p-1", "bob")
    assert again == first
    assert store._get(store.record_key(NS, "p-1", 1)) is None


@pytest.mark.parametrize("status", ["accepting", "accepted", "rejected", "cancelled"])
def test_opening_again_returns_the_draft_whatever_the_proposals_status(status):
    first = opened_draft()
    dynamo_store.update_proposal("p-1", namespace=NS, status=status)
    assert store.open_draft(NS, "p-1", "bob") == first
    assert stored_row()["status"] == status


def test_open_on_a_brand_new_namespace_has_no_base():
    seed_proposal()
    state = store.open_draft(NS, "p-1", "alice")
    assert state.base_version is None
    assert store.head_version(NS) is None


def test_the_open_record_gives_its_line_as_a_code():
    seed_proposal()
    store.open_draft(NS, "p-1", "alice")
    record = store.get_record(NS, "p-1", 0)
    assert record["summary"] == ["Opened the draft on no version"]
    assert record["summaryMessages"] == [{"code": "OPENED_DRAFT_NO_VERSION", "params": {}}]


def test_open_in_a_legacy_namespace_captures_v1_first():
    seed_proposal()
    captured = []

    def capture_v1(namespace, ontology_id):
        if not captured:  # publish_version calls bootstrap_if_needed again
            captured.append((namespace, ontology_id))
            publish_base()

    with patch.object(publish, "bootstrap_if_needed", side_effect=capture_v1):
        state = store.open_draft(NS, "p-1", "alice")
    assert captured == [(NS, ONTO)]
    assert state.base_version == 1
    assert store.head_version(NS) == 1


@pytest.mark.parametrize("status", ["accepting", "accepted", "rejected", "cancelled"])
def test_open_refuses_a_proposal_that_cannot_change(status):
    seed_proposal(status=status)
    with pytest.raises(store.NotEditable):
        store.open_draft(NS, "p-1", "alice")


def test_open_unknown_proposal():
    with pytest.raises(store.ProposalNotFound):
        store.open_draft(NS, "nope", "alice")


def test_open_refuses_a_proposal_that_carries_an_import_directive():
    # Only an upload binds a class to a graph source; the draft would keep the directive and bind nothing.
    publish_base()
    seed_proposal(turtle=PROPOSAL_TBOX + f'<{SHIPMENT}> <{IMPORT_VOCAB_URI}dataSourceName> "support-graph" .\n')
    with pytest.raises(store.StudioError, match="cannot be merged onto v1: A proposal cannot carry coa_import:"):
        store.open_draft(NS, "p-1", "alice")
    assert store.state_of(stored_row()) is None


def test_merged_base_is_the_head_and_what_a_plain_accept_publishes():
    publish_base()
    seed_proposal()
    item = store.get_proposal(NS, "p-1", hydrate_turtle=True)
    base, candidate = store.merged_base(NS, "p-1", item, ontology_id=ONTO, created_by="alice")
    assert base == 1
    assert (snapshot.canonical_nt(candidate.tbox), snapshot.canonical_nt(candidate.r2rml)) == _accept_would_publish(1)


def test_merged_base_refuses_a_namespace_that_publishes_another_ontology():
    publish_base()
    seed_proposal()
    item = store.get_proposal(NS, "p-1", hydrate_turtle=True)
    with pytest.raises(store.StudioError, match="publishes versions of ontology"):
        store.merged_base(NS, "p-1", item, ontology_id=f"{ONTO[:-1]}-other#", created_by="alice")


def test_merged_base_refuses_a_proposal_with_no_ontology():
    publish_base()
    seed_proposal()
    item = store.get_proposal(NS, "p-1", hydrate_turtle=True)
    with (
        patch.object(proposals, "proposal_turtle", return_value=("", "")),
        pytest.raises(store.StudioError, match="no ontology"),
    ):
        store.merged_base(NS, "p-1", item, ontology_id=ONTO, created_by="alice")


def test_merged_base_reports_a_proposal_that_cannot_be_merged():
    publish_base()
    seed_proposal()
    item = store.get_proposal(NS, "p-1", hydrate_turtle=True)
    unmergeable = snapshot.SnapshotValidationError("two labels for one class")
    with (
        patch.object(publish, "union_candidate", side_effect=unmergeable),
        pytest.raises(store.StudioError, match="cannot be merged onto v1: two labels for one class"),
    ):
        store.merged_base(NS, "p-1", item, ontology_id=ONTO, created_by="alice")


def test_a_taken_revision_number_is_skipped():
    store._put(store.record_key(NS, "p-1", 0), "{}", "application/json")
    n = store.claim_and_write(NS, "p-1", 0, {"kind": "open"}, "", "")
    assert n == 1
    assert store.get_record(NS, "p-1", 1)["revision"] == 1


def test_claiming_gives_up_when_every_number_in_reach_is_taken():
    for n in range(store.MAX_CLAIM_ATTEMPTS):
        store._put(store.record_key(NS, "p-1", n), "{}", "application/json")
    with pytest.raises(store.StudioError, match="Could not claim"):
        store.claim_and_write(NS, "p-1", 0, {"kind": "open"}, "", "")
    assert store._get(store.revision_key(NS, "p-1", store.MAX_CLAIM_ATTEMPTS, "ontology.nt")) is None


def test_discarding_frees_the_number_only_after_its_files_are_gone(versions_aws):
    n = store.claim_and_write(NS, "p-1", 0, {"kind": "change"}, "loser-tbox", "loser-r2rml")
    real_delete = versions_aws.s3.delete_object
    reclaimed = []

    def delete_then_let_another_writer_claim(**kwargs):
        result = real_delete(**kwargs)
        if kwargs["Key"] == store.record_key(NS, "p-1", n) and not reclaimed:  # the number is free from here on
            reclaimed.append(store.claim_and_write(NS, "p-1", n, {"kind": "change"}, "winner-tbox", "winner-r2rml"))
        return result

    with patch.object(versions_aws.s3, "delete_object", side_effect=delete_then_let_another_writer_claim):
        store.discard(NS, "p-1", n)
    assert reclaimed == [n]
    assert store._get(store.revision_key(NS, "p-1", n, "ontology.nt")) == "winner-tbox"
    assert store._get(store.revision_key(NS, "p-1", n, "r2rml.nt")) == "winner-r2rml"


def test_a_cached_revision_survives_its_files_until_the_cache_is_cleared():
    opened_draft()
    first = store.load_revision(NS, "p-1", 0)
    assert store.load_revision(NS, "p-1", 0) is first
    store.discard(NS, "p-1", 0)
    assert store.load_revision(NS, "p-1", 0) is first
    store.clear_cache()
    with pytest.raises(store.StudioStateError, match="revision 0 are missing"):
        store.load_revision(NS, "p-1", 0)
    with pytest.raises(store.StudioStateError, match="revision 0 is missing"):
        store.get_record(NS, "p-1", 0)


def test_a_lost_open_race_returns_the_winner():
    publish_base()
    seed_proposal()
    winner = store.open_draft(NS, "p-1", "alice")
    store.clear_cache()
    real_get = store.get_proposal
    calls = []

    def stale_then_real(*args, **kwargs):
        item = real_get(*args, **kwargs)
        if not calls:
            calls.append(1)
            item = {k: v for k, v in item.items() if k != "studio"}  # this opener read before the winner wrote
        return item

    with patch.object(store, "get_proposal", side_effect=stale_then_real):
        assert store.open_draft(NS, "p-1", "bob") == winner
    assert store._get(store.record_key(NS, "p-1", 1)) is None  # the loser's claim was discarded
    assert store._get(store.revision_key(NS, "p-1", 1, "ontology.nt")) is None
    assert winner.opened_by == "alice" and stored_state() == winner
    assert store.revision_text(NS, "p-1", winner.revision) == _accept_would_publish(1)


PARCEL = f"{ONTO}Parcel"
EDITED_TBOX = PROPOSAL_TBOX + f"<{PARCEL}> a <{OWL.Class}> .\n"


def _edit_the_proposal() -> None:
    """Save an edit of the proposal's Turtle through the proposal update route, which gives it a new ``revision_id``."""
    request = proposals.UpdateProposalRequest(proposal_id="p-1", ontology_turtle=EDITED_TBOX)
    assert proposals.update_proposal(request, namespace=NS) == {"proposal_id": "p-1", "status": "updated"}


def test_an_edit_that_lands_while_the_draft_is_built_is_in_the_draft():
    """The open read the proposal before the edit; its save fails on ``revision_id``, and it builds again."""
    publish_base()
    seed_proposal()
    real_claim = store.claim_and_write
    claims: list[int] = []

    def edit_then_claim(*args, **kwargs):
        if not claims:
            _edit_the_proposal()
        claims.append(real_claim(*args, **kwargs))
        return claims[-1]

    with patch.object(store, "claim_and_write", side_effect=edit_then_claim):
        state = store.open_draft(NS, "p-1", "alice")
    assert claims == [0, 0]  # the first build's claim was discarded, so the second claimed 0 again
    assert state.revision == 0 and stored_state() == state
    tbox_nt, r2rml_nt = store.revision_text(NS, "p-1", 0)
    assert (URIRef(PARCEL), RDF.type, OWL.Class) in parse_nt(tbox_nt)
    assert (tbox_nt, r2rml_nt) == _accept_would_publish(1)
    assert store._get(store.record_key(NS, "p-1", 1)) is None
    assert stored_row()["status"] == "updated"  # the edit's; opening changes no status


def test_an_open_that_loses_to_an_edit_every_time_gives_up():
    publish_base()
    seed_proposal()
    real_claim = store.claim_and_write
    claims: list[int] = []

    def edit_then_claim(*args, **kwargs):
        _edit_the_proposal()
        claims.append(real_claim(*args, **kwargs))
        return claims[-1]

    with (
        patch.object(store, "claim_and_write", side_effect=edit_then_claim),
        pytest.raises(store.StudioError) as raised,
    ):
        store.open_draft(NS, "p-1", "alice")
    assert raised.value.detail() == {
        "code": "StudioConflict",
        "message": "The proposal was edited while its draft was being built; open it again",
    }
    assert claims == [0] * store.MAX_OPEN_ATTEMPTS
    assert "studio" not in stored_row()
    for key in (store.record_key(NS, "p-1", 0), store.revision_key(NS, "p-1", 0, "ontology.nt")):
        assert store._get(key) is None  # every claim was discarded


def test_an_open_after_an_edit_builds_on_the_edit():
    publish_base()
    seed_proposal()
    _edit_the_proposal()
    assert stored_row()["revision_id"]
    state = store.open_draft(NS, "p-1", "alice")
    assert state.revision == 0 and stored_state() == state
    assert (URIRef(PARCEL), RDF.type, OWL.Class) in parse_nt(store.revision_text(NS, "p-1", 0)[0])
    assert store.revision_text(NS, "p-1", 0) == _accept_would_publish(1)


def test_a_retried_open_that_had_already_landed_keeps_its_draft(versions_aws):
    publish_base()
    seed_proposal()
    with _first_update_reported_lost(versions_aws.table):
        state = store.open_draft(NS, "p-1", "alice")
    assert state == stored_state() and state.revision == 0
    assert store.revision_text(NS, "p-1", 0) == _accept_would_publish(1)
    assert store.get_record(NS, "p-1", 0)["kind"] == "open"


def test_a_retried_open_that_had_already_landed_keeps_its_files_when_reads_lag(versions_aws):
    """The swarm review's: a plain read after the lost condition showed no draft, so the open deleted its files."""
    publish_base()
    seed_proposal()
    with lagging_reads(versions_aws.table), _first_update_reported_lost(versions_aws.table):
        state = store.open_draft(NS, "p-1", "alice")
    assert state == stored_state() and state.revision == 0
    assert store.revision_text(NS, "p-1", 0) == _accept_would_publish(1)
    assert store.get_record(NS, "p-1", 0)["kind"] == "open"


def test_require_state_wants_an_open_draft_and_optionally_an_editable_proposal():
    seed_proposal()
    with pytest.raises(store.NotOpen):
        store.require_state(stored_row(), editable=False)
    publish_base()
    store.open_draft(NS, "p-1", "alice")
    assert store.require_state(stored_row(), editable=True) == stored_state()
    dynamo_store.update_proposal("p-1", namespace=NS, status="accepted")
    assert store.require_state(stored_row(), editable=False) == stored_state()
    with pytest.raises(store.NotEditable) as raised:
        store.require_state(stored_row(), editable=True)
    assert raised.value.detail()["status"] == "accepted"


def test_commit_makes_the_claimed_revision_current():
    opened_draft()
    n = _claim()
    _commit(0, n)
    state = stored_state()
    assert (state.revision, state.applied, state.redo, state.counts) == (1, (1,), (), {"classes": 7})
    assert (state.updated_by, state.opened_by, state.base_version) == ("bob", "alice", 1)
    assert stored_row()["status"] == "updated"
    assert store.get_record(NS, "p-1", 1)["revision"] == 1


def test_a_retried_commit_that_had_already_landed_keeps_its_revision(versions_aws):
    opened_draft()
    n = store.claim_and_write(NS, "p-1", 1, {"kind": "change"}, *store.revision_text(NS, "p-1", 0))
    with _first_update_reported_lost(versions_aws.table):
        _commit(0, n)
    assert stored_state().revision == n
    assert store.load_revision(NS, "p-1", n).tbox_nt == store.revision_text(NS, "p-1", 0)[0]
    assert store.get_record(NS, "p-1", n)["kind"] == "change"


def test_a_retried_commit_that_had_already_landed_is_not_a_conflict_when_reads_lag(versions_aws):
    """The review's: a plain read after the failed condition can still show the old revision."""
    opened_draft()
    n = store.claim_and_write(NS, "p-1", 1, {"kind": "change"}, *store.revision_text(NS, "p-1", 0))
    with lagging_reads(versions_aws.table), _first_update_reported_lost(versions_aws.table):
        _commit(0, n)
    assert stored_state().revision == n


@contextlib.contextmanager
def _first_update_held(table: Any, meanwhile: Callable[[], Any] | None = None) -> Iterator[list[dict[str, Any]]]:
    """The first ``update_item`` meets a transaction that holds its row (a designer's first message checks the
    proposal's row in one, a proposal's deletion deletes it in one), and DynamoDB refuses it; the next goes through.
    ``meanwhile`` is what that transaction did, done before the refusal."""
    real_update, calls = table.update_item, []

    def held_once(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if len(calls) == 1:
            if meanwhile is not None:
                meanwhile()
            raise ClientError({"Error": {"Code": "TransactionConflictException", "Message": "busy"}}, "UpdateItem")
        return real_update(**kwargs)

    with patch.object(table, "update_item", side_effect=held_once), patch.object(dynamo_store, "_sleep"):
        yield calls


def test_commit_tries_again_while_a_transaction_holds_the_proposal_row(versions_aws: Any) -> None:
    opened_draft()
    n = _claim()
    with _first_update_held(versions_aws.table) as calls:
        _commit(0, n)
    assert len(calls) == 2 and calls[0] == calls[1]  # sent again with its condition
    assert stored_state().revision == n


def test_open_tries_again_while_a_transaction_holds_the_proposal_row(versions_aws: Any) -> None:
    publish_base()
    seed_proposal()
    with _first_update_held(versions_aws.table) as calls:
        state = store.open_draft(NS, "p-1", "alice")
    assert len(calls) == 2 and calls[0] == calls[1]
    assert stored_state() == state


def test_update_proposal_tries_again_while_a_transaction_holds_the_proposal_row(versions_aws: Any) -> None:
    seed_proposal()
    with _first_update_held(versions_aws.table) as calls:
        dynamo_store.update_proposal("p-1", namespace=NS, status="accepted", expected_status="pending")
    assert len(calls) == 2 and calls[0] == calls[1]
    assert stored_row()["status"] == "accepted"


def _partition(proposal_id: str = "p-1") -> list[str]:
    """The sort keys left in the proposal's partition."""
    items = dynamo_store._get_table().query(
        KeyConditionExpression="PK = :pk",
        ExpressionAttributeValues={":pk": dynamo_store._proposal_pk(NS, proposal_id)},
        ConsistentRead=True,
    )["Items"]
    return sorted(i["SK"] for i in items)


def _deleted() -> None:
    dynamo_store.delete_proposal(NS, "p-1")


def test_update_proposal_held_by_the_proposal_s_deletion_does_not_make_the_row_again(versions_aws: Any) -> None:
    """The write met the transaction that deleted the proposal: sent again, it fails its condition rather than
    leave a row with only the fields it sets."""
    seed_proposal()
    with (
        _first_update_held(versions_aws.table, meanwhile=_deleted) as calls,
        pytest.raises(ClientError) as raised,
    ):
        dynamo_store.update_proposal("p-1", namespace=NS, status="rejected", reject_reason="Not this one")
    assert len(calls) == 2
    assert raised.value.response["Error"]["Code"] == "ConditionalCheckFailedException"
    assert _partition() == []


def test_reject_of_a_proposal_deleted_meanwhile_says_it_is_not_found(versions_aws: Any) -> None:
    seed_proposal()
    with _first_update_held(versions_aws.table, meanwhile=_deleted):
        rejected = proposals.reject_proposals(proposals.RejectRequest(proposal_ids=["p-1"], reason="no"), namespace=NS)
    assert rejected == [{"proposal_id": "p-1", "error": "not found"}]
    assert _partition() == []


def test_cancel_of_a_proposal_deleted_meanwhile_is_not_found(versions_aws: Any) -> None:
    seed_proposal()
    with _first_update_held(versions_aws.table, meanwhile=_deleted), pytest.raises(HTTPException) as raised:
        proposals.cancel_proposal("p-1", namespace=NS)
    assert raised.value.status_code == 404
    assert _partition() == []


def test_commit_held_by_the_proposal_s_deletion_finds_it_gone(versions_aws: Any) -> None:
    opened_draft()
    n = _claim()
    with _first_update_held(versions_aws.table, meanwhile=_deleted), pytest.raises(store.ProposalNotFound):
        _commit(0, n)
    assert _partition() == []


def test_open_held_by_the_proposal_s_deletion_finds_it_gone(versions_aws: Any) -> None:
    publish_base()
    seed_proposal()
    with _first_update_held(versions_aws.table, meanwhile=_deleted), pytest.raises(store.ProposalNotFound):
        store.open_draft(NS, "p-1", "alice")
    assert _partition() == []


def test_a_failed_accept_of_a_proposal_deleted_meanwhile_records_nothing(
    versions_aws: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Its row is gone, not accepted: nothing is written, and the log says so."""
    with caplog.at_level(logging.WARNING, logger="proposals.accept"):
        proposals._accept_fail("p-1", NS, "Publish failed", step="publish")
    assert _partition() == []
    assert "was deleted" in caplog.text and "already accepted" not in caplog.text


def test_a_failed_accept_whose_proposal_cannot_be_read_again_records_nothing_and_does_not_raise(
    versions_aws: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A late failure of an accepted proposal, and DynamoDB unreachable when its row is read again: the worker logs
    it and writes nothing, rather than raise out of its failure handling."""
    seed_proposal(status="accepted")
    unreachable = EndpointConnectionError(endpoint_url="https://dynamodb")
    with (
        patch.object(proposals, "_read_again", side_effect=unreachable) as read_again,
        caplog.at_level(logging.WARNING, logger="proposals.accept"),
    ):
        proposals._accept_fail("p-1", NS, "Publish failed", step="publish")
    row = stored_row()
    assert row["status"] == "accepted" and "accept_error" not in row and "accept_progress" not in row
    read_again.assert_called_once()
    assert "could not be read again" in caplog.text and "already accepted" not in caplog.text


def test_commit_moves_the_base_only_for_a_rebase():
    opened_draft()
    _commit(0, _claim(), base_version=5)
    assert stored_state().base_version == 1
    _commit(1, _claim(2), base_version=5, rebased=True)
    assert stored_state().base_version == 5


def test_a_lost_commit_names_the_current_revision_and_leaves_its_claim_as_a_gap():
    opened_draft()
    text = store.revision_text(NS, "p-1", 0)
    first, second = (store.claim_and_write(NS, "p-1", 1, {"kind": "change"}, *text) for _ in range(2))
    assert (first, second) == (1, 2)  # two writers both read revision 0
    _commit(0, first)
    with pytest.raises(store.DraftConflict) as raised:
        _commit(0, second)
    assert raised.value.detail() == {
        "code": "DraftConflict",
        "message": "Another change was applied first; the draft is now at revision 1.",
        "revision": 1,
    }
    assert stored_state().revision == first
    assert store.load_revision(NS, "p-1", first).tbox_nt == text[0]  # the current revision is untouched
    for name in ("ontology.nt", "r2rml.nt"):  # the loser's revision stays: nothing walks to it, nothing deletes it
        assert store._get(store.revision_key(NS, "p-1", second, name)) is not None
    assert store.get_record(NS, "p-1", second)["revision"] == second


def test_commit_refuses_a_proposal_that_left_review():
    opened_draft()
    n = _claim()
    dynamo_store.update_proposal("p-1", namespace=NS, status="accepting")
    with pytest.raises(store.NotEditable):
        _commit(0, n)
    assert store.get_record(NS, "p-1", n)["revision"] == n
    assert stored_state().revision == 0 and stored_row()["status"] == "accepting"
    assert store.load_revision(NS, "p-1", 0).number == 0


def test_commit_without_an_open_draft_is_not_open():
    seed_proposal()
    n = _claim(0)
    with pytest.raises(store.NotOpen):
        _commit(0, n)
    assert store.get_record(NS, "p-1", n)["revision"] == n
