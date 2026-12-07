# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Local-only graph manifest and optional prototype runtime."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
from typing import Any

from coa_metrics.api.graph_contract import (
    DEMO_ENV,
    DEMO_FLAG,
    GraphFiles,
    GraphRouteUnavailable,
)


def enabled() -> bool:
    """Only the local API turns the seam on (``COA_LOCAL_DEMO=1`` and a manifest), and never inside a Lambda."""
    in_lambda = bool(os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))
    return os.environ.get(DEMO_FLAG) == "1" and bool(os.environ.get(DEMO_ENV)) and not in_lambda


def in_lambda() -> bool:
    """Inside the metric Lambda, where only the deployed route answers a graph source."""
    return bool(os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))


def demo_files(namespace: str) -> GraphFiles | None:
    """The local demo's catalog, source policy and measure files for ``namespace``, when the demo serves it."""
    if not enabled():
        return None
    manifest = Path(os.environ[DEMO_ENV])
    try:
        entry = json.loads(manifest.read_text()).get("namespaces", {}).get(namespace)
        if entry is None:
            return None
        base = manifest.resolve().parent
        return base / entry["metrics"], base / entry["sources"], base / entry["measures"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise GraphRouteUnavailable("the demo graph manifest is unreadable") from exc


def _runtime() -> Any:
    return importlib.import_module("coa_metric_graph.measure_runtime")  # demo-only, optional


def _definition_refusal() -> Any:
    return importlib.import_module("coa_metric_graph.measure_models").DefinitionRefusal  # demo-only, optional
