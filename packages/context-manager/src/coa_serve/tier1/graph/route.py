# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The graph Tier 1 route: read the catalog and labels, bind the question, answer through EvaluateMetrics.

The bound call goes to ``structured_request.resolve`` with the caller's own token, so the answer, its trace and the
engine's refusals are exactly the structured route's. Graph Tier 1 records one ``t1.graph_match`` step before it.
A decline that recognised graph segments becomes a ``DeclinedMetricContext`` carrying their SPARQL bodies to Tier 2;
a question it recognises nothing in is left to the steps after it.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import structlog

from ... import structured_request
from ...models import InvokeRequest, InvokeResponse
from ...namespace_language import current_label_preference
from ...query_preview import is_tier1_metric_preview
from ...step_ids import StepId
from ...tier2.strategy import capped_max_rows
from ...trace import TraceCollector
from ..lexicon import MemberExamples, language_for_tag, member_examples
from ..metric_types import GRAPH_MATCH_SOURCE, DeclinedMetricContext
from .binder import MAX_MEMBERS, BoundCall, GraphDecline, bind
from .catalog import GraphCatalog, GraphCatalogReader, GraphSegment
from .labels import GraphLabelReader, name_tokens
from .lexicon_en import SINGULAR_MEMBER_PREFIX, tokenize

if TYPE_CHECKING:
    from coa_common.governed_model.segments import Parameter

    from ...deadline import Deadline

logger = structlog.get_logger(__name__)

LANGUAGE = "en"


@dataclass(frozen=True)
class GraphOutcome:
    """The route's answer, or the Tier-2 context of a decline that recognised graph segments; else neither."""

    response: InvokeResponse | None = None
    declined: DeclinedMetricContext | None = None

    @property
    def recognised(self) -> bool:
        """Whether graph segments were recognised: the Tier-1 LLM fallback won't try it; the SQL steps still run."""
        return self.response is not None or self.declined is not None


class GraphTier1:
    """Graph Tier 1 for one serve: the EvaluateMetrics client, the catalog reader and the label reader."""

    def __init__(
        self,
        client: structured_request.MetricClient,
        catalog: GraphCatalogReader,
        labels: GraphLabelReader,
    ) -> None:
        """Answer through ``client``; read the catalog and the labels through the two readers."""
        self._client = client
        self._catalog = catalog
        self._labels = labels

    async def resolve(
        self,
        request: InvokeRequest,
        authorization: str | None,
        trace: TraceCollector,
        deadline: Deadline | None = None,
        include_sql: bool = False,
        include_sparql: bool = False,
    ) -> GraphOutcome:
        """Bind ``request.query`` and answer it, or decline; engine errors are the route's typed ServeErrors."""
        started = time.perf_counter()
        language = language_for_tag(current_label_preference().preferred_tag)
        if not authorization:
            return _skipped(trace, started, "no caller token")
        if language != LANGUAGE:
            return _skipped(trace, started, f"namespace language {language}")
        catalog = await self._catalog.read(request.namespace, authorization, deadline, request.profile)
        if catalog is None:
            return _skipped(trace, started, "catalog unavailable")
        catalog = readable_catalog(catalog, request.profile)
        preview = is_tier1_metric_preview(request.options)
        labels = await self._labels.index(
            request.namespace,
            catalog.segments,
            deadline,
            request.profile,
            cache_only=preview,
            question=request.query,
        )
        examples = member_examples(request.query, language) or _singular_example(request.query, catalog)
        if examples and not examples.valid:
            return _declined(
                trace, started, GraphDecline("examples require a positive quantity and a member set"), request.namespace
            )
        result = bind(f"list {examples.cohort}" if examples else request.query, catalog, labels)
        if isinstance(result, GraphDecline) and labels.unread:  # no value was read; say why, not "unrecognised"
            result = replace(result, reason=labels.unread)
        if isinstance(result, GraphDecline):
            return _declined(trace, started, result, request.namespace)
        example_limit = None
        if examples:
            example_limit = min(examples.limit(capped_max_rows(request.options)), MAX_MEMBERS)
            result = replace(
                result,
                call={key: value for key, value in result.call.items() if key != "entity"}
                | {"maxMembers": example_limit},
            )
        _bound(trace, started, result, request.namespace)
        budget = None if deadline is None else deadline.remaining_s()
        response = await structured_request.resolve(  # graph_aggregate: an average answers with its avg
            self._client,
            request,
            result.call,
            authorization,
            trace,
            budget,
            graph_aggregate=True,
            include_sql=include_sql,
            include_sparql=include_sparql,
            allow_preview=preview,
        )
        if example_limit is not None and response.result.result_rows is not None:
            # The engine applies the deterministic sample bound. Keep this slice
            # as a compatibility guard for an older route that returns more.
            rows = response.result.result_rows
            if len(rows) > example_limit:
                response.result.result_rows = rows[:example_limit]
                response.result.synthesized_answer = f"{example_limit} rows."
        return GraphOutcome(response=response)


def _singular_example(question: str, catalog: GraphCatalog) -> MemberExamples | None:
    """Read 'show me a <registered entity> ...' as one example, retaining the whole cohort for binding."""
    match = SINGULAR_MEMBER_PREFIX.match(question)
    if match is None:
        return None
    cohort = question[match.end() :]
    tokens = tuple(tokenize(cohort))
    for entity in catalog.entities:
        name = name_tokens(entity.name)
        if name and tokens[: len(name)] == name:
            return MemberExamples(cohort, "1")
    return None


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def _skipped(trace: TraceCollector, started: float, reason: str) -> GraphOutcome:
    trace.record(StepId.T1_GRAPH_MATCH, "skipped", _ms(started), detail={"reason": reason})
    return GraphOutcome()


def _bound(trace: TraceCollector, started: float, bound: BoundCall, namespace: str) -> None:
    detail = {"call": bound.call, "spans": list(bound.spans), "segments": [s.name for s in bound.segments]}
    trace.record(StepId.T1_GRAPH_MATCH, "success", _ms(started), detail=detail)
    # As for a decline: the call and spans stay in the caller's trace, and the log carries only a count.
    logger.info("graph_tier1_answered", namespace=namespace, segments=len(bound.segments))


def _declined(trace: TraceCollector, started: float, decline: GraphDecline, namespace: str) -> GraphOutcome:
    context = decline_context(decline)
    detail = {
        "reason": decline.reason,
        "recognised": [s.name for s in decline.recognised],
        "governedDefinitionForwarded": bool(context and context.prompt_block),
    }
    if decline.code:  # a named grouping decline; every other decline's detail is unchanged
        detail["code"] = decline.code
    trace.record(StepId.T1_GRAPH_MATCH, "declined", _ms(started), detail=detail)
    # The reason quotes the question: it stays in the caller's trace, and the log carries only its code.
    code = decline.code or "unnamed"
    logger.info("graph_tier1_declined", namespace=namespace, code=code, recognised=len(decline.recognised))
    return GraphOutcome(declined=context)


def readable_catalog(catalog: GraphCatalog, profile: Mapping[str, Any] | None) -> GraphCatalog:
    """The catalog as the caller's ``allowedMetrics`` grant lets them read it: what it denies is absent."""
    allowed = (profile or {}).get("allowedMetrics")
    if allowed is None:
        return catalog
    permitted = set(allowed)
    metrics = tuple(m for m in catalog.metrics if {m.metric_id, m.name} & permitted)
    evaluable = frozenset(s.name for s in catalog.segments if {s.segment_id, s.name} & permitted)
    part_of = {segment_id for m in metrics for segment_id in m.segments}  # read only as part of a permitted metric
    segments = tuple(s for s in catalog.segments if s.name in evaluable or s.segment_id in part_of)
    return replace(catalog, segments=segments, metrics=metrics, evaluable=evaluable)


def decline_context(decline: GraphDecline) -> DeclinedMetricContext | None:
    """The recognised graph segments as Tier-2 context, or None when the decline recognised none."""
    if not decline.recognised:
        return None
    return DeclinedMetricContext(
        metric_id="+".join(s.segment_id for s in decline.recognised),
        metric_name="+".join(s.name for s in decline.recognised),
        sql_template="\n\n".join(describe_segment(s) for s in decline.recognised),
        unhandled_qualifier=decline.reason,
        match_source=GRAPH_MATCH_SOURCE,
    )


def describe_segment(segment: GraphSegment) -> str:
    """A segment as authored: its parameters, presets and SPARQL pattern, for a Tier-2 prompt."""
    names = " and ".join(f"?{p.name}" for p in segment.parameters)
    lines = [
        f"Segment {segment.name} (selects {segment.entity} members):",
        *(f"- parameter {_describe_parameter(p)}" for p in segment.parameters),
        *(f"- preset {preset}" for preset in segment.presets),
        f"SPARQL pattern (?member is the {segment.entity}; {names} are the parameters):",
        segment.sparql,
    ]
    return "\n".join(lines)


def _describe_parameter(parameter: Parameter) -> str:
    facts: list[Any] = [parameter.name, parameter.type]
    if parameter.entity_class:
        facts.append(f"an instance of <{parameter.entity_class}>")
    if parameter.operator:
        facts.append(f"compared with {parameter.operator}")
    if parameter.minimum is not None or parameter.maximum is not None:
        facts.append(f"from {parameter.minimum} to {parameter.maximum}")
    if parameter.default is not None:
        facts.append(f"default {parameter.default}")
    if parameter.allowed_values:
        facts.append("one of " + ", ".join(parameter.allowed_values))
    return ", ".join(str(f) for f in facts)
