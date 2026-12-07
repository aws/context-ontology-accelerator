# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The reviewed allowlist and pairing map."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from drift.compare import Difference
from drift.pair import canonical

# Relative, not drift.__main__.REPO (would import __main__ from here): an Entry's source is part of
# its identity (Entry is a plain frozen dataclass), and two split CI jobs on different checkout
# paths would otherwise build the same logical entry with two different absolute sources, so
# neither would ever hash-equal the other's -- reconcile_stale's union of "used" would silently
# miscount which entries either job actually exercised.
REPO = Path(__file__).resolve().parents[3]

SIDES = ("generated", "hand", "both")
KEYS = frozenset({"side", "match", "reason", "attribute", "value"})


class AllowError(ValueError):
    pass


@dataclass(frozen=True)
class Entry:
    side: str
    match: str
    reason: str
    attribute: str | None = None
    source: str = ""
    # The one differing value a both entry explains, as canonical JSON; None explains any.
    value: str | None = None


def glob(pattern: str, text: str) -> bool:
    return re.fullmatch(".*".join(re.escape(p) for p in pattern.split("*")), text) is not None


def _read(path: Path, kind: type) -> object:
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise AllowError(f"{path}: not valid JSON: {e}") from e
    if not isinstance(data, kind):
        raise AllowError(f"{path}: must be a JSON {'list' if kind is list else 'object'}")
    return data


def _too_broad(side: str, match: str, attribute: str | None) -> str | None:
    """An entry that would hide every future instance of a type, or every type, is refused."""
    kind, _, name = match.partition(".")
    if "*" in kind:
        return "match needs a literal resource type before the first dot"
    if attribute is not None and set(attribute) == {"*"}:
        return "attribute is only wildcards"
    if side != "both" and not set(name) - set("*[]."):
        return f"match names a whole type ({kind}.*); name the resources, or use side both with an attribute"
    return None


def load_allow(paths: list[Path]) -> list[Entry]:
    entries: list[Entry] = []
    problems: list[str] = []
    for path in paths:
        if not path.exists():
            continue
        for i, raw in enumerate(_read(path, list)):
            where = f"{path}[{i}]"
            if not isinstance(raw, dict):
                problems.append(f"{where}: must be an object")
                continue
            if unknown := sorted(raw.keys() - KEYS):
                problems.append(f"{where}: unknown key {', '.join(unknown)}")
                continue
            side, match, reason, attribute = raw.get("side"), raw.get("match"), raw.get("reason"), raw.get("attribute")
            if side not in SIDES:
                problems.append(f"{where}: side must be one of {SIDES}")
            elif not isinstance(match, str) or not match:
                problems.append(f"{where}: match is empty")
            elif not isinstance(reason, str) or not reason.strip():
                problems.append(f"{where}: reason is empty")
            elif (attribute is not None) != (side == "both"):
                problems.append(f"{where}: attribute is required with side both and allowed only there")
            elif side == "both" and (not isinstance(attribute, str) or not attribute):
                problems.append(f"{where}: attribute is empty")
            elif "value" in raw and (side != "both" or raw["value"] is None):
                problems.append(f"{where}: value needs side both and a non-null value")
            elif problem := _too_broad(side, match, attribute):
                problems.append(f"{where}: {problem}")
            else:
                value = _canonical_json(raw["value"]) if "value" in raw else None
                try:
                    source = str(path.relative_to(REPO))
                except ValueError:  # a path outside REPO, e.g. a test fixture under tmp_path
                    source = str(path)
                entries.append(Entry(side, match, reason.strip(), attribute, source, value))
    if problems:
        raise AllowError("\n".join(problems))
    return entries


def load_map(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    pairs = _read(path, dict).get("pairs", {})
    if not isinstance(pairs, dict) or not all(isinstance(v, str) for v in pairs.values()):
        raise AllowError(f"{path}: pairs must map generated addresses to hand addresses")
    return pairs


def _canonical_json(value: object) -> str:
    return json.dumps(canonical(value), sort_keys=True)


def _value_explains(entry: Entry, diff: Difference) -> bool:
    """A value entry explains a list difference whose every lacking element is its value, or a scalar one whose
    set values (one side may be unset) are all its value."""
    if entry.value is None:
        return True
    g, h = diff.generated_value, diff.hand_value
    found = [*g, *h] if isinstance(g, list) and isinstance(h, list) else [v for v in (g, h) if v is not None]
    return bool(found) and all(_canonical_json(v) == entry.value for v in found)


def _explains(entry: Entry, diff: Difference) -> bool:
    if diff.kind == "only-generated":
        return entry.side == "generated" and glob(entry.match, diff.generated or "")
    if diff.kind == "only-hand":
        return entry.side == "hand" and glob(entry.match, diff.hand or "")
    if diff.kind == "type":
        # A cross-provider pair is explained only by an entry naming exactly the attribute "type".
        return entry.side == "both" and entry.attribute == "type" and glob(entry.match, diff.hand or "")
    if diff.kind == "attribute":
        # A both entry names the stable hand address; matching the generated address too would let it
        # explain a pair whose generated side shares the name but whose hand partner is another resource.
        return (
            entry.side == "both"
            and glob(entry.attribute or "", diff.attribute or "")
            and glob(entry.match, diff.hand or "")
            and _value_explains(entry, diff)
        )
    return False


def explain(differences: list[Difference], entries: list[Entry]) -> tuple[list[Difference], set[Entry]]:
    unexplained: list[Difference] = []
    used: set[Entry] = set()
    for diff in differences:
        entry = next((e for e in entries if _explains(e, diff)), None)
        if entry is None:
            unexplained.append(diff)
        else:
            used.add(entry)
    return unexplained, used
