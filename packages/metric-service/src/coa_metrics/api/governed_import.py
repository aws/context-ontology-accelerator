# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed document shape, collision and local catalog import helpers.

ImportMetrics applies the shared admission boundary to these envelopes; dryRun uses the same attempt against
caller-found state, without persistence or publication. The local API’s demo load uses import_model as well.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import structlog
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import import_namespace
from coa_common.governed_model.refusals import DUPLICATE_NAME, ModelError

from coa_metrics import metric_grant, readable_catalog, sql_contract
from coa_metrics.neptune_client import InvalidMetricDefinitionError, MetricNeptuneClient

logger = structlog.get_logger(__name__)


def import_model(
    namespace: str,
    source_item: dict[str, Any],
    exported: dict[str, Any],
    principal: str,
    *,
    replace: bool = False,
    grant: metric_grant.MetricGrant | None = None,
) -> dict[str, Any]:
    """Import raw governed envelopes through the shared protected admission boundary."""
    from coa_metrics.api.model_admission import ImportAttempt, Mode
    from coa_metrics.api.model_transport import Refused

    access = grant or metric_grant.MetricGrant("ImportMetrics", namespace, None, True)
    attempt = ImportAttempt(namespace, access, {"source": source_item})

    def run(catalog: Catalog, mode: Mode, outside: readable_catalog.Outside) -> dict[str, Any]:
        sql_contract.require_statements(exported["documents"])
        return import_namespace(catalog, namespace, exported, principal=principal, replace=replace)

    try:
        return attempt.execute(exported["documents"], run)
    except Refused as exc:
        if exc.status == 400:
            raise ModelError(exc.body.get("code", "invalid_shape"), exc.body["message"]) from exc
        raise RuntimeError(exc.body["message"]) from exc


def validate_model(
    namespace: str,
    source_item: dict[str, Any],
    exported: dict[str, Any],
    principal: str,
    *,
    replace: bool = False,
    grant: metric_grant.MetricGrant | None = None,
) -> dict[str, Any]:
    """The complete shared attempt on caller-found state, rolled back without publication."""
    from coa_metrics.api.model_admission import ImportAttempt, Mode
    from coa_metrics.api.model_transport import Refused

    access = grant or metric_grant.MetricGrant("ImportMetrics", namespace, None, True)
    attempt = ImportAttempt(namespace, access, {"source": source_item})

    def run(catalog: Catalog, mode: Mode, outside: readable_catalog.Outside) -> dict[str, Any]:
        sql_contract.require_statements(exported["documents"])
        return import_namespace(catalog, namespace, exported, principal=principal, replace=replace)

    try:
        return attempt.execute(exported["documents"], run, checking=True)
    except Refused as exc:
        if exc.status == 400:
            return {"valid": False, **exc.body}
        raise RuntimeError(exc.body["message"]) from exc


def _documents_shaped(documents: Any) -> bool:
    return isinstance(documents, list) and all(
        isinstance(d, dict)
        and isinstance(d.get("kind"), str)
        and isinstance(d.get("key"), str)
        and isinstance(d.get("document"), dict)
        for d in documents
    )


def _body(event: dict[str, Any]) -> dict[str, Any] | None:
    """The request body when it has the documented shape, else None."""
    try:
        body = json.loads(event.get("body") or "null")
    except (ValueError, TypeError, RecursionError):  # a decode error, too many digits, too deep
        return None
    if not isinstance(body, dict) or not isinstance(body.get("dataSourceId"), str) or not body["dataSourceId"]:
        return None
    if not _documents_shaped(body.get("documents")) or not isinstance(body.get("loss", []), list):
        return None
    if not isinstance(body.get("replace", False), bool):
        return None
    return body


def _metric_store_clash(
    namespace: str, documents: list[Any], catalog: Catalog, visible: Callable[[str], bool]
) -> ModelError | None:
    """For a validation, which writes nothing: the refusal the store gives a metric named as a metric-store metric.

    A name a governed metric holds is its own (a raw SQL metric's metric-store subject is its projection). ``visible``
    names the metrics the caller may know of; the others validate as missing.
    """
    held = {
        str(catalog.stored_document(namespace, row).get("name"))
        for row in catalog.listing(namespace)
        if row.kind == "metric" and row.status == "ok"
    }
    names = [
        str(d["document"].get("name", ""))
        for d in documents
        if isinstance(d, dict) and d.get("kind") == "metric" and isinstance(d.get("document"), dict)
    ]
    clash = next((n for n in names if n not in held and visible(n) and _metric_store_holds(namespace, n)), None)
    return None if clash is None else ModelError(DUPLICATE_NAME, f"metric {clash!r} already exists")


def _metric_store_holds(namespace: str, name: str) -> bool:
    """Whether a metric-store subject holds ``name``; a name no subject can hold is refused by the import itself."""
    try:
        return MetricNeptuneClient().has_metric(namespace, name)
    except InvalidMetricDefinitionError:
        return False
