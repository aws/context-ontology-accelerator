# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Namespace grant tools (grant.smithy) and the safeguards COA lacks."""

from __future__ import annotations

import threading
import time
import uuid
from unittest.mock import patch

import pytest
from coa_workflow_agents.clients.coa_api_client import CoaApiError
from coa_workflow_agents.tools import grants as grants_module
from coa_workflow_agents.tools.grants import build_grant_tools
from structlog.testing import capture_logs

from tests.unit.conftest import BLIND, GRANT_NS, FakeGrantClient, FakePlatformGrantClient, grant_row, platform_grant_row

pytestmark = pytest.mark.unit

NS = GRANT_NS
OTHER_NS = "22222222-2222-4222-8222-222222222222"


def _tool(client: FakeGrantClient, name: str, namespace_id: str = NS):
    return next(t for t in build_grant_tools(client, namespace_id) if t.tool_name == name)  # type: ignore[arg-type]


def _writes(client: FakeGrantClient) -> list[str]:
    return [c[0] for c in client.calls if c[0] in ("create", "delete")]


def test_mutating_tool_names_are_exactly_the_writers():
    assert {
        "grant_role",
        "revoke_grant",
        "change_grant",
        "grant_platform_role",
        "revoke_platform_grant",
    } == grants_module.MUTATING_TOOL_NAMES


# ── list ────────────────────────────────────────────────────────────────


def test_list_grants_follows_every_page_and_filters_by_coa_principal_key():
    client = FakeGrantClient([grant_row("g1", "namespace-owner"), grant_row("g2", "data-analyst", pid="Bob+1@X.com")])
    assert [g["grantId"] for g in _tool(client, "list_grants")()["grants"]] == ["g1", "g2"]
    one = _tool(client, "list_grants")(principal_type="User", principal_id="Bob+1@X.com")
    assert [g["grantId"] for g in one["grants"]] == ["g2"]
    assert ("list", ("User::bob%2B1@x.com", None)) in client.calls


def test_list_grants_needs_both_principal_fields():
    with pytest.raises(ValueError, match="both"):
        _tool(FakeGrantClient(), "list_grants")(principal_type="User")


def test_list_my_grants_follows_every_page():
    client = FakeGrantClient()
    assert _tool(client, "list_my_grants")()["grants"] == [
        {"namespaceId": "GLOBAL", "role": "platform-admin"},
        {"namespaceId": NS, "role": "data-analyst"},
    ]
    assert [c for c in client.calls if c[0] == "mine"] == [("mine", None), ("mine", "2")]


# ── grant_role ──────────────────────────────────────────────────────────


def test_grant_preview_changes_nothing_then_apply_sends_camelcase_restrictions():
    client = FakeGrantClient()
    tool = _tool(client, "grant_role")
    args = {
        "principal_type": "User",
        "principal_id": "analyst@x.com",
        "role": "data-analyst",
        "table_allowlist": ["sales.orders"],
        "column_denylist": {"sales.orders": ["card_number"]},
        "allowed_metrics": [],
    }
    preview = tool(**args)
    assert preview["dryRun"] is True and preview["fullControl"] is False
    assert preview["existingGrants"] == []
    assert _writes(client) == []

    result = tool(**args, apply=True, confirmation_code=preview["confirmationCode"])

    (_, (body, token)) = next(c for c in client.calls if c[0] == "create")
    assert body == {
        "principalType": "User",
        "principalId": "analyst@x.com",
        "role": "data-analyst",
        "tableAllowlist": ["sales.orders"],
        "columnDenylist": {"sales.orders": ["card_number"]},
        "allowedMetrics": [],  # an empty list means "no metrics", so it is sent
    }
    assert uuid.UUID(token).version == 4
    assert result["grant"]["grantId"] == "g-new"


def test_each_grant_apply_sends_a_fresh_client_token():
    client = FakeGrantClient()
    tool = _tool(client, "grant_role")
    for pid in ("a1@x.com", "a2@x.com"):
        code = tool(principal_type="User", principal_id=pid, role="data-analyst")["confirmationCode"]
        tool(principal_type="User", principal_id=pid, role="data-analyst", apply=True, confirmation_code=code)
    tokens = [c[1][1] for c in client.calls if c[0] == "create"]
    assert len(tokens) == 2 and len(set(tokens)) == 2
    assert all(uuid.UUID(t).version == 4 for t in tokens)


def test_grant_apply_refuses_a_grant_made_after_the_preview():
    client = FakeGrantClient()
    tool = _tool(client, "grant_role")
    args = {"principal_type": "User", "principal_id": "a@x.com", "role": "data-analyst"}
    code = tool(**args)["confirmationCode"]
    conflict = CoaApiError("POST", "/grants", 409, '{"message": "Grant already exists"}')
    with patch.object(client, "create_grant", side_effect=conflict):
        result = tool(**args, apply=True, confirmation_code=code)
    assert result["error"] == "refused" and "meanwhile" in result["errors"][0]


def test_grant_apply_replayed_after_success_is_refused_as_already_held():
    client = FakeGrantClient()
    tool = _tool(client, "grant_role")
    args = {"principal_type": "User", "principal_id": "a@x.com", "role": "data-analyst"}
    code = tool(**args)["confirmationCode"]
    assert tool(**args, apply=True, confirmation_code=code)["dryRun"] is False

    replay = tool(**args, apply=True, confirmation_code=code)

    assert replay["error"] == "refused" and "already holds" in replay["errors"][0]
    assert _writes(client) == ["create"]


def test_grant_apply_reraises_a_client_token_conflict():
    client = FakeGrantClient()
    tool = _tool(client, "grant_role")
    args = {"principal_type": "User", "principal_id": "a@x.com", "role": "data-analyst"}
    code = tool(**args)["confirmationCode"]
    conflict = CoaApiError("POST", "/grants", 409, '{"message": "clientToken reused with different parameters"}')
    with patch.object(client, "create_grant", side_effect=conflict), pytest.raises(CoaApiError):
        tool(**args, apply=True, confirmation_code=code)


def test_grant_preview_lists_the_principals_other_grants():
    client = FakeGrantClient(
        [grant_row("g-owner", "namespace-owner", pid="owner@x.com"), grant_row("g1", "data-analyst")]
    )
    preview = _tool(client, "grant_role")(principal_type="User", principal_id="a@x.com", role="data-steward")
    assert [g["grantId"] for g in preview["existingGrants"]] == ["g1"]


def test_grant_preview_flags_full_control_roles():
    assert _tool(FakeGrantClient(), "grant_role")(
        principal_type="Group", principal_id="admins", role="namespace-maintainer"
    )["fullControl"]


def test_grant_apply_needs_the_code_of_exactly_this_grant():
    client = FakeGrantClient()
    tool = _tool(client, "grant_role")
    base = {"principal_type": "User", "principal_id": "a2@x.com", "role": "data-analyst"}
    code = tool(**base, table_allowlist=["sales.orders"])["confirmationCode"]
    for changed, namespace_id in (
        ({**base, "role": "data-steward"}, NS),
        ({**base, "principal_id": "a3@x.com", "table_allowlist": ["sales.orders"]}, NS),
        (base, NS),  # the restriction dropped: an unrestricted grant
        ({**base, "table_allowlist": ["sales.refunds"]}, NS),
        ({**base, "table_allowlist": ["sales.orders"]}, OTHER_NS),
    ):
        refused = _tool(client, "grant_role", namespace_id)(**changed, apply=True, confirmation_code=code)
        assert refused["error"] == "confirmation", changed
    assert _writes(client) == []


_BAD_PRINCIPAL_CHARS = ["<", ">", '"', "`", "\\", "#", "|", "\x00", "\x1f", "\x7f"]


@pytest.mark.parametrize("char", _BAD_PRINCIPAL_CHARS)
def test_grant_refuses_every_character_coa_excludes_from_principal_ids(char):
    client = FakeGrantClient()
    with pytest.raises(ValueError, match="principal_id"):
        _tool(client, "grant_role")(principal_type="User", principal_id=f"a{char}b", role="data-analyst")
    assert client.calls == []


def test_grant_accepts_the_longest_principal_id_and_the_largest_restrictions():
    preview = _tool(FakeGrantClient(), "grant_role")(
        principal_type="Group",
        principal_id="g" * 256,
        role="data-analyst",
        table_allowlist=["t" * 1024] * 1000,
        column_denylist={"t" * 1024: ["c" * 1024] * 1000},
        allowed_metrics=["m" * 256],
    )
    assert preview["dryRun"] is True


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"principal_type": "Agent", "principal_id": "bot", "role": "data-analyst"}, "Agent"),
        ({"principal_type": "Robot", "principal_id": "bot", "role": "data-analyst"}, "User"),
        ({"principal_type": "User", "principal_id": "a::b", "role": "data-analyst"}, "principal_id"),
        ({"principal_type": "User", "principal_id": "a#b", "role": "data-analyst"}, "principal_id"),
        ({"principal_type": "User", "principal_id": "", "role": "data-analyst"}, "principal_id"),
        ({"principal_type": "User", "principal_id": "x" * 257, "role": "data-analyst"}, "principal_id"),
        ({"principal_type": "User", "principal_id": "a@x.com", "role": "bad role"}, "role"),
        ({"principal_type": "User", "principal_id": "a@x.com", "role": "r", "table_allowlist": "t"}, "table_allowlist"),
        (
            {"principal_type": "User", "principal_id": "a@x.com", "role": "r", "allowed_metrics": [""]},
            "allowed_metrics",
        ),
        ({"principal_type": "User", "principal_id": "a@x.com", "role": "r", "column_denylist": {"t": "c"}}, "column"),
        ({"principal_type": "User", "principal_id": "a@x.com", "role": "r", "table_allowlist": ["t"] * 1001}, "1000"),
        (
            {"principal_type": "User", "principal_id": "a@x.com", "role": "r", "allowed_metrics": ["m" * 257]},
            "256",
        ),
        (
            {"principal_type": "User", "principal_id": "a@x.com", "role": "r", "column_denylist": {"t": ["c" * 1025]}},
            "1024",
        ),
        ({"principal_type": "User", "principal_id": "a@x.com", "role": "r", "column_denylist": ["t"]}, "map at most"),
        (
            {"principal_type": "User", "principal_id": "a@x.com", "role": "r", "column_denylist": {"": ["c"]}},
            "table names",
        ),
        (
            {"principal_type": "User", "principal_id": "a@x.com", "role": "r", "column_denylist": {"t" * 1025: ["c"]}},
            "table names",
        ),
    ],
)
def test_grant_refuses_bad_input_before_calling_coa(kwargs, match):
    client = FakeGrantClient()
    with pytest.raises(ValueError, match=match):
        _tool(client, "grant_role")(**kwargs)
    assert client.calls == []


def test_grant_refuses_a_role_this_namespace_does_not_have():
    result = _tool(FakeGrantClient(), "grant_role")(
        principal_type="User", principal_id="a@x.com", role="platform-admin"
    )
    assert result["error"] == "refused" and "platform-admin" in result["errors"][0]


def test_grant_refuses_a_role_the_principal_already_holds():
    client = FakeGrantClient(
        [grant_row("g-owner", "namespace-owner", pid="owner@x.com"), grant_row("g1", "data-analyst")]
    )
    result = _tool(client, "grant_role")(principal_type="User", principal_id="a@x.com", role="data-analyst")
    assert result["error"] == "refused"
    assert _writes(client) == []


# ── revoke_grant ────────────────────────────────────────────────────────


def test_revoke_preview_then_apply_returns_the_grant():
    client = FakeGrantClient(
        [grant_row("g-owner", "namespace-owner", pid="owner@x.com"), grant_row("g1", "data-analyst")]
    )
    tool = _tool(client, "revoke_grant")
    preview = tool(grant_id="g1")
    assert preview["dryRun"] is True and preview["grant"]["role"] == "data-analyst"
    assert _writes(client) == []

    result = tool(grant_id="g1", apply=True, confirmation_code=preview["confirmationCode"])

    assert result == {"dryRun": False, "revoked": True, "grant": preview["grant"]}
    assert _writes(client) == ["delete"]


def test_revoke_refuses_an_id_not_listed_in_this_namespace():
    client = FakeGrantClient()
    assert _tool(client, "revoke_grant")(grant_id="nope", apply=True, confirmation_code="x")["error"] == "not_found"
    assert _writes(client) == []


@pytest.mark.parametrize("role", ["namespace-owner", "namespace-maintainer"])
def test_revoke_refuses_the_last_full_control_grant(role):
    client = FakeGrantClient([grant_row("g1", role), grant_row("g2", "data-steward", pid="s@x.com")])
    result = _tool(client, "revoke_grant")(grant_id="g1")
    assert result["error"] == "last_owner"
    assert _writes(client) == []


def test_revoke_allows_an_owner_when_a_maintainer_remains():
    client = FakeGrantClient(
        [grant_row("g1", "namespace-owner"), grant_row("g2", "namespace-maintainer", ptype="Group", pid="admins")]
    )
    assert _tool(client, "revoke_grant")(grant_id="g1")["dryRun"] is True


def test_revoke_does_not_count_an_agent_owner_as_a_remaining_owner():
    client = FakeGrantClient(
        [grant_row("g1", "namespace-owner"), grant_row("g2", "namespace-owner", ptype="Agent", pid="bot")]
    )
    assert _tool(client, "revoke_grant")(grant_id="g1")["error"] == "last_owner"
    assert _writes(client) == []


def test_revoke_apply_rechecks_the_last_owner_after_the_preview():
    client = FakeGrantClient([grant_row("g1", "namespace-owner"), grant_row("g2", "namespace-owner", pid="b@x.com")])
    tool = _tool(client, "revoke_grant")
    code = tool(grant_id="g1")["confirmationCode"]
    client.grants = [g for g in client.grants if g["grantId"] != "g2"]  # the other owner went after the preview

    assert tool(grant_id="g1", apply=True, confirmation_code=code)["error"] == "last_owner"
    assert _writes(client) == []


def test_revoke_code_binds_the_grant_and_the_namespace():
    client = FakeGrantClient(
        [grant_row("g-owner", "namespace-owner", pid="owner@x.com"), grant_row("g1", "data-analyst")]
    )
    code = _tool(client, "revoke_grant")(grant_id="g1")["confirmationCode"]
    # The same grant id in another namespace.
    assert _tool(client, "revoke_grant", OTHER_NS)(grant_id="g1", apply=True, confirmation_code=code)["error"] == (
        "confirmation"
    )
    # The grant changed between preview and apply.
    client.grants[1]["tableAllowlist"] = ["sales.orders"]
    assert _tool(client, "revoke_grant")(grant_id="g1", apply=True, confirmation_code=code)["error"] == "confirmation"
    assert _writes(client) == []


def test_revoke_apply_needs_the_code():
    client = FakeGrantClient(
        [grant_row("g-owner", "namespace-owner", pid="owner@x.com"), grant_row("g1", "data-analyst")]
    )
    assert _tool(client, "revoke_grant")(grant_id="g1", apply=True, confirmation_code="nope")["error"] == "confirmation"
    assert _writes(client) == []


@pytest.mark.parametrize("bad", ["", "a/b", "..", "x" * 1025])
def test_revoke_refuses_a_malformed_grant_id(bad):
    client = FakeGrantClient()
    with pytest.raises(ValueError):
        _tool(client, "revoke_grant")(grant_id=bad)
    assert client.calls == []


# ── platform grants ─────────────────────────────────────────────────────


def test_list_platform_grants_follows_every_page_and_filters_by_principal_key():
    client = FakePlatformGrantClient(
        [platform_grant_row("p1", "platform-admin"), platform_grant_row("p2", "platform-viewer", "User", "Bob+1@X.com")]
    )
    tool = _tool(client, "list_platform_grants")
    assert [g["grantId"] for g in tool()["grants"]] == ["p1", "p2"]
    assert [g["grantId"] for g in tool(principal_type="User", principal_id="Bob+1@X.com")["grants"]] == ["p2"]
    assert ("plist", ("User::bob%2B1@x.com", None, 100)) in client.calls
    with pytest.raises(ValueError, match="both"):
        tool(principal_type="User")
    with pytest.raises(ValueError, match="Agent"):
        tool(principal_type="Agent", principal_id="bot")
    with pytest.raises(ValueError, match="principal_id"):
        tool(principal_type="User", principal_id="a#b")


def test_grant_platform_role_preview_then_apply():
    client = FakePlatformGrantClient()
    tool = _tool(client, "grant_platform_role")
    args = {"principal_type": "User", "principal_id": "viewer@x.com", "role": "platform-viewer"}
    preview = tool(**args)
    assert preview["dryRun"] is True and preview["fullControl"] is False and preview["existingGrants"] == []
    assert _writes(client) == []

    result = tool(**args, apply=True, confirmation_code=preview["confirmationCode"])

    (_, (body, token)) = next(c for c in client.calls if c[0] == "create")
    assert body == {"principalType": "User", "principalId": "viewer@x.com", "role": "platform-viewer"}
    assert uuid.UUID(token).version == 4
    assert result["grant"]["grantId"] == "p-new"


def test_grant_platform_role_flags_platform_admin_as_full_control():
    preview = _tool(FakePlatformGrantClient(), "grant_platform_role")(
        principal_type="User", principal_id="a@x.com", role="platform-admin"
    )
    assert preview["fullControl"] is True


def test_grant_platform_role_code_binds_the_exact_grant():
    client = FakePlatformGrantClient()
    tool = _tool(client, "grant_platform_role")
    base = {"principal_type": "User", "principal_id": "a@x.com", "role": "platform-viewer"}
    code = tool(**base)["confirmationCode"]
    for changed in ({**base, "role": "platform-admin"}, {**base, "principal_id": "b@x.com"}):
        assert tool(**changed, apply=True, confirmation_code=code)["error"] == "confirmation"
    # A namespace grant's code does not authorize the platform grant, and vice versa.
    ns_code = _tool(client, "grant_role")(**{**base, "role": "data-analyst"})["confirmationCode"]
    assert tool(**base, apply=True, confirmation_code=ns_code)["error"] == "confirmation"
    assert _writes(client) == []


def test_grant_platform_role_refuses_a_namespace_role_and_a_duplicate():
    client = FakePlatformGrantClient(
        [platform_grant_row("p1", "platform-admin"), platform_grant_row("p2", "platform-viewer", "User", "a@x.com")]
    )
    tool = _tool(client, "grant_platform_role")
    ns_role = tool(principal_type="User", principal_id="a@x.com", role="namespace-owner")
    assert ns_role["error"] == "refused" and "platform role" in ns_role["errors"][0]
    dup = tool(principal_type="User", principal_id="a@x.com", role="platform-viewer")
    assert dup["error"] == "refused" and "already holds" in dup["errors"][0]
    assert _writes(client) == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"principal_type": "Agent", "principal_id": "bot", "role": "platform-viewer"},
        {"principal_type": "User", "principal_id": "a#b", "role": "platform-viewer"},
        {"principal_type": "User", "principal_id": "a@x.com", "role": "bad role"},
    ],
)
def test_grant_platform_role_refuses_bad_input_before_calling_coa(kwargs):
    client = FakePlatformGrantClient()
    with pytest.raises(ValueError):
        _tool(client, "grant_platform_role")(**kwargs)
    assert client.calls == []


def test_grant_platform_role_refuses_a_grant_made_after_the_preview():
    client = FakePlatformGrantClient()
    tool = _tool(client, "grant_platform_role")
    args = {"principal_type": "User", "principal_id": "a@x.com", "role": "platform-viewer"}
    code = tool(**args)["confirmationCode"]
    conflict = CoaApiError("POST", "/grants", 409, '{"message": "Grant already exists"}')
    with patch.object(client, "create_platform_grant", side_effect=conflict):
        assert tool(**args, apply=True, confirmation_code=code)["error"] == "refused"
    token_conflict = CoaApiError("POST", "/grants", 409, '{"message": "clientToken reused"}')
    with patch.object(client, "create_platform_grant", side_effect=token_conflict), pytest.raises(CoaApiError):
        tool(**args, apply=True, confirmation_code=code)
    for other in (CoaApiError("POST", "/grants", 500, "boom"), CoaApiError("POST", "/grants", 404, "role not found")):
        with patch.object(client, "create_platform_grant", side_effect=other), pytest.raises(CoaApiError):
            tool(**args, apply=True, confirmation_code=code)


def test_revoke_platform_grant_preview_then_apply():
    client = FakePlatformGrantClient(
        [platform_grant_row("p1", "platform-admin"), platform_grant_row("p2", "platform-viewer", "User", "v@x.com")]
    )
    tool = _tool(client, "revoke_platform_grant")
    preview = tool(grant_id="p2")
    assert preview["dryRun"] is True and "IdP group mapping" not in preview["note"]
    assert _writes(client) == []
    result = tool(grant_id="p2", apply=True, confirmation_code=preview["confirmationCode"])
    assert result == {"dryRun": False, "revoked": True, "grant": preview["grant"]}
    assert [c for c in client.calls if c[0] == "delete"] == [("delete", "p2")]


def test_revoke_platform_grant_warns_that_a_seeded_mapping_comes_back():
    client = FakePlatformGrantClient(
        [
            platform_grant_row("p-seed", "platform-viewer", pid="Viewers", grantedBy="system"),
            platform_grant_row("p1", "platform-admin"),
        ]
    )
    assert "next COA deploy re-creates it" in _tool(client, "revoke_platform_grant")(grant_id="p-seed")["note"]


def test_revoke_platform_grant_does_not_call_a_user_named_system_a_seeded_mapping():
    client = FakePlatformGrantClient(
        [
            platform_grant_row("p-u", "platform-viewer", "User", "v@x.com", grantedBy="system"),
            platform_grant_row("p1", "platform-admin"),
        ]
    )
    assert "IdP group mapping" not in _tool(client, "revoke_platform_grant")(grant_id="p-u")["note"]


def test_revoke_platform_grant_reports_a_grant_revoked_after_the_preview():
    client = FakePlatformGrantClient(
        [platform_grant_row("p1", "platform-admin"), platform_grant_row("p2", "platform-viewer", "User", "v@x.com")]
    )
    tool = _tool(client, "revoke_platform_grant")
    code = tool(grant_id="p2")["confirmationCode"]
    gone = CoaApiError("DELETE", "/grants/p2", 404, '{"message": "Platform grant not found"}')
    with patch.object(client, "delete_platform_grant", side_effect=gone):
        assert tool(grant_id="p2", apply=True, confirmation_code=code)["error"] == "not_found"
    with (
        patch.object(client, "delete_platform_grant", side_effect=CoaApiError("DELETE", "/grants/p2", 500, "boom")),
        pytest.raises(CoaApiError),
    ):
        tool(grant_id="p2", apply=True, confirmation_code=code)


def test_revoke_platform_grant_refuses_the_last_admin():
    client = FakePlatformGrantClient(
        [
            platform_grant_row("p1", "platform-admin"),
            platform_grant_row("p2", "platform-admin", "Agent", "bot"),  # never authorizes anything
            platform_grant_row("p3", "platform-viewer", "User", "v@x.com"),
        ]
    )
    assert _tool(client, "revoke_platform_grant")(grant_id="p1")["error"] == "last_admin"
    assert _writes(client) == []


def test_revoke_platform_grant_apply_rechecks_the_last_admin_after_the_preview():
    client = FakePlatformGrantClient(
        [platform_grant_row("p1", "platform-admin"), platform_grant_row("p2", "platform-admin", "User", "a@x.com")]
    )
    tool = _tool(client, "revoke_platform_grant")
    code = tool(grant_id="p1")["confirmationCode"]
    client.platform = [g for g in client.platform if g["grantId"] != "p2"]  # the other admin went after the preview

    assert tool(grant_id="p1", apply=True, confirmation_code=code)["error"] == "last_admin"
    assert _writes(client) == []


def test_revoke_platform_grant_allows_an_admin_when_another_remains():
    client = FakePlatformGrantClient(
        [platform_grant_row("p1", "platform-admin"), platform_grant_row("p2", "platform-admin", "User", "a@x.com")]
    )
    assert _tool(client, "revoke_platform_grant")(grant_id="p1")["dryRun"] is True


def test_revoke_platform_grant_refuses_an_unlisted_id_and_a_changed_grant():
    client = FakePlatformGrantClient(
        [platform_grant_row("p1", "platform-admin"), platform_grant_row("p2", "platform-viewer", "User", "v@x.com")]
    )
    tool = _tool(client, "revoke_platform_grant")
    assert tool(grant_id="nope", apply=True, confirmation_code="x")["error"] == "not_found"
    code = tool(grant_id="p2")["confirmationCode"]
    client.platform[1]["grantedAt"] = "later"
    assert tool(grant_id="p2", apply=True, confirmation_code=code)["error"] == "confirmation"
    # A namespace revoke code for the same id does not authorize it either.
    client.grants.append(grant_row("p2", "data-analyst"))
    ns_code = _tool(client, "revoke_grant")(grant_id="p2")["confirmationCode"]
    assert tool(grant_id="p2", apply=True, confirmation_code=ns_code)["error"] == "confirmation"
    assert _writes(client) == []


@pytest.mark.parametrize("bad", ["", "a/b", "..", "x" * 1025])
def test_revoke_platform_grant_refuses_a_malformed_grant_id(bad):
    client = FakePlatformGrantClient()
    with pytest.raises(ValueError):
        _tool(client, "revoke_platform_grant")(grant_id=bad)
    assert client.calls == []


# ── merged restrictions, blind callers, concurrent revokes ─────────────


def _analyst(gid: str, role: str, **restrictions):
    return grant_row(gid, role, pid="a@x.com", **restrictions)


def _owner_pair() -> list:
    return [grant_row("o1", "namespace-owner", pid="o1@x.com"), grant_row("o2", "namespace-owner", pid="o2@x.com")]


def test_revoking_the_only_grant_that_names_an_allowlist_widens_access():
    client = FakeGrantClient(
        [*_owner_pair(), _analyst("g1", "data-analyst", tableAllowlist=["orders"]), _analyst("g2", "data-steward")]
    )

    preview = _tool(client, "revoke_grant")(grant_id="g1")

    assert [g["grantId"] for g in preview["otherGrants"]] == ["g2"]
    assert preview["widensAccess"] is True
    assert "grants merge" in preview["note"]


def test_revoking_one_of_two_allowlists_narrows_the_merge():
    client = FakeGrantClient(
        [
            *_owner_pair(),
            _analyst("g1", "data-analyst", tableAllowlist=["orders"]),
            _analyst("g2", "data-steward", tableAllowlist=["items"]),
        ]
    )

    assert _tool(client, "revoke_grant")(grant_id="g1")["widensAccess"] is False


def test_revoking_a_principals_last_grant_is_not_a_wider_one():
    client = FakeGrantClient([*_owner_pair(), _analyst("g1", "data-analyst", tableAllowlist=["orders"])])

    preview = _tool(client, "revoke_grant")(grant_id="g1")

    assert preview["otherGrants"] == [] and preview["widensAccess"] is False


def test_a_second_grant_with_its_own_allowlist_widens_access_and_a_denylist_does_not():
    client = FakeGrantClient([*_owner_pair(), _analyst("g1", "data-analyst", tableAllowlist=["orders"])])
    tool = _tool(client, "grant_role")

    wider = tool(principal_type="User", principal_id="a@x.com", role="data-steward", table_allowlist=["items"])
    narrower = tool(
        principal_type="User", principal_id="a@x.com", role="data-steward", column_denylist={"orders": ["ssn"]}
    )
    first = tool(principal_type="User", principal_id="new@x.com", role="data-steward", table_allowlist=["items"])

    assert wider["widensAccess"] is True
    assert narrower["widensAccess"] is False
    assert first["widensAccess"] is False
    assert "grants merge" in wider["note"]


def test_the_previews_say_when_the_caller_cannot_see_all_restrictions():
    client = FakeGrantClient([*_owner_pair(), _analyst("g1", "data-analyst", tableAllowlist=["orders"])])
    client.sources_error = BLIND

    revoke = _tool(client, "revoke_grant")(grant_id="g1")
    grant = _tool(client, "grant_role")(principal_type="User", principal_id="b@x.com", role="data-steward")

    assert "hides table and column restrictions" in revoke["note"]
    assert "hides table and column restrictions" in grant["note"]


def _race(first, second) -> list[dict]:
    """Run two zero-argument callables on two threads at once; a thread that raises re-raises here."""
    results: list[dict] = [{}, {}]
    errors: list[BaseException] = []

    def run(n: int, call) -> None:
        try:
            results[n] = call()
        except BaseException as exc:  # re-raised on the test's thread
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(n, c)) for n, c in enumerate((first, second))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    return results


class _SlowOwners(FakeGrantClient):
    def list_namespace_grants(self, *args, **kwargs):
        # Read first, then wait: both threads have seen both owners before either one deletes.
        answer = super().list_namespace_grants(*args, **kwargs)
        time.sleep(0.05)
        return answer


class _SlowAdmins(FakePlatformGrantClient):
    def list_platform_grants(self, *args, **kwargs):
        answer = super().list_platform_grants(*args, **kwargs)
        time.sleep(0.05)
        return answer


@pytest.mark.parametrize(
    ("client_factory", "tool_name", "ids", "loser"),
    [
        (lambda: _SlowOwners(_owner_pair()), "revoke_grant", ("o1", "o2"), "last_owner"),
        (
            lambda: _SlowAdmins(
                [platform_grant_row("p1", "platform-admin"), platform_grant_row("p2", "platform-admin")]
            ),
            "revoke_platform_grant",
            ("p1", "p2"),
            "last_admin",
        ),
    ],
    ids=["owners", "platform-admins"],
)
def test_two_runs_revoking_the_last_two_at_once_cannot_both_pass_the_check(client_factory, tool_name, ids, loser):
    client = client_factory()
    # Two runs of one server each build their own tools: the lock must not belong to one build.
    run_a, run_b = _tool(client, tool_name), _tool(client, tool_name)
    code_a = run_a(grant_id=ids[0])["confirmationCode"]
    code_b = run_b(grant_id=ids[1])["confirmationCode"]

    results = _race(
        lambda: run_a(grant_id=ids[0], apply=True, confirmation_code=code_a),
        lambda: run_b(grant_id=ids[1], apply=True, confirmation_code=code_b),
    )

    assert sorted(r.get("error", "") for r in results) == ["", loser]
    remaining = client.platform if tool_name == "revoke_platform_grant" else client.grants
    assert len(remaining) == 1


class _SlowRevoke(_SlowOwners):
    def delete_grant(self, *args, **kwargs):
        answer = super().delete_grant(*args, **kwargs)
        time.sleep(0.05)  # the other run's revoke would land here, before this run's re-create
        return answer


def test_two_runs_changing_the_two_owners_grants_at_once_run_one_after_the_other():
    client = _SlowRevoke(_owner_pair())
    run_a, run_b = _tool(client, "change_grant"), _tool(client, "change_grant")
    code_a = run_a(grant_id="o1", table_allowlist=["orders"])["confirmationCode"]
    code_b = run_b(grant_id="o2", table_allowlist=["orders"])["confirmationCode"]
    client.calls.clear()

    results = _race(
        lambda: run_a(grant_id="o1", table_allowlist=["orders"], apply=True, confirmation_code=code_a),
        lambda: run_b(grant_id="o2", table_allowlist=["orders"], apply=True, confirmation_code=code_b),
    )

    assert all(r.get("changed") for r in results)
    # Without the lock both revokes land before either re-create.
    assert [c[0] for c in client.calls if c[0] in ("delete", "create")] == ["delete", "create", "delete", "create"]


def test_the_wait_for_the_write_lock_is_bounded_by_the_configured_wait(monkeypatch):
    waits: list[float] = []

    class SpyLock:
        def acquire(self, timeout: float = -1) -> bool:
            waits.append(timeout)
            return True

        def release(self) -> None:
            pass

    monkeypatch.setattr(grants_module, "_WRITE_LOCK", SpyLock())
    monkeypatch.setattr(grants_module, "_LOCK_WAIT_S", 7.5)
    client = FakeGrantClient(_owner_pair())
    tool = _tool(client, "revoke_grant")

    tool(grant_id="o1", apply=True, confirmation_code=tool(grant_id="o1")["confirmationCode"])

    assert waits == [7.5]


@pytest.mark.parametrize(
    ("client_factory", "tool_name", "kwargs"),
    [
        (lambda: FakeGrantClient(_owner_pair()), "revoke_grant", {"grant_id": "o1"}),
        (lambda: FakeGrantClient(_owner_pair()), "change_grant", {"grant_id": "o1", "table_allowlist": ["orders"]}),
        (
            lambda: FakePlatformGrantClient(
                [platform_grant_row("p1", "platform-admin"), platform_grant_row("p2", "platform-admin")]
            ),
            "revoke_platform_grant",
            {"grant_id": "p1"},
        ),
    ],
    ids=["revoke_grant", "change_grant", "revoke_platform_grant"],
)
def test_a_preview_takes_no_lock_and_an_apply_that_cannot_get_it_answers_busy(
    monkeypatch, client_factory, tool_name, kwargs
):
    client = client_factory()
    tool = _tool(client, tool_name)
    code = tool(**kwargs)["confirmationCode"]
    monkeypatch.setattr(grants_module, "_LOCK_WAIT_S", 0.05)

    with capture_logs() as logged, grants_module._WRITE_LOCK:
        preview = tool(**kwargs)
        applied = tool(**kwargs, apply=True, confirmation_code=code)

    assert preview["dryRun"] is True
    assert applied["error"] == "busy"
    assert logged == [{"event": "grant_write_busy", "tool_name": tool_name, "log_level": "warning"}]
    assert not any(c[0] in ("delete", "create") for c in client.calls)


def test_an_apply_passed_positionally_is_locked_too(monkeypatch):
    client = FakeGrantClient(_owner_pair())
    tool = _tool(client, "revoke_grant")
    code = tool(grant_id="o1")["confirmationCode"]
    monkeypatch.setattr(grants_module, "_LOCK_WAIT_S", 0.05)

    with grants_module._WRITE_LOCK:
        applied = tool("o1", True, code)

    assert applied["error"] == "busy"
