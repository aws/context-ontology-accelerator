# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``metric_lookup``: deep reasoning answers with a governed metric.

The planner is shown a catalogue (up to 30 of the namespace's governed metrics the
caller's grant permits) and names a metric; the tool runs it the way Tier 1
does: the ``allowedMetrics`` check with Tier 1's rule
(:func:`coa_serve.role_resolver.metric_allowed`), then, through
:mod:`coa_serve.tier1.governed`, the metric's SQL, the SQL firewall and Cedar and
the authorized SQL on the metric's data source. Its rows go on the ``rows``
channel, so the answer step treats them like any structured result, under the
composition rules.

The metric runs as defined, with no filter, grouping or time window: a question
that needs one goes to ``nl_to_sql``, whose SQL writer gets the governed
definition. The catalogue is a guide, not a limit: any governed metric of the
namespace can be named. A name that is not one is a miss. A metric the grant does
not permit is no candidate, as in Tier 1: it neither matches a question nor runs by
name, so it reads as a missing metric and its existence does not leak. SQL the
firewall denies raises :class:`AccessDeniedError`, as Tier 1 does, so a denial is
never mistaken for "no data". A failed run is an empty result with
``degraded_reason`` set, so the answer is marked partial.

The per-request catalogue is built by :meth:`MetricLookupTool.for_request`; the
first pass's governed-metric fetch (``AgenticRetriever._prefetch``) uses
:meth:`MetricLookupTool.match_question` to apply Tier 1's own matching rule.
"""

from __future__ import annotations

import copy
from typing import Any, cast

import structlog

from ....clients.base import QueryResult
from ....exceptions import AccessDeniedError, NamespaceScopeDeniedError
from ....role_resolver import metric_allowed
from ....tier1.governed import MetricRunError, metric_sql, run_metric_sql
from ....tier1.metric_resolver import MetricMatch
from ....tier2.sql_firewall import NamespaceSQLScopeError
from .base import ExecutedQuery, ToolResult
from .registry import ToolRegistry

logger = structlog.get_logger(__name__)

METRIC_LOOKUP_TOOL = "metric_lookup"

# The catalogue shown to the planner: at most this many metrics, each description cut.
_MAX_CATALOGUE_METRICS = 30
_MAX_CATALOGUE_DESCRIPTION = 160

_DESCRIPTION = (
    "Governed metric lookup: returns the value of one of the namespace's governed metrics, "
    "computed by its approved definition. Use it whenever the question asks for one of the "
    "metrics listed below as defined, instead of writing SQL for it. It takes no filters, "
    "groupings or time windows: for a sliced or filtered metric use nl_to_sql."
)
_INPUT_SCHEMA: dict = {"metric": "str (the metric's name, exactly as listed)"}
_OUTPUT_SCHEMA: dict = {"rows": "list"}


def _permits(profile: dict | None, metric_id: object, name: object) -> bool:
    """Tier 1's grant rule, so the catalogue, the match and the backstop agree with Tier 1 on every grant.

    That rule also accepts the grant's resolved metric names (``_coa_metric_names``)
    and fails closed on a malformed list, which ``tier1.governed.metric_name_allowed``
    does not.
    """
    return metric_allowed(profile or {}, str(metric_id or ""), str(name or ""))


def _one_line(text: object, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


class MetricLookupTool:
    """Runs one governed metric by name, with Tier 1's checks."""

    def __init__(self, metric_resolver: Any, *, firewall: Any, executor: Any, timeout_seconds: int) -> None:
        """Bind the metric resolver, the SQL firewall and the query executor Tier 1 uses."""
        self.name = METRIC_LOOKUP_TOOL
        self.description = _DESCRIPTION
        self.input_schema = dict(_INPUT_SCHEMA)
        self.output_schema = dict(_OUTPUT_SCHEMA)
        self._resolver = metric_resolver
        self._firewall = firewall
        self._executor = executor
        self._timeout_seconds = timeout_seconds

    async def catalogue(self, namespace: str, profile: dict | None) -> list[dict[str, Any]]:
        """The namespace's governed metrics the caller's grant permits (no SQL).

        Loads the namespace's metrics first when the cache has not read them, as a
        match does, so the first question to a namespace gets the catalogue too.
        """
        try:
            metrics = await self._resolver.list_loaded(namespace)
        except Exception as exc:  # noqa: BLE001 - no catalogue means no tool, never a failed request
            logger.warning("metric_lookup_catalogue_failed", namespace=namespace, error_type=type(exc).__name__)
            return []
        return [m for m in metrics if _permits(profile, m.get("metric_id"), m.get("name"))]

    def for_request(self, catalogue: list[dict[str, Any]]) -> MetricLookupTool:
        """A copy whose description lists ``catalogue``, so the planner sees the metrics it can name."""
        variant = copy.copy(self)
        lines = []
        for metric in catalogue[:_MAX_CATALOGUE_METRICS]:
            line = f"- {_one_line(metric.get('name'), 100)}"
            description = _one_line(metric.get("description"), _MAX_CATALOGUE_DESCRIPTION)
            if description:
                line += f": {description}"
            lines.append(line)
        variant.description = _DESCRIPTION + "\nGoverned metrics:\n" + "\n".join(lines)
        return variant

    async def _match(self, text: str, namespace: str, profile: dict | None) -> MetricMatch:
        """The resolver's match over the metrics ``profile``'s grant permits, as ``Orchestrator._readable_match``."""
        if (profile or {}).get("allowedMetrics") is None:
            return await self._resolver.match(text, namespace)
        return await self._resolver.match(text, namespace, lambda d: _permits(profile, d.metric_id, d.name))

    async def match_question(self, question: str, namespace: str, profile: dict | None) -> str:
        """The metric Tier 1 would answer ``question`` with, or "".

        Tier 1's rule: exactly one metric the grant permits matches and the question
        has no part the metric cannot express (a filter, grouping or time window).
        Never raises.
        """
        try:
            match = await self._match(question, namespace, profile)
        except Exception as exc:  # noqa: BLE001 - no match means no first-pass fetch
            logger.warning("metric_lookup_match_failed", namespace=namespace, error_type=type(exc).__name__)
            return ""
        if not match.found or match.match_count != 1 or match.residual:
            return ""
        return match.metric_name

    async def invoke(
        self,
        *,
        namespace: str,
        metric: str = "",
        profile: dict | None = None,
        withheld_metrics: frozenset[str] = frozenset(),
        **_: Any,
    ) -> ToolResult:
        """Run the named metric; a miss, a hidden metric or a failure is an empty result, a denial raises.

        ``withheld_metrics``: ids of metrics Tier 1 declined for a qualifier it cannot
        apply. Their value as defined covers the whole period, not the one asked for.
        """
        name = " ".join(str(metric or "").split())
        if not name:
            return ToolResult(detail=f"{self.name}: no metric named")
        try:
            match = await self._match(name, namespace, profile)
        except Exception as exc:  # noqa: BLE001 - a Tool must never raise into the loop
            logger.warning("metric_lookup_failed", namespace=namespace, error_type=type(exc).__name__)
            return ToolResult(detail=f"{self.name} error: {type(exc).__name__}", degraded_reason="error")
        # Only the metric the planner named: an exact name or synonym, nothing left over.
        if not match.found or match.match_count != 1 or match.residual or match.match_source not in ("name", "synonym"):
            return ToolResult(detail=f"{self.name}: no governed metric named {name[:80]!r}")
        # Backstop: the match above already leaves hidden metrics out.
        if not _permits(profile, match.metric_id, match.metric_name):
            logger.warning("metric_lookup_denied", namespace=namespace, metric_name=match.metric_name)
            raise AccessDeniedError(f"Metric '{match.metric_name}' not in principal's allowedMetrics")
        if match.metric_id in withheld_metrics:
            # The answer step would present the unfiltered value as the qualified one.
            logger.info(
                "metric_lookup_withheld_qualified",
                namespace=namespace,
                metric=match.metric_name,
                metric_id=match.metric_id,
            )
            return ToolResult(
                detail=f"{self.name}: {match.metric_name} as defined has no filter or time window, "
                "and this question needs one; use nl_to_sql with its definition"
            )
        if not match.sql_template:
            return ToolResult(detail=f"{self.name}: {match.metric_name} has no SQL definition")
        try:
            sql = metric_sql(match, {})
        except ValueError as exc:
            logger.info(
                "metric_lookup_dimension_substitution_failed",
                namespace=namespace,
                metric=match.metric_name,
                error=str(exc)[:200],
            )
            return ToolResult(
                detail=f"{self.name}: {match.metric_name} needs filter values; use nl_to_sql with its definition"
            )
        try:
            run = await run_metric_sql(
                match,
                sql,
                profile=profile or {},
                namespace=namespace,
                firewall=self._firewall,
                executor=self._executor,
                max_timeout_s=self._timeout_seconds,
            )
        except MetricRunError as exc:
            cause = exc.__cause__ or exc
            # As in Tier 1: SQL naming an object outside the namespace is a policy denial.
            if isinstance(cause.__cause__, NamespaceSQLScopeError):
                raise NamespaceScopeDeniedError(
                    "Access denied: SQL reference is outside the requested namespace"
                ) from cause
            logger.warning(
                "metric_lookup_run_failed",
                namespace=namespace,
                metric=match.metric_name,
                stage=exc.stage,
                error_type=type(cause).__name__,
                detail=str(cause)[:200],
            )
            return ToolResult(detail=f"{self.name} error: {type(cause).__name__}", degraded_reason="error")
        if run.firewall.denied:
            logger.warning("metric_lookup_firewall_denied", namespace=namespace, reason=run.firewall.reason)
            raise AccessDeniedError(run.firewall.reason)
        # Set on every run that was neither denied nor skipped; nothing here skips.
        rows = tuple(cast(QueryResult, run.result).rows)
        return ToolResult(
            rows=rows,
            items=tuple({"type": "row", **row} for row in rows),
            detail=f"{self.name}: {len(rows)} rows for governed metric {match.metric_name}",
            # The metric's SQL, as Tier 1 reports it; not the firewall's rewrite.
            executed_queries=(ExecutedQuery(kind="sql", query=sql),),
        )


def build_metric_tool(
    registry: ToolRegistry, metric_resolver: Any, *, firewall: Any, executor: Any, timeout_seconds: int
) -> None:
    """Register ``metric_lookup``."""
    registry.register(
        MetricLookupTool(metric_resolver, firewall=firewall, executor=executor, timeout_seconds=timeout_seconds)
    )
    logger.info("metric_tool_registered", tool=METRIC_LOOKUP_TOOL)
