# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The docs site's tool reference is generated from the agents, so it cannot drift from them."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from coa_workflow_agents.agents.supervisor import ALL_MUTATING_TOOL_NAMES

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[4] / "external-docs/scripts/workflow_agents_reference.py"


def _generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("workflow_agents_reference", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_tool_reference_page_matches_the_agents_and_the_skill_errors():
    generator = _generator()
    page = generator.PAGE.read_text()
    assert generator.render(page) == page, "run: uv run python external-docs/scripts/workflow_agents_reference.py"


def test_every_mutating_tool_has_a_row_that_says_to_name_it_and_a_section():
    page = _generator().PAGE.read_text()
    rows = [re.split(r"(?<!\\)\|", row) for row in page.splitlines() if row.startswith("| `")]
    gated = {cells[1].strip(" `"): cells[3].strip() for cells in rows if len(cells) == 6}
    assert {n: gated.get(n) for n in ALL_MUTATING_TOOL_NAMES} == dict.fromkeys(ALL_MUTATING_TOOL_NAMES, "yes")
    assert [n for n in sorted(ALL_MUTATING_TOOL_NAMES) if f"#### `{n}`" not in page] == []


def test_the_cookbook_permissions_table_matches_the_tools_routes_and_policies():
    generator = _generator()
    page = generator.COOKBOOK.read_text()
    assert generator.render_cookbook(page) == page, (
        "run: uv run python external-docs/scripts/workflow_agents_reference.py"
    )


def test_every_tool_maps_to_cedar_actions_and_no_gated_tool_is_open_to_a_read_only_role():
    permissions = _generator().tool_permissions()
    assert [tool for tool, (actions, _) in permissions.items() if not actions] == []
    read_only = {"data-analyst", "platform-viewer"}
    gated = {tool: roles for tool, (_, roles) in permissions.items() if tool in ALL_MUTATING_TOOL_NAMES}
    assert [tool for tool, roles in gated.items() if read_only & set(roles)] == []
    assert permissions["create_namespace"][1] == ["platform-admin"]
    assert "data-analyst" in permissions["list_metrics"][1] and "data-analyst" not in permissions["list_sources"][1]


def test_the_permission_lookup_finds_a_literal_segment_and_refuses_an_unmapped_route():
    generator = _generator()
    actions = {("GET", "/principals/{}/grants"): ("list", "Namespace")}
    assert generator._find_action(("GET", "/principals/me/grants"), actions) == ("list", "Namespace")
    with pytest.raises(KeyError, match="would deny"):
        generator._find_action(("GET", "/nowhere"), actions)


def test_the_cedar_action_lookup_names_the_handler_when_its_mapping_is_gone(tmp_path, monkeypatch):
    generator = _generator()
    handler = tmp_path / "handler.py"
    handler.write_text("_PATH_MAPPING = build_mapping()\n")
    monkeypatch.setattr(generator, "HANDLER", handler)
    with pytest.raises(ValueError, match="handler.py: no module-level _PATH_MAPPING dict literal"):
        generator._route_actions()


def test_the_route_lookup_refuses_a_client_attribute_with_no_route():
    with pytest.raises(KeyError, match="too wide"):
        _generator()._routes_of("base_url", {"list_sources": {("GET", "/namespaces/{}/sources")}})


def test_the_route_lookup_refuses_a_client_method_whose_requests_it_cannot_read():
    generator = _generator()
    with pytest.raises(KeyError, match="sends no request the route parser can read"):
        generator._routes_of("indirect", {"indirect": set()})
    assert generator._routes_of("put_presigned", {"put_presigned": set()}) == set()


def test_every_function_that_calls_the_client_is_reached_by_some_tool():
    """A call the generator cannot attribute to a tool would leave that tool's roles too wide."""
    generator = _generator()
    calls, names, tool_keys = generator._call_graph()
    reached = set().union(*(generator._reachable(key, names) for key in tool_keys.values()))
    assert sorted(key for key, methods in calls.items() if methods and key not in reached) == []


def _fake_tools(tmp_path, monkeypatch, files: dict[str, str]) -> ModuleType:
    """The generator, reading tool modules from ``files`` instead of the real tools package."""
    generator = _generator()
    for name, text in {"__init__.py": "", **files}.items():
        (tmp_path / name).write_text(text)
    monkeypatch.setattr(generator, "tools_package", SimpleNamespace(__file__=str(tmp_path / "__init__.py")))
    return generator


def test_a_helper_used_by_reference_or_from_another_tools_module_counts_for_the_tool(tmp_path, monkeypatch):
    helpers = "def drop(client, rule_id):\n    client.delete_rule('ns', rule_id)\n"
    tools = (
        "from coa_workflow_agents.tools import _helpers\n"
        "from coa_workflow_agents.tools._helpers import drop as remove\n"
        "def build_fake_tools(client):\n"
        "    @tool\n"
        "    def by_reference():\n"
        "        return run(remove)\n"
        "    @tool\n"
        "    def by_module():\n"
        "        return _helpers.drop(client, 'r')\n"
    )
    generator = _fake_tools(tmp_path, monkeypatch, {"_helpers.py": helpers, "fake.py": tools})
    calls = generator._client_calls()
    assert calls["by_reference"] == {"delete_rule"} and calls["by_module"] == {"delete_rule"}


def test_the_call_graph_refuses_a_client_argument_under_another_name(tmp_path, monkeypatch):
    tools = "def build_fake_tools(api: CoaApiClient):\n    pass\n"
    generator = _fake_tools(tmp_path, monkeypatch, {"fake.py": tools})
    with pytest.raises(ValueError, match="a CoaApiClient argument named 'api'"):
        generator._call_graph()


def test_a_client_method_picked_before_it_is_called_counts_for_the_tool():
    calls = _generator()._client_calls()
    assert {"approve_source", "reject_source"} <= calls["apply_source_review"]


def test_the_ask_table_roles_and_tool_names_match_the_generated_permissions():
    """Each row of the hand-written ask table names its tools, and its roles are what the generated table gives them.

    A row that changes nothing reads "none (reads ...)" and names read-only tools; any other row names mutating ones.
    The first role is the lowest one that can run every tool of the row, and an "(or ...)" alternative can run them too.
    """
    generator = _generator()
    permissions = generator.tool_permissions()
    order = ["data-analyst", "data-steward", "namespace-owner", "platform-admin"]
    section = generator.COOKBOOK.read_text().split("## What you can ask", 1)[1].split("\n## ", 1)[0]
    rows = [r for r in section.splitlines() if r.startswith("|")][2:]
    wrong, checked = [], 0
    for row in rows:
        cells = [c.strip() for c in row.split("|")[1:-1]]
        assert len(cells) == 4, row
        tools = re.findall(r"`([a-z_]+)`", cells[2])
        assert tools, f"names no tool: {row}"
        reads = cells[2].startswith("none")
        claimed, *alternatives = re.findall(r"`([a-z-]+)`", cells[3])
        for tool in tools:
            checked += 1
            roles = permissions[tool][1]
            if (tool in ALL_MUTATING_TOOL_NAMES) == reads:
                wrong.append((tool, "listed as a read" if reads else "listed as a change"))
            if next(r for r in order if r in roles) != claimed:
                wrong.append((tool, claimed, next(r for r in order if r in roles)))
            wrong += [(tool, "not allowed for", alt) for alt in alternatives if alt not in roles]
    assert checked, "no tool rows parsed from the ask table"
    assert wrong == []


def test_every_name_the_pages_put_in_confirm_mutations_is_a_mutating_tool():
    """A renamed tool would leave the recipes naming a tool the server refuses (the generated reference aside)."""
    pages = sorted(p for p in _generator().COOKBOOK.parent.glob("*.md") if p.name != "reference.md")
    named = {
        (page.name, name)
        for page in pages
        for listed in re.findall(r"confirm_mutations=\[([^\]]*)\]", page.read_text())
        for name in re.findall(r"[\"']([^\"']+)[\"']", listed)
    }
    assert len({page for page, _ in named}) >= 3, named
    assert sorted((page, name) for page, name in named if name not in {*ALL_MUTATING_TOOL_NAMES, "*"}) == []
