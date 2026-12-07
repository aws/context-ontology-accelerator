# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The markdown the public mirror publishes links only to what it publishes, and carries no review-process notes.

The mirror is ``npm pack`` of the tree, filtered by the ``.npmignore`` allowlist. A link from a published page to a
path the allowlist leaves out (``demos/``, say) is dead on the mirror, and text about how a change was reviewed
("Direct worker receipts remain provisional ...") tells a reader nothing about the product.
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]

# npm pack always leaves .npmignore out, so the public mirror itself has none to evaluate; its job says so with
# COA_PUBLIC_MIRROR=1. Anywhere else a missing .npmignore would publish everything, so it fails.
if not (ROOT / ".npmignore").exists():
    if os.environ.get("COA_PUBLIC_MIRROR") == "1":
        pytest.skip(".npmignore is absent from this checkout (public mirror)", allow_module_level=True)
    pytest.fail(".npmignore is missing, and COA_PUBLIC_MIRROR=1 is not set", pytrace=False)

# Dead links older than this check, each to be fixed by its page's owner; the set must match exactly.
KNOWN_DEAD_LINKS = {
    ("CONTRIBUTING.md", "DEVELOPMENT.md"),
    ("external-docs/content/cross-account-sources.md", "index.md"),
    ("packages/control-plane/README.md", "src/coa_authorization/"),
    ("packages/sources/README.md", "../../docs/guides/structured-data/index.md"),
}

PROCESS_NOTE = re.compile(
    r"\bthis branch\b|\bfeature[- ]branch\b|\bcollect(?:ed|ing) (?:code )?on (?:a|one) (?:feature )?branch\b"
    r"|\breceipts?\b|\bprovisional\b|\bthis MR\b|\breview round\b|\baccepted at [0-9a-f]{7,}\b"
    r"|\bindependent (?:acceptance|candidate review|verification|exact evaluation)\b"
    r"|\bindependent(?:ly)? review(?:ed)?\b"
    r"|\bsame-candidate\b|\b(?:outer )?runner review\b|\breview findings?\b"
    r"|\bfrozen (?:candidate|base)\b|\bfrozen-packet\b|\bowned-report\b|\bseparately sealed\b"
    r"|\borchestration (?:metadata|workspace)\b|\bworker (?:results|receipts)\b"
    r"|\breviewed by the (?:lead|controller)\b|\bthe reviewer asked\b|\bas agreed in (?:the )?review\b",
    re.IGNORECASE,
)
# Inline [text](target) and [text](<target with spaces>), reference-style [label]: target, and HTML href/src.
LINKS = (
    re.compile(r"\]\(\s*<([^>\n]+)>"),
    re.compile(r"\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'(][^)]*)?\)"),
    re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s|$)", re.MULTILINE),
    re.compile(r"\b(?:href|src)\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE),
)


def _process_notes(text: str) -> list[str]:
    """Each paragraph of a page, its lines joined, that reads as a note about how the change was reviewed."""
    paragraphs = (" ".join(block.split()) for block in re.split(r"\n\s*\n", text))
    return [paragraph for paragraph in paragraphs if PROCESS_NOTE.search(paragraph)]


def _links(text: str) -> list[str]:
    """Every link target in a markdown page, in every form a reader's renderer follows."""
    return [match.group(1) for pattern in LINKS for match in pattern.finditer(text)]


def _rules() -> list[tuple[bool, str]]:
    """``.npmignore`` as (re-include, anchored pattern) pairs, in order."""
    rules = []
    for line in (ROOT / ".npmignore").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            include = line.startswith("!")
            rules.append((include, line.removeprefix("!").strip("/")))
    return rules


def _published(path: str, rules: list[tuple[bool, str]]) -> bool:
    """Whether the mirror ships ``path``: the last rule matching it or one of its parent directories wins."""
    parts = path.split("/")
    shipped = True
    for include, pattern in rules:
        anywhere = pattern.startswith("**/")
        pattern = pattern.removeprefix("**/")
        depth = pattern.count("/") + 1
        starts = range(len(parts) - depth + 1) if anywhere else range(1)
        if any(fnmatch.fnmatchcase("/".join(parts[i : i + depth]), pattern) for i in starts):
            shipped = include
    return shipped


def _published_markdown() -> list[str]:
    rules = _rules()
    tracked = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "*.md"], check=True, capture_output=True, text=True
    ).stdout.split()
    return [path for path in tracked if _published(path, rules)]


def test_published_markdown_links_only_to_published_paths() -> None:
    rules = _rules()
    dead = set()
    for page in _published_markdown():
        for link in _links((ROOT / page).read_text(encoding="utf-8")):
            target = link.split("#")[0].split("?")[0]
            if not target or re.match(r"^[a-z][a-z+.-]*:", target) or target.startswith("//"):
                continue
            base = ROOT if target.startswith("/") else (ROOT / page).parent
            resolved = (base / target.lstrip("/")).resolve()
            if not resolved.exists() and page.startswith("external-docs/"):
                # The docs site serves external-docs/public/ at its root: a page links a screenshot there by its
                # path under it, as external-docs/README.md says.
                public = (ROOT / "external-docs" / "public" / target.lstrip("/")).resolve()
                resolved = public if public.exists() else resolved
            inside = resolved.is_relative_to(ROOT.resolve())
            if (
                not inside
                or not resolved.exists()
                or not _published(resolved.relative_to(ROOT.resolve()).as_posix(), rules)
            ):
                dead.add((page, target))
    assert dead == KNOWN_DEAD_LINKS


def test_published_markdown_carries_no_review_process_notes() -> None:
    notes = [
        f"{page}: {paragraph}"
        for page in _published_markdown()
        for paragraph in _process_notes((ROOT / page).read_text(encoding="utf-8"))
    ]
    assert notes == []


@pytest.mark.parametrize(
    "note",
    [
        "Independent review of that repair is still required.",
        "Implemented --> Verified: Same-candidate checks and independent review",
        "Preserve the independently reviewed fixture codec and resolve wrapper review",
        "review, separate outer runner review and observed evaluation accept one revision.",
        "This MR adds the codec.",
        "Collected on a feature-branch for now.",
        "Fixed in review" + " round 3.",
        "Reviewed by the controller; accepted at 8103f9da.",
        "Collecting code on a branch does not advance native or engine readiness.",
        "`checks/selected_cases.py --packet <frozen-packet> --output <owned-report>`",
        "Reviewed by the lead before merge.",
        "The reviewer asked for this check.",
        "As agreed in the review, the cap stays.",
    ],
)
def test_the_process_note_check_catches_review_wording(note: str) -> None:
    assert PROCESS_NOTE.search(note)


@pytest.mark.parametrize(
    "sentence",
    [
        "Validation runs on save; the page links to Validate Without Saving.",
        "A reviewer can approve the proposal before it is accepted.",
        "Each record names the branch of the ontology it extends.",
        "The import reports every loss by name and reason.",
    ],
)
def test_the_process_note_check_leaves_product_wording_alone(sentence: str) -> None:
    assert not PROCESS_NOTE.search(sentence)


@pytest.mark.parametrize(
    ("text", "target"),
    [
        ("[the studio]: ../../demos/example/README.md", "../../demos/example/README.md"),
        ('<a href="../../demos/example/README.md">studio</a>', "../../demos/example/README.md"),
        ('<img src="../../demos/example/shot.png">', "../../demos/example/shot.png"),
        ("[studio](/demos/example/README.md)", "/demos/example/README.md"),
        ("[studio](../../demos/example/README.md)", "../../demos/example/README.md"),
        ("[studio](<../../demos/metric studio.md>)", "../../demos/metric studio.md"),
    ],
)
def test_every_link_form_is_read(text: str, target: str) -> None:
    assert target in _links(text)


@pytest.mark.parametrize(
    ("path", "shipped"),
    [
        ("packages/sources/tests/integ/README.md", False),
        ("packages/sources/README.md", True),
        ("packages/web-app/dist/index.html", False),
        ("demos/example/README.md", False),
    ],
)
def test_a_double_star_rule_applies_at_any_depth(path: str, shipped: bool) -> None:
    assert _published(path, _rules()) is shipped


def test_a_process_note_wrapped_across_lines_is_read() -> None:
    page = "Ships the codec.\n\nThe repair still needs an independent\nreview before it lands.\n"
    assert _process_notes(page) == ["The repair still needs an independent review before it lands."]
