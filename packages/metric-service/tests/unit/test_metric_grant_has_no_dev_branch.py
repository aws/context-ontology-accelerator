# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The deployed metric grant has no dev-only branch, and the dev-only local API is not part of the package.

The local API (``scripts/local_api.py``) reads unrestricted by replacing ``metric_grant.for_caller`` in its own
process. So the grant module the Lambda runs holds no context, flag or environment switch that would relax it, and
no module under ``src/coa_metrics`` serves HTTP.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from coa_metrics import metric_grant

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

SRC = Path(__file__).resolve().parents[2] / "src" / "coa_metrics"
NO_IDENTITY: dict = {"requestContext": {}}


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def test_the_grant_module_holds_no_context_variable_or_dev_switch() -> None:
    tree = _tree(SRC / "metric_grant.py")
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert "contextvars" not in imported
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert not {n for n in names if "dev" in n.lower() or "local" in n.lower()}, names
    assert "AWS_LAMBDA_FUNCTION_NAME" not in (SRC / "metric_grant.py").read_text(encoding="utf-8")


def test_no_module_of_the_package_serves_http() -> None:
    serving = []
    for path in sorted(SRC.rglob("*.py")):
        tree = _tree(path)
        modules = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        modules |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        if "http.server" in modules:
            serving.append(str(path.relative_to(SRC)))
    assert serving == []
    assert not (SRC / "local_api.py").exists()


def test_a_caller_without_an_identity_is_refused() -> None:
    with pytest.raises(metric_grant.GrantRefusedError) as refused:
        metric_grant.for_caller(NO_IDENTITY, "NS", "ListMetrics")
    assert refused.value.reason == "no_identity"
    assert refused.value.response["statusCode"] == 403
