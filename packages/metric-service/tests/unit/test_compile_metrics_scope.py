# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""CompileMetrics shows a statement only to a caller who may read it, as EvaluateMetrics does.

The caller's table and column grant refuses a compile before anything is compiled, and the refusal names no
statement. A compiled SQL statement needs ``viewSource`` and a compiled SPARQL statement ``viewOntology``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from coa_common import metric_grant_read
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics.api import evaluate_metrics

from .test_compile_metrics import _compile
from .test_evaluate_metrics_graph import TV_CALLS, _tv_manifest
from .test_evaluate_metrics_handler import CALL, _governed, _Sources
from .test_evaluate_metrics_table_grant import (
    CALLER,
    MEMBERS,
    NS,
    REVENUE,
    SOURCE,
    _catalog,
    _Executor,
    _grant,
    _Grants,
)
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

SCHEMA_BLIND = {"canViewSource": "false", "canViewOntology": "false"}
SOURCE_ONLY = {"canViewSource": "true", "canViewOntology": "false"}
ONTOLOGY_ONLY = {"canViewSource": "false", "canViewOntology": "true"}


def _compile_as(body: dict[str, Any], grants: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> tuple:
    """CompileMetrics for the table-grant caller, over the table-grant test's catalog and source."""
    monkeypatch.setenv("RRM_TABLE_NAME", "grants")
    catalog: Catalog = _catalog()
    executor = _Executor()

    async def namespace_catalog(*_: Any, **__: Any) -> Catalog:
        return catalog

    async def answering_source(*_: Any) -> Source:
        return SOURCE

    event = {
        "pathParameters": {"namespaceId": NS},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {**CALLER, "canViewSource": "true", "canViewOntology": "true"}},
    }
    with (
        patch.object(metric_grant_read, "_dao", return_value=_Grants(grants)),
        patch.object(evaluate_metrics, "_namespace_catalog", namespace_catalog),
        patch.object(evaluate_metrics, "_answering_source", answering_source),
        patch.object(evaluate_metrics, "_query_executor", return_value=executor),
        patch.object(evaluate_metrics, "_demo_files", return_value=(None, False)),
    ):
        response = evaluate_metrics.compile_handler(event, None)
    return response["statusCode"], json.loads(response["body"]), executor.statements


@pytest.mark.real_metric_grants
@pytest.mark.parametrize("body", [REVENUE, MEMBERS], ids=["metric", "members"])
def test_an_unrestricted_caller_s_compile_shows_its_statement(
    body: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    status, compiled, statements = _compile_as(body, _grant(), monkeypatch)
    assert (status, compiled["status"]) == (200, "ok"), compiled
    assert compiled["query"]
    assert statements == []


@pytest.mark.real_metric_grants
@pytest.mark.parametrize("body", [REVENUE, MEMBERS], ids=["metric", "members"])
@pytest.mark.parametrize(
    "restriction",
    [{"tableAllowlist": ["customers"]}, {"tableAllowlist": []}, {"columnDenylist": {"orders": ["amount"]}}],
    ids=["table-not-allowed", "no-table-allowed", "column-denied"],
)
def test_a_restricted_caller_s_compile_is_refused_and_shows_no_statement(
    body: dict[str, Any], restriction: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    if body is MEMBERS and restriction != {"tableAllowlist": []}:
        pytest.skip("a members read of customers reads neither orders nor orders.amount")
    status, compiled, statements = _compile_as(body, _grant(**restriction), monkeypatch)
    assert (status, compiled["status"]) == (200, "refused"), compiled
    assert "query" not in compiled
    assert statements == []


def _compile_with(flags: dict[str, str], body: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """``test_compile_metrics._compile`` with the caller's schema rights in the authorizer context."""
    from . import test_compile_metrics as compile_tests

    def event(body: object) -> dict[str, Any]:
        return {**real(body), "requestContext": {"authorizer": {"principalId": "console-user", **flags}}}

    real = compile_tests._event
    with patch.object(compile_tests, "_event", event):
        _, compiled, executor = _compile(body, **kwargs)
    assert executor.calls == []
    return compiled


@pytest.mark.parametrize(
    ("flags", "shown"),
    [(SOURCE_ONLY, True), (ONTOLOGY_ONLY, False), (SCHEMA_BLIND, False)],
    ids=["view-source", "view-ontology-only", "schema-blind"],
)
def test_a_compiled_sql_statement_needs_view_source(flags: dict[str, str], shown: bool) -> None:
    _governed()
    compiled = _compile_with(flags, CALL)
    assert compiled["status"] == "ok", compiled
    assert ("query" in compiled) is shown


@pytest.mark.parametrize(
    ("flags", "shown"),
    [(ONTOLOGY_ONLY, True), (SOURCE_ONLY, False), (SCHEMA_BLIND, False)],
    ids=["view-ontology", "view-source-only", "schema-blind"],
)
def test_a_compiled_sparql_statement_needs_view_ontology(tmp_path: Path, flags: dict[str, str], shown: bool) -> None:
    item = TV_CALLS[0]
    manifest = _tv_manifest(tmp_path)
    env = {"COA_DEMO_GRAPH_CATALOG": str(manifest), "COA_LOCAL_DEMO": "1"}
    sources = _Sources({"G1": {"sourceId": "G1", "sourceSubType": "RDF_SPARQL"}})
    compiled = _compile_with(flags, item["call"], sources=sources, env=env)
    assert (compiled["status"], compiled["language"]) == ("ok", "SPARQL"), compiled
    assert ("query" in compiled) is shown
