# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The designer chat's turn lease, chat row and event files."""

from __future__ import annotations

import contextlib
import time
from typing import Any
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from coa_ontology import dynamo_store, governed_visibility
from coa_ontology.studio import chat_store as chat
from coa_ontology.studio import draft as store

from .studio_fakes import NS

pytestmark = [pytest.mark.unit]
P = "p-1"


@pytest.fixture(autouse=True)
def _aws(versions_aws):
    # The proposal's row: a chat row is created only beside it (``_create_row``).
    versions_aws.table.put_item(Item={"PK": dynamo_store._proposal_pk(NS, P), "SK": "META"})
    return versions_aws


def _start(text: str = "Add a parent", author: str = "alice"):
    return chat.start_turn(NS, P, author=author, text=text, selection=[])


def _stale_lease(turn_id: str) -> None:
    """Age the turn lease past ``STALE_SECONDS``, as a worker that died leaves it."""
    old = int(time.time()) - chat.STALE_SECONDS - 5
    dynamo_store._get_table().put_item(Item={**chat._lock_key(NS, P), "turn_id": turn_id, "heartbeat_ts": old})


def test_one_live_turn_per_proposal_and_a_stale_lease_can_be_taken():
    assert chat.acquire_turn_lock(NS, P, "t-1")
    assert not chat.acquire_turn_lock(NS, P, "t-2")
    assert chat.turn_lock_holder(NS, P) == "t-1"
    assert chat.acquire_turn_lock(NS, "p-2", "t-3")  # another proposal has its own lease
    assert chat.heartbeat(NS, P, "t-1") and not chat.heartbeat(NS, P, "t-2")
    _stale_lease("t-1")
    assert chat.turn_lock_holder(NS, P) is None
    assert chat.acquire_turn_lock(NS, P, "t-2")
    chat.release_turn_lock(NS, P, "t-1")  # not the holder: a no-op
    assert chat.turn_lock_holder(NS, P) == "t-2"
    chat.release_turn_lock(NS, P, "t-2")
    assert chat.turn_lock_holder(NS, P) is None


def test_start_turn_writes_the_user_message_and_marks_the_turn_running():
    selection = [{"iri": "http://e/o#Customer", "label": "Customer", "kind": "class"}]
    log, memory = chat.start_turn(NS, P, author="alice", text="고객에 상위 클래스를 추가해줘", selection=selection)
    assert memory == {"summary": "", "recent": []}
    assert [e["type"] for e in log.events] == ["user_message"]
    first = log.events[0]
    assert (first["seq"], first["turnId"], first["text"], first["author"]) == (
        1,
        log.turn_id,
        "고객에 상위 클래스를 추가해줘",
        "alice",
    )
    assert first["selection"] == selection
    assert chat.read_events(NS, P, log.turn_id) == log.events
    row = chat.get_chat(NS, P)
    assert row is not None
    assert (row["last_seq"], row["active_turn"]) == (1, log.turn_id)
    assert row["turns"][log.turn_id]["status"] == chat.RUNNING
    assert chat.turn_lock_holder(NS, P) == log.turn_id


def test_appends_keep_seq_order_across_turns():
    log, _ = _start()
    log.append("thinking", text="Let me look")
    log.append("answer", text="Done")
    log.finish(chat.COMPLETED)
    second, _ = _start("Next")
    assert second.events[0]["seq"] == 5  # user_message, thinking, answer, turn_ended, then this one
    assert [e["seq"] for e in chat.read_events(NS, P, log.turn_id)] == [1, 2, 3, 4]
    assert chat.get_chat(NS, P)["last_seq"] == 5


def test_an_append_after_the_turn_was_swept_raises_turn_lost():
    log, _ = _start()
    _stale_lease(log.turn_id)
    assert chat.sweep_stalled(NS, P)
    with pytest.raises(chat.TurnLost):
        log.append("thinking", text="still here")
    with pytest.raises(chat.TurnLost):
        log.finish(chat.COMPLETED)


def test_finish_turn_ends_it_stores_memory_and_frees_the_lease():
    log, _ = _start()
    memory = {"summary": "s", "recent": [{"role": "user", "text": "Add a parent"}]}
    log.finish(chat.LIMITED, message="Tool budget reached", memory=memory)
    row = chat.get_chat(NS, P)
    assert "active_turn" not in row and row["memory"] == memory
    turn = row["turns"][log.turn_id]
    assert turn["status"] == chat.LIMITED and turn["ended_at"] and turn["last_seq"] == 2
    assert chat.read_events(NS, P, log.turn_id)[-1] == {
        **log.events[-1],
        "type": "turn_ended",
        "status": chat.LIMITED,
        "message": "Tool budget reached",
    }
    assert chat.turn_lock_holder(NS, P) is None


def test_finish_keeps_the_waiting_messages_in_an_item_of_their_own_with_the_memory() -> None:
    """The chat row is one DynamoDB item; the older messages a turn could not fold yet go to another, in the same
    transaction as the memory, and leave it when none wait."""
    waiting = [{"role": "user", "text": "Which metrics break?", "metricsHidden": False}]
    log, _ = _start()
    log.finish(chat.COMPLETED, memory={"summary": "", "recent": [], "unfolded": waiting})
    assert "unfolded" not in chat.get_chat(NS, P)["memory"]
    assert chat.load_memory(NS, P) == {"summary": "", "recent": [], "unfolded": waiting}
    log, memory = _start("again")
    assert memory["unfolded"] == waiting  # a turn begins from both items
    log.finish(chat.COMPLETED, memory={"summary": "s", "recent": []})
    assert chat.load_memory(NS, P) == {"summary": "s", "recent": []}
    assert dynamo_store._get_table().get_item(Key=chat._unfolded_key(NS, P)).get("Item") is None


def test_finish_keeps_waiting_messages_whole_that_would_not_fit_in_the_chat_row() -> None:
    """300 turns of long author ids fill much of the chat row's 400 KB: waiting messages, each within its length,
    would not fit beside them, and go whole to their own item."""
    log, _ = _start()
    row = chat.get_chat(NS, P)
    entry = {"status": chat.COMPLETED, "author": "a" * 650, "started_at": "2026-12-01T00:00:00+00:00"}
    turns = {f"t-{n:03}": {**entry, "first_seq": n, "last_seq": n, "ended_at": entry["started_at"]} for n in range(299)}
    dynamo_store._get_table().update_item(
        Key=chat._chat_key(NS, P),
        UpdateExpression="SET turns = :t",
        ExpressionAttributeValues={":t": {**turns, log.turn_id: row["turns"][log.turn_id]}},
    )
    waiting = [
        {"role": r, "text": "😀" * (4000 if r == "user" else 8000), "metricsHidden": False}
        for _ in range(5)
        for r in ("user", "assistant")
    ]
    # The premise: their text and the author ids alone are past the item's 409,600 bytes.
    assert sum(len(m["text"].encode()) for m in waiting) + 300 * len(entry["author"]) > 409_600
    log.finish(chat.COMPLETED, memory={"summary": "", "recent": [], "unfolded": waiting})
    assert chat.load_memory(NS, P)["unfolded"] == waiting
    assert chat.get_chat(NS, P)["turns"][log.turn_id]["status"] == chat.COMPLETED


def test_finish_of_a_lost_turn_changes_neither_the_memory_nor_the_waiting_messages() -> None:
    waiting = [{"role": "user", "text": "Which metrics break?", "metricsHidden": False}]
    log, _ = _start()
    log.finish(chat.COMPLETED, memory={"summary": "", "recent": [], "unfolded": waiting})
    log, _ = _start("again")
    _stale_lease(log.turn_id)
    chat.sweep_stalled(NS, P)
    with pytest.raises(chat.TurnLost):
        log.finish(chat.COMPLETED, memory={"summary": "s", "recent": []})
    assert chat.load_memory(NS, P) == {"summary": "", "recent": [], "unfolded": waiting}


_WAITING = [{"role": "user", "text": "Which metrics break?", "metricsHidden": False}]


def _cancelled(*reasons: str) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": "TransactionCanceledException", "Message": "cancelled"},
            "CancellationReasons": [{"Code": r} for r in reasons],
        },
        "TransactWriteItems",
    )


def test_start_turn_that_cannot_read_the_memory_leaves_no_turn_running() -> None:
    """The memory is read before the turn is committed, so a failed read frees the lease and starts nothing."""
    throttled = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "GetItem")
    with patch.object(chat, "load_memory", side_effect=throttled), pytest.raises(ClientError):
        _start()
    row = chat.get_chat(NS, P) or {}
    assert chat.turn_lock_holder(NS, P) is None and "active_turn" not in row and not row.get("turns")


def test_finish_tries_a_throttled_transaction_again() -> None:
    """botocore does not retry a transaction DynamoDB cancelled for throttling."""
    log, _ = _start()
    client = dynamo_store._get_table().meta.client
    real, calls = client.transact_write_items, []

    def throttled_once(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if len(calls) == 1:
            raise _cancelled("ThrottlingError", "None")
        return real(**kwargs)

    with patch.object(client, "transact_write_items", side_effect=throttled_once), patch.object(dynamo_store, "_sleep"):
        log.finish(chat.COMPLETED, memory={"summary": "", "recent": [], "unfolded": _WAITING})
    assert len(calls) == 2 and chat.load_memory(NS, P)["unfolded"] == _WAITING


def test_finish_writes_only_the_chat_row_when_no_message_waits_or_waited() -> None:
    log, _ = _start()
    client = dynamo_store._get_table().meta.client
    with patch.object(client, "transact_write_items", side_effect=AssertionError("no transaction")):
        log.finish(chat.COMPLETED, memory={"summary": "s", "recent": []})
    assert chat.load_memory(NS, P) == {"summary": "s", "recent": []}


@pytest.mark.parametrize("write", ["sweep", "start"])
def test_sweep_stalled_and_start_turn_try_again_while_a_turn_s_last_transaction_holds_the_row(write: str) -> None:
    log, _ = _start()
    _stale_lease(log.turn_id)
    table = dynamo_store._get_table()
    real, calls = table.update_item, []

    def conflict_once(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if len(calls) == 1:
            raise ClientError({"Error": {"Code": "TransactionConflictException", "Message": "busy"}}, "UpdateItem")
        return real(**kwargs)

    with patch.object(table, "update_item", side_effect=conflict_once), patch.object(dynamo_store, "_sleep"):
        if write == "sweep":
            assert chat.sweep_stalled(NS, P)
        else:
            chat.sweep_stalled(NS, P)
            calls.clear()
            _start("again")
    assert len(calls) >= 2


def test_delete_proposal_leaves_no_waiting_messages_of_a_turn_that_ends_meanwhile() -> None:
    """The deletion lists the partition's rows, then deletes them: a turn that ends in between may not leave its
    waiting messages behind under a proposal that is gone."""
    log, _ = _start()
    table = dynamo_store._get_table()
    real = table.query

    def query_then_finish(**kwargs: Any) -> Any:
        page = real(**kwargs)
        with contextlib.suppress(chat.TurnLost):
            log.finish(chat.COMPLETED, memory={"summary": "", "recent": [], "unfolded": _WAITING})
        return page

    with patch.object(table, "query", side_effect=query_then_finish):
        dynamo_store.delete_proposal(NS, P)
    assert table.get_item(Key=chat._unfolded_key(NS, P)).get("Item") is None


def _conflict(operation: str) -> ClientError:
    return ClientError({"Error": {"Code": "TransactionConflictException", "Message": "busy"}}, operation)


def test_delete_proposal_deletes_the_waiting_messages_a_listing_misses() -> None:
    """A turn that ended just before the deletion wrote its waiting messages, which a listing need not show yet: the
    deletion deletes them by key, and lists the rest with a strongly consistent read."""
    log, _ = _start()
    log.finish(chat.COMPLETED, memory={"summary": "", "recent": [], "unfolded": _WAITING})
    table = dynamo_store._get_table()
    real, queries = table.query, []

    def without_the_waiting_messages(**kwargs: Any) -> Any:
        queries.append(kwargs)
        page = real(**kwargs)
        return {**page, "Items": [i for i in page["Items"] if i["SK"] != chat.UNFOLDED_SK]}

    with patch.object(table, "query", side_effect=without_the_waiting_messages):
        assert dynamo_store.delete_proposal(NS, P)
    assert table.get_item(Key=chat._unfolded_key(NS, P)).get("Item") is None
    assert queries and all(q.get("ConsistentRead") is True for q in queries)
    assert (
        table.query(
            KeyConditionExpression="PK = :pk", ExpressionAttributeValues={":pk": dynamo_store._proposal_pk(NS, P)}
        )["Items"]
        == []
    )


def test_delete_proposal_tries_the_chat_rows_again_while_a_turn_s_last_transaction_holds_them() -> None:
    log, _ = _start()
    log.finish(chat.COMPLETED, memory={"summary": "", "recent": [], "unfolded": _WAITING})
    table = dynamo_store._get_table()
    real, calls = table.delete_item, []

    def conflict_once(**kwargs: Any) -> Any:
        calls.append(kwargs["Key"]["SK"])
        if calls.count(kwargs["Key"]["SK"]) == 1 and kwargs["Key"]["SK"] in (chat.CHAT_SK, chat.UNFOLDED_SK):
            raise _conflict("DeleteItem")
        return real(**kwargs)

    with patch.object(table, "delete_item", side_effect=conflict_once), patch.object(dynamo_store, "_sleep"):
        assert dynamo_store.delete_proposal(NS, P)
    assert calls.count(chat.CHAT_SK) == 2 and calls.count(chat.UNFOLDED_SK) == 2
    assert chat.get_chat(NS, P) is None and table.get_item(Key=chat._unfolded_key(NS, P)).get("Item") is None


def test_delete_proposal_that_cannot_delete_the_chat_row_raises_and_keeps_the_proposal() -> None:
    """A deletion that could not remove the conversation is not done: it raises before the proposal's row goes, so
    the proposal stays listed and deleting it again finishes the job."""
    _start()
    table = dynamo_store._get_table()
    real = table.delete_item

    def always_held(**kwargs: Any) -> Any:
        if kwargs["Key"]["SK"] == chat.CHAT_SK:
            raise _conflict("DeleteItem")
        return real(**kwargs)

    with (
        patch.object(table, "delete_item", side_effect=always_held),
        patch.object(dynamo_store, "_sleep"),
        pytest.raises(ClientError),
    ):
        dynamo_store.delete_proposal(NS, P)
    assert table.get_item(Key={"PK": dynamo_store._proposal_pk(NS, P), "SK": "META"}).get("Item") is not None
    assert dynamo_store.delete_proposal(NS, P)
    assert chat.get_chat(NS, P) is None


def _partition() -> list[str]:
    """The sort keys left in the proposal's partition."""
    items = dynamo_store._get_table().query(
        KeyConditionExpression="PK = :pk",
        ExpressionAttributeValues={":pk": dynamo_store._proposal_pk(NS, P)},
        ConsistentRead=True,
    )["Items"]
    return sorted(i["SK"] for i in items)


def test_delete_proposal_that_cannot_delete_the_waiting_messages_keeps_the_marker_that_refuses_a_new_chat() -> None:
    """The chat row went but the waiting messages did not: the proposal's row and its marker stay, so the first
    message of a new chat is refused rather than read them, and deleting the proposal again empties its partition."""
    log, _ = _start()
    log.finish(chat.COMPLETED, memory={"summary": "", "recent": [], "unfolded": _WAITING})
    table = dynamo_store._get_table()
    real = table.delete_item

    def always_held(**kwargs: Any) -> Any:
        if kwargs["Key"]["SK"] == chat.UNFOLDED_SK:
            raise _conflict("DeleteItem")
        return real(**kwargs)

    with (
        patch.object(table, "delete_item", side_effect=always_held),
        patch.object(dynamo_store, "_sleep"),
        pytest.raises(ClientError),
    ):
        dynamo_store.delete_proposal(NS, P)
    assert _partition() == sorted(["META", dynamo_store.PROPOSAL_DELETING_SK, chat.UNFOLDED_SK])
    with pytest.raises(store.ProposalNotFound):
        _start("again")
    assert chat.turn_lock_holder(NS, P) is None
    assert dynamo_store.delete_proposal(NS, P)
    assert _partition() == []


def test_delete_proposal_deletes_the_proposal_row_and_the_marker_whatever_its_first_read_saw() -> None:
    """A read can miss a proposal row just written: the deletion reads it strongly consistently, and deletes it with
    the marker whatever that read saw."""
    table = dynamo_store._get_table()
    real, reads = table.get_item, []

    def missed(**kwargs: Any) -> Any:
        reads.append(kwargs)
        return {} if len(reads) == 1 else real(**kwargs)

    with patch.object(table, "get_item", side_effect=missed):
        dynamo_store.delete_proposal(NS, P)
    assert reads[0].get("ConsistentRead") is True
    assert _partition() == []


@pytest.mark.parametrize(
    ("reasons", "sends"),
    [
        (("TransactionConflict", "None"), dynamo_store.CONFLICT_ATTEMPTS),
        (("ThrottlingError", "None"), dynamo_store.CONFLICT_ATTEMPTS),
        (("TransactionConflict", "ConditionalCheckFailed"), 1),
        ((), 1),
    ],
    ids=["held", "throttled", "a failed condition too", "no reason"],
)
def test_delete_proposal_whose_last_transaction_fails_keeps_the_proposal_row_and_its_marker(
    reasons: tuple[str, ...], sends: int
) -> None:
    """The proposal's row and the marker go together, in one transaction after the rest, sent again while another
    holds an item or DynamoDB throttles it: when it fails, both stay, so the proposal is still listed and deleting it
    again finishes the job."""
    log, _ = _start()
    log.finish(chat.COMPLETED, memory={"summary": "", "recent": [], "unfolded": _WAITING})
    client = dynamo_store._get_table().meta.client
    with (
        patch.object(client, "transact_write_items", side_effect=_cancelled(*reasons)) as refused,
        patch.object(dynamo_store, "_sleep"),
        pytest.raises(ClientError),
    ):
        dynamo_store.delete_proposal(NS, P)
    assert refused.call_count == sends
    assert _partition() == sorted(["META", dynamo_store.PROPOSAL_DELETING_SK])
    assert dynamo_store.delete_proposal(NS, P)
    assert _partition() == []


def test_delete_proposal_tries_its_last_transaction_again_while_another_holds_the_proposal_row() -> None:
    client = dynamo_store._get_table().meta.client
    real, calls = client.transact_write_items, []

    def held_once(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if len(calls) == 1:
            raise _cancelled("TransactionConflict", "None")
        return real(**kwargs)

    with patch.object(client, "transact_write_items", side_effect=held_once), patch.object(dynamo_store, "_sleep"):
        assert dynamo_store.delete_proposal(NS, P)
    assert len(calls) == 2 and _partition() == []


def test_start_turn_creates_no_chat_row_for_a_proposal_being_deleted() -> None:
    """A message checked before the deletion began reaches start_turn while it runs: the chat row is not created
    again, so none is left once the proposal is gone."""
    log, _ = _start()
    log.finish(chat.COMPLETED)
    table = dynamo_store._get_table()
    real, started = table.query, []

    def query_then_start(**kwargs: Any) -> Any:
        page = real(**kwargs)
        with pytest.raises(store.ProposalNotFound):
            _start("again")
        started.append(True)
        return page

    with patch.object(table, "query", side_effect=query_then_start):
        assert dynamo_store.delete_proposal(NS, P)
    assert started and chat.get_chat(NS, P) is None
    assert (
        table.query(
            KeyConditionExpression="PK = :pk", ExpressionAttributeValues={":pk": dynamo_store._proposal_pk(NS, P)}
        )["Items"]
        == []
    )
    assert chat.turn_lock_holder(NS, P) is None


def test_start_turn_creates_no_chat_row_for_a_deleted_proposal() -> None:
    log, _ = _start()
    log.finish(chat.COMPLETED)
    assert dynamo_store.delete_proposal(NS, P)
    with pytest.raises(store.ProposalNotFound):
        _start("again")
    assert chat.get_chat(NS, P) is None and chat.turn_lock_holder(NS, P) is None


@pytest.mark.parametrize("reasons", [(), ("None", "None")], ids=["no reasons", "no failed item"])
def test_finish_sends_a_transaction_cancelled_for_no_known_cause_once(reasons: tuple[str, ...]) -> None:
    log, _ = _start()
    client = dynamo_store._get_table().meta.client
    with (
        patch.object(client, "transact_write_items", side_effect=_cancelled(*reasons)) as transact,
        patch.object(dynamo_store, "_sleep"),
        pytest.raises(ClientError),
    ):
        log.finish(chat.COMPLETED, memory={"summary": "", "recent": [], "unfolded": _WAITING})
    assert transact.call_count == 1


def test_finish_writes_the_message_code_the_web_shows_the_line_by():
    """A turn's end line read in English in the Japanese UI: the web needs a code to localize it."""
    log, _ = _start()
    log.finish(chat.LIMITED, message="The content filter blocked this message.", message_code="MESSAGE_BLOCKED")
    ended = chat.read_events(NS, P, log.turn_id)[-1]
    assert (ended["type"], ended["messageCode"], ended["message"]) == (
        "turn_ended",
        "MESSAGE_BLOCKED",
        "The content filter blocked this message.",
    )
    completed, _ = _start("again")
    completed.finish(chat.COMPLETED)
    assert "messageCode" not in chat.read_events(NS, P, completed.turn_id)[-1]  # optional: only a line has one


def test_list_events_after_a_seq_reads_only_newer_turns_and_pages():
    first, _ = _start("one")
    first.append("answer", text="1")
    first.finish(chat.COMPLETED)
    second, _ = _start("two")
    second.append("answer", text="2")
    everything = chat.list_events(NS, P, after=0, limit=200)
    assert [e["seq"] for e in everything["events"]] == [1, 2, 3, 4, 5]
    assert everything["lastSeq"] == 5 and not everything["more"]
    assert everything["turn"]["turnId"] == second.turn_id and everything["turn"]["status"] == chat.RUNNING
    with patch.object(chat, "read_events", wraps=chat.read_events) as reads:
        newer = chat.list_events(NS, P, after=3, limit=200)
    assert [e["seq"] for e in newer["events"]] == [4, 5]
    assert [c.args[2] for c in reads.call_args_list] == [second.turn_id]  # the first turn's file is not read
    page = chat.list_events(NS, P, after=0, limit=2)
    assert [e["seq"] for e in page["events"]] == [1, 2] and page["more"]
    rest = chat.list_events(NS, P, after=2, limit=2)
    assert [e["seq"] for e in rest["events"]] == [3, 4] and rest["more"]
    assert chat.list_events(NS, "p-none", after=0, limit=10) == {
        "events": [],
        "lastSeq": 0,
        "more": False,
        "turn": None,
    }


def test_list_events_never_shows_an_event_the_row_has_not_committed():
    log, _ = _start()
    with (
        patch.object(chat.dynamo_store, "_get_table", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError),
    ):
        log.append("thinking", text="written to S3 only")
    assert len(chat.read_events(NS, P, log.turn_id)) == 2
    assert [e["seq"] for e in chat.list_events(NS, P, after=0, limit=10)["events"]] == [1]


_WRITTEN = [
    ("thinking", {"text": "Margin would break"}),
    ("tool_call", {"tool": "find_terms", "input": 'query="margin"'}),
    ("tool_result", {"tool": "find_terms", "status": "success", "summary": "1 term for 'margin'"}),
    ("query", {"language": "sparql", "target": "draft", "query": "ASK { ?m a :Margin }", "rowCount": 1}),
    ("change_set", {"changeSetId": "cs-1", "opSummaries": ["Added class Supplier"], "opSummaryMessages": []}),
    ("answer", {"text": "Margin would break."}),
]


@pytest.mark.parametrize("marked", [False, None], ids=["a turn that showed them", "an unmarked turn"])
def test_a_request_that_hides_the_governed_metrics_gets_no_text_of_a_turn_that_did_not(marked):
    """Its author and model may have named them: the turn's message, steps, query and answer come without their
    text, its change set's lines (the draft's terms) and its end as they are. A turn that hid them comes whole."""
    log, _ = chat.start_turn(NS, P, author="alice", text="Why does Margin break?", selection=[], metrics_hidden=False)
    if marked is None:  # as an earlier release left a turn
        dynamo_store._get_table().update_item(
            Key=chat._chat_key(NS, P),
            UpdateExpression="REMOVE #turns.#t.metrics_hidden",
            ExpressionAttributeNames={"#turns": "turns", "#t": log.turn_id},
        )
    for type_, fields in _WRITTEN:
        log.append(type_, **fields)
    log.finish(chat.COMPLETED)
    hidden, _ = chat.start_turn(NS, P, author="bob", text="Add Supplier", selection=[], metrics_hidden=True)
    hidden.append("answer", text="Added.")
    everything = chat.list_events(NS, P, after=0, limit=100)
    with governed_visibility.marked(governed_visibility.HIDDEN):
        listed = chat.list_events(NS, P, after=0, limit=100)
    assert {**listed, "events": None} == {**everything, "events": None}
    assert listed["events"][8:] == everything["events"][8:] == hidden.events
    assert [{k: v for k, v in e.items() if k not in ("seq", "turnId", "at")} for e in listed["events"][:8]] == [
        {"type": "user_message", "text": "", "author": "alice", "selection": [], "withheld": True},
        {"type": "thinking", "text": "", "withheld": True},
        {"type": "tool_call", "tool": "find_terms", "input": "", "withheld": True},
        {"type": "tool_result", "tool": "find_terms", "status": "success", "summary": "", "withheld": True},
        {"type": "query", "language": "sparql", "target": "draft", "query": "", "rowCount": 1, "withheld": True},
        {"type": "change_set", "changeSetId": "cs-1", "opSummaries": ["Added class Supplier"], "opSummaryMessages": []},
        {"type": "answer", "text": "", "withheld": True},
        {"type": "turn_ended", "status": chat.COMPLETED, "message": None},
    ]
    assert "argin" in str(everything["events"][:8])  # a request that shows them reads the turn as it was written


def test_a_turn_whose_lease_went_stale_is_swept_as_failed():
    log, _ = _start()
    log.append("thinking", text="Looking")
    assert not chat.sweep_stalled(NS, P)  # the lease is live
    _stale_lease(log.turn_id)
    listed = chat.list_events(NS, P, after=0, limit=10)  # a read sweeps too
    assert [e["type"] for e in listed["events"]] == ["user_message", "thinking", "turn_ended"]
    ended = listed["events"][-1]
    assert (ended["seq"], ended["status"], ended["message"]) == (3, chat.FAILED, chat.DEAD_TURN_MESSAGE)
    assert ended["messageCode"] == chat.TURN_STOPPED == "TURN_STOPPED"
    assert listed["turn"]["status"] == chat.FAILED and listed["lastSeq"] == 3
    assert "active_turn" not in chat.get_chat(NS, P)
    assert not chat.sweep_stalled(NS, P)


def test_a_late_write_of_a_swept_worker_never_shows():
    log, _ = _start()
    _stale_lease(log.turn_id)
    chat.sweep_stalled(NS, P)
    chat._write_events(NS, P, log.turn_id, [*log.events, {**log.events[0], "seq": 2, "type": "answer", "text": "late"}])
    assert [e["type"] for e in chat.list_events(NS, P, after=0, limit=10)["events"]] == ["user_message", "turn_ended"]


def test_a_message_after_a_dead_turn_starts_a_new_turn():
    dead, _ = _start()
    _stale_lease(dead.turn_id)
    log, _ = _start("again")
    assert log.turn_id != dead.turn_id and log.events[0]["seq"] == 3  # the dead turn's turn_ended took 2
    row = chat.get_chat(NS, P)
    assert row["turns"][dead.turn_id]["status"] == chat.FAILED and row["active_turn"] == log.turn_id


def test_a_live_turn_is_refused_with_its_id():
    log, _ = _start()
    with pytest.raises(chat.TurnInProgress) as raised:
        _start("again")
    assert raised.value.detail()["turnId"] == log.turn_id and raised.value.status == 409
    assert chat.turn_lock_holder(NS, P) == log.turn_id


def test_a_full_conversation_is_refused_and_frees_the_lease():
    log, _ = _start()
    log.finish(chat.COMPLETED)
    with patch.object(chat, "MAX_TURNS", 1), pytest.raises(chat.ConversationFull):
        _start("again")
    assert chat.turn_lock_holder(NS, P) is None


def test_live_turns_counts_only_fresh_leases():
    assert chat.live_turns(NS) == 0
    chat.acquire_turn_lock(NS, "p-1", "t-1")
    chat.acquire_turn_lock(NS, "p-2", "t-2")
    assert chat.live_turns(NS) == 2
    old = int(time.time()) - chat.STALE_SECONDS - 5
    dynamo_store._get_table().put_item(Item={**chat._lock_key(NS, "p-2"), "turn_id": "t-2", "heartbeat_ts": old})
    assert chat.live_turns(NS) == 1
    assert chat.live_turns("99999999-2222-3333-4444-555555555555") == 0


def test_ids_sort_by_time():
    first = chat.new_id()
    time.sleep(0.001)
    assert first < chat.new_id()


def test_deleting_a_proposal_deletes_its_studio_rows(versions_aws):
    from .studio_fakes import seed_proposal

    seed_proposal(P)
    _start()
    table = versions_aws.table
    table.put_item(Item={"PK": dynamo_store._proposal_pk(NS, P), "SK": "STUDIOCS#cs-1", "status": "pending"})
    assert dynamo_store.delete_proposal(NS, P)
    rows = table.query(KeyConditionExpression="PK = :pk", ExpressionAttributeValues={":pk": f"{NS}#PROPOSAL#{P}"})
    assert rows["Items"] == []
    assert not dynamo_store.delete_proposal(NS, P)


class _LandedThenFailed:
    """A table whose ``method`` lands the write and then reports a failed condition, as a retried write does."""

    def __init__(self, table, method: str) -> None:
        self._table = table
        self._method = method

    def __getattr__(self, name):
        real = getattr(self._table, name)
        if name != self._method:
            return real

        def landed(**kwargs):
            real(**kwargs)
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, name)

        return landed


def test_a_retried_write_that_had_landed_is_not_a_lost_turn(versions_aws):
    log, _ = _start()
    flaky = _LandedThenFailed(versions_aws.table, "update_item")
    with patch.object(chat.dynamo_store, "_get_table", return_value=flaky):
        log.append("thinking", text="once")
        log.finish(chat.COMPLETED)
    assert [e["type"] for e in chat.list_events(NS, P, after=0, limit=10)["events"]] == [
        "user_message",
        "thinking",
        "turn_ended",
    ]
    assert chat.get_chat(NS, P)["turns"][log.turn_id]["status"] == chat.COMPLETED


def test_a_retried_lease_or_start_that_had_landed_counts_as_taken(versions_aws):
    with patch.object(chat.dynamo_store, "_get_table", return_value=_LandedThenFailed(versions_aws.table, "put_item")):
        assert chat.acquire_turn_lock(NS, P, "t-1")
    chat.release_turn_lock(NS, P, "t-1")
    chat._create_row(NS, P)
    flaky = _LandedThenFailed(versions_aws.table, "update_item")
    with patch.object(chat.dynamo_store, "_get_table", return_value=flaky):
        log, _ = _start()
    assert chat.get_chat(NS, P)["active_turn"] == log.turn_id
    assert chat.turn_lock_holder(NS, P) == log.turn_id
