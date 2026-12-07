# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The AdminAgent's namespace tools against COA's current namespace model, and the two prompts."""

from __future__ import annotations

import pytest
from coa_control_plane_server.models.create_namespace_request_content import CreateNamespaceRequestContent
from coa_control_plane_server.models.namespace_detail import NamespaceDetail
from coa_control_plane_server.models.namespace_status import NamespaceStatus
from coa_control_plane_server.models.update_namespace_request_content import UpdateNamespaceRequestContent
from coa_workflow_agents.agents.sub_agents import ADMIN_SYSTEM_PROMPT
from coa_workflow_agents.tools import admin

from tests.unit.conftest import FakeNamespaceClient
from tests.unit.test_tools_admin import _tool

pytestmark = pytest.mark.unit


def _aliases(model: object) -> set[str]:
    return {f.alias or n for n, f in model.model_fields.items()}  # type: ignore[attr-defined]


def test_namespace_statuses_come_from_the_generated_enum():
    values = {s.value for s in NamespaceStatus}
    assert {admin._ACTIVE, admin._ARCHIVED, admin._DELETING, admin._DELETE_FAILED} <= values
    # DELETED is never observed: COA answers 404 once the namespace is gone.
    assert values - {admin._ACTIVE, admin._ARCHIVED, admin._DELETING, admin._DELETE_FAILED} == {"DELETED"}


def test_create_namespace_sends_every_create_field_the_model_has():
    client = FakeNamespaceClient()
    _tool(client, "create_namespace")(
        name="sales-ns", owner="o@example.com", display_name="Sales", description="d", language="pt-BR"
    )
    body = next(c[1][0] for c in client.calls if c[0] == "create")
    assert set(body) == _aliases(CreateNamespaceRequestContent) - {"clientToken"}
    CreateNamespaceRequestContent.model_validate(body)


def test_update_namespace_sends_only_update_fields():
    client = FakeNamespaceClient()
    _tool(client, "update_namespace")(display_name="New", description="")
    body = next(c[1] for c in client.calls if c[0] == "update")
    assert set(body) == {"displayName", "description"}
    assert set(body) <= _aliases(UpdateNamespaceRequestContent)


@pytest.mark.parametrize(
    ("tool_name", "kwargs"),
    [
        ("create_namespace", {"name": "sales-ns", "owner": "o@example.com", "display_name": "a\nb"}),
        ("create_namespace", {"name": "sales-ns", "owner": "o@example.com", "description": "bell\x07"}),
        ("create_namespace", {"name": "sales-ns", "owner": "o@example.com", "language": "x"}),
        ("update_namespace", {"display_name": "tab\there"}),
        ("update_namespace", {"description": "<b>"}),
    ],
)
def test_text_the_model_rejects_is_refused_before_any_call(tool_name, kwargs):
    client = FakeNamespaceClient()
    with pytest.raises(ValueError):
        _tool(client, tool_name)(**kwargs)
    assert client.calls == []


def test_a_description_may_have_newlines_and_tabs():
    client = FakeNamespaceClient()
    _tool(client, "update_namespace")(description="line one\n\tline two\r\n")
    assert any(c[0] == "update" for c in client.calls)


def test_get_namespace_describes_the_cross_account_and_athena_fields():
    doc = _tool(FakeNamespaceClient(), "get_namespace").tool_spec["description"]
    for field in ("datasourceExternalId", "athenaWorkgroupName", "sts:ExternalId", "vkgHealthReason"):
        assert field in doc
    for field in ("datasourceExternalId", "athenaWorkgroupName", "vkgHealthReason", "dataZoneProjectId"):
        assert field in _aliases(NamespaceDetail)


def test_admin_prompt_mentions_the_external_id_and_the_widening_flag():
    assert "datasourceExternalId" in ADMIN_SYSTEM_PROMPT
    assert "widensAccess" in ADMIN_SYSTEM_PROMPT
