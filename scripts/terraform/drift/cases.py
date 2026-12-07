# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The configurations the drift check synthesizes and applies (terraform/drift/cases.json)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


class CaseError(ValueError):
    pass


@dataclass(frozen=True)
class Case:
    name: str
    context: dict[str, str]
    tfvars: tuple[Path, ...]
    roots: tuple[str, ...]


def _context_value(v: object) -> str:
    # cdk synth -c passes a string; the app compares it with "true", which str(True) would spell "True".
    if isinstance(v, str):
        return v
    return json.dumps(v)


def terraform_roots(repo: Path) -> list[str]:
    return sorted(p.parent.name for p in (repo / "terraform").glob("*/providers.tf"))


def load_cases(repo: Path) -> tuple[list[Case], dict[str, str]]:
    drift = repo / "terraform/drift"
    base = json.loads((drift / "base-context.json").read_text())
    doc = json.loads((drift / "cases.json").read_text())
    roots = terraform_roots(repo)
    uncovered = dict(doc.get("uncovered", {}))
    problems: list[str] = []
    cases: list[Case] = []
    for raw in doc["cases"]:
        name = raw["name"]
        if any(c.name == name for c in cases):
            problems.append(f"case {name} repeats")
        wanted = [r for r in roots if r not in uncovered] if raw.get("roots", "all") == "all" else list(raw["roots"])
        problems += [f"case {name}: no root {r}" for r in wanted if r not in roots]
        tfvars = tuple((repo / t).resolve() for t in raw.get("tfvars", []))
        problems += [f"case {name}: no tfvars file {t}" for t in tfvars if not t.is_file()]
        context = {**base, **{k: _context_value(v) for k, v in raw.get("context", {}).items()}}
        cases.append(Case(name, context, tfvars, tuple(wanted)))
    # A case known to be wanted but not run yet: recorded with why, so the gap stays visible.
    for skipped in doc.get("skipped", []):
        name = skipped.get("name")
        if not name:
            problems.append("skipped case without a name")
        elif not str(skipped.get("reason", "")).strip():
            problems.append(f"skipped case {name} has no reason")
        elif any(c.name == name for c in cases):
            problems.append(f"skipped case {name} is also a case")
    covered = {r for c in cases for r in c.roots}
    orphans = [r for r in roots if r not in covered and r not in uncovered]
    problems += [f"root {r} is in no case and not listed under uncovered" for r in orphans]
    problems += [f"uncovered root {r} does not exist" for r in uncovered if r not in roots]
    problems += [f"uncovered root {r} has no reason" for r, why in uncovered.items() if not str(why).strip()]
    if problems:
        raise CaseError("\n".join(problems))
    return cases, uncovered
