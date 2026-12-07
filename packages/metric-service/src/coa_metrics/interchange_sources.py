# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The sources an interchange document names, by name as well as by id, so it can import into another namespace.

An export lists each source its document references as ``{dataSourceId, name, sourceSubType}``. Import into another
namespace resolves each listed id there (``resolve``) and rewrites every ``dataSourceId`` of the document to the
resolved id (``rewritten``) before the existing all-or-nothing import.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

# Sources being deleted are not matches, as in the ontology import's resolver (graph_source_resolver.py).
_EXCLUDED_STATUSES = frozenset({"DELETING", "DELETE_FAILED"})


class Unresolved(Exception):
    """A listed source that does not resolve to exactly one source of the importing namespace."""


class Mismatch(Exception):
    """The importing namespace holds a listed source's id, but for a source of another name or kind."""


def check_held(source_id: str, entry: Mapping[str, Any], row: Mapping[str, Any], namespace: str) -> None:
    """Raise ``Mismatch`` unless the held row is the listed source.

    The same name (a row without one is named by its id, as ``entries`` exports it), and the same sub-type when both are
    known. An entry without a name never
    matches.
    """
    name, kind = entry.get("name"), entry.get("sourceSubType")
    held_name, held_kind = row.get("name") or source_id, row.get("sourceSubType")
    if not name:
        raise Mismatch(
            f"the file lists source id {source_id!r} with no name, so it cannot be matched to {held_name!r} in"
            f" namespace {namespace!r}; refusing to bind it by id alone"
        )
    if held_name != name:
        raise Mismatch(
            f"source id {source_id!r} is {held_name!r} in namespace {namespace!r}, but the file lists it as {name!r};"
            " refusing to bind it to another source"
        )
    if kind and held_kind and held_kind != kind:
        raise Mismatch(
            f"source id {source_id!r} in namespace {namespace!r} is a {held_kind!r} source, but the file lists"
            f" {name!r} as a {kind!r} source; refusing to bind it to another source"
        )


def entries(rows: Mapping[str, Mapping[str, Any]], referenced: Iterable[str]) -> list[dict[str, str]]:
    """The export's ``sources`` list: each referenced source the registry returned, by id, name and sub-type."""
    return [
        {
            "dataSourceId": source_id,
            "name": str(row.get("name") or source_id),
            "sourceSubType": str(row.get("sourceSubType", "")),
        }
        for source_id in sorted(set(referenced))
        if (row := rows.get(source_id))
    ]


def listed(value: Any) -> dict[str, dict[str, Any]]:
    """A document's ``sources`` list by id; entries that are not objects with a string id are ignored."""
    items = value if isinstance(value, list) else []
    return {e["dataSourceId"]: e for e in items if isinstance(e, dict) and isinstance(e.get("dataSourceId"), str)}


def resolve(source_id: str, entry: Mapping[str, Any], candidates: Iterable[Mapping[str, Any]], namespace: str) -> str:
    """The one source of ``namespace`` with the listed source's name and sub-type, or ``Unresolved`` naming it."""
    name, kind = entry.get("name"), entry.get("sourceSubType")
    named = [c for c in candidates if c.get("name") == name and c.get("status") not in _EXCLUDED_STATUSES]
    matches = [c for c in named if not kind or c.get("sourceSubType") == kind]
    if len(matches) == 1:
        return str(matches[0]["sourceId"])
    exported = f"source {name!r} (id {source_id!r} where it was exported)"
    if len(matches) > 1:
        raise Unresolved(f"{exported} matches {len(matches)} sources named {name!r} in namespace {namespace!r}")
    if named:
        raise Unresolved(f"{exported} is a {kind} source; the source named {name!r} in namespace {namespace!r} is not")
    raise Unresolved(f"{exported} is not registered in namespace {namespace!r}")


def rewritten(value: Any, mapping: Mapping[str, str]) -> Any:
    """``value`` with every ``dataSourceId`` that ``mapping`` names replaced, at any depth."""
    if isinstance(value, dict):
        return {
            k: mapping.get(v, v) if k == "dataSourceId" and isinstance(v, str) else rewritten(v, mapping)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [rewritten(v, mapping) for v in value]
    return value
