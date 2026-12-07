# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""change_grant (revoke + re-create in one confirmed step) and the grant tools' enums.

COA has no UpdateGrant, and a grant's key is principal + role, so two grants
of one role with different restrictions cannot coexist: changing restrictions
means revoking and re-creating.
"""

from __future__ import annotations

import typing
from typing import Any

import pytest
from coa_control_plane_server.models.create_grant_request import CreateGrantRequest
from coa_control_plane_server.models.principal_type import PrincipalType
from coa_workflow_agents.clients.coa_api_client import CoaApiError, _wire_body
from coa_workflow_agents.tools import grants as grants_module

from tests.unit.conftest import BLIND, GRANT_NS, FakeGrantClient, grant_row
from tests.unit.test_tools_grants import _tool, _writes

pytestmark = pytest.mark.unit


def _client() -> FakeGrantClient:
    return FakeGrantClient(
        [
            grant_row("g-owner", "namespace-owner", pid="owner@x.com", grantedAt="2025-01-01T00:00:00.000001+00:00"),
            grant_row(
                "g1",
                "data-analyst",
                tableAllowlist=["orders"],
                allowedMetrics=["revenue"],
                grantedAt="2025-01-02T00:00:00.000001+00:00",
            ),
        ]
    )


@pytest.fixture(autouse=True)
def sleeps(monkeypatch) -> list[float]:
    """Record change_grant's re-read waits instead of sleeping."""
    waited: list[float] = []
    monkeypatch.setattr(grants_module.time, "sleep", waited.append)
    return waited


def _principal_reads(client: FakeGrantClient) -> int:
    return sum(1 for kind, args in client.calls if kind == "list" and args[0] is not None and args[1] is None)


def _refused(namespace_id, body, *, client_token):
    raise CoaApiError("POST", "/x", 400, '{"message": "bad request"}')


# ── enums ──────────────────────────────────────────────────────────────


def test_principal_type_literal_is_coa_principal_types_minus_agent():
    assert set(typing.get_args(grants_module.PrincipalType)) == {p.value for p in PrincipalType} - {"Agent"}
    assert set(typing.get_args(grants_module.PrincipalType)) == grants_module._GRANTABLE_TYPES


def test_agent_refusal_names_the_reason():
    with pytest.raises(ValueError, match="reads only User and Group"):
        grants_module._check_principal(PrincipalType.AGENT.value, "agent-1")


def test_restriction_names_match_the_generated_grant_model():
    fields = {f.alias or n for n, f in CreateGrantRequest.model_fields.items()}
    assert set(grants_module._RESTRICTIONS.values()) <= fields


# ── change_grant ───────────────────────────────────────────────────────


def test_preview_changes_nothing_and_keeps_omitted_restrictions():
    client = _client()
    preview = _tool(client, "change_grant")(grant_id="g1", table_allowlist=["orders", "items"])

    assert preview["dryRun"] is True
    assert preview["grant"] == {
        "principalType": "User",
        "principalId": "a@x.com",
        "role": "data-analyst",
        "tableAllowlist": ["orders", "items"],
        "allowedMetrics": ["revenue"],
    }
    assert preview["previous"]["tableAllowlist"] == ["orders"]
    assert preview["widensAccess"] is True  # "items" joins the allowlist
    assert "no grant of this role" in preview["note"]
    assert "stop limiting their other roles" in preview["note"]
    assert "grants merge" in preview["note"] and "not a guarantee" in preview["note"]
    assert _writes(client) == []


def test_a_caller_who_cannot_view_the_source_cannot_change_a_grant():
    client = _client()
    client.sources_error = BLIND
    tool = _tool(client, "change_grant")

    preview = tool(grant_id="g1", table_allowlist=["orders", "items"])
    applied = tool(grant_id="g1", table_allowlist=["orders", "items"], apply=True, confirmation_code="x")

    for result in (preview, applied):
        assert result["error"] == "refused"
        assert "cannot view" in result["errors"][0]
    assert _writes(client) == []


def _two_owner_client(*, mine: list[dict[str, Any]]) -> FakeGrantClient:
    client = FakeGrantClient(
        [
            grant_row("g-me", "namespace-owner", pid="me@x.com"),
            grant_row("g-other", "namespace-owner", pid="other@x.com"),
        ]
    )
    client.mine = mine
    return client


def test_changing_the_only_control_grant_the_caller_holds_is_refused():
    client = _two_owner_client(mine=[{"namespaceId": GRANT_NS, "role": "namespace-owner", "grantId": "g-me"}])

    result = _tool(client, "change_grant")(grant_id="g-me", table_allowlist=["orders"])

    assert result["error"] == "refused" and "another owner's session" in result["errors"][0]
    assert _writes(client) == []


@pytest.mark.parametrize(
    "mine",
    [
        # Another control grant keeps the caller in control after the revoke.
        [
            {"namespaceId": GRANT_NS, "role": "namespace-owner", "grantId": "g-me"},
            {"namespaceId": GRANT_NS, "role": "namespace-maintainer", "grantId": "g-group"},
        ],
        # A platform-admin never loses control of a namespace.
        [
            {"namespaceId": GRANT_NS, "role": "namespace-owner", "grantId": "g-me"},
            {"namespaceId": "GLOBAL", "role": "platform-admin", "grantId": "p1"},
        ],
        # The grant is someone else's.
        [{"namespaceId": GRANT_NS, "role": "data-analyst", "grantId": "g-x"}],
    ],
)
def test_changing_a_control_grant_is_allowed_when_the_caller_keeps_control(mine):
    client = _two_owner_client(mine=mine)

    result = _tool(client, "change_grant")(grant_id="g-me", table_allowlist=["orders"])

    assert result["dryRun"] is True


def test_a_control_grant_in_another_namespace_does_not_keep_the_caller_in_control_here():
    client = _two_owner_client(
        mine=[
            {"namespaceId": GRANT_NS, "role": "namespace-owner", "grantId": "g-me"},
            {
                "namespaceId": "22222222-2222-4222-8222-222222222222",
                "role": "namespace-owner",
                "grantId": "g-elsewhere",
            },
        ]
    )

    result = _tool(client, "change_grant")(grant_id="g-me", table_allowlist=["orders"])

    assert result["error"] == "refused" and "another owner's session" in result["errors"][0]


def test_a_failed_probe_is_asked_again():
    client = _client()
    tool = _tool(client, "change_grant")

    client.sources_error = CoaApiError("GET", "/sources", 503, "unavailable")
    assert tool(grant_id="g1", table_allowlist=["orders", "items"])["error"] == "refused"
    client.sources_error = None

    assert tool(grant_id="g1", table_allowlist=["orders", "items"])["dryRun"] is True


def test_the_probe_is_asked_once_when_it_answers():
    client = _client()
    tool = _tool(client, "change_grant")

    tool(grant_id="g1", table_allowlist=["orders", "items"])
    tool(grant_id="g1", table_allowlist=["orders", "items", "more"])

    assert [c for c in client.calls if c[0] == "sources"] == [("sources", GRANT_NS)]


def test_an_unreachable_probe_counts_as_no_and_is_asked_again():
    client = _client()
    client.sources_error = OSError("connection reset")
    tool = _tool(client, "change_grant")

    assert tool(grant_id="g1", table_allowlist=["orders", "items"])["error"] == "refused"
    client.sources_error = None

    assert tool(grant_id="g1", table_allowlist=["orders", "items"])["dryRun"] is True


def test_a_403_from_the_probe_is_remembered_for_the_run():
    client = _client()
    tool = _tool(client, "change_grant")

    client.sources_error = BLIND
    assert tool(grant_id="g1", table_allowlist=["orders", "items"])["error"] == "refused"
    client.sources_error = None

    assert tool(grant_id="g1", table_allowlist=["orders", "items"])["error"] == "refused"


def test_one_email_in_two_cases_is_one_principal_for_the_merge():
    client = FakeGrantClient(
        [
            grant_row("o1", "namespace-owner", pid="o1@x.com"),
            grant_row("o2", "namespace-owner", pid="o2@x.com"),
            grant_row("g1", "data-analyst", pid="Alice@X.com", tableAllowlist=["orders"]),
            grant_row("g2", "data-steward", pid="alice@x.com"),
        ]
    )

    preview = _tool(client, "revoke_grant")(grant_id="g1")

    assert [g["grantId"] for g in preview["otherGrants"]] == ["g2"]
    assert preview["widensAccess"] is True


def test_widens_access_merges_the_principals_grants():
    """Allowlists union across grants: clearing one narrows the merge while another still names tables."""
    client = _client()
    client.grants.append(
        grant_row("g3", "data-steward", tableAllowlist=["items"], grantedAt="2025-01-03T00:00:00.000001+00:00")
    )
    tool = _tool(client, "change_grant")

    with_other = tool(grant_id="g1", clear_restrictions=["table_allowlist"])
    client.grants = [g for g in client.grants if g["grantId"] != "g3"]
    alone = tool(grant_id="g1", clear_restrictions=["table_allowlist"])

    assert with_other["widensAccess"] is False  # {items, orders} becomes {items}
    assert alone["widensAccess"] is True  # no allowlist is left


def test_apply_revokes_then_recreates_with_the_new_restrictions():
    client = _client()
    tool = _tool(client, "change_grant")
    code = tool(grant_id="g1", clear_restrictions=["allowed_metrics"])["confirmationCode"]

    result = tool(grant_id="g1", clear_restrictions=["allowed_metrics"], apply=True, confirmation_code=code)

    assert result["changed"] is True
    assert result["grant"]["tableAllowlist"] == ["orders"]
    assert "allowedMetrics" not in result["grant"]
    assert result["previous"]["allowedMetrics"] == ["revenue"]
    assert _writes(client) == ["delete", "create"]
    assert [c[1] for c in client.calls if c[0] == "delete"] == ["g1"]


@pytest.mark.parametrize(
    ("kwargs", "widens"),
    [
        ({"table_allowlist": ["orders", "items"]}, True),
        ({"table_allowlist": ["items"]}, True),
        ({"table_allowlist": []}, False),
        ({"allowed_metrics": ["revenue", "cost"]}, True),
        ({"allowed_metrics": []}, False),
        ({"column_denylist": {"orders": ["ssn"]}}, True),
        ({"column_denylist": {"items": ["ssn", "dob"]}}, True),
        ({"column_denylist": {"orders": ["ssn", "dob", "email"]}}, False),
    ],
)
def test_widens_access_compares_the_restriction_contents(kwargs, widens):
    client = _client()
    client.grants[1]["columnDenylist"] = {"orders": ["ssn", "dob"]}
    preview = _tool(client, "change_grant")(grant_id="g1", **kwargs)
    assert preview["widensAccess"] is widens


def test_apply_refuses_a_stale_or_missing_code():
    client = _client()
    tool = _tool(client, "change_grant")
    code = tool(grant_id="g1", allowed_metrics=[])["confirmationCode"]
    client.grants[1]["tableAllowlist"] = ["other"]  # changed after the preview

    assert tool(grant_id="g1", allowed_metrics=[], apply=True, confirmation_code=code)["error"] == "confirmation"
    assert tool(grant_id="g1", allowed_metrics=[], apply=True)["error"] == "confirmation"
    assert _writes(client) == []


def test_refuses_an_unknown_grant_and_an_unchanged_one():
    client = _client()
    tool = _tool(client, "change_grant")
    assert tool(grant_id="nope", allowed_metrics=[])["error"] == "not_found"
    assert tool(grant_id="g1", allowed_metrics=["revenue"])["error"] == "refused"
    assert _writes(client) == []


def test_refuses_the_last_full_control_grant():
    client = FakeGrantClient([grant_row("g-owner", "namespace-owner", pid="owner@x.com")])
    assert _tool(client, "change_grant")(grant_id="g-owner", table_allowlist=["t"])["error"] == "last_owner"
    assert _writes(client) == []


def test_refuses_an_agent_grant():
    client = FakeGrantClient(
        [grant_row("g-owner", "namespace-owner", pid="owner@x.com"), grant_row("g-ag", "data-analyst", ptype="Agent")]
    )
    assert _tool(client, "change_grant")(grant_id="g-ag", table_allowlist=["t"])["error"] == "refused"


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"clear_restrictions": ["role"]},
        {"table_allowlist": ["t"], "clear_restrictions": ["table_allowlist"]},
        {"table_allowlist": "orders"},
        {"grant_id": "bad id!", "table_allowlist": ["t"]},
    ],
)
def test_bad_arguments_are_refused_before_any_call(kwargs):
    client = _client()
    with pytest.raises(ValueError):
        _tool(client, "change_grant")(**{"grant_id": "g1", **kwargs})
    assert client.calls == []


def _apply_with_create(client: FakeGrantClient, create) -> dict[str, Any]:
    tool = _tool(client, "change_grant")
    code = tool(grant_id="g1", table_allowlist=["items"])["confirmationCode"]
    client.create_grant = create  # type: ignore[method-assign]
    return tool(grant_id="g1", table_allowlist=["items"], apply=True, confirmation_code=code)


def test_a_failed_recreate_restores_the_original_grant(sleeps):
    """The restore re-creates the grant under the original's id with a new grantedAt: one read settles it."""
    client = _client()
    real = client.create_grant
    attempts: list[dict[str, Any]] = []

    def fail_once(namespace_id, request, *, client_token):
        attempts.append(_wire_body(request))
        if len(attempts) == 1:
            raise CoaApiError("POST", "/x", 500, "boom")
        return real(namespace_id, request, client_token=client_token)

    result = _apply_with_create(client, fail_once)

    assert result["error"] == "partial"
    assert result["restored"] is True
    assert "original grant was re-created" in result["note"]
    assert result["current"]["grantId"] == "g1"
    assert attempts[1]["tableAllowlist"] == ["orders"]
    assert attempts[1]["allowedMetrics"] == ["revenue"]
    assert _principal_reads(client) == 1
    assert sleeps == []


@pytest.mark.parametrize("status", [500, 504])
def test_a_revoke_that_fails_may_have_committed_and_says_so(status):
    client = _client()
    tool = _tool(client, "change_grant")
    code = tool(grant_id="g1", table_allowlist=["items"])["confirmationCode"]

    def failing_delete(namespace_id, grant_id):
        raise CoaApiError("DELETE", "/x", status, "gateway timeout")

    client.delete_grant = failing_delete  # type: ignore[method-assign]
    result = tool(grant_id="g1", table_allowlist=["items"], apply=True, confirmation_code=code)
    assert result["error"] == "partial" and result["restored"] is None and result["current"] is None
    assert result["previous"]["grantId"] == "g1"
    assert "check list_grants" in result["note"]
    assert "create" not in [k for k, _ in client.calls]


def test_a_revoke_refused_outright_changes_nothing_and_raises():
    client = _client()
    tool = _tool(client, "change_grant")
    code = tool(grant_id="g1", table_allowlist=["items"])["confirmationCode"]

    def refused_delete(namespace_id, grant_id):
        raise CoaApiError("DELETE", "/x", 403, "forbidden")

    client.delete_grant = refused_delete  # type: ignore[method-assign]
    with pytest.raises(CoaApiError):
        tool(grant_id="g1", table_allowlist=["items"], apply=True, confirmation_code=code)


def test_the_write_lock_is_released_when_an_apply_raises(monkeypatch):
    client = _client()
    tool = _tool(client, "change_grant")
    code = tool(grant_id="g1", table_allowlist=["items"])["confirmationCode"]

    def refused_delete(namespace_id, grant_id):
        raise CoaApiError("DELETE", "/x", 403, "forbidden")

    client.delete_grant = refused_delete  # type: ignore[method-assign]
    with pytest.raises(CoaApiError):
        tool(grant_id="g1", table_allowlist=["items"], apply=True, confirmation_code=code)

    assert not grants_module._WRITE_LOCK.locked()


def test_a_refused_restore_says_the_principal_has_no_grant(sleeps):
    """Only when COA refused every create outright (a 4xx other than 409) is "no grant" certain."""
    client = _client()
    result = _apply_with_create(client, _refused)

    assert result["error"] == "partial"
    assert result["restored"] is False
    assert result["current"] is None
    assert "NO grant" in result["note"]
    assert "any other grant they hold applies without the revoked grant's restrictions" in result["note"]
    assert len(result["errors"]) == 2
    assert result["previous"]["grantId"] == "g1"
    assert _principal_reads(client) == 1
    assert sleeps == []


def test_failed_creates_that_may_have_committed_and_an_empty_listing_are_unknown(sleeps):
    """A timeout can follow a committed create; an empty listing then may just not show it yet."""
    client = _client()

    def always_fail(namespace_id, body, *, client_token):
        raise OSError("connection reset")

    result = _apply_with_create(client, always_fail)

    assert result["restored"] is None
    assert result["current"] is None
    assert result["note"].startswith("Unknown whether")
    assert "may have committed" in result["errors"][-1]
    assert _principal_reads(client) == grants_module._REREAD_ATTEMPTS
    assert sleeps == [grants_module._REREAD_DELAY_S] * 2


def test_a_conflicting_recreate_does_not_try_to_restore(sleeps):
    """A business 409 says the role is held, so an empty listing is lag, not "no grant"."""
    calls: list[int] = []

    def conflict(namespace_id, body, *, client_token):
        calls.append(1)
        raise CoaApiError("POST", "/x", 409, '{"message": "Grant already exists for this principal and role"}')

    result = _apply_with_create(_client(), conflict)

    assert result["error"] == "partial"
    assert result["restored"] is None
    assert result["current"] is None
    assert calls == [1]
    assert sleeps == [grants_module._REREAD_DELAY_S] * 2


def test_a_recreate_that_committed_before_failing_reports_the_change_made():
    """A timeout or 5xx can follow a committed create; the restore then 409s.
    The tool must report the grant COA holds, not "no grant"."""
    client = _client()
    real = client.create_grant
    attempts: list[dict[str, Any]] = []

    def commit_then_time_out(namespace_id, body, *, client_token):
        attempts.append(body)
        real(namespace_id, body, client_token=client_token)  # the restore 409s: the key is granted
        raise OSError("read timed out")

    result = _apply_with_create(client, commit_then_time_out)

    assert result["changed"] is True
    assert result["grant"]["tableAllowlist"] == ["items"]
    assert len(attempts) == 2
    # The restore met COA's 409 for the still-granted key: one analyst grant, not two.
    assert sum(1 for g in client.grants if g["role"] == "data-analyst") == 1


def test_change_grant_failed_re_read_reports_the_outcome_unknown(sleeps):
    client = _client()

    def fail_and_break_the_listing(namespace_id, body, *, client_token):
        def list_fails(*args, **kwargs):
            raise CoaApiError("GET", "/grants", 503, "unavailable")

        client.list_namespace_grants = list_fails  # type: ignore[method-assign]
        raise OSError("connection reset")

    result = _apply_with_create(client, fail_and_break_the_listing)

    assert result["error"] == "partial"
    assert result["restored"] is None
    assert result["current"] is None
    assert result["note"].startswith("Unknown whether")
    assert "re-read failed: CoaApiError" in result["errors"][-1]
    assert sleeps == []  # a failed read is not retried


def test_change_grant_re_read_ignores_the_principals_grant_of_another_role():
    """A grant of another role with the new restrictions is not this role's grant."""
    client = _client()
    client.grants.append(grant_row("g2", "data-steward", tableAllowlist=["items"], allowedMetrics=["revenue"]))

    result = _apply_with_create(client, _refused)

    assert "changed" not in result
    assert result["restored"] is False
    assert result["current"] is None


def _lagging_listing(client: FakeGrantClient, *, stale_reads: int, hide_new: bool) -> None:
    """After the delete, make the principal listing lag for ``stale_reads`` reads:
    still return the revoked g1, or (``hide_new``) not yet return grants created after the delete."""
    original = next(g for g in client.grants if g["grantId"] == "g1")
    real_list = client.list_namespace_grants
    real_delete = client.delete_grant
    reads: list[int] = []

    def delete(namespace_id, grant_id):
        out = real_delete(namespace_id, grant_id)
        before = {id(g) for g in client.grants}

        def lagging(namespace_id, *, principal=None, next_token=None, max_results=100):
            listed = real_list(namespace_id, principal=principal, next_token=next_token, max_results=max_results)
            if principal is not None and next_token is None:
                reads.append(1)
                if len(reads) <= stale_reads:
                    if hide_new:
                        return {"grants": [g for g in listed["grants"] if id(g) in before]}
                    return {"grants": [*listed["grants"], original]}
            return listed

        client.list_namespace_grants = lagging  # type: ignore[method-assign]
        return out

    client.delete_grant = delete  # type: ignore[method-assign]


def test_change_grant_re_read_still_listing_the_revoked_original_is_unknown(sleeps):
    """The principal listing is eventually consistent: the revoked original
    (same grantedAt) must not be read as a restored grant."""
    client = _client()
    _lagging_listing(client, stale_reads=99, hide_new=False)

    result = _apply_with_create(client, _refused)

    assert result["restored"] is None
    assert result["current"] is None
    assert "revoked original" in result["errors"][-1]
    assert _principal_reads(client) == grants_module._REREAD_ATTEMPTS
    assert sleeps == [grants_module._REREAD_DELAY_S] * 2


def test_change_grant_re_read_waits_for_the_revoked_original_to_go(sleeps):
    client = _client()
    _lagging_listing(client, stale_reads=1, hide_new=False)

    result = _apply_with_create(client, _refused)

    assert result["restored"] is False
    assert "NO grant" in result["note"]
    assert _principal_reads(client) == 2
    assert sleeps == [grants_module._REREAD_DELAY_S]


def _fail_then_restore(client: FakeGrantClient):
    real = client.create_grant
    attempts: list[int] = []

    def create(namespace_id, body, *, client_token):
        attempts.append(1)
        if len(attempts) == 1:
            raise CoaApiError("POST", "/x", 500, "boom")
        return real(namespace_id, body, client_token=client_token)

    return create


def test_change_grant_restore_not_yet_listed_is_waited_for(sleeps):
    """The listing goes original → nothing → restored grant: the empty step is lag, not "no grant"."""
    client = _client()
    _lagging_listing(client, stale_reads=1, hide_new=True)

    result = _apply_with_create(client, _fail_then_restore(client))

    assert result["restored"] is True
    assert result["current"]["grantId"] == "g1"
    assert _principal_reads(client) == 2
    assert sleeps == [grants_module._REREAD_DELAY_S]


def test_change_grant_restore_never_listed_is_unknown(sleeps):
    client = _client()
    _lagging_listing(client, stale_reads=99, hide_new=True)

    result = _apply_with_create(client, _fail_then_restore(client))

    assert result["restored"] is None
    assert result["current"] is None
    assert "may have committed" in result["errors"][-1]
    assert sleeps == [grants_module._REREAD_DELAY_S] * 2


def test_change_grant_refused_create_then_restore_not_yet_listed_is_waited_for(sleeps):
    """A refused create proves nothing landed, but the restore did: an empty listing is then lag."""
    client = _client()
    _lagging_listing(client, stale_reads=1, hide_new=True)
    real = client.create_grant
    attempts: list[int] = []

    def refuse_then_restore(namespace_id, body, *, client_token):
        attempts.append(1)
        if len(attempts) == 1:
            _refused(namespace_id, body, client_token=client_token)
        return real(namespace_id, body, client_token=client_token)

    result = _apply_with_create(client, refuse_then_restore)

    assert result["restored"] is True
    assert result["current"]["grantId"] == "g1"
    assert _principal_reads(client) == 2
    assert sleeps == [grants_module._REREAD_DELAY_S]


def test_change_grant_refused_create_and_a_restore_that_may_have_committed_is_unknown(sleeps):
    """The restore timed out, so it may have landed: an empty listing is not "no grant"."""
    client = _client()
    attempts: list[int] = []

    def refuse_then_time_out(namespace_id, body, *, client_token):
        attempts.append(1)
        if len(attempts) == 1:
            _refused(namespace_id, body, client_token=client_token)
        raise OSError("read timed out")

    result = _apply_with_create(client, refuse_then_time_out)

    assert result["restored"] is None
    assert result["current"] is None
    assert "restore failed: OSError" in result["errors"][1]
    assert "may have committed" in result["errors"][-1]
    assert sleeps == [grants_module._REREAD_DELAY_S] * 2


def test_change_grant_create_and_restore_both_5xx_is_unknown(sleeps):
    """A 5xx is no proof COA refused the create: either may have landed."""
    client = _client()

    def server_error(namespace_id, body, *, client_token):
        raise CoaApiError("POST", "/x", 500, "boom")

    result = _apply_with_create(client, server_error)

    assert result["restored"] is None
    assert result["current"] is None
    assert "may have committed" in result["errors"][-1]
    assert sleeps == [grants_module._REREAD_DELAY_S] * 2


def test_change_grant_timed_out_create_and_refused_restore_is_unknown(sleeps):
    """A create that timed out may have landed even when the restore is refused (403):
    an empty listing must read as unknown, not "no grant"."""
    client = _client()
    _lagging_listing(client, stale_reads=99, hide_new=True)
    attempts: list[int] = []

    def time_out_then_refuse(namespace_id, body, *, client_token):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("read timed out")
        raise CoaApiError("POST", "/x", 403, "Forbidden")

    result = _apply_with_create(client, time_out_then_refuse)

    assert result["restored"] is None
    assert result["current"] is None
    assert sleeps == [grants_module._REREAD_DELAY_S] * 2


def test_a_stored_value_the_model_refuses_fails_before_the_revoke():
    """The restore request is built from COA's listing: a value it cannot hold must stop the change up front."""
    client = _client()
    client.grants[1]["tableAllowlist"] = ["t" * 5000]

    with pytest.raises(ValueError):
        _tool(client, "change_grant")(grant_id="g1", allowed_metrics=["cost"])

    assert _writes(client) == []


def test_a_role_granted_again_with_other_restrictions_is_reported_as_current():
    """A business 409 on the re-create: someone granted the role meanwhile, with restrictions of their own."""
    client = _client()

    def granted_meanwhile(namespace_id, body, *, client_token):
        client.grants.append(
            grant_row("g1", "data-analyst", tableAllowlist=["other"], grantedAt="2025-02-01T00:00:00.000001+00:00")
        )
        raise CoaApiError("POST", "/x", 409, '{"message": "Grant already exists for this principal and role"}')

    result = _apply_with_create(client, granted_meanwhile)

    assert result["error"] == "partial"
    assert result["restored"] is False
    assert result["current"]["tableAllowlist"] == ["other"]
    assert "granted again meanwhile" in result["note"]
