# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The COA REST routes each ``CoaApiClient`` method sends, read from the client's own source.

The server does not use this. Two checks do: the unit test
``tests/unit/test_route_lists.py``, which fails when the route lists the integ
route-drift test probes and the client disagree, and the docs generator
(``external-docs/scripts/workflow_agents_reference.py``), which maps each tool
to the routes it calls. Keeping the parser here gives both one copy.
"""

from __future__ import annotations

import ast
from pathlib import Path

from coa_workflow_agents.clients import coa_api_client

# Client methods that send a request, and the HTTP method each one uses.
_SENDERS = {
    "get": "GET",
    "post": "POST",
    "post_idempotent": "POST",
    "_post_maybe_idempotent": "POST",
    "put": "PUT",
    "patch": "PATCH",
    "delete": "DELETE",
}
# The generic senders themselves: their ``path`` argument is a parameter, not a route.
_GENERIC = {*_SENDERS, "_request"}
PLACEHOLDER = "{}"


def _template(node: ast.expr) -> str:
    """The path template of an f-string or literal path, query part dropped.

    A ``{_seg(x)}`` or any other interpolated segment becomes ``{}``; an
    interpolation that only appends a query string (a trailing ``{q}`` or a
    ``{_query_string(...)}``) is dropped.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.split("?")[0]
    if not isinstance(node, ast.JoinedStr):
        raise ValueError(f"line {node.lineno}: client path is not a literal or f-string: {ast.unparse(node)}")
    parts: list[str] = []
    for i, value in enumerate(node.values):
        if isinstance(value, ast.Constant):
            parts.append(str(value.value))
            continue
        if not isinstance(value, ast.FormattedValue):
            raise ValueError(f"line {node.lineno}: unexpected f-string part: {ast.unparse(value)}")
        inner = value.value
        is_query_builder = isinstance(inner, ast.Call) and getattr(inner.func, "id", "") == "_query_string"
        is_seg = isinstance(inner, ast.Call) and getattr(inner.func, "id", "") == "_seg"
        if is_query_builder or (not is_seg and i == len(node.values) - 1):
            continue
        parts.append(PLACEHOLDER)
    return "".join(parts).split("?")[0]


def routes_by_method() -> dict[str, set[tuple[str, str]]]:
    """Each ``CoaApiClient`` method's ``(method, template)`` requests, including those of the client methods it calls.

    Raises:
        ValueError: the client source has no ``CoaApiClient`` class, or a request whose path or HTTP method
            this parser cannot read.
    """
    tree = ast.parse(Path(coa_api_client.__file__).read_text())
    client = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "CoaApiClient"), None)
    if client is None:
        raise ValueError(f"{coa_api_client.__file__}: no CoaApiClient class")
    direct: dict[str, set[tuple[str, str]]] = {}
    helpers: dict[str, set[str]] = {}
    for method in client.body:
        if not isinstance(method, ast.FunctionDef) or method.name in _GENERIC:
            continue
        direct[method.name], helpers[method.name] = set(), set()
        for call in ast.walk(method):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
                continue
            if not (isinstance(call.func.value, ast.Name) and call.func.value.id == "self"):
                continue
            name = call.func.attr
            if name == "_request":
                verb = call.args[0]
                if not isinstance(verb, ast.Constant):
                    raise ValueError(f"{method.name}: _request method is not a literal")
                direct[method.name].add((str(verb.value), _template(call.args[1])))
            elif name in _SENDERS:
                direct[method.name].add((_SENDERS[name], _template(call.args[0])))
            else:
                helpers[method.name].add(name)

    def reach(name: str, seen: set[str]) -> set[tuple[str, str]]:
        seen.add(name)
        out = set(direct.get(name, ()))
        for helper in helpers.get(name, set()) - seen:
            out |= reach(helper, seen)
        return out

    return {name: reach(name, set()) for name in direct}
