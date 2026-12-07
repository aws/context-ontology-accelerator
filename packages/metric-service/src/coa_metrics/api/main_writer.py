# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The metric routes' writer (``MetricWriter``), loaded only when a route writes, and its refusals."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from coa_common.governed_model.refusals import ModelError

if TYPE_CHECKING:
    from coa_metrics.api.metric_writer import MetricWriter


class WriterUnavailableError(RuntimeError):
    """The sources registry did not answer, so nothing was written: the request's answer is 503."""


def for_namespace(namespace: str) -> MetricWriter:
    """The writer of ``namespace``'s metrics."""
    from coa_metrics.api import metric_writer  # the writer reads the evaluate stack, which main's routes load without

    return metric_writer.MetricWriter(namespace)


def refusal(error: ModelError, name: str, namespace: str) -> tuple[int, dict[str, Any]]:
    """The status and body a write's refusal answers: 409 for a held name or a lost race, 503 corrupt, else 400."""
    if error.code == "duplicate_name":
        return 409, {"message": f"Metric '{name}' already exists in namespace '{namespace}'"}
    if error.code == "revision_conflict":
        return 409, {"code": error.code, "message": f"Metric '{name}' changed while it was written; retry"}
    if error.code == "unknown_reference":
        return 404, {"message": "Metric not found in namespace"}
    if error.code == "corrupt_record":
        return 503, {"code": error.code, "message": "The metric catalog is unavailable; retry later"}
    return 400, {"code": error.code, "message": error.message}
