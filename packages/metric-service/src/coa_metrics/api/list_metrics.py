# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""List Metrics Lambda handler.

GET /namespaces/{namespaceId}/metrics → 200 OK

Returns a paginated list of metrics with optional filters. Without ``view``, one page of every kind sorted by name: all
of them as ``Metric`` (``models``) and the raw SQL ones among them in main's shape (``metrics``), so a page can hold
fewer raw SQL metrics than it asked for. ``view=models`` answers ``models`` alone (``model`` is its alias);
``view=metrics`` answers raw SQL metrics alone, paged by offset exactly as v0.3.11. A token names the view that issued
it and is refused under any other, except that a bare offset token sent without ``view`` (a v0.3.11 client's) pages on
as ``view=metrics``.
Query params: dataSourceId, sourceTable, maxResults, nextToken, view
"""

from __future__ import annotations

import base64
import binascii
import os
from itertools import islice
from typing import Any

import structlog
from coa_common.logging import setup_logging
from coa_common.response import api_response

from coa_metrics import metric_grant, metric_reader
from coa_metrics.api.contract import (
    LIST_METRICS_MAX_RESULTS_MAX,
    LIST_METRICS_MAX_RESULTS_MIN,
    SOURCE_TABLE_MAX_LENGTH,
    SOURCE_TABLE_MIN_LENGTH,
    check_data_source_id,
    check_metric_name,
    check_string,
)
from coa_metrics.api.create_metric import _metric_to_dict
from coa_metrics.api.schema_visibility import SchemaVisibility, visibility_from_event, withhold_metric_schema
from coa_metrics.data_grant import table_readable
from coa_metrics.metric_reader import View
from coa_metrics.neptune_client import MetricDefinition, MetricNeptuneClient

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = LIST_METRICS_MAX_RESULTS_MAX
# Largest offset a nextToken may carry. Far beyond any listing this service
# pages through, and it keeps a long digit string from reaching int() (which
# refuses more than 4300 digits) or the graph query's OFFSET clause.
_MAX_OFFSET = 2**31 - 1

_neptune: MetricNeptuneClient | None = None


def _get_neptune() -> MetricNeptuneClient:
    global _neptune  # noqa: PLW0603
    if _neptune is None:
        _neptune = MetricNeptuneClient()
    return _neptune


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """API Gateway proxy-integration Lambda handler for GET /namespaces/{ns}/metrics."""
    namespace = event.get("pathParameters", {}).get("namespaceId", "")
    query_params = event.get("queryStringParameters") or {}
    logger.info("list_metrics", namespace=namespace, filters=query_params)

    try:
        view = _requested_view(query_params)
    except metric_reader.ViewError as exc:
        return api_response(400, {"message": str(exc)})
    page = _parse_page(query_params, view)
    if isinstance(page, str):
        return api_response(400, {"message": page})
    limit, offset, after = page

    data_source_id = query_params.get("dataSourceId")
    source_table = query_params.get("sourceTable")
    filter_error = None
    if data_source_id is not None:
        filter_error = check_data_source_id(data_source_id)
    if filter_error is None and source_table is not None:
        filter_error = check_string(
            source_table, "sourceTable", min_length=SOURCE_TABLE_MIN_LENGTH, max_length=SOURCE_TABLE_MAX_LENGTH
        )
    if filter_error:
        return api_response(400, {"message": filter_error})

    try:
        grant = metric_grant.for_caller(event, namespace, "ListMetrics")
    except metric_grant.GrantRefusedError as refused:
        return refused.response

    vis = visibility_from_event(event)
    if source_table is not None and not (vis.source and table_readable(source_table, None, grant.data_profile)):
        # A sourceTable filter is a table-existence oracle; a caller who may not see source schema, or whose data
        # grant denies the table, gets the same answer as for a table with no metrics.
        logger.info("list_metrics_source_table_filter_withheld", namespace=namespace)
        return api_response(200, _empty(view))
    if view is not View.METRICS:
        return _model_page(grant, vis, data_source_id, source_table, limit, after, view)
    restricted = metric_reader.data_grant(namespace, grant.data_profile)

    # Fetch one extra to determine if there's a next page.
    metrics = _read_page(grant, data_source_id, source_table, limit + 1, offset)

    has_next = len(metrics) > limit
    if has_next:
        metrics = metrics[:limit]
    next_token = str(offset + limit) if has_next else None

    response_body: dict[str, Any] = {
        "metrics": [
            withhold_metric_schema(shown, metric_reader.granted_visibility(shown, vis, restricted))
            for shown in (_metric_to_dict(m) for m in metrics)
        ],
    }
    if next_token:
        response_body["nextToken"] = next_token

    return api_response(200, response_body)


def _requested_view(query_params: dict[str, Any]) -> View:
    """The request's view; a bare offset token without one is a v0.3.11 client paging across a deploy: view=metrics.

    Raises:
        metric_reader.ViewError: an unknown ``view``.
    """
    view = metric_reader.parse_view(query_params.get("view"))
    return View.METRICS if view is View.BOTH and _is_offset(query_params.get("nextToken")) else view


def _empty(view: View) -> dict[str, Any]:
    """An empty page carrying the members ``view`` answers."""
    return {**({"metrics": []} if view.metrics else {}), **({"models": []} if view.models else {})}


def _model_page(
    grant: metric_grant.MetricGrant,
    vis: SchemaVisibility,
    data_source_id: str | None,
    source_table: str | None,
    limit: int,
    after: str | None,
    view: View,
) -> dict[str, Any]:
    """One page of the readable metrics of every kind named after ``after``, sorted by name.

    Without ``view`` the page also carries its raw SQL metrics in main's shape (``metrics``), each answered as the
    ``view=metrics`` page answers it.
    """
    if grant.strict and grant.allowed == frozenset():
        return api_response(200, _empty(view))
    store = metric_reader.NeptuneEnvelopeStore([grant.namespace])
    restricted = metric_reader.data_grant(grant.namespace, grant.data_profile, store)
    metrics = metric_reader.iter_metrics(grant.namespace, store, grant, after)
    listed = list(islice((m for m in metrics if m.matches(data_source_id, source_table)), limit + 1))
    shown = listed[:limit]
    page: dict[str, Any] = {}
    if view.metrics:
        mains = (metric_reader.main_shape(m.definition) for m in shown if m.definition is not None)
        page["metrics"] = [
            withhold_metric_schema(main, metric_reader.granted_visibility(main, vis, restricted)) for main in mains
        ]
    page["models"] = [
        metric_reader.withhold(m.shape, metric_reader.granted_visibility(m.shape, vis, restricted, m.graph), m.graph)
        for m in shown
    ]
    if len(listed) > limit:
        page["nextToken"] = _name_token(view, listed[limit - 1].name)
    return api_response(200, page)


def _name_token(view: View, after: str) -> str:
    """The token of a page over every kind: the view that issued it and the last name listed, opaque."""
    return base64.urlsafe_b64encode(f"{view.value}:{after}".encode()).decode().rstrip("=")


def _token_view(token: str) -> tuple[str, str] | None:
    """The view and name a ``_name_token`` holds; None for a token it did not mint."""
    try:
        decoded = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
    except (binascii.Error, ValueError):
        return None
    view, sep, after = decoded.partition(":")
    if not sep or view not in {v.value for v in View} or check_metric_name(after):
        return None
    return view, after


def _parse_page(query_params: dict[str, Any], view: View = View.METRICS) -> tuple[int, int, str | None] | str:
    """The page size, offset and last name listed that the query asks for, or the contract violation's message.

    A ``view=metrics`` token is an offset, as on v0.3.11. Any other view's token is the view and the last name listed
    (offset 0). A token is refused under a view other than the one that issued it.
    """
    # maxResults above the page cap is clamped rather than rejected: existing
    # callers (the MCP list_metrics tool) pass larger values and page with
    # nextToken. Non-integer or < 1 values are contract violations.
    raw_limit = query_params.get("maxResults")
    if raw_limit is None:
        limit = DEFAULT_PAGE_SIZE
    else:
        try:
            limit = int(raw_limit)
        except (ValueError, TypeError):
            return "maxResults must be an integer"
        if limit < LIST_METRICS_MAX_RESULTS_MIN:
            return f"maxResults must be at least {LIST_METRICS_MAX_RESULTS_MIN}"
        limit = min(limit, MAX_PAGE_SIZE)

    raw_token = query_params.get("nextToken")
    if raw_token is None:
        return limit, 0, None
    named = _token_view(raw_token) if isinstance(raw_token, str) else None
    if view is not View.METRICS:
        if named is None:
            return _WRONG_VIEW if _is_offset(raw_token) else "Invalid nextToken"
        token_view, after = named
        return (limit, 0, after) if token_view == view.value else _WRONG_VIEW
    # nextToken is the offset of the next page (simple offset-based pagination
    # for Neptune). A token this service did not mint is rejected rather than
    # silently restarting at the first page.
    if named is not None:
        return _WRONG_VIEW
    if not _is_offset(raw_token):
        return "Invalid nextToken"
    return limit, int(raw_token), None


_WRONG_VIEW = "nextToken was issued under another view: resend it with that view, or omit nextToken to start again"


def _is_offset(token: Any) -> bool:
    """Whether ``token`` is a ``view=metrics`` offset this service may have minted."""
    return (
        isinstance(token, str)
        and len(token) <= len(str(_MAX_OFFSET))
        and token.isascii()
        and token.isdigit()
        and int(token) <= _MAX_OFFSET
    )


def _read_page(
    grant: metric_grant.MetricGrant, data_source_id: str | None, source_table: str | None, limit: int, offset: int
) -> list[MetricDefinition]:
    """One page of the metrics the caller may read, in the store's order.

    Unscoped, the store pages. Scoped by a grant, the page is cut from the readable metrics alone, so an offset counts
    readable metrics only and a page is never short while a next one exists: the listing a namespace holding only
    those metrics gives.
    """
    neptune = _get_neptune()
    readable = grant.readable_names
    if readable is None:
        return grant.screen(
            neptune.list_metrics(
                namespace=grant.namespace,
                data_source_id=data_source_id,
                source_table=source_table,
                limit=limit,
                offset=offset,
            )
        )
    candidates = neptune.get_metrics_bulk(grant.namespace, names=readable) if readable else []
    visible = [
        m
        for m in candidates
        if (not data_source_id or m.data_source_id == data_source_id)
        and (not source_table or m.source_table == source_table)
    ]
    return visible[offset : offset + limit]
