# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every Python package's tests run in CI, and no test skips because a sibling package is missing.

CI installs the root uv workspace (``uv sync --all-packages --locked``) and runs ``nx affected -t test``. A package
that is not a workspace member is not installed, and one without a project.json test target is never run: that is how
the metric-graph suite went unrun while metric-service bundled metric-graph into its Lambda,
and how 18 or more metric-service graph test files skipped on ``find_spec("coa_metric_graph") is None``.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = sorted(p.parent for p in [*ROOT.glob("packages/*/pyproject.toml"), *ROOT.glob("libs/*/pyproject.toml")])


def _members() -> set[str]:
    root = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return set(root["tool"]["uv"]["workspace"]["members"])


def _project(package: Path) -> dict[str, object]:
    project: dict[str, object] = json.loads((package / "project.json").read_text(encoding="utf-8"))
    return project


@pytest.mark.parametrize("package", PACKAGES, ids=[str(p.relative_to(ROOT)) for p in PACKAGES])
def test_every_python_package_is_a_workspace_member(package: Path) -> None:
    assert str(package.relative_to(ROOT)) in _members()


@pytest.mark.parametrize("package", PACKAGES, ids=[str(p.relative_to(ROOT)) for p in PACKAGES])
def test_every_python_package_has_an_nx_test_target_over_its_tests(package: Path) -> None:
    assert (package / "project.json").is_file()
    command = _project(package)["targets"]["test"]["command"]  # type: ignore[index]
    match = re.search(r"pytest\s+(\S+)", command)
    assert match, command
    tests = ROOT / match.group(1)
    assert tests.is_dir() and tests.is_relative_to(package), command


def test_no_package_keeps_its_own_lock() -> None:
    """A workspace member resolves from the root uv.lock; a second lock would pin versions nothing installs."""
    locks = [p / name for p in PACKAGES for name in ("uv.lock", "requirements.lock")]
    assert [lock.relative_to(ROOT) for lock in locks if lock.exists()] == []


def test_metric_service_is_affected_by_metric_graph() -> None:
    """Its Lambda bundles packages/metric-graph/src, so a metric-graph change must rerun its tests."""
    assert "metric-graph" in _project(ROOT / "packages" / "metric-service")["implicitDependencies"]  # type: ignore[operator]


def test_no_metric_service_test_skips_on_a_missing_metric_graph() -> None:
    skips = re.compile(r'skipif\(\s*find_spec\("coa_metric_graph"\)|importorskip\("coa_metric_graph"')
    found = [
        str(path.relative_to(ROOT))
        for path in sorted((ROOT / "packages" / "metric-service" / "tests").rglob("*.py"))
        if skips.search(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def _python_projects() -> set[str]:
    extra = [
        p.parent
        for tree in ("coa-ai", "context-edition")
        for p in (ROOT / tree).glob("*/pyproject.toml")
        if (p.parent / "project.json").is_file()
    ]
    return {str(_project(package)["name"]) for package in [*PACKAGES, *extra]}


class _CiLoader(yaml.SafeLoader):
    """GitLab YAML: a custom tag such as !reference reads as nothing instead of failing the load."""


_CiLoader.add_multi_constructor("!", lambda loader, suffix, node: None)

_CI_DIR = ROOT / "ci"


@dataclass(frozen=True)
class NxTest:
    """One ``nx run-many|affected ... -t test`` command in a CI job's script."""

    job: str
    mode: str
    projects: frozenset[str] | None
    exclude: frozenset[str]


def _ci_jobs() -> dict[str, dict[str, Any]]:
    """Every job in ci/*.yml and .gitlab-ci.yml with its ``extends`` resolved (the job's own keys win)."""
    if not _CI_DIR.is_dir():
        if os.environ.get("COA_PUBLIC_MIRROR") == "1":
            pytest.skip("ci/ is absent from this checkout (public mirror)")
        pytest.fail("ci/ is missing, and COA_PUBLIC_MIRROR=1 is not set", pytrace=False)
    defined: dict[str, Any] = {}
    for path in [*sorted(_CI_DIR.glob("*.yml")), ROOT / ".gitlab-ci.yml"]:
        if path.exists():
            defined.update(yaml.load(path.read_text(encoding="utf-8"), Loader=_CiLoader) or {})  # nosec B506  # SafeLoader subclass

    def resolved(name: str) -> dict[str, Any]:
        job = defined.get(name)
        if not isinstance(job, dict):
            return {}
        parents = job.get("extends") or []
        merged: dict[str, Any] = {}
        for parent in [parents] if isinstance(parents, str) else parents:
            merged.update(resolved(parent))
        return {**merged, **job}

    return {name: resolved(name) for name, job in defined.items() if isinstance(job, dict) and not name.startswith(".")}


def _never_runs(job: dict[str, Any]) -> bool:
    """Whether a job's rules never let it run: GitLab takes the first rule that matches, and a rule with no ``if``,
    ``changes`` or ``exists`` always matches, so the job never runs when every rule up to that one says never."""
    for rule in job.get("rules") or []:
        if not isinstance(rule, dict) or rule.get("when") != "never":
            return False
        if not {"if", "changes", "exists"} & set(rule):
            return True
    return False


def _option(words: list[str], *names: str) -> list[str]:
    """Every value of ``--name=v``, ``--name v`` or ``-n v`` in ``words``."""
    values = []
    for i, word in enumerate(words):
        for name in names:
            if word.startswith(name + "="):
                values.append(word.split("=", 1)[1])
            elif word == name and i + 1 < len(words):
                values.append(words[i + 1])
    return values


def _nx_tests() -> list[NxTest]:
    found = []
    for name, job in _ci_jobs().items():
        if _never_runs(job):
            continue
        script = job.get("script") or []
        for entry in [script] if isinstance(script, str) else script:
            for line in str(entry or "").replace("\\\n", " ").splitlines():
                if not re.search(r"\bnx\b", line):
                    continue
                words = shlex.split(line, comments=True)
                if "nx" not in words or not {"run-many", "affected"} & set(words):
                    continue
                targets = {t for value in _option(words, "-t", "--target", "--targets") for t in value.split(",")}
                if "test" not in targets:
                    continue
                listed = _option(words, "--projects", "-p")
                unresolved = [v for v in [*listed, *_option(words, "--exclude")] if "$" in v]
                assert unresolved == [], f"{name}: nx test list {unresolved} is not written out, so it can't be checked"
                found.append(
                    NxTest(
                        job=name,
                        mode="run-many" if "run-many" in words else "affected",
                        projects=frozenset(p for v in listed for p in v.split(",")) if listed else None,
                        exclude=frozenset(p for v in _option(words, "--exclude") for p in v.split(",")),
                    )
                )
    assert found, "no nx test command found in the CI files: the parse no longer reads them"
    return found


def _excluded(test: NxTest, jobs: dict[str, dict[str, Any]]) -> frozenset[str]:
    """What a job excludes, less the projects the merge train runs in a job of their own."""
    if test.job != "unit-test-merge-train-python":
        return test.exclude
    own = {p for p in test.exclude if (job := jobs.get(f"unit-test-merge-train-{p}")) and not _never_runs(job)}
    return test.exclude - own


def test_every_python_job_runs_every_python_package() -> None:
    """Each *-python job runs the whole Python slice: run-many naming every member, or affected excluding none.
    The merge train may leave out a project that runs in its own unit-test-merge-train-<project> job."""
    python = _python_projects()
    jobs = _ci_jobs()
    names = {t.job for t in _nx_tests() if t.job.endswith("-python")}
    assert {"unit-test-mr-python", "unit-test-merge-train-python", "unit-test-main-python"} <= names
    short = [
        (t.job, sorted(python - (t.projects or python)), sorted(python & _excluded(t, jobs)))
        for t in _nx_tests()
        if t.job.endswith("-python") and (python - (t.projects or python) or python & _excluded(t, jobs))
    ]
    assert short == []


def test_every_run_many_list_that_runs_python_runs_every_python_package() -> None:
    """A job that runs the Python slice runs all of it, so a new member is never left to one pipeline."""
    python = _python_projects()
    missing = [
        (t.job, sorted(python - t.projects))
        for t in _nx_tests()
        if t.projects is not None and t.projects & python and python - t.projects
    ]
    assert missing == []


def test_every_affected_job_that_excludes_python_excludes_every_python_package() -> None:
    """The web-app and infra jobs exclude the Python slice; a member left off would run there instead."""
    python = _python_projects()
    jobs = _ci_jobs()
    missing = [
        (t.job, sorted(python - t.exclude)) for t in _nx_tests() if _excluded(t, jobs) & python and python - t.exclude
    ]
    assert missing == []


@pytest.mark.parametrize(
    ("rules", "never"),
    [
        ([{"when": "never"}], True),
        ([{"when": "never"}, {"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}], True),
        ([{"if": '$CI_MERGE_REQUEST_EVENT_TYPE == "merge_train"', "when": "never"}, {"when": "never"}], True),
        ([{"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}], False),
        ([{"if": '$CI_MERGE_REQUEST_EVENT_TYPE == "merge_train"', "when": "never"}, {"when": "on_success"}], False),
        ([{"changes": ["packages/**/*"], "when": "never"}, {"when": "always"}], False),
        (None, False),
    ],
)
def test_a_job_whose_rules_never_let_it_run_is_not_counted(rules: list[dict[str, Any]] | None, never: bool) -> None:
    assert (
        _never_runs({"script": ["pnpm nx run-many -t test"], **({"rules": rules} if rules is not None else {})})
        is never
    )


def test_a_python_job_its_rules_turn_off_no_longer_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = _ci_jobs()
    job = jobs["unit-test-mr-python"]
    jobs["unit-test-mr-python"] = {**job, "rules": [{"when": "never"}, *(job.get("rules") or [])]}
    monkeypatch.setattr(sys.modules[__name__], "_ci_jobs", lambda: jobs)
    assert "unit-test-mr-python" not in {t.job for t in _nx_tests()}
