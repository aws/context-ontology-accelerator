# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Write the generated parts of the workflow agents' tool reference and cookbook pages.

``content/workflow-agents/reference.md``: the tool sections come from the agents the server builds for a
run (each sub-agent's tools, their descriptions and argument schemas, the mutating-tool names and which
tools take a confirmation code); the error table is copied from the "Errors" section of
``coa-ai/skills/workflow-agents/SKILL.md``.

``content/workflow-agents/cookbook.md``: the permissions table. For each tool it follows the COA REST
calls the tool's code makes (``CoaApiClient`` methods, read from the tool modules, and each method's
routes from ``coa_workflow_agents.clients.routes``), the Cedar action
COA's authorizer checks for each route (``_PATH_MAPPING`` in the control plane's authorization handler),
and the roles COA's seed Cedar policies allow for every one of those actions.

Everything outside the generated blocks is written by hand. Run from the repository root:

    uv run python external-docs/scripts/workflow_agents_reference.py          # rewrite both pages
    uv run python external-docs/scripts/workflow_agents_reference.py --check  # fail if either is stale

A unit test in ``coa-ai/workflow-agents/tests/unit`` runs the check.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from typing import Any

from coa_authorization.policy_evaluator import evaluate, load_seed_policies
from coa_workflow_agents import tools as tools_package
from coa_workflow_agents.agents.supervisor import ALL_MUTATING_TOOL_NAMES, build_supervisor_agent
from coa_workflow_agents.clients.coa_api_client import GRAPH_VERTEX_ROUTES
from coa_workflow_agents.clients.routes import routes_by_method
from coa_workflow_agents.config import WorkflowAgentsConfig
from strands import Agent

REPO = Path(__file__).resolve().parents[2]
PAGE = REPO / "external-docs/content/workflow-agents/reference.md"
COOKBOOK = REPO / "external-docs/content/workflow-agents/cookbook.md"
SKILL = REPO / "coa-ai/skills/workflow-agents/SKILL.md"
HANDLER = REPO / "packages/control-plane/src/coa_control_plane/authorization/handler.py"

TOOLS_BEGIN = "<!-- BEGIN GENERATED: tools (external-docs/scripts/workflow_agents_reference.py) -->"
TOOLS_END = "<!-- END GENERATED: tools -->"
ERRORS_BEGIN = "<!-- BEGIN GENERATED: errors (from coa-ai/skills/workflow-agents/SKILL.md) -->"
ERRORS_END = "<!-- END GENERATED: errors -->"
PERMISSIONS_BEGIN = "<!-- BEGIN GENERATED: permissions (external-docs/scripts/workflow_agents_reference.py) -->"
PERMISSIONS_END = "<!-- END GENERATED: permissions -->"

# The roles a COA grant can name, in the order the table shows them.
ROLES = ("namespace-owner", "namespace-maintainer", "data-steward", "data-analyst", "platform-admin", "platform-viewer")
_PLATFORM_ROLES = frozenset({"platform-admin", "platform-viewer"})
# Routes API Gateway answers without an authorizer.
_PUBLIC_ROUTES = frozenset({("GET", "/health")})
# Client methods that send no COA request (presigned S3 transfers, connection cleanup), so they have no route.
_NOT_COA_METHODS = frozenset({"put_presigned", "download_presigned", "download_presigned_prefix", "close"})

# The agents are built, never run: no model call and no COA call happens.
_NAMESPACE = "00000000-0000-4000-8000-000000000000"
_CONFIG = WorkflowAgentsConfig(bedrock_model_id="", aws_region="us-east-1")
_SECTION = re.compile(r"^(Returns|Raises):\s*$")
_LIST_ITEM = re.compile(r"^(- |\d+\. )")


def _md(text: str) -> str:
    """Docstring markup as Markdown: ``code`` becomes `code`."""
    return re.sub(r"``(.+?)``", r"`\1`", text, flags=re.DOTALL)


def _paragraphs(lines: list[str]) -> str:
    """Lines joined into paragraphs, a blank line ending each one; a ``- `` or ``1. `` line starts a list item."""
    out: list[str] = []
    current: list[str] = []
    for line in [*lines, ""]:
        text = line.strip()
        if _LIST_ITEM.match(text) and current:
            current.append("\n" + text)
        elif text:
            current.append(" " + text if current else text)
        elif current:
            out.append("".join(current))
            current = []
    return "\n\n".join(out)


def _split(description: str) -> tuple[str, str, str]:
    """A tool description as (summary, Returns text, Raises text)."""
    parts: dict[str, list[str]] = {"": [], "Returns": [], "Raises": []}
    key = ""
    for line in description.splitlines():
        if match := _SECTION.match(line.strip()):
            key = match.group(1)
            continue
        parts[key].append(line)
    return _paragraphs(parts[""]), _paragraphs(parts["Returns"]), _raises(parts["Raises"])


def _raises(lines: list[str]) -> str:
    """A Raises section as one bullet per exception."""
    items: list[str] = []
    for line in lines:
        if not line.strip():
            continue
        if re.match(r"^\s{0,4}\w+(Error|Exception)\b.*:", line) and not line.startswith(" " * 5):
            items.append(line.strip())
        elif items:
            items[-1] += " " + line.strip()
    return "\n".join(f"- {item}" for item in items)


def _arguments(spec: dict[str, Any]) -> str:
    """The input schema as one bullet per argument."""
    schema = spec["inputSchema"]["json"]
    required = set(schema.get("required", []))
    rows = []
    for name, prop in schema.get("properties", {}).items():
        kind = prop.get("type") or "/".join(sorted({p.get("type", "?") for p in prop.get("anyOf", [])}))
        need = "required" if name in required else "optional"
        description = " ".join(str(prop.get("description", "")).split())
        rows.append(f"- `{name}` ({kind}, {need}): {description}")
    return "\n".join(rows)


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def _tool_section(tool: Any) -> str:
    spec = tool.tool_spec
    summary, returns, raises = (_md(part) for part in _split(spec["description"]))
    parts = [f"#### `{tool.tool_name}`", summary]
    if arguments := _arguments(spec):
        parts.append("**Arguments**\n\n" + _md(arguments))
    if returns:
        parts.append("**Returns**\n\n" + returns)
    if raises:
        parts.append("**Raises**\n\n" + raises)
    return "\n\n".join(parts)


def _agent_section(agent: Agent, tools: list[Any]) -> str:
    rows = [
        "| Tool | What it does | Name it in `confirm_mutations` | Preview, then apply with a code |",
        "|---|---|---|---|",
    ]
    for tool in tools:
        first = _md(tool.tool_spec["description"]).split("\n\n", 1)[0].replace("\n", " ").strip()
        gated = "yes" if tool.tool_name in ALL_MUTATING_TOOL_NAMES else "no"
        two_step = "yes" if "confirmation_code" in tool.tool_spec["inputSchema"]["json"].get("properties", {}) else "no"
        rows.append(f"| `{tool.tool_name}` | {_cell(first)} | {gated} | {two_step} |")
    body = [f"### {agent.name}", _md(agent.description or ""), "\n".join(rows)]
    body += [_tool_section(t) for t in tools]
    return "\n\n".join(body)


def _agents() -> list[tuple[Any, list[Any]]]:
    """Each agent the server wires with its own tools: the supervisor first, without its sub-agents."""
    built = build_supervisor_agent(object(), _NAMESPACE, _CONFIG, frozenset())  # type: ignore[arg-type]
    sub_agent_names = {a.name for a in built.sub_agents}
    supervisor_tools = [t for n, t in built.supervisor.tool_registry.registry.items() if n not in sub_agent_names]
    return [(built.supervisor, supervisor_tools)] + [
        (a, list(a.tool_registry.registry.values())) for a in built.sub_agents
    ]


def tools_block() -> str:
    """The generated tool sections: the supervisor's own tools, then each sub-agent's."""
    return "\n\n".join(_agent_section(agent, tools) for agent, tools in _agents())


def errors_block() -> str:
    """The table under SKILL.md's "## Errors" heading, as written there."""
    text = SKILL.read_text()
    section = text.split("\n## Errors\n", 1)[1].split("\n## ", 1)[0]
    return "\n".join(line for line in section.splitlines() if line.startswith("|"))


def _tool_imports(module: ast.Module) -> tuple[dict[str, str], dict[str, str]]:
    """What a tool module imports from the tools package: ``{alias: module stem}`` and ``{alias: key}``."""
    modules: dict[str, str] = {}
    functions: dict[str, str] = {}
    package = "coa_workflow_agents.tools"
    for node in module.body:
        if not isinstance(node, ast.ImportFrom):
            continue
        source = node.module or ""
        if node.level == 0 and source == package or node.level and not source:
            modules.update({a.asname or a.name: a.name for a in node.names})
        elif node.level == 0 and source.startswith(f"{package}.") or node.level and source:
            stem = source.rsplit(".", 1)[-1]
            functions.update({a.asname or a.name: f"{stem}.{a.name}" for a in node.names})
    return modules, functions


def _call_graph() -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, str]]:
    """The tool modules' named functions: their ``client.<method>`` uses, the named functions they use,
    and each tool's key (``<module>.<name>``).

    Named functions are those at module level and those directly in a ``build_*_tools`` body (the tools
    and their shared closures). A function nested deeper is part of its parent's walk, so it is counted
    there; keying it by name too would merge same-named helpers of different tools.

    A function counts as used when its name is read at all, not only when it is called: passed as an
    argument, used as a decorator, or imported from another tools module (by name or as
    ``<module>.<name>``). Counting too much only narrows a role column; missing a use would widen it.
    """
    calls: dict[str, set[str]] = {}
    names: dict[str, set[str]] = {}
    tool_keys: dict[str, str] = {}
    for path in sorted(Path(tools_package.__file__).parent.glob("*.py")):
        module = ast.parse(path.read_text())
        imported_modules, imported_functions = _tool_imports(module)
        scope = [n for n in module.body if isinstance(n, ast.FunctionDef) and not n.name.startswith("build_")]
        for builder in (n for n in module.body if isinstance(n, ast.FunctionDef) and n.name.startswith("build_")):
            _check_client_arguments(f"{path.stem}.{builder.name}", builder.args)
            scope += [n for n in builder.body if isinstance(n, ast.FunctionDef)]
        for node in scope:
            key = f"{path.stem}.{node.name}"
            if key in calls:
                raise ValueError(f"{key} is defined twice: the permissions table cannot tell them apart")
            calls[key], names[key] = set(), set()
            for sub in ast.walk(node):
                if isinstance(sub, ast.arguments):
                    _check_client_arguments(key, sub)
                # Any ``client.<method>`` counts, called or not: a method picked first and called later
                # (``(client.a if x else client.b)(...)``) is still a request the tool makes.
                if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name):
                    if sub.value.id == "client":
                        calls[key].add(sub.attr)
                    elif sub.value.id in imported_modules:
                        names[key].add(f"{imported_modules[sub.value.id]}.{sub.attr}")
                elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                    names[key].add(imported_functions.get(sub.id, f"{path.stem}.{sub.id}"))
            if any(getattr(d, "id", None) == "tool" for d in node.decorator_list):
                tool_keys[node.name] = key
    return calls, names, tool_keys


def _check_client_arguments(key: str, arguments: ast.arguments) -> None:
    """Refuse a ``CoaApiClient`` argument not named ``client``: the walk follows only that name."""
    for arg in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
        annotation = arg.annotation
        if annotation is None or arg.arg == "client":
            continue
        text = annotation.value if isinstance(annotation, ast.Constant) else ast.unparse(annotation)
        if "CoaApiClient" in str(text):
            raise ValueError(
                f"{key}: a CoaApiClient argument named {arg.arg!r}; the permissions table follows only "
                "uses of a name 'client'"
            )


def _reachable(key: str, names: dict[str, set[str]], seen: set[str] | None = None) -> set[str]:
    """``key`` and every function of the tool modules it calls, directly or through others."""
    seen = set() if seen is None else seen
    seen.add(key)
    for helper in names.get(key, set()) - seen:
        if helper in names:
            _reachable(helper, names, seen)
    return seen


def _client_calls() -> dict[str, set[str]]:
    """Each tool's ``client.<method>`` calls, through the helper functions of its module."""
    calls, names, tool_keys = _call_graph()
    return {tool: set().union(*(calls[k] for k in _reachable(key, names))) for tool, key in tool_keys.items()}


def _route_actions() -> dict[tuple[str, str], tuple[str, str]]:
    """``(method, template)`` to the ``(Cedar action, resource type)`` COA's authorizer checks."""
    tree = ast.parse(HANDLER.read_text())
    node = next(
        (
            n
            for n in tree.body
            if isinstance(n, (ast.Assign, ast.AnnAssign))
            and any(
                getattr(t, "id", None) == "_PATH_MAPPING"
                for t in (n.targets if isinstance(n, ast.Assign) else [n.target])
            )
        ),
        None,
    )
    try:
        mapping = ast.literal_eval(node.value) if node is not None and node.value is not None else None
    except ValueError:
        mapping = None
    if not isinstance(mapping, dict):
        raise ValueError(f"{HANDLER}: no module-level _PATH_MAPPING dict literal to read the Cedar actions from")
    return {
        (method, re.sub(r"\{[^}]+\}", "{}", template)): action
        for template, methods in mapping.items()
        for method, action in methods.items()
    }


def _find_action(route: tuple[str, str], actions: dict[tuple[str, str], tuple[str, str]]) -> tuple[str, str]:
    """The Cedar action for one client route.

    A literal segment the client sends (``me``) matches the authorizer's ``{}`` in the same place.
    """
    method, template = route
    if route in actions:
        return actions[route]
    segments = template.split("/")
    for (verb, key), action in actions.items():
        parts = key.split("/")
        same_shape = verb == method and len(parts) == len(segments)
        if same_shape and all(p == s or p == "{}" for p, s in zip(parts, segments, strict=True)):
            return action
    raise KeyError(f"COA's authorizer maps no Cedar action for {method} {template}: it would deny the call")


def _routes_of(method_name: str, routes: dict[str, set[tuple[str, str]]]) -> set[tuple[str, str]]:
    """A client method's routes, with the graph vertex kind spelled out."""
    if method_name not in routes:
        raise KeyError(
            f"client.{method_name} has no route: the permissions table would leave its tool's roles too wide"
        )
    if not routes[method_name] and method_name not in _NOT_COA_METHODS:
        raise KeyError(
            f"client.{method_name} sends no request the route parser can read: the permissions table would leave "
            "its tool's roles too wide (add it to _NOT_COA_METHODS only if it never calls COA)"
        )
    out: set[tuple[str, str]] = set()
    for verb, template in routes[method_name]:
        if template.endswith("/graph/{}"):
            out |= {(verb, template[: -len("{}")] + kind) for kind in GRAPH_VERTEX_ROUTES}
        else:
            out.add((verb, template))
    return out


def _allowed(action: str, resource_type: str, namespace_scoped: bool, role: str, policies: str) -> bool:
    """Whether ``role`` alone lets a caller take ``action``, as COA's authorizer evaluates it."""
    resource_id = _NAMESPACE if namespace_scoped else "*"
    platform = role in _PLATFORM_ROLES
    result = evaluate(
        policies=policies,
        user_id="docs-generator",
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        global_roles=[role] if platform else [],
        resource_roles=[] if platform else [{"role": role, "resourceUID": _NAMESPACE}],
        resource_attrs={"namespace": resource_id},
    )
    return bool(result.allowed)


def tool_permissions() -> dict[str, tuple[list[str], list[str]]]:
    """Each tool's Cedar actions, and the roles that hold every one of them."""
    routes = routes_by_method()
    actions = _route_actions()
    policies = load_seed_policies()
    out: dict[str, tuple[list[str], list[str]]] = {}
    for tool, methods in _client_calls().items():
        checks: set[tuple[str, str, bool]] = set()
        for method in methods:
            for route in _routes_of(method, routes):
                if route in _PUBLIC_ROUTES:
                    continue
                action, resource_type = _find_action(route, actions)
                checks.add((action, resource_type, route[1].startswith("/namespaces/{}")))
        roles = [r for r in ROLES if all(_allowed(a, t, scoped, r, policies) for a, t, scoped in checks)]
        out[tool] = (sorted({a for a, _, _ in checks}), roles)
    return out


def permissions_block() -> str:
    """One table per agent: each tool, whether it is gated, its Cedar actions and the roles that can run it."""
    permissions = tool_permissions()
    header = "| Tool | Name it in `confirm_mutations` | COA checks | " + " | ".join(f"`{r}`" for r in ROLES) + " |"
    sections = []
    for agent, tools in _agents():
        rows = [header, "|---|---|---|" + "---|" * len(ROLES)]
        for name in (t.tool_name for t in tools):
            actions, roles = permissions[name]
            gated = "yes" if name in ALL_MUTATING_TOOL_NAMES else "no"
            marks = " | ".join("yes" if r in roles else "" for r in ROLES)
            checked = ", ".join(f"`{a}`" for a in actions)
            rows.append(f"| `{name}` | {gated} | {checked} | {marks} |")
        sections.append(f"### {agent.name}\n\n" + "\n".join(rows))
    return "\n\n".join(sections)


def _replace(page: str, begin: str, end: str, block: str) -> str:
    head, rest = page.split(begin, 1)
    _old, tail = rest.split(end, 1)
    return f"{head}{begin}\n\n{block}\n\n{end}{tail}"


def render(page: str) -> str:
    """The reference ``page`` with both generated blocks rewritten."""
    page = _replace(page, TOOLS_BEGIN, TOOLS_END, tools_block())
    return _replace(page, ERRORS_BEGIN, ERRORS_END, errors_block())


def render_cookbook(page: str) -> str:
    """The cookbook ``page`` with its permissions table rewritten."""
    return _replace(page, PERMISSIONS_BEGIN, PERMISSIONS_END, permissions_block())


def main(argv: list[str]) -> int:
    stale = []
    for path, rendered in ((PAGE, render), (COOKBOOK, render_cookbook)):
        current = path.read_text()
        fresh = rendered(current)
        if fresh == current:
            continue
        if "--check" in argv:
            stale.append(path)
        else:
            path.write_text(fresh)
    for path in stale:
        sys.stderr.write(f"{path.relative_to(REPO)} is stale: run {Path(__file__).relative_to(REPO)}\n")
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
