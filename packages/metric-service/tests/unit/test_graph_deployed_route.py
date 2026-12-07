# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Retired: the bundled catalog no longer answers in the Lambda.

An earlier build configured one namespace (``COA_GRAPH_NAMESPACE``) to answer from the bundled catalog folder
(``COA_GRAPH_CATALOG_DIR``). Now every graph call goes through the entity's registered source and its usability gate
(test_graph_source_usable.py). These pin that the old variables no longer route a call: the examples' source ``G1``
declares no status or configuration, so even the namespace the variables name is refused ``graph_source_unusable``,
and the bundled folder is never handed to the entry point (a recording fake here).
"""

from __future__ import annotations

import os
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest

from .test_evaluate_metrics_demo_seam import _handle
from .test_evaluate_metrics_graph import SOCCER_MOMS_INTO_JAZZ, declare_member
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]
CATALOG_FILES = ("segments.yaml", "sources.json", "measures.json")
AFFINITY_PROTOTYPE = (
    Path(__file__).resolve().parents[4] / "packages" / "metric-graph" / "tests" / "fixtures" / "affinity" / "prototype"
)
if not AFFINITY_PROTOTYPE.exists():
    pytest.skip(f"{AFFINITY_PROTOTYPE} is not in the public mirror", allow_module_level=True)
ANSWER = {"status": "ok", "metric": "member_count", "value": 2, "query": "SELECT (COUNT(DISTINCT ?member) AS ?n) {}"}


def _entry_point(answer: dict[str, Any] | Exception) -> tuple[ModuleType, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    module = ModuleType("coa_metric_graph.deployed")

    def evaluate_graph(*paths: Path, **kwargs: Any) -> dict[str, Any]:
        calls.append({"paths": paths, **kwargs})
        if isinstance(answer, Exception):
            raise answer
        return answer

    module.evaluate_graph = evaluate_graph  # type: ignore[attr-defined]
    return module, calls


def _catalog_dir(tmp_path: Path) -> Path:
    """The bundled folder; its segments file is a real catalog, since the route rewrites it with the stored segments."""
    folder = tmp_path / "coa_graph_catalog" / "affinity"
    folder.mkdir(parents=True)
    for name in CATALOG_FILES:
        (folder / name).write_text("{}")
    (folder / "segments.yaml").write_text((AFFINITY_PROTOTYPE / "segments.yaml").read_text())
    return folder


def _deployed_env(tmp_path: Path, namespace: str = "N1") -> dict[str, str]:
    return {
        "AWS_LAMBDA_FUNCTION_NAME": "coa-dev-metric-api",
        "COA_GRAPH_CATALOG_DIR": str(_catalog_dir(tmp_path)),
        "COA_GRAPH_NAMESPACE": namespace,
        "COA_GRAPH_NEPTUNE_ENDPOINT": "https://coa-dev-neptune.cluster-x.us-west-2.neptune.amazonaws.com:8182",
    }


def _deployed_call(env: dict[str, str], answer: dict[str, Any] | Exception) -> tuple[dict[str, Any], list[Any]]:
    declare_member()
    module, calls = _entry_point(answer)
    with patch.dict("sys.modules", {"coa_metric_graph.deployed": module}):
        response, body, executor = _handle(SOCCER_MOMS_INTO_JAZZ, env)
    assert executor.calls == [], "a graph call never reaches the SQL executor"
    return {"statusCode": response["statusCode"], **body}, calls


def _refused_without_the_bundle(env: dict[str, str]) -> None:
    answer, calls = _deployed_call(env, ANSWER)
    assert (answer["status"], answer["code"], answer["answerExecutions"], calls) == (
        "refused",
        "graph_source_unusable",
        0,
        [],
    )


def test_the_namespace_the_seam_names_is_no_longer_answered_from_the_bundle(tmp_path: Path) -> None:
    _refused_without_the_bundle(_deployed_env(tmp_path))


def test_another_namespace_is_refused_by_its_source_not_by_the_seam(tmp_path: Path) -> None:
    _refused_without_the_bundle(_deployed_env(tmp_path, namespace="N2"))


def test_without_the_catalog_folder_the_lambda_refuses_by_its_source(tmp_path: Path) -> None:
    env = {k: v for k, v in _deployed_env(tmp_path).items() if k != "COA_GRAPH_CATALOG_DIR"}
    os.environ.pop("COA_GRAPH_CATALOG_DIR", None)
    _refused_without_the_bundle(env)


def test_the_local_demo_flag_does_not_turn_the_seam_on_in_the_lambda(tmp_path: Path) -> None:
    _refused_without_the_bundle({**_deployed_env(tmp_path), "COA_LOCAL_DEMO": "1"})
