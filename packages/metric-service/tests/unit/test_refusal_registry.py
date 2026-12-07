# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One machine-readable refusal-code registry, and internal codes never reach a response.

The lint reads the candidate's sources (the governed model, tier1's RefusalReason, the fragment contract,
the graph prototype and metric-service) and checks them against the registry.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common import refusal_registry
from coa_control_plane_server.models.evaluate_metrics_response_content import EvaluateMetricsResponseContent
from coa_metrics.api import evaluate_metrics

from .sealed_suites import SealedSuiteLinkError, sealed_suite_files
from .test_evaluate_metrics_handler import CALL, _call, _governed
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[4]
INTERNAL = {
    "fan_out_risk": "fan_out_refused",
    "unknown_dimension": "undeclared_dimension",
    "unknown_measure": refusal_registry.UNMAPPED,
    "bad_definition": refusal_registry.UNMAPPED,
    "unknown_source": refusal_registry.UNMAPPED,
    "unsupported_profile": refusal_registry.UNMAPPED,
}


def _emitted() -> dict[str, set[str]]:
    """Every refusal-code literal the candidate emits, by where it is emitted."""
    found: dict[str, set[str]] = {}

    def add(code: str, where: str) -> None:
        found.setdefault(code, set()).add(where)

    governed = (REPO / "libs/common/src/coa_common/governed_model/refusals.py").read_text()
    for code in re.findall(r'^[A-Z_]+ = "([a-z_]+)"', governed, re.M):
        add(code, "governed_model")
    tier1 = (REPO / "packages/context-manager/src/coa_serve/tier1/metric_types.py").read_text()
    reasons = re.search(r"class RefusalReason.*?\n\n\n", tier1, re.S)
    assert reasons is not None
    for code in re.findall(r'^\s+[A-Z_]+ = "([a-z_]+)"', reasons.group(0), re.M):
        add(code, "tier1")
    contract = (REPO / "libs/common/src/coa_common/fragment_contract.py").read_text()
    for code in re.findall(r'^[A-Z_]+ = "([a-z_]+)"', contract, re.M):
        add(code, "fragment_contract")
    for path in (REPO / "packages/metric-graph/src").rglob("*.py"):
        text = path.read_text()
        patterns = (
            r'Error\(\s*"[a-z_]+",\s*"([a-z_]+)"',  # AdmissionError("stage", "code", ...)
            r'__init__\(\s*\w+,\s*"([a-z_]+)"',  # a subclass passing its fixed code up
            r'"code":\s*"([a-z_]+)"',
            r'\bcode="([a-z_]+)"',
        )
        for code in (c for pattern in patterns for c in re.findall(pattern, text)):
            add(code, "graph_prototype")
    for path in (REPO / "packages/metric-service/src/coa_metrics").rglob("*.py"):
        text = path.read_text()
        patterns = (
            r'"code":\s*"([a-z_]+)"',
            r'\b_?[Rr]efusal\(\s*(?:f?"[^"]*"|[\w.]+),\s*"([a-z_]+)"',  # a file refusal: Refusal(path, "code", ...)
        )
        for code in (c for pattern in patterns for c in re.findall(pattern, text)):
            add(code, "metric_service")
    return found


def _sealed_codes(root: Path) -> set[str]:
    codes: set[str] = set()
    for path in sealed_suite_files(root):
        codes |= set(re.findall(r'"code": ?"([a-z_]+)"', path.read_text()))
    return codes


def test_the_scan_never_opens_the_cohort_seal(tmp_path: Path) -> None:
    """Builders never open suite-cohort-*; the scan skips it by name, before reading."""
    (tmp_path / "suite-x-1").mkdir()
    (tmp_path / "suite-x-1" / "SUITE_X_FOR_SEAL.json").write_text('{"code": "visible_code"}')
    cohort = tmp_path / "suite-cohort-20261020" / "out"
    cohort.mkdir(parents=True)
    (cohort / "SUITE_COHORT_FOR_SEAL.json").write_text('{"code": "cohort_only_code"}')
    assert _sealed_codes(tmp_path) == {"visible_code"}
    listed = sealed_suite_files(tmp_path)
    assert all("suite-cohort-" not in str(p).lower() for p in listed)  # any case


@pytest.mark.parametrize("name", ["Suite-Cohort-20261020", "SUITE-COHORT-x"])
def test_the_cohort_prune_ignores_case(tmp_path: Path, name: str) -> None:
    """A differently cased cohort folder is pruned too."""
    (tmp_path / name).mkdir()
    (tmp_path / name / "SUITE_COHORT_FOR_SEAL.json").write_text('{"code": "cohort_only_code"}')
    assert list(sealed_suite_files(tmp_path)) == []


def test_a_cohort_folder_given_as_the_root_is_not_listed(tmp_path: Path) -> None:
    """The root itself is checked, not only its subfolders."""
    root = tmp_path / "suite-cohort-20261020"
    root.mkdir()
    (root / "SUITE_COHORT_FOR_SEAL.json").write_text('{"code": "cohort_only_code"}')
    assert list(sealed_suite_files(root)) == []


@pytest.mark.parametrize("below", ["Suite-Cohort-20261020/sub", "suite-cohort-x/a/b"])
def test_a_root_inside_a_cohort_folder_is_never_scanned(tmp_path: Path, below: str) -> None:
    """A root anywhere under a cohort folder lists nothing (synthetic folders only)."""
    root = tmp_path / below
    root.mkdir(parents=True)
    (root / "SUITE_X_FOR_SEAL.json").write_text('{"code": "cohort_root_sub"}')
    assert list(sealed_suite_files(root)) == []


@pytest.mark.parametrize("cohort", ["suite-cohort-20261020", "Suite-Cohort-X"])
def test_a_symlink_into_a_cohort_folder_is_never_listed(tmp_path: Path, cohort: str) -> None:
    """A link is resolved before the cohort exclusion (synthetic folders only)."""
    (tmp_path / cohort).mkdir()
    (tmp_path / cohort / "C_FOR_SEAL.json").write_text('{"code": "cohort_only_code"}')
    (tmp_path / "suite-x-1").mkdir()
    (tmp_path / "suite-x-1" / "Z_FOR_SEAL.json").symlink_to(Path("..") / cohort / "C_FOR_SEAL.json")
    (tmp_path / "suite-x-1" / "A_FOR_SEAL.json").write_text('{"code": "visible_code"}')
    for root in (tmp_path, tmp_path / "suite-x-1"):
        assert [p.name for p in sealed_suite_files(root)] == ["A_FOR_SEAL.json"]


@pytest.mark.parametrize("target", ["suite-cohort-20261020", "suite-b"], ids=["into-the-cohort", "a-plain-suite"])
def test_a_hard_linked_suite_file_is_never_read_and_never_dropped_silently(tmp_path: Path, target: str) -> None:
    """A hard link cannot be told apart by its path, so the scan stops loudly,
    naming it, instead of reading it (it may be a cohort file) or dropping it (it may be a genuine suite)."""
    (tmp_path / target).mkdir()
    (tmp_path / target / "C_FOR_SEAL.json").write_text('{"code": "linked_code"}')
    nested = tmp_path / "root" / "nested"
    nested.mkdir(parents=True)
    os.link(tmp_path / target / "C_FOR_SEAL.json", nested / "HARD_FOR_SEAL.json")
    with pytest.raises(SealedSuiteLinkError) as raised:
        list(sealed_suite_files(tmp_path / "root"))
    assert "HARD_FOR_SEAL.json" in str(raised.value)


def test_a_dangling_link_is_skipped(tmp_path: Path) -> None:
    """A link to nothing lists nothing and raises nothing."""
    (tmp_path / "suite-x").mkdir()
    (tmp_path / "suite-x" / "A_FOR_SEAL.json").write_text('{"code": "visible_code"}')
    (tmp_path / "suite-x" / "DANGLING_FOR_SEAL.json").symlink_to(tmp_path / "nowhere.json")
    assert [p.name for p in sealed_suite_files(tmp_path)] == ["A_FOR_SEAL.json"]


def test_the_registry_is_one_machine_readable_file() -> None:
    entries = json.loads(refusal_registry.REGISTRY_PATH.read_text())["codes"]
    keys = {"code", "level", "stage", "definition", "status", "visibility", "profileVersion"}
    assert entries and all(keys <= set(e) for e in entries)
    assert len({e["code"] for e in entries}) == len(entries)
    assert {e["status"] for e in entries} <= {"sealed", "proposed", "internal"}
    assert {e["visibility"] for e in entries} <= {"public", "internal"}


def test_every_emitted_code_is_registered() -> None:
    unregistered = {c: sorted(w) for c, w in _emitted().items() if c not in refusal_registry.REGISTRY}
    assert unregistered == {}


UNTESTED_ELSEWHERE = {
    # Graph-prototype import/definition codes with no test naming them; the prototype tests them itself.
    "malformed_yaml": "graph prototype",
    "unsupported_yaml": "graph prototype",
}


def _untested() -> list[str]:
    """Public codes no test names as a literal or by its constant."""
    tests = "\n".join(
        p.read_text()
        for root in (
            "libs/common/tests",
            "packages/metric-service/tests",
            "packages/context-manager/tests",
            "packages/metric-graph/tests",
        )
        for p in (REPO / root).rglob("*.py")
        if p.resolve() != Path(__file__).resolve()
    ) + re.sub(r"UNTESTED_ELSEWHERE = \{.*?\n\}\n", "", Path(__file__).read_text(), flags=re.S)

    def tested(code: str) -> bool:
        named = f'"{code}"' in tests or f"'{code}'" in tests or re.search(rf"\b{code.upper()}\b", tests)
        return bool(named)

    public = [e for e in refusal_registry.REGISTRY.values() if e["visibility"] == "public"]
    assert [e["code"] for e in public if len(e["definition"]) < 12] == []
    return sorted(e["code"] for e in public if not tested(e["code"]))


def test_every_public_code_has_a_definition_and_a_test() -> None:
    """A test names the code as a literal or by its constant."""
    assert _untested() == sorted(UNTESTED_ELSEWHERE)


def test_pending_decision_stays_registered_but_is_no_longer_emitted() -> None:
    """A reference row still expects pending_decision, so it stays a public, stable code that
    reaches the wire as itself; graph refusals carry SQL's codes since 3038159, so no candidate emits it."""
    entry = refusal_registry.REGISTRY["pending_decision"]
    assert (entry["visibility"], entry["status"]) == ("public", "sealed")
    assert refusal_registry.public_code("pending_decision") == "pending_decision"
    assert "pending_decision" not in _emitted()


def test_internal_codes_map_as_registered() -> None:
    assert {c: refusal_registry.public_code(c) for c in INTERNAL} == INTERNAL
    for code, entry in refusal_registry.REGISTRY.items():
        if entry["visibility"] == "public":
            assert refusal_registry.public_code(code) == code
    assert refusal_registry.public_code("never_registered") == refusal_registry.UNMAPPED
    assert refusal_registry.UNMAPPED == "internal_refusal"
    assert refusal_registry.REGISTRY["internal_refusal"]["visibility"] == "public"


@pytest.mark.usefixtures("neptune")
@pytest.mark.parametrize("internal", sorted(INTERNAL) + ["never_registered"])
def test_an_internal_code_never_reaches_the_evaluate_response(internal: str) -> None:
    """The handler's mapper is an allowlist; an unmapped internal code is the typed UNMAPPED refusal."""
    _governed()

    async def refusing(*_: Any, **__: Any) -> dict[str, Any]:
        return {"status": "refused", "code": internal, "answerExecutions": 0}

    with patch.object(evaluate_metrics, "_evaluate", refusing):
        _, body, _, _ = _call(CALL)
    expected = INTERNAL.get(internal, refusal_registry.UNMAPPED)
    assert (body["status"], body["code"]) == ("refused", expected)


PROFILE_LIMITS = ("unsupported_read", "unsupported_composition")


@pytest.mark.usefixtures("neptune")
@pytest.mark.parametrize("code", [*PROFILE_LIMITS, "undeclared_field"])
def test_a_profile_limit_refusal_carries_the_profile_version(code: str) -> None:
    """A refusal that says what this version serves names the profile that imposed it."""
    _governed()

    async def refusing(*_: Any, **__: Any) -> dict[str, Any]:
        return {"status": "refused", "code": code, "answerExecutions": 0}

    with patch.object(evaluate_metrics, "_evaluate", refusing):
        _, body, _, _ = _call(CALL)
    EvaluateMetricsResponseContent.model_validate(body)
    if code in PROFILE_LIMITS:
        assert body["profileVersion"] == refusal_registry.REGISTRY[code]["profileVersion"] == "0.1.0"
    else:
        assert "profileVersion" not in body
