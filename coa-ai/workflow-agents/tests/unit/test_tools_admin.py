# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The AdminAgent's tools: namespaces, health and roles (namespace.smithy, role.smithy)."""

from __future__ import annotations

import itertools
import json
from unittest.mock import MagicMock

import pytest
from coa_workflow_agents.clients.coa_api_client import CoaApiError
from coa_workflow_agents.tools import admin
from coa_workflow_agents.tools.admin import build_admin_tools
from coa_workflow_agents.tools.polling import PollFailureError, PollFetchError, PollTimeoutError

from tests.unit.conftest import GRANT_NS as NS
from tests.unit.conftest import FakeNamespaceClient

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("instant_polls")]


def _tool(client: FakeNamespaceClient, name: str):
    tools = build_admin_tools(client, NS)  # type: ignore[arg-type]
    return next(t for t in tools if t.tool_name == name)


def _blocked(blockers: list[str]) -> CoaApiError:
    body = json.dumps({"message": "Cannot delete namespace: scans", "blockers": blockers})
    return CoaApiError("DELETE", "/x", 409, body)


def test_mutating_tool_names_are_exactly_the_five_writers():
    assert {
        "create_namespace",
        "update_namespace",
        "archive_namespace",
        "reactivate_namespace",
        "delete_namespace",
    } == admin.MUTATING_TOOL_NAMES


# ── read ────────────────────────────────────────────────────────────────


def test_get_namespace_returns_the_runs_namespace():
    assert _tool(FakeNamespaceClient(), "get_namespace")()["namespace"]["name"] == "sales"


def test_list_namespaces_follows_every_page():
    result = _tool(FakeNamespaceClient(), "list_namespaces")()
    assert [n["namespaceId"] for n in result["namespaces"]] == [NS, "other"]
    assert result["count"] == 2


def test_health_and_roles():
    client = FakeNamespaceClient()
    assert _tool(client, "get_system_health")() == {
        "api": {"status": "ok"},
        "system": {"status": "degraded", "neptuneKg": "error"},
    }
    assert _tool(client, "list_roles")() == {
        "platformRoles": [{"roleId": "platform-admin"}],
        "namespaceRoles": [{"roleId": "data-analyst"}],
    }
    assert _tool(client, "get_role")(role_id="data-steward")["role"]["roleId"] == "data-steward"


@pytest.mark.parametrize("bad", ["", "a/b", "..", "x" * 129])
def test_get_role_refuses_a_bad_role_id(bad):
    client = FakeNamespaceClient()
    with pytest.raises(ValueError):
        _tool(client, "get_role")(role_id=bad)
    assert not any(c[0] == "role" for c in client.calls)


# ── create / update ─────────────────────────────────────────────────────


def test_create_namespace_sends_camelcase_and_a_fresh_token():
    client = FakeNamespaceClient()
    tool = _tool(client, "create_namespace")
    tool(name="sales-eu", owner=" Owner@Example.com ", display_name="Sales EU", language="de")
    tool(name="sales-eu", owner="owner@example.com")
    (_, (body1, token1)), (_, (body2, token2)) = [c for c in client.calls if c[0] == "create"]
    assert body1 == {"name": "sales-eu", "owner": "Owner@Example.com", "displayName": "Sales EU", "language": "de"}
    assert body2 == {"name": "sales-eu", "owner": "owner@example.com"}
    assert token1 != token2


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "Sales", "owner": "a@b.co"},  # uppercase
        {"name": "ab", "owner": "a@b.co"},  # too short
        {"name": "-sales", "owner": "a@b.co"},
        {"name": "sales-", "owner": "a@b.co"},
        {"name": "x" * 65, "owner": "a@b.co"},
        {"name": "sales", "owner": "not-an-email"},
        {"name": "sales", "owner": "a@b.co", "display_name": "<b"},
        {"name": "sales", "owner": "a@b.co", "display_name": "a>b"},
        {"name": "sales", "owner": "a@b.c"},  # under 6 characters
        {"name": "sales", "owner": "a@b.co", "description": "x" * 1025},
    ],
)
def test_create_namespace_refuses_bad_input_before_calling_coa(kwargs):
    client = FakeNamespaceClient()
    with pytest.raises(ValueError):
        _tool(client, "create_namespace")(**kwargs)
    assert client.calls == []


def test_create_namespace_names_the_rule_for_a_bad_name():
    with pytest.raises(ValueError, match="3-64 lowercase letters"):
        _tool(FakeNamespaceClient(), "create_namespace")(name="Sales", owner="a@b.co")


def test_update_namespace_sends_only_given_fields_and_returns_the_previous_values():
    client = FakeNamespaceClient()
    result = _tool(client, "update_namespace")(description="")
    assert ("update", {"description": ""}) in client.calls
    assert result["previous"] == {"displayName": "Sales", "description": "d"}


@pytest.mark.parametrize("kwargs", [{"description": "x" * 1025}, {"display_name": "a<b"}])
def test_update_namespace_refuses_bad_text_before_calling_coa(kwargs):
    client = FakeNamespaceClient()
    with pytest.raises(ValueError):
        _tool(client, "update_namespace")(**kwargs)
    assert client.calls == []


def test_create_namespace_omits_empty_optional_fields():
    client = FakeNamespaceClient()
    _tool(client, "create_namespace")(name="sales", owner="owner@example.com", display_name="", description="")
    body = next(c for c in client.calls if c[0] == "create")[1][0]
    assert body == {"name": "sales", "owner": "owner@example.com"}


def test_update_namespace_needs_a_field():
    client = FakeNamespaceClient()
    with pytest.raises(ValueError):
        _tool(client, "update_namespace")()
    assert client.calls == []


# ── archive / reactivate ────────────────────────────────────────────────


def test_archive_then_reactivate():
    client = FakeNamespaceClient()
    archived = _tool(client, "archive_namespace")()
    assert archived["changed"] is True and archived["previous"] == "ACTIVE"
    assert _tool(client, "archive_namespace")() == {"namespaceId": NS, "status": "ARCHIVED", "changed": False}
    assert _tool(client, "reactivate_namespace")()["namespace"]["status"] == "ACTIVE"
    assert [c[1] for c in client.calls if c[0] == "status"] == ["ARCHIVED", "ACTIVE"]


# ── delete ──────────────────────────────────────────────────────────────


def test_delete_dry_run_changes_nothing_and_counts_what_will_be_destroyed():
    client = FakeNamespaceClient()
    preview = _tool(client, "delete_namespace")()
    assert preview["dryRun"] is True
    assert preview["contents"] == {"sources": 2, "ontologies": 1, "metrics": None}  # unreadable -> None
    assert preview["willArchiveFirst"] is True
    assert preview["note"].endswith("call again with apply=True and this confirmationCode.")
    assert preview["confirmationCode"]
    assert [c[0] for c in client.calls] == ["get"]
    assert client.record is not None and client.record["status"] == "ACTIVE"


def test_delete_refuses_without_the_preview_code():
    client = FakeNamespaceClient()
    assert _tool(client, "delete_namespace")(apply=True, confirmation_code="nope")["error"] == "confirmation"
    assert not any(c[0] in ("status", "delete") for c in client.calls)


def test_delete_code_is_bound_to_the_namespace_name():
    a, b = FakeNamespaceClient(), FakeNamespaceClient()
    b.record["name"] = "other"  # type: ignore[index]
    assert _tool(a, "delete_namespace")()["confirmationCode"] != _tool(b, "delete_namespace")()["confirmationCode"]


def test_delete_archives_an_active_namespace_then_deletes_and_waits_until_gone():
    client = FakeNamespaceClient()
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]

    result = tool(apply=True, confirmation_code=code)

    assert result == {"dryRun": False, "deleted": True, "namespaceId": NS, "archivedFirst": True}
    order = [c[0] for c in client.calls if c[0] in ("status", "delete")]
    assert order == ["status", "delete"]
    assert client.record is None


@pytest.mark.parametrize("timeout_seconds", [0, -5, 10**400])  # the wait the model picks must not break the delete
def test_delete_bounds_the_wait_the_model_asks_for(timeout_seconds):
    client = FakeNamespaceClient("ARCHIVED")
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]
    out = tool(apply=True, confirmation_code=code, timeout_seconds=timeout_seconds)
    assert out["deleted"] is True
    assert [k for k, _ in client.calls].count("delete") == 1


def test_delete_of_an_archived_namespace_does_not_archive_again():
    client = FakeNamespaceClient("ARCHIVED")
    tool = _tool(client, "delete_namespace")
    result = tool(apply=True, confirmation_code=tool()["confirmationCode"])
    assert result["archivedFirst"] is False
    assert not any(c[0] == "status" for c in client.calls)


def test_delete_rejoins_a_delete_already_running():
    client = FakeNamespaceClient("DELETING")
    client.polls_until_gone = 3
    tool = _tool(client, "delete_namespace")
    result = tool(apply=True, confirmation_code=tool()["confirmationCode"])
    assert result["deleted"] is True
    assert not any(c[0] == "delete" for c in client.calls)


def test_a_refused_delete_of_an_already_archived_namespace_does_not_claim_it_archived_it():
    client = FakeNamespaceClient("ARCHIVED", delete_error=_blocked(["1 source(s) scanning"]))
    tool = _tool(client, "delete_namespace")

    result = tool(apply=True, confirmation_code=tool()["confirmationCode"])

    assert result["archivedByThisCall"] is False
    assert result["note"] == ("The namespace is ARCHIVED and was not deleted; reactivate_namespace undoes the archive.")


def test_delete_blocked_leaves_the_namespace_archived_and_says_so():
    client = FakeNamespaceClient(delete_error=_blocked(["1 source(s) scanning"]))
    tool = _tool(client, "delete_namespace")
    result = tool(apply=True, confirmation_code=tool()["confirmationCode"])
    assert result == {
        "error": "blocked",
        "errors": ["Cannot delete namespace: scans"],
        "status": "ARCHIVED",
        "archivedByThisCall": True,
        "note": (
            "The namespace is ARCHIVED and was not deleted (this call archived it); "
            "reactivate_namespace undoes the archive."
        ),
        "blockers": ["1 source(s) scanning"],
    }
    assert client.record is not None and client.record["status"] == "ARCHIVED"


def test_delete_blocked_from_delete_failed_does_not_suggest_reactivating():
    """A DELETE_FAILED namespace is not ARCHIVED and cannot be reactivated."""
    client = FakeNamespaceClient("DELETE_FAILED", delete_error=_blocked(["1 induction job running"]))
    tool = _tool(client, "delete_namespace")
    result = tool(apply=True, confirmation_code=tool()["confirmationCode"])
    assert result["error"] == "blocked"
    assert result["status"] == "DELETE_FAILED"
    assert result["archivedByThisCall"] is False
    assert "reactivate" not in result["note"]
    assert not any(c[0] == "status" for c in client.calls)


def test_delete_409_without_blockers_reports_the_status_found():
    """Someone reactivated between the read and the DELETE: COA says it must be ARCHIVED."""
    client = FakeNamespaceClient("ARCHIVED")
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]

    def reactivated_then_refused(namespace_id):
        client.record["status"] = "ACTIVE"  # type: ignore[index]
        raise CoaApiError("DELETE", "/x", 409, '{"message": "Namespace must be ARCHIVED or DELETE_FAILED"}')

    client.delete_namespace = reactivated_then_refused  # type: ignore[method-assign]
    result = tool(apply=True, confirmation_code=code)
    assert result["error"] == "refused"
    assert result["status"] == "ACTIVE"
    assert "blockers" not in result
    assert "ARCHIVED and was not deleted" not in result["note"]


def test_delete_reports_a_pipeline_failure():
    client = FakeNamespaceClient()
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]
    real_delete = client.delete_namespace

    def failing_delete(namespace_id):
        real_delete(namespace_id)
        client.record["status"] = "DELETE_FAILED"  # type: ignore[index]

    client.delete_namespace = failing_delete  # type: ignore[method-assign]
    with pytest.raises(PollFailureError):
        tool(apply=True, confirmation_code=code)


def test_delete_retry_from_delete_failed_ignores_a_stale_first_read():
    client = FakeNamespaceClient("DELETE_FAILED")
    client.polls_until_gone = 1
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]
    stale = {"n": 1}
    real_get = client.get_namespace

    def get_with_stale_read(namespace_id):
        if client.record and client.record["status"] == "DELETING" and stale["n"]:
            stale["n"] -= 1
            return {"namespace": {**client.record, "status": "DELETE_FAILED"}}
        return real_get(namespace_id)

    client.get_namespace = get_with_stale_read  # type: ignore[method-assign]
    assert tool(apply=True, confirmation_code=code)["deleted"] is True


@pytest.mark.parametrize("error", [CoaApiError("DELETE", "/x", 500, "boom"), ConnectionError("reset")])
def test_delete_failure_after_archiving_is_reported_as_partial(error):
    client = FakeNamespaceClient(delete_error=error)  # type: ignore[arg-type]
    tool = _tool(client, "delete_namespace")
    result = tool(apply=True, confirmation_code=tool()["confirmationCode"])
    assert result["error"] == "partial"
    assert result["status"] == "ARCHIVED"
    assert "reactivate_namespace" in result["note"]
    assert client.record is not None and client.record["status"] == "ARCHIVED"


def test_a_failed_delete_call_that_started_the_delete_reports_the_status_now():
    """A timeout can follow a delete COA accepted: the namespace is DELETING, not ARCHIVED."""
    client = FakeNamespaceClient()
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]

    def accepted_then_timed_out(namespace_id):
        assert client.record is not None
        client.record["status"] = "DELETING"
        raise ConnectionError("read timed out")

    client.delete_namespace = accepted_then_timed_out  # type: ignore[method-assign]
    result = tool(apply=True, confirmation_code=code)

    assert result["error"] == "partial"
    assert result["status"] == "DELETING"
    assert "may be running" in result["note"]
    assert "reactivate_namespace" not in result["note"]


def test_a_failed_delete_call_and_an_unreadable_status_say_to_check_the_namespace():
    """The follow-up read can fail on the same transport error as the delete: still a partial result."""
    client = FakeNamespaceClient()
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]

    def timed_out(namespace_id):
        client.get_namespace = MagicMock(side_effect=ConnectionError("read timed out"))  # type: ignore[method-assign]
        raise ConnectionError("read timed out")

    client.delete_namespace = timed_out  # type: ignore[method-assign]
    result = tool(apply=True, confirmation_code=code)

    assert (result["error"], result["status"]) == ("partial", None)
    assert "check get_namespace" in result["note"]


def test_a_failed_delete_call_that_left_delete_failed_says_to_retry():
    client = FakeNamespaceClient()
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]

    def failed(namespace_id):
        assert client.record is not None
        client.record["status"] = "DELETE_FAILED"
        raise CoaApiError("DELETE", "/x", 500, "boom")

    client.delete_namespace = failed  # type: ignore[method-assign]
    result = tool(apply=True, confirmation_code=code)

    assert (result["error"], result["status"]) == ("partial", "DELETE_FAILED")
    assert "preview and apply again to retry" in result["note"]


def test_delete_failure_without_a_prior_archive_reraises():
    client = FakeNamespaceClient("ARCHIVED", delete_error=CoaApiError("DELETE", "/x", 500, "boom"))
    tool = _tool(client, "delete_namespace")
    with pytest.raises(CoaApiError):
        tool(apply=True, confirmation_code=tool()["confirmationCode"])


def test_delete_reports_the_end_as_unconfirmed_when_the_wait_is_refused_with_403():
    """COA removes the namespace's grants before the namespace itself."""
    client = FakeNamespaceClient()
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]
    real_get = client.get_namespace

    def get_after_grants_removed(namespace_id):
        if client.record and client.record["status"] == "DELETING":
            raise CoaApiError("GET", "/x", 403, '{"Message": "User is not authorized"}')
        return real_get(namespace_id)

    client.get_namespace = get_after_grants_removed  # type: ignore[method-assign]
    result = tool(apply=True, confirmation_code=code)
    assert result["deleted"] is None
    assert result["confirmed"] is False


@pytest.mark.parametrize("status_code", [403, 500])
def test_delete_reraises_a_non_404_error_at_the_first_read(status_code):
    client = FakeNamespaceClient()
    client.get_namespace = MagicMock(side_effect=CoaApiError("GET", "/x", status_code, "x"))  # type: ignore[method-assign]
    with pytest.raises(CoaApiError):
        _tool(client, "delete_namespace")()


def test_delete_dry_run_of_a_namespace_already_gone():
    client = FakeNamespaceClient()
    client.record = None
    assert _tool(client, "delete_namespace")() == {
        "dryRun": True,
        "deleted": False,
        "alreadyGone": True,
        "namespaceId": NS,
    }


def test_delete_apply_of_a_namespace_already_gone_needs_no_code():
    client = FakeNamespaceClient()
    client.record = None
    result = _tool(client, "delete_namespace")(apply=True)
    assert result == {"dryRun": False, "deleted": False, "alreadyGone": True, "namespaceId": NS}
    assert not any(c[0] in ("status", "delete") for c in client.calls)


@pytest.mark.parametrize("body", ["not json", "[1]"])
def test_delete_409_with_a_body_that_is_not_an_object_still_reports_the_refusal(body):
    client = FakeNamespaceClient("ARCHIVED", delete_error=CoaApiError("DELETE", "/x", 409, body))
    tool = _tool(client, "delete_namespace")
    result = tool(apply=True, confirmation_code=tool()["confirmationCode"])
    assert (result["error"], result["errors"], result["status"]) == ("refused", [body], "ARCHIVED")


def test_delete_409_with_an_unreadable_namespace_says_so_in_the_note():
    client = FakeNamespaceClient("ARCHIVED")
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]

    def refused_then_unreadable(namespace_id):
        client.get_namespace = MagicMock(side_effect=CoaApiError("GET", "/x", 503, "down"))  # type: ignore[method-assign]
        raise CoaApiError("DELETE", "/x", 409, "{}")

    client.delete_namespace = refused_then_unreadable  # type: ignore[method-assign]
    result = tool(apply=True, confirmation_code=code)
    assert (result["error"], result["status"]) == ("refused", None)
    assert "status could not be read" in result["note"] and "ARCHIVED the namespace" not in result["note"]


def test_delete_409_after_this_call_archived_with_an_unreadable_namespace_says_it_archived():
    client = FakeNamespaceClient()
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]

    def refused_then_unreadable(namespace_id):
        client.get_namespace = MagicMock(side_effect=ConnectionError("read timed out"))  # type: ignore[method-assign]
        raise CoaApiError("DELETE", "/x", 409, "{}")

    client.delete_namespace = refused_then_unreadable  # type: ignore[method-assign]
    result = tool(apply=True, confirmation_code=code)
    assert result["archivedByThisCall"] is True and "this call archived it" in result["note"]


def test_delete_gives_up_on_a_server_error_that_keeps_coming_while_waiting():
    client = FakeNamespaceClient("ARCHIVED")
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]

    def accepted(namespace_id):
        client.get_namespace = MagicMock(side_effect=CoaApiError("GET", "/x", 500, "boom"))  # type: ignore[method-assign]

    client.delete_namespace = accepted  # type: ignore[method-assign]
    with pytest.raises(PollFetchError):
        tool(apply=True, confirmation_code=code)


def test_delete_refuses_an_unknown_status():
    client = FakeNamespaceClient("SOMETHING_NEW")
    tool = _tool(client, "delete_namespace")
    result = tool(apply=True, confirmation_code=tool()["confirmationCode"])
    assert (result["error"], result["status"], result["note"]) == ("refused", "SOMETHING_NEW", "Nothing was changed.")
    assert not any(c[0] in ("status", "delete") for c in client.calls)


def test_delete_honours_timeout_seconds(monkeypatch):
    # A clock that jumps 100 s per read: past the 5 s asked for, well inside the 1800 s default, so the delete
    # times out only if timeout_seconds reaches the poll.
    ticks = itertools.count(0, 100)
    monkeypatch.setattr("coa_workflow_agents.tools.polling.time.monotonic", lambda: float(next(ticks)))
    client = FakeNamespaceClient("DELETING")
    client.polls_until_gone = 10
    tool = _tool(client, "delete_namespace")
    with pytest.raises(PollTimeoutError):
        tool(apply=True, confirmation_code=tool()["confirmationCode"], timeout_seconds=5)


def test_delete_preview_counts_an_older_coa_s_metrics_member():
    """A COA before 0.4.0 answers ListMetrics with ``metrics`` only; the preview counts them, not 0."""
    client = FakeNamespaceClient()
    client.list_metrics = lambda ns, next_token=None, max_results=50: {"metrics": [{}, {}, {}]}  # type: ignore[method-assign]
    assert _tool(client, "delete_namespace")()["contents"]["metrics"] == 3


def test_delete_code_changes_with_namespace_id_status_and_contents():
    base = _tool(FakeNamespaceClient(), "delete_namespace")()["confirmationCode"]
    other_id = next(
        t
        for t in build_admin_tools(FakeNamespaceClient(), "22222222-2222-4222-8222-222222222222")
        if t.tool_name == "delete_namespace"
    )  # type: ignore[arg-type]
    assert other_id()["confirmationCode"] != base
    assert _tool(FakeNamespaceClient("ARCHIVED"), "delete_namespace")()["confirmationCode"] != base
    more = FakeNamespaceClient()
    more.list_sources = lambda ns, next_token=None, max_results=50: {"sources": [{}, {}, {}]}  # type: ignore[method-assign]
    assert _tool(more, "delete_namespace")()["confirmationCode"] != base


def test_delete_refuses_an_apply_after_contents_changed():
    client = FakeNamespaceClient()
    tool = _tool(client, "delete_namespace")
    code = tool()["confirmationCode"]
    client.list_sources = lambda ns, next_token=None, max_results=50: {"sources": [{}, {}, {}]}  # type: ignore[method-assign]
    assert tool(apply=True, confirmation_code=code)["error"] == "confirmation"
    assert client.record is not None and client.record["status"] == "ACTIVE"


def test_delete_preview_of_an_archived_namespace_will_not_archive():
    assert _tool(FakeNamespaceClient("ARCHIVED"), "delete_namespace")()["willArchiveFirst"] is False
