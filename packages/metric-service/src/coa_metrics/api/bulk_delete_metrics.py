# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bulk Delete Metrics Lambda handler.

POST /namespaces/{namespaceId}/bulk-delete-metrics → 200 OK

Deletes metrics by explicit name list or filter criteria: without ``view`` and with ``view=models`` (or its alias
``model``), metrics of every kind (``metric_reader``); with ``view=metrics``, raw SQL metrics (metric-store subjects)
only, as v0.3.11.
Uses a single SPARQL DELETE WHERE for efficiency.
"""

from __future__ import annotations

import json
import os
from typing import Any

import structlog
from coa_common.constants import NamespaceStatus
from coa_common.logging import setup_logging
from coa_common.response import api_response

from coa_metrics import metric_grant, metric_reader, publication
from coa_metrics.api import governed_deletes
from coa_metrics.api.contract import (
    BULK_DELETE_FILTER_DATA_SOURCE_ID_MAX_LENGTH,
    BULK_DELETE_FILTER_NAME_PREFIX_MAX_LENGTH,
    BULK_DELETE_FILTER_SOURCE_TABLE_MAX_LENGTH,
    BULK_DELETE_NAMES_MAX_ITEMS,
    check_metric_name_list,
    check_string,
)
from coa_metrics.namespace_status import namespace_status
from coa_metrics.neptune_client import MetricDefinition, MetricNeptuneClient
from coa_metrics.opensearch_client import MetricOpenSearchClient

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

_neptune: MetricNeptuneClient | None = None
_opensearch: MetricOpenSearchClient | None = None


def _get_neptune() -> MetricNeptuneClient:
    global _neptune  # noqa: PLW0603
    if _neptune is None:
        _neptune = MetricNeptuneClient()
    return _neptune


def _get_opensearch() -> MetricOpenSearchClient:
    global _opensearch  # noqa: PLW0603
    if _opensearch is None:
        _opensearch = MetricOpenSearchClient()
    return _opensearch


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """API Gateway proxy-integration Lambda handler."""
    namespace = event.get("pathParameters", {}).get("namespaceId", "")
    logger.info("bulk_delete_metrics", namespace=namespace)

    try:
        body = json.loads(event.get("body") or "null")
    except (ValueError, TypeError, RecursionError):  # a decode error, too many digits, too deep
        return api_response(400, {"message": "Invalid JSON in request body"})

    if not body or not isinstance(body, dict):
        return api_response(400, {"message": "Request body is required"})

    query_params = event.get("queryStringParameters") or {}
    try:
        model = metric_reader.parse_view(query_params.get("view")).models
    except metric_reader.ViewError as exc:
        return api_response(400, {"message": str(exc)})
    names = body.get("names")
    filter_criteria = body.get("filter")
    delete_all = body.get("deleteAll", False)
    bound_error = _check_bounds(names, filter_criteria, delete_all)
    if bound_error:
        return api_response(400, {"message": bound_error})

    if delete_all and "requestContext" not in event:
        return _delete_namespace(namespace)
    try:
        grant = metric_grant.for_caller(event, namespace, "BulkDeleteMetrics")
    except metric_grant.GrantRefusedError as refused:
        return refused.response
    neptune = _get_neptune()
    opensearch = _get_opensearch()
    try:
        if model:
            return _delete_any_kind(grant, body, neptune, opensearch)
        return _delete_for(grant, body, neptune, opensearch)
    # Nothing was deleted, except the batches a batched deleteAll finished before the failure.
    except governed_deletes.GovernedDeleteRefusedError as refused:
        return refused.response


def _delete_for(
    grant: metric_grant.MetricGrant,
    body: dict[str, Any],
    neptune: MetricNeptuneClient,
    opensearch: MetricOpenSearchClient,
) -> dict[str, Any]:
    """An API caller's delete, by deleteAll, names or filter (one of them, validated)."""
    if body.get("deleteAll"):
        return _delete_all_readable(grant, neptune, opensearch)
    if body.get("names"):
        return _delete_by_names(grant, body["names"], neptune, opensearch)
    return _delete_by_filter(grant, body["filter"], neptune, opensearch)


def _delete_any_kind(
    grant: metric_grant.MetricGrant,
    body: dict[str, Any],
    neptune: MetricNeptuneClient,
    opensearch: MetricOpenSearchClient,
) -> dict[str, Any]:
    """A delete of every kind (no ``view``, or ``view=models``) by names, filter or deleteAll, among permitted metrics.

    A filter's source and table match a SQL or fragment metric's; a SPARQL metric matches by source only.
    """
    if body.get("deleteAll") and grant.readable_names is None:
        # Unrestricted (or report mode): as the raw SQL deleteAll, every listed name in bounded batches, with the
        # metrics of every other kind listed too.
        listed = set(_all_names(neptune, grant.namespace))
        listed.update(m.name for m in metric_reader.read_all(grant.namespace))
        return _delete_listed(grant, sorted(listed), neptune, opensearch, every_kind=True)
    readable = metric_reader.readable(grant)
    response: dict[str, Any] = {}
    if body.get("names"):
        wanted, held = list(dict.fromkeys(body["names"])), {m.name for m in readable}
        targets = [name for name in wanted if name in held]
        if len(targets) < len(wanted):
            response["notFound"] = [name for name in wanted if name not in held]
    else:
        criteria = body.get("filter") or {}
        if not body.get("deleteAll") and not any(
            criteria.get(k) for k in ("dataSourceId", "sourceTable", "namePrefix")
        ):
            return api_response(400, {"message": "At least one filter field is required"})
        targets = [
            m.name
            for m in readable
            if m.matches(criteria.get("dataSourceId"), criteria.get("sourceTable"), criteria.get("namePrefix"))
        ]
    deleted, failed = _delete_each(grant.namespace, targets, neptune, opensearch)
    logger.info("bulk_delete_any_kind", namespace=grant.namespace, deleted=deleted, failed=len(failed))
    return _failed(deleted, failed) if failed else api_response(200, {"deleted": deleted, **response})


def _check_bounds(names: Any, filter_criteria: Any, delete_all: Any) -> str | None:
    """Enforce the BulkDeleteMetrics input bounds from the Smithy model (no value echo)."""
    if names is not None:
        error = check_metric_name_list(names, "names", max_items=BULK_DELETE_NAMES_MAX_ITEMS)
        if error:
            return error
    if filter_criteria is not None:
        if not isinstance(filter_criteria, dict):
            return "filter must be an object"
        for field, max_length in (
            ("dataSourceId", BULK_DELETE_FILTER_DATA_SOURCE_ID_MAX_LENGTH),
            ("sourceTable", BULK_DELETE_FILTER_SOURCE_TABLE_MAX_LENGTH),
            ("namePrefix", BULK_DELETE_FILTER_NAME_PREFIX_MAX_LENGTH),
        ):
            value = filter_criteria.get(field)
            if value is not None:
                error = check_string(value, f"filter.{field}", max_length=max_length)
                if error:
                    return error
    if not isinstance(delete_all, bool):
        return "deleteAll must be a boolean"
    provided = sum((bool(names), bool(filter_criteria), delete_all))
    if not provided:
        return "One of 'names', 'filter', or 'deleteAll' is required"
    return "'names', 'filter', and 'deleteAll' are mutually exclusive" if provided > 1 else None


def _delete_namespace(namespace: str) -> dict[str, Any]:
    """Purge both metric graphs only while the namespace is undergoing deletion."""
    if namespace_status(namespace) != NamespaceStatus.DELETING:
        return api_response(403, {"message": "Namespace deletion is not in progress"})
    neptune = _get_neptune()
    deleted_count = neptune.delete_all_metrics_for_namespace(namespace)
    neptune.drop_namespace_graph(namespace)
    logger.info("bulk_delete_all", namespace=namespace, deleted=deleted_count)
    return api_response(200, {"deleted": deleted_count})


def _delete_by_names(
    grant: metric_grant.MetricGrant,
    names: list[str],
    neptune: MetricNeptuneClient,
    opensearch: MetricOpenSearchClient,
) -> dict[str, Any]:
    """Delete metrics by explicit name list; a name the grant denies is reported not found, as a missing one.

    Each name counts once however often it is listed. The governed metrics of the legacy metrics named go first, as
    one change; a refusal deletes nothing. A legacy delete that fails answers 503 (retry), never not found.
    """
    namespace = grant.namespace
    names = list(dict.fromkeys(names))
    removed: list[str] = []
    not_found: list[str] = []
    failed: list[str] = []
    hidden = set(grant.hidden(names))
    readable = sorted({name for name in names if name not in hidden})
    legacy = {m.name for m in neptune.get_metrics_bulk(namespace, names=readable)} if readable else set()
    governed = governed_deletes.delete_envelopes(namespace, legacy)

    for name in names:
        if name in hidden:
            not_found.append(name)
            continue
        try:
            (removed if neptune.delete_metric(namespace, name) or name in governed else not_found).append(name)
        except Exception as exc:
            logger.warning("bulk_delete_error", name=name, error=str(exc))
            failed.append(name)
    _unindex(namespace, removed, opensearch)
    deleted = len(removed)

    logger.info(
        "bulk_delete_by_names", namespace=namespace, deleted=deleted, not_found=len(not_found), failed=len(failed)
    )
    if failed:
        return _failed(deleted, failed)

    response: dict[str, Any] = {"deleted": deleted}
    if not_found:
        response["notFound"] = not_found
    return api_response(200, response)


def _delete_by_filter(
    grant: metric_grant.MetricGrant,
    filter_criteria: dict[str, Any],
    neptune: MetricNeptuneClient,
    opensearch: MetricOpenSearchClient,
) -> dict[str, Any]:
    """Delete the metrics matching filter criteria that the grant lets the caller read; the count is theirs alone."""
    namespace = grant.namespace
    data_source_id = filter_criteria.get("dataSourceId")
    source_table = filter_criteria.get("sourceTable")
    name_prefix = filter_criteria.get("namePrefix")

    if not data_source_id and not source_table and not name_prefix:
        return api_response(400, {"message": "At least one filter field is required"})

    all_metrics = _matching(grant, neptune, data_source_id, source_table, name_prefix)

    if not all_metrics:
        return api_response(200, {"deleted": 0})

    deleted, failed = _delete_each(namespace, [m.name for m in all_metrics], neptune, opensearch)

    logger.info(
        "bulk_delete_by_filter",
        namespace=namespace,
        deleted=deleted,
        failed=len(failed),
        total_matched=len(all_metrics),
        filter=filter_criteria,
    )
    if failed:
        return _failed(deleted, failed)
    return api_response(200, {"deleted": deleted})


def _matching(
    grant: metric_grant.MetricGrant,
    neptune: MetricNeptuneClient,
    data_source_id: str | None,
    source_table: str | None,
    name_prefix: str | None,
) -> list[MetricDefinition]:
    """The metrics the filter matches among those the caller may read (a denied metric is never read)."""
    readable = grant.readable_names
    if readable is None:
        listed = neptune.list_metrics(
            namespace=grant.namespace,
            data_source_id=data_source_id,
            source_table=source_table,
            limit=10000,
            offset=0,
        )
    else:
        candidates = neptune.get_metrics_bulk(grant.namespace, names=readable) if readable else []
        listed = [
            m
            for m in candidates
            if (not data_source_id or m.data_source_id == data_source_id)
            and (not source_table or m.source_table == source_table)
        ]
    matched = [m for m in listed if not name_prefix or m.name.startswith(name_prefix)]
    return grant.screen(matched)


def _delete_all_readable(
    grant: metric_grant.MetricGrant,
    neptune: MetricNeptuneClient,
    opensearch: MetricOpenSearchClient,
) -> dict[str, Any]:
    """An API caller's deleteAll: every metric the caller may read, counted alone; unrestricted, today's delete."""
    if grant.readable_names is not None:
        readable = _matching(grant, neptune, None, None, None)
        deleted, failed = _delete_each(grant.namespace, [m.name for m in readable], neptune, opensearch)
        logger.info("bulk_delete_all_readable", namespace=grant.namespace, deleted=deleted, failed=len(failed))
        return _failed(deleted, failed) if failed else api_response(200, {"deleted": deleted})
    return _delete_listed(grant, _all_names(neptune, grant.namespace), neptune, opensearch)


def _delete_listed(
    grant: metric_grant.MetricGrant,
    names: list[str],
    neptune: MetricNeptuneClient,
    opensearch: MetricOpenSearchClient,
    *,
    every_kind: bool = False,
) -> dict[str, Any]:
    """An unrestricted (or report mode) deleteAll of the listed names, counted as listed.

    Their governed metrics go first in bounded batches, then the legacy subjects by the listed names, so one created
    after the listing is not touched. The namespace graph itself is not dropped: only the deletion pipeline deletes
    the whole namespace.
    """
    if grant.allowed is not None:  # report mode: log what strict mode would have kept
        grant.hidden(names)
    try:
        governed_deletes.delete_envelopes(grant.namespace, set(names), batch=_ENVELOPE_BATCH)
        legacy = neptune.delete_metrics_named(grant.namespace, names)
    except governed_deletes.GovernedDeleteRefusedError:
        _unindex_deleted(grant.namespace, names, neptune, opensearch, every_kind)
        raise
    except Exception as exc:
        _unindex_deleted(grant.namespace, names, neptune, opensearch, every_kind)
        logger.warning("bulk_delete_all_listed_failed", namespace=grant.namespace, error=type(exc).__name__)
        return api_response(503, {"message": "the metric store did not delete the metrics; retry the request"})
    _unindex(grant.namespace, names, opensearch)
    logger.info("bulk_delete_all_listed", namespace=grant.namespace, listed=len(names), legacy_deleted=legacy)
    return api_response(200, {"deleted": len(names)})


_PAGE = 1000
# Governed envelopes per SPARQL update in an unrestricted deleteAll: an adopted metric is about 2.8 KB of
# update, so a namespace of thousands would otherwise be one unbounded request.
_ENVELOPE_BATCH = 16


def _all_names(neptune: MetricNeptuneClient, namespace: str) -> list[str]:
    """Every legacy metric name of the namespace, page by page (no cap)."""
    names: list[str] = []
    while True:
        page = neptune.list_metric_names(namespace, limit=_PAGE, offset=len(names))
        names += page
        if len(page) < _PAGE:
            return names


def _unindex_deleted(
    namespace: str,
    before: list[str],
    neptune: MetricNeptuneClient,
    opensearch: MetricOpenSearchClient,
    every_kind: bool = False,
) -> None:
    """After an interrupted batched delete, retire only names confirmed absent from the metric store.

    ``every_kind``: a governed metric of another kind still stored is a survivor too.
    """
    try:
        remaining = set(_all_names(neptune, namespace))
        if every_kind:
            remaining.update(m.name for m in metric_reader.read_all(namespace))
    except Exception as exc:
        logger.warning("opensearch_delete_failed", namespace=namespace, step="list_survivors", error=type(exc).__name__)
        return
    _unindex(namespace, [name for name in before if name not in remaining], opensearch)


def _failed(deleted: int, failed: list[str]) -> dict[str, Any]:
    """The answer when some legacy deletes failed: 503, so the caller retries; never not found."""
    message = f"{deleted} metrics were deleted and {len(failed)} could not be; retry the request"
    return api_response(503, {"message": message})


def _delete_each(
    namespace: str,
    names: list[str],
    neptune: MetricNeptuneClient,
    opensearch: MetricOpenSearchClient,
) -> tuple[int, list[str]]:
    """Delete each named metric, its governed metric first (one change) and its embedding best-effort.

    How many were deleted, and the names whose legacy delete failed.
    """
    governed = governed_deletes.delete_envelopes(namespace, set(names))
    removed: list[str] = []
    failed: list[str] = []
    for name in names:
        try:
            if neptune.delete_metric(namespace, name) or name in governed:
                removed.append(name)
        except Exception as exc:
            logger.warning("bulk_delete_filter_error", name=name, error=str(exc))
            failed.append(name)
    _unindex(namespace, removed, opensearch)
    return len(removed), failed


def _unindex(namespace: str, names: list[str], opensearch: MetricOpenSearchClient) -> None:
    """Retire the confirmed deletions within one publish deadline."""
    opensearch.delete_metric_embeddings(namespace, names, publication.deadline())
