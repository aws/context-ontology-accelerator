# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed Tier 1: one matcher for SQL and graph segments, answered through the EvaluateMetrics route.

The namespace's governed catalog is read with the caller's own token (``GET /evaluate-metrics/catalog``) and turned
into one matcher view per entity (``matcher_catalog``). The configured matcher (spaCy, LLM or cascade) shapes the
question over each view; ``composer.evaluate`` turns the shaped call into one EvaluateMetrics call, the same for a SQL
and a graph catalog, and ``structured_request.resolve`` sends it. The back end's own compiler and guard write and
check the query. A question is answered only when exactly one entity's view shapes it; anything else declines to the
steps after it. A graph segment's entity values (member IRIs) are read from its source by ``graph_values``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import hashlib
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog

from .. import structured_request
from ..clients.ttl_cache import TtlLruCache
from ..exceptions import DataSourceUnavailableError
from ..models import MAX_TRACE_DETAIL_CHARS, InvokeRequest, InvokeResponse, QueryResult
from ..namespace_language import current_label_preference
from ..query_preview import is_preview
from ..step_ids import StepId
from ..timeouts import GOVERNED_CATALOG_TIMEOUT_S, env_count
from ..trace import TraceCollector
from . import lexicon
from .ambiguity import Ambiguity, ambiguity_of, two_subjects
from .caller_dimensions import ATTRIBUTE_PREFIX as _ATTRIBUTE_PREFIX
from .caller_dimensions import with_dimensions
from .composer.evaluate import configured_max_members, to_evaluate_call
from .graph_values import FAILED_READ_TTL_S, GraphValueReader, value_reads
from .listed_nouns import ListedNouns, listed_nouns, read_by_model
from .matcher.base import EntityQuestion, MatchDecline, Matcher, MatchResult, match_entities
from .matcher.shared_terms import definition_terms, words_of
from .matcher.timing import MatchTiming
from .matcher_catalog import CatalogBody, MatcherView, matcher_view
from .matcher_confidence import LLM_MATCHER, llm_match_confidence, mark_matcher
from .metric_types import ComposeRefusal, ParamType, Polarity, ResolvedCall
from .sql_values import SqlValueReader, sql_value_reads
from .values import identifier_words

if TYPE_CHECKING:
    from ..deadline import Deadline
    from .metric_types import MetricDefinition

logger = structlog.get_logger(__name__)

CATALOG_TTL_S = 60.0
CATALOG_CACHE_MAX_SIZE = 128
CATALOG_READ_TIMEOUT_S = GOVERNED_CATALOG_TIMEOUT_S
ROUTE_REJECTED = "route_rejected"  # the route's 400: the call as sent is not one it accepts
UNAVAILABLE = "engine_unavailable"  # the route could not be reached, or failed (5xx)
# Why the governed catalog gave no view: what a skipped ``t1.governed_match`` step says.
NO_TOKEN = "no caller token to read the governed catalog with"
NOT_PERMITTED = "the caller may not read the governed catalog"
UNREADABLE = "the governed catalog could not be read (the read failed or ran out of time)"
NO_SEGMENTS = "the governed catalog has no segment or dimension any entity can be asked by"


REFUSAL_POLICY_ENV = "COA_GOVERNED_REFUSAL_POLICY"
FALL_THROUGH = "fallthrough"
ANSWER = "answer"
_POLICIES = (FALL_THROUGH, ANSWER)
UNEVALUATED_NOTE = (
    "A governed definition matched this question but could not be evaluated, so this answer was not computed from"
    " the governed definition."
)


def refusal_policy() -> str:
    """What a governed call the engine refuses becomes: ``fallthrough`` (default) or ``answer``.

    ``fallthrough`` (the serve and query-routing design: declining is not discarding, and a tier that cannot answer
    hands on rather than erroring) lets the tiers after Tier 1 answer, and that answer says the governed definition
    matched but was not evaluated, with the reason (``governedRefusal``). ``answer`` returns the engine's refusal as
    the answer, for deployments where an ungoverned number must never stand in for a governed one. An unknown value
    keeps the default.
    """
    raw = os.environ.get(REFUSAL_POLICY_ENV, "").strip().lower()
    if raw and raw not in _POLICIES:
        logger.warning("governed_refusal_policy_unknown", value=raw[:40], default=FALL_THROUGH)
    return raw if raw in _POLICIES else FALL_THROUGH


@dataclass(frozen=True)
class GovernedRefusal:
    """Why a question governed Tier 1 shaped was not answered by the engine: its typed code and the route's message.

    Both are what the route returned to this caller, with the caller's own token; nothing more is added.
    """

    entity: str
    backend: str
    code: str
    message: str = ""

    def metadata(self) -> dict[str, Any]:
        """The ``governedRefusal`` member of the answer the tiers after Tier 1 give."""
        out: dict[str, Any] = {"entity": self.entity, "backend": self.backend, "code": self.code}
        if self.message:
            out["message"] = self.message
        return out | {"note": UNEVALUATED_NOTE}


@dataclass(frozen=True)
class GovernedOutcome:
    """The answer, or nothing; ``recognised`` when some view shaped the question but it was not answered.

    ``refusal`` says why a shaped call was not answered (the engine refused it, the route rejected it, or the engine
    was unavailable), for the answer of the tiers after this one. ``decline`` is the status and reason of the trace
    step when no call was sent (skipped, every entity declined, the question names another entity, or it is
    ambiguous), so a caller told "no result" learns why.
    """

    response: InvokeResponse | None = None
    recognised: bool = False
    refusal: GovernedRefusal | None = None
    # {status, reason, public} of the trace step when no call was sent; ``public`` names no physical schema.
    decline: dict[str, str] | None = None
    # The ambiguity Tier 1 declined for (code, term, candidates), when it declined because the question reads two ways.
    ambiguity: dict[str, Any] | None = None


@dataclass
class CatalogTiming:
    """What reading the matcher views cost, filled in by ``GovernedCatalogReader.read`` for the ``t1.catalog`` step.

    ``cache``: ``hit`` (the views were cached), ``warm`` (the decoded catalog was cached, the views were rebuilt) or
    ``cold`` (the catalog was read from the metric service). Times are whole milliseconds; the counts are of governed
    things (entities, graph value reads, values read), never of the physical schema.
    """

    cache: str = ""
    entities: int = 0
    catalog_ms: int = 0  # the metric service's catalog call and its decoding (cold only)
    build_ms: int = 0  # building each entity's matcher view (the value index parses every stored name)
    value_ms: int = 0  # reading the graph value sets the matcher recognises values by
    value_reads: int = 0  # how many value sets were asked for
    values_read: int = 0  # how many distinct values they hold

    def detail(self) -> dict[str, Any]:
        """The ``t1.catalog`` step's detail."""
        return {
            "entities": self.entities,
            "cache": self.cache,
            "catalogMs": self.catalog_ms,
            "buildMs": self.build_ms,
            "valueMs": self.value_ms,
            "valueReads": self.value_reads,
            "valuesRead": self.values_read,
        }


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


class GovernedCatalogReader:
    """Reads and caches the namespace's matcher views, per (namespace, caller token)."""

    def __init__(
        self,
        client: structured_request.MetricClient,
        values: GraphValueReader | None = None,
        *,
        sql_values: SqlValueReader | None = None,
        ttl_s: float = CATALOG_TTL_S,
    ) -> None:
        """Read through ``client``; graph entity values through ``values``, SQL ones through ``sql_values``.

        Views are cached for ``ttl_s``.
        """
        self._client = client
        self._values = values
        self._sql_values = sql_values
        self._cache: TtlLruCache[tuple[str, str], tuple[MatcherView, ...]] = TtlLruCache(
            ttl_s=ttl_s, max_size=CATALOG_CACHE_MAX_SIZE
        )
        # The decoded catalog, kept apart from the views built from it: a view whose graph values were not all read is
        # not cached (its values are retried), but the catalog it was built from is not read again for that.
        self._bodies: TtlLruCache[tuple[str, str], CatalogBody] = TtlLruCache(
            ttl_s=ttl_s, max_size=CATALOG_CACHE_MAX_SIZE
        )
        self._flights: dict[tuple[str, str], asyncio.Future[CatalogBody | None]] = {}
        # A catalog read that failed a moment ago: the next question does not wait out the same failure again (as
        # ``graph_values`` remembers a failed value read).
        self._failed: TtlLruCache[tuple[str, str], bool] = TtlLruCache(
            ttl_s=FAILED_READ_TTL_S, max_size=CATALOG_CACHE_MAX_SIZE
        )

    async def views(
        self,
        namespace: str,
        authorization: str,
        deadline: Deadline | None,
        profile: Mapping[str, Any] | None = None,
    ) -> tuple[MatcherView, ...]:
        """One view per entity that has a condition or a dimension segment; () when the catalog cannot be read.

        ``profile`` is the caller's authorization profile: SQL entity values are read as the caller.
        """
        return (await self.read(namespace, authorization, deadline, profile))[0]

    async def read(
        self,
        namespace: str,
        authorization: str,
        deadline: Deadline | None,
        profile: Mapping[str, Any] | None = None,
        stats: CatalogTiming | None = None,
        *,
        discover_values: bool = True,
    ) -> tuple[tuple[MatcherView, ...], str]:
        """``views``, and when there are none, why: the read failed or found no segment.

        ``stats``, when given, is filled in with where the time went (the ``t1.catalog`` trace step). With
        ``discover_values`` False no entity value is read (a preview waits for none): the views are not cached, and
        each says which of its segments' values were left unread (``MatcherView.unread``). ``profile`` is the caller's
        authorization profile: SQL entity values are read as the caller.
        """
        stats = stats if stats is not None else CatalogTiming()
        key = (namespace, hashlib.sha256(authorization.encode()).hexdigest())
        # A direct call has no authorizer in front of it: the read check runs on a cache hit too.
        if not await self._client.permits(namespace, authorization, profile):
            return (), NOT_PERMITTED
        cached = self._cache.get(key)
        if cached is not None:
            stats.cache, stats.entities = "hit", len(cached)
            return cached, "" if cached else NO_SEGMENTS
        stats.cache = "warm" if self._bodies.peek(key) is not None else "cold"
        began = time.perf_counter()
        objects = await self._catalog(key, namespace, authorization, deadline, profile)
        stats.catalog_ms = 0 if stats.cache == "warm" else _ms(began)
        if objects is None:
            return (), UNREADABLE
        views: list[MatcherView] = []
        complete = True
        for e in objects.entities(namespace):
            # Building the value index parses every stored name: off the event loop.
            began = time.perf_counter()
            view = await asyncio.to_thread(matcher_view, objects, namespace, e.name)
            stats.build_ms += _ms(began)
            if view is None or not (view.definitions or view.dimension_segments):
                continue
            used = [s for s in objects.segments(namespace) if s.name in view.segments]
            reads = value_reads(used)
            sql_reads = sql_value_reads(objects, namespace, used)
            read: dict[str, Any] = {}
            unread: set[str] = set()
            if discover_values and reads and self._values is not None:
                began = time.perf_counter()
                graph_read, all_read = await self._values.values(namespace, view.data_source_id, reads, deadline)
                stats.value_ms += _ms(began)
                stats.value_reads += len(reads)
                stats.values_read += sum(len({iri for iri, _ in rows}) for rows in graph_read.values())
                read |= graph_read
                if not all_read:
                    unread |= {r.segment for r in reads if not graph_read.get(r.segment)}  # a failed read has no rows
                    complete = False
            elif reads:
                unread |= {r.segment for r in reads}
            if discover_values and sql_reads and self._sql_values is not None:
                began = time.perf_counter()
                sql_read, all_read = await self._sql_values.values(
                    namespace, view.data_source_id, sql_reads, profile, deadline
                )
                stats.value_ms += _ms(began)
                stats.value_reads += len(sql_reads)
                stats.values_read += sum(len({iri for iri, _ in rows}) for rows in sql_read.values())
                read |= sql_read
                if not all_read:
                    unread |= {r.segment for r in sql_reads if not sql_read.get(r.segment)}
                    complete = False
            elif sql_reads:
                unread |= {r.segment for r in sql_reads}
            if read:
                began = time.perf_counter()
                view = await asyncio.to_thread(matcher_view, objects, namespace, e.name, read) or view
                stats.build_ms += _ms(began)
            notes = self._values.notes(namespace, view.data_source_id, reads) if self._values and reads else {}
            if notes:
                view = dataclasses.replace(view, value_notes=tuple(notes[k] for k in sorted(notes)))
            if unread:
                view = dataclasses.replace(view, unread=frozenset(unread))
            views.append(view)
        viewed = {v.entity for v in views}
        unviewed = {e.name: tuple(e.subject) for e in objects.entities(namespace) if e.name not in viewed and e.subject}
        if unviewed:  # an entity the question may name though nothing can be asked of it: another's answer is not its
            views = [dataclasses.replace(v, unviewed=unviewed) for v in views]
        if discover_values and complete:  # a failed value read is retried after its back-off, not hidden for the TTL
            self._cache.set(key, tuple(views))
        stats.entities = len(views)
        return tuple(views), "" if views else NO_SEGMENTS

    async def _catalog(
        self,
        key: tuple[str, str],
        namespace: str,
        authorization: str,
        deadline: Deadline | None,
        profile: Mapping[str, Any] | None,
    ) -> CatalogBody | None:
        """The decoded catalog, read once per (namespace, caller) however many entity views and callers ask.

        Callers asking while a read is in flight await that read (single flight); a read within the TTL is not
        repeated even when the views built from it are not cached (a value read that failed is retried alone). A
        failed read is shared too, and remembered for ``FAILED_READ_TTL_S``.
        """
        body = self._bodies.get(key)
        if body is not None:
            return body
        if self._failed.get(key):
            return None
        flight = self._flights.get(key)
        if flight is None:
            flight = asyncio.ensure_future(self._read(key, namespace, authorization, profile))
            self._flights[key] = flight
            flight.add_done_callback(lambda _: self._flights.pop(key, None))
        # The read has its full time whoever started it; each caller waits only for what its own deadline leaves. A
        # caller that gives up (its budget, or its request is cancelled) does not cancel the read the others await,
        # and the read, when it ends, is cached or remembered as failed for the next request.
        remaining = None if deadline is None else max(0.0, deadline.remaining_s())
        try:
            return await asyncio.wait_for(asyncio.shield(flight), timeout=remaining)
        except TimeoutError:
            logger.info("governed_tier1_catalog_wait_cut_short", namespace=namespace, remaining_s=remaining)
            return None

    async def _read(
        self, key: tuple[str, str], namespace: str, authorization: str, profile: Mapping[str, Any] | None
    ) -> CatalogBody | None:
        try:
            status, body = await self._client.catalog(namespace, authorization, CATALOG_READ_TIMEOUT_S, profile)
        except Exception as e:  # route boundary: an unreadable catalog is no governed Tier 1, never a failure
            logger.warning("governed_tier1_catalog_failed", namespace=namespace, error=type(e).__name__)
            self._failed.set(key, True)  # a read given its full time that failed is remembered for a moment
            return None
        if status != 200 or not isinstance(body, dict):
            logger.info("governed_tier1_catalog_unavailable", namespace=namespace, status=status)
            self._failed.set(key, True)
            return None
        try:
            objects = CatalogBody.decode(body)
        except Exception as e:  # route boundary: a body that cannot be read is no governed Tier 1, never a failure
            logger.warning("governed_tier1_catalog_undecodable", namespace=namespace, error=type(e).__name__)
            self._failed.set(key, True)
            return None
        self._bodies.set(key, objects)
        return objects


class GovernedTier1:
    """Governed Tier 1 over the EvaluateMetrics route."""

    def __init__(
        self, client: structured_request.MetricClient, reader: GovernedCatalogReader, matcher: Matcher
    ) -> None:
        """Answer through ``client``, over the views ``reader`` reads, shaped by ``matcher``."""
        self._client = client
        self._reader = reader
        self._matcher = matcher

    async def resolve(
        self,
        request: InvokeRequest,
        authorization: str | None,
        trace: TraceCollector,
        deadline: Deadline | None = None,
        include_sql: bool = False,
        include_sparql: bool = False,
    ) -> GovernedOutcome:
        """Shape ``request.query`` over the governed catalog and answer it, or decline."""
        started = time.perf_counter()
        if not authorization:
            return _record(trace, started, "skipped", {"reason": NO_TOKEN})
        catalog = CatalogTiming()
        began = time.perf_counter()
        preview = is_preview(request.options)
        views, cause = await self._reader.read(
            request.namespace, authorization, deadline, request.profile, stats=catalog, discover_values=not preview
        )
        catalog.entities = catalog.entities or len(views)  # a reader that does not report its own count
        trace.record(StepId.T1_CATALOG, _catalog_status(views, cause), _ms(began), detail=catalog.detail())
        if not views:
            return _record(trace, started, "skipped", {"reason": cause or NO_SEGMENTS})
        language = lexicon.language_for_tag(current_label_preference().preferred_tag)
        page = _member_question(request.query, language, member_page(request.options))
        if isinstance(page, MatchDecline):
            return _record(trace, started, "declined", {"reason": page.reason})
        question = page.question  # the question the matcher reads: without a leading "show N examples of"
        calls: list[tuple[MatcherView, dict[str, Any], str]] = []
        resolved: dict[str, ResolvedCall] = {}  # each call's entity -> the call the matcher shaped
        declines: list[_Decline] = []  # why each entity's view did not shape the question
        said: tuple[str, ...] | None = None  # the subjects the model matcher read, when one did
        # The question is read once against every entity: one model call for all of them when the model is asked.
        timings = [MatchTiming() for _ in views]
        readings = await match_entities(
            self._matcher,
            question,
            [EntityQuestion(v.entity, v.definitions, v.values) for v in views],
            language,
            timings,
        )
        for view, timing, shaped in zip(views, timings, readings, strict=True):
            outcome = _shape(request, view, shaped, language, page)
            if shaped.subjects is not None:  # every view's reading counts: one that names none does not hide another
                said = (*(said or ()), *shaped.subjects)
            if isinstance(outcome, _Decline):
                declines.append(outcome)
            else:
                call, shaped = outcome
                calls.append((view, call, shaped.matched_by))
                resolved[view.entity] = shaped
            _record_match(trace, view, timing, shaped, outcome)
        # What the question counts or lists: the model matcher's reading when it gave one (no tagging), else spaCy's.
        reads = getattr(self._matcher, "reads_subjects", False)
        listed = read_by_model(question, said or (), language) if reads or said is not None else None
        if listed is not None and not listed.heads:
            # The model named no subject the question holds: any entity's own noun the question says is taken as named,
            # found by its words (no tagging), so a model that leaves the subject out never turns the guard off.
            listed = read_by_model(question, _entity_nouns(views), language)
        chosen: dict[str, str] = {}
        other: str | None = None
        began = time.perf_counter()
        candidates = [v.entity for v, _, _ in calls]
        if len(calls) > 1:
            picked = choose_entity(question, calls, language, listed)
            # When the question names an entity that shaped nothing, that entity is what was asked for (alone, or
            # beside the one chosen: "how many members and people ..."), and the ones that shaped it would answer
            # another question. ``choose_entity`` only weighs the entities that shaped it, so this is asked either way.
            other = names_another_entity(
                question, tuple(v for v, _, _ in calls), views, language, resolved=resolved, listed=listed
            )
            if picked is not None and other is None:
                calls, chosen = picked
            by = chosen.get("chosenBy") or ("named_other" if other is not None else "ambiguous")
            picked_entity = calls[0][0].entity if chosen else None
            detail = {"candidates": candidates[: decline_list_max()], "candidateCount": len(candidates)}
            trace.record(
                StepId.T1_CHOOSE,
                "success" if chosen else "declined",
                _ms(began),
                detail={**detail, "picked": picked_entity, "by": by},
            )
        elif len(calls) == 1:
            other = names_another_entity(question, (calls[0][0],), views, language, resolved=resolved, listed=listed)
        if other is None and calls:
            other = names_unviewed_entity(question, tuple(v for v, _, _ in calls), views, language, listed)
        if other is not None:
            detail, public = _named_decline(other, calls, declines)
            named = _decline_ambiguity(*(d for d in declines if d.entity == other))
            return _record(trace, started, "declined", detail, recognised=True, public=public, ambiguity=named)
        if not calls:
            detail = {"reason": _reasons(*_entity_reasons(declines))}
            public = _reasons(*_entity_reasons(declines, public=True))
            named = _named_views(question, views, language, listed)
            found = _decline_ambiguity(*(d for d in declines if d.entity in named)) if len(named) == 1 else None
            ambiguity = found or _shared_ambiguity(declines)
            return _record(trace, started, "declined", detail, public=public, ambiguity=ambiguity)
        if len(calls) == 1:
            view_shaped = calls[0][0]
            asked = names_entity(question, view_shaped, language=language, listed=listed) or names_entity(
                question, view_shaped, by="table", language=language, listed=listed
            )
            unsettled = [d for d in declines if d.entity != view_shaped.entity and _decline_ambiguity(d) is not None]
            if unsettled and not asked and _only_values(calls[0][1]):
                # Another subject reads the question two ways and nothing names the one that shaped it: answering
                # for that one would settle, in its favour, what the other cannot. Only a question of plain value
                # conditions is held back: a fixed segment, a breakdown or a measure that only the shaped subject
                # has means the other could not have answered it whichever way it read the value.
                detail, public = _unsettled_decline(calls, unsettled, declines)
                return _record(
                    trace,
                    started,
                    "declined",
                    detail,
                    recognised=True,
                    public=public,
                    ambiguity=_decline_ambiguity(*unsettled),
                )
        if len(calls) > 1:
            detail, public = _ambiguous(calls, declines)
            subjects = two_subjects([v.entity for v, _, _ in calls])
            return _record(trace, started, "ambiguous", detail, recognised=True, public=public, ambiguity=subjects)
        view, call, matched_by = calls[0]
        if _needs_competing_labels(view, call, question, view.unread):
            return _record(
                trace, started, "declined", {"reason": "competing segment labels are unavailable"}, recognised=True
            )
        _record(
            trace,
            started,
            "success",
            {"call": call, "entity": view.entity, "backend": view.backend, "matcher": matched_by, **chosen},
        )
        budget = None if deadline is None else deadline.remaining_s()  # resolve caps it at the route's own limit
        try:
            response = await structured_request.resolve(
                self._client,
                request,
                call,
                authorization,
                trace,
                budget,
                # A graph average comes back as {avg, sum, count}: the answer reads its avg.
                graph_aggregate=view.backend == "graph",
                include_sql=include_sql,
                include_sparql=include_sparql,
            )
        except structured_request.EngineRequestError as e:
            # The route refused the call as malformed: the tiers after this one may still answer, and say why this
            # one did not. A denied or unauthenticated caller is final and propagates.
            logger.info("governed_tier1_route_failed", namespace=request.namespace, error=type(e).__name__)
            refusal = GovernedRefusal(view.entity, view.backend, ROUTE_REJECTED, str(e.message)[:500])
            return GovernedOutcome(recognised=True, refusal=refusal)
        except DataSourceUnavailableError as e:
            logger.info("governed_tier1_route_failed", namespace=request.namespace, error=type(e).__name__)
            return GovernedOutcome(recognised=True, refusal=GovernedRefusal(view.entity, view.backend, UNAVAILABLE))
        if preview:  # the compiled query, never executed: no engine answer to read
            return GovernedOutcome(response=response, recognised=True)
        metadata = response.result.metadata or {}
        if metadata.get("engineStatus") != "ok":
            # The engine refused the call (a typed refusal, 0 executions): not an answer to the question, unless the
            # deployment makes the refusal the answer (``COA_GOVERNED_REFUSAL_POLICY=answer``).
            refusal = GovernedRefusal(
                view.entity,
                view.backend,
                str(metadata.get("refusal") or metadata.get("engineStatus") or "refused"),
                str(metadata.get("refusalMessage") or ""),
            )
            logger.info("governed_tier1_refused", namespace=request.namespace, code=refusal.code)
            _warn_if_older_metric_service(request.namespace, call, refusal.code)
            answered = response if refusal_policy() == ANSWER else None
            return GovernedOutcome(response=answered, recognised=True, refusal=refusal)
        result = _sampled(mark_matcher(response.result, matched_by), call, page)
        response = response.model_copy(update={"result": result})
        return GovernedOutcome(response=response, recognised=True)


def _shape(
    request: InvokeRequest, view: MatcherView, shaped: MatchResult, language: str, page: _MemberQuestion
) -> _Decline | tuple[dict[str, Any], ResolvedCall]:
    """One entity's matcher result as its composed call, or why that entity did not shape the question."""
    if isinstance(shaped, MatchDecline):
        notes = f" ({'; '.join(view.value_notes)})" if view.value_notes else ""
        return _Decline(view.entity, f"{shaped.reason}{notes}")
    if page.explicit and shaped.matched_by != "spacy":
        return _Decline(view.entity, "examples require a deterministic member-set match")
    defaulted = _quantified_default(page.question, shaped, language)
    if defaulted is not None:
        return _Decline(view.entity, defaulted)
    # The caller's dimensions are member filters of the call: a call that cannot take them is not answered.
    filtered = with_dimensions(shaped, request.options.get("dimensions"))
    if isinstance(filtered, str):
        return _Decline(view.entity, f"caller dimensions: {filtered}")
    # A graph call reads the complete set (more is row_limit) and the answer keeps its first ``page.limit`` members.
    sampled = page.explicit and view.backend == "graph"
    call = to_evaluate_call(view, filtered, max_members=None if sampled else page.limit)
    if isinstance(call, ComposeRefusal):
        # The composer's detail can name the physical schema (a column): only the caller who may see the
        # schema is given it; anyone else gets the refusal code.
        return _Decline(view.entity, f"{call.reason}: {call.detail}", str(call.reason))
    if page.explicit and call.get("read") != "members":
        return _Decline(view.entity, "examples require a members read")
    if page.explicit and view.backend == "sql":
        # "1 example of ..." asks for a sample, not the whole set: ``limit`` makes the SQL route return the first
        # ``limit`` members by key instead of refusing ``row_limit`` when more match. The graph route refuses
        # ``limit`` (unsupported_feature).
        call["limit"] = page.limit
    return call, filtered


def _catalog_status(views: tuple[MatcherView, ...], cause: str) -> str:
    """The ``t1.catalog`` step's status: the views were read, or why none were."""
    if views:
        return "success"
    return {NOT_PERMITTED: "denied", UNREADABLE: "failed"}.get(cause, "empty")


def _record_match(
    trace: TraceCollector,
    view: MatcherView,
    timing: MatchTiming,
    shaped: MatchResult,
    outcome: _Decline | tuple[dict[str, Any], ResolvedCall],
) -> None:
    """Record one entity's ``t1.match`` step: which matcher read the question, what each cost, and why it declined.

    The reason is the one a caller who may not see the physical schema is given (governed names only), cut as the
    ``t1.governed_match`` reasons are. A shaped entity also says what its call uses (``_match_uses``). The step's time
    is this entity's reading and its model call; a model call that read several entities at once is that one call,
    so ``modelCallEntities`` says how many it read (the time is not spent once per entity).
    """
    ran = timing.spacy_ms is not None or timing.llm_matcher_ran
    matcher = timing.matcher() if ran else (shaped.matched_by if isinstance(shaped, ResolvedCall) else "")
    status = "declined" if isinstance(outcome, _Decline) else "success"
    ambiguity = _decline_ambiguity(outcome) if isinstance(outcome, _Decline) else None
    if ambiguity is not None:
        status = "ambiguous"
    detail: dict[str, Any] = {
        "entity": _reasons(view.entity),  # cut like a reason: an entity name is the author's, and unbounded
        "matcher": matcher,
        "status": status,
        "spacyMs": timing.spacy_ms,
        "llmMs": timing.llm_ms,
        "modelCalled": timing.model_called,
    }
    if timing.model_entities > 1:
        detail["modelCallEntities"] = timing.model_entities
    if isinstance(outcome, _Decline):
        detail["reason"] = _reasons(outcome.public if outcome.public is not None else outcome.why)
        if ambiguity is not None:
            detail["ambiguity"] = ambiguity.as_detail()
            logger.info(
                "tier1_ambiguous", entity=view.entity, code=ambiguity.code, term=ambiguity.term[:_REASON_CHARS_EACH]
            )
    else:
        call, resolved = outcome
        detail |= _match_uses(view, resolved, call)
        if resolved.matched_by == LLM_MATCHER:
            detail["confidenceCap"] = llm_match_confidence()
    trace.record(StepId.T1_MATCH, status, (timing.spacy_ms or 0) + (timing.llm_ms or 0), detail=detail)


# How long one value of a ``t1.match`` step's ``segments`` may be: a value label is the catalog's, and unbounded.
_USE_VALUE_CHARS = 80


def _use_value(value: object) -> object:
    if isinstance(value, bool | int | float):
        return value
    text = str(value)
    return text if len(text) <= _USE_VALUE_CHARS else text[: _USE_VALUE_CHARS - 1] + "…"


def _match_uses(view: MatcherView, shaped: ResolvedCall, call: Mapping[str, Any]) -> dict[str, Any]:
    """What a shaped entity's call uses, for its ``t1.match`` step: governed names and value labels only.

    ``segments`` are the question's own conditions as the matcher read them (the segment, the values and levels the
    question gave it as labels, never the stored form), at most ``TIER1_DECLINE_LIST_MAX`` of them; ``metric``,
    ``read`` and ``groupBy`` (the governed dimension name) say what the call returns.
    """
    segments: list[dict[str, Any]] = []
    for cond in shaped.every_condition():
        name = cond.metric.name
        if name in view.metric_conditions:
            continue  # the call's metric, not a segment
        values = {k: _use_value(v) for k, v in cond.params.items() if v is not None}
        if name in view.segments:
            segment = view.segments[name].segment
        elif name.startswith(_ATTRIBUTE_PREFIX):
            dimension = name[len(_ATTRIBUTE_PREFIX) :]
            ref = view.dimension_segments.get(dimension)
            segment = ref.segment if ref is not None else dimension
            if ref is not None and len(cond.metric.filters) == 1:
                values = {ref.parameter or dimension: _use_value(cond.metric.filters[0].value)}
            elif len(cond.metric.filters) == 1:
                values = {dimension: _use_value(cond.metric.filters[0].value)}
        else:
            segment = name
        entry: dict[str, Any] = {"segment": _reasons(segment), "values": values}
        if cond.polarity is Polarity.EXCLUDE:
            entry["exclude"] = True
        segments.append(entry)
    out: dict[str, Any] = {"segments": segments[: decline_list_max()], "segmentCount": len(segments)}
    metrics = [str(m) for m in call.get("metrics") or ()]
    if metrics:
        out["metric"] = metrics[0]
    if call.get("read"):
        out["read"] = str(call["read"])
    if shaped.group_by:
        out["groupBy"] = shaped.group_by
    return out


# The members bound a metric service from before the 10,000-member change accepts (``maxMembers`` 1 to 1000).
PREVIOUS_ROUTE_MAX_MEMBERS = 1000


def _warn_if_older_metric_service(namespace: str, call: dict[str, Any], code: str) -> None:
    """Name the likely cause when a members bound or sample only an older metric service refuses is refused.

    Serve asks for up to ``TIER1_MAX_MEMBERS`` (10,000) members; a metric service deployed before that change refuses
    anything above 1,000 as ``out_of_bounds``, so every large members question falls to the later tiers. The question
    still falls through (the refusal policy decides); this makes a serve-before-metric-service rollout visible. A
    spoken-count sample (``limit``) is refused ``unsupported_feature`` by a metric service older than samples.
    """
    if code == "unsupported_feature" and call.get("read") == "members" and "limit" in call:
        logger.warning(
            "governed_members_sample_refused",
            namespace=namespace,
            limit=call["limit"],
            hint="the metric-service refused a members sample (limit): it is likely older than serve. Deploy it first",
        )
        return
    bound = call.get("maxMembers")
    if code != "out_of_bounds" or call.get("read") != "members" or not isinstance(bound, int):
        return
    if bound <= PREVIOUS_ROUTE_MAX_MEMBERS:
        return
    logger.warning(
        "governed_members_bound_refused",
        namespace=namespace,
        max_members=bound,
        hint=(
            "the metric-service refused maxMembers above 1000: it is likely older than serve. Deploy metric-service,"
            " or set TIER1_MAX_MEMBERS=1000 until it is updated"
        ),
    )


def _sampled(result: QueryResult, call: dict[str, Any], page: _MemberQuestion) -> QueryResult:
    """An examples answer: partial when a SQL sample is full, or cut to the first ``page.limit`` of a graph set."""
    rows = result.result_rows
    if not page.explicit or rows is None:
        return result
    if "limit" in call:
        return result.model_copy(update={"partial": True}) if len(rows) >= call["limit"] else result
    if len(rows) <= page.limit:
        return result
    return result.model_copy(
        update={"result_rows": rows[: page.limit], "partial": True, "synthesized_answer": f"{page.limit} rows."}
    )


@dataclass(frozen=True)
class _MemberQuestion:
    question: str
    limit: int
    explicit: bool = False


def _member_question(question: str, language: str, page: int) -> _MemberQuestion | MatchDecline:
    prefix = lexicon.load(language).member_examples if lexicon.available(language) else None
    text = question.lstrip()
    match = prefix.match(text) if prefix else None
    if match is None:
        return _MemberQuestion(question, page)
    quantity = match["quantity"]
    if not re.fullmatch(r"[1-9][0-9]*", quantity):
        return MatchDecline("examples require a positive whole number")
    cohort = text[match.end() :].strip()
    if not cohort:
        return MatchDecline("examples require a member set")
    # A number with more digits than the page ceiling cannot lower that ceiling.
    limit = page if len(quantity) > len(str(page)) else min(page, int(quantity))
    return _MemberQuestion(cohort, limit, explicit=True)


_EDGE = ",.?!;:()[]{}\"'"


def _quantified_default(question: str, shaped: ResolvedCall, language: str) -> str | None:
    """Why "any" cannot stand on a threshold's default, or None.

    "Any app affinity for X" reads as above zero; a condition that leaves its threshold to the segment's default
    (0.5) would answer a narrower question with confidence. Whatever matcher shaped the call, it declines.
    """
    with lexicon.using(language):
        quantifiers = lexicon.active().existential_quantifiers
    said = sorted({w.strip(_EDGE) for w in question.casefold().split()} & quantifiers)
    if not said:
        return None
    conditions = (*shaped.conditions, *(c for g in shaped.groups for c in g.conditions))
    for cond in conditions:
        unset = [n for n, p in cond.metric.parameters.items() if p.type is ParamType.NUMBER and n not in cond.params]
        if unset:
            return f"{said[0]!r} would leave {cond.metric.name}.{unset[0]} at its default"
    return None


def member_page(options: dict[str, Any]) -> int:
    """How many members a members answer asks for: the request's ``maxResults``, at most ``TIER1_MAX_MEMBERS``.

    Only a positive whole number counts as a request limit; anything else (absent, malformed) leaves the ceiling,
    as the request is validated where it enters. A member set larger than the page is refused ``row_limit``.
    """
    ceiling = configured_max_members()
    asked = options.get("maxResults")
    if isinstance(asked, bool) or not isinstance(asked, int) or asked < 1:
        return ceiling
    return min(asked, ceiling)


def _needs_competing_labels(view: MatcherView, call: dict, question: str, unread: frozenset[str]) -> bool:
    """Only a condition explicitly scoped away from unread vocabularies can use a partial graph catalog."""
    if not unread:
        return False
    chosen = {
        entry["segment"] for group in [call, *call.get("segmentGroups", ())] for entry in group.get("segments", ())
    }
    definitions = {d.name: d for d in view.definitions}
    words = lexicon.member_words(question)
    return any(
        _ambiguous_with_unread(name, view, definitions, unread, words, question)
        for name in chosen.intersection(view.segments)
    )


def _ambiguous_with_unread(
    name: str,
    view: MatcherView,
    definitions: dict[str, MetricDefinition],
    unread: frozenset[str],
    words: list[str],
    question: str,
) -> bool:
    ref = view.segments[name]
    competitors = unread - {name}
    shared_condition = any(_names_condition(question, definitions[n]) for n in competitors if n in definitions)
    if not ref.parameter:
        return shared_condition
    if not competitors or _contains_phrase(words, identifier_words(name)):
        return False
    same_parameter = any(view.segments[n].parameter == ref.parameter for n in competitors if n in view.segments)
    if not same_parameter and _contains_phrase(words, identifier_words(ref.parameter)):
        return False
    return shared_condition or not _names_condition(question, definitions[name])


def _names_condition(question: str, definition: MetricDefinition) -> bool:
    phrases = [*definition.triggers, *definition.synonyms, " ".join(identifier_words(definition.name))]
    if definition.fragment is not None:
        phrases.extend(definition.fragment.presets)
    words = lexicon.member_words(question)
    return any(_contains_phrase(words, lexicon.member_words(phrase)) for phrase in phrases)


def _contains_phrase(words: list[str], phrase: list[str]) -> bool:
    """A contiguous match, including inflection at any position of a trigger."""
    return bool(phrase) and any(
        all(lexicon.same_word(words[i + j], word) for j, word in enumerate(phrase))
        for i in range(len(words) - len(phrase) + 1)
    )


def choose_entity(
    question: str,
    calls: list[tuple[MatcherView, dict[str, Any], str]],
    language: str,
    listed: ListedNouns | None = None,
) -> tuple[list[tuple[MatcherView, dict[str, Any], str]], dict[str, str]] | None:
    """The one call whose entity the question names by what it counts or lists, or None (stay ambiguous).

    The subject pass and the table pass together must name exactly one entity, and no other entity may be named by
    another noun of the listed phrase (spaCy reads "orders customers placed" as one phrase headed by "customers").
    When the head names none, the other nouns of its phrase may name the one: the parser can read a whole question as
    one compound headed by its value ("members love mystery", lower case, headed by "mystery"), so the noun counted
    stands inside the phrase. They are read only then, and must name exactly one entity too (``chosenBy`` says
    ``subject_other`` or ``table_other``).
    """

    def named(by: str, others: bool = False) -> list[tuple[MatcherView, dict[str, Any], str]]:
        return [
            c for c in calls if names_entity(question, c[0], by=by, language=language, others=others, listed=listed)
        ]

    by_subject, by_table = named("subject"), named("table")
    found = list({id(c): c for c in (*by_subject, *by_table)}.values())
    elsewhere = {id(c) for c in (*named("subject", True), *named("table", True))}
    suffix = ""
    if not found:  # the head names no entity: the phrase's other nouns may, and are then all there is to veto by
        by_subject, by_table = named("subject", True), named("table", True)
        found, suffix = list({id(c): c for c in (*by_subject, *by_table)}.values()), "_other"
    if len(found) != 1:  # a subject and a table word naming different entities, or several
        return None
    if elsewhere - {id(found[0])}:  # another noun of the phrase names a different entity
        return None
    return found, {"chosenBy": ("subject" if found[0] in by_subject else "table") + suffix}


def names_another_entity(
    question: str,
    shaped: tuple[MatcherView, ...],
    views: tuple[MatcherView, ...],
    language: str,
    *,
    resolved: Mapping[str, ResolvedCall] | None = None,
    listed: ListedNouns | None = None,
) -> str | None:
    """The entity, other than the ``shaped`` ones, the question asks for besides or instead of them; None if none.

    With one call left there is nothing for ``choose_entity`` to choose between, and with several it may find none
    named, but the question may still ask for another entity: instead of these ("how many ORDERS ..." shaped only over
    customers), or beside them ("customers and orders", "customers/orders"). Answering with a shaped entity's members
    would answer a different question. Another entity counts as named only by a phrase that does not name a shaped one
    too: two entities over one member table are both named by its name, and that names the shaped one. Nor by a noun
    inside a longer phrase a definition of a ``resolved`` call answers to ("longtime MEMBERS", a shaped synonym):
    that noun names the definition. A question naming no entity, or only shaped ones, returns None.
    """
    own: frozenset[tuple[str, ...]] = frozenset()
    for view in shaped:
        own |= naming_phrases(question, view, language, listed=listed) | naming_phrases(
            question, view, language, others=True, listed=listed
        )
    names = {v.entity for v in shaped}
    words = (listed or listed_nouns(question, language)).words
    taken = frozenset(
        s for v in shaped if (call := (resolved or {}).get(v.entity)) for s in _phrase_spans(words, v, call, language)
    )
    for other in (v for v in views if v.entity not in names):
        theirs = naming_phrases(question, other, language, taken=taken, listed=listed) | naming_phrases(
            question, other, language, others=True, taken=taken, listed=listed
        )
        if theirs - own:
            return other.entity
    return None


def names_unviewed_entity(
    question: str,
    shaped: tuple[MatcherView, ...],
    views: tuple[MatcherView, ...],
    language: str,
    listed: ListedNouns | None = None,
) -> str | None:
    """The catalog entity with no view that the question names by a subject (and the shaped ones do not), or None.

    An entity with no condition or dimension to ask by has no view, so ``names_another_entity`` cannot see it; a
    question for its members is not answered with another entity's.
    """
    unviewed = next((v.unviewed for v in views if v.unviewed), {})
    if not unviewed:
        return None
    own: frozenset[tuple[str, ...]] = frozenset()
    for view in shaped:
        own |= naming_phrases(question, view, language, listed=listed) | naming_phrases(
            question, view, language, others=True, listed=listed
        )
    listed = listed or listed_nouns(question, language)
    with lexicon.using(language):
        for entity, subjects in unviewed.items():
            for phrase in subjects:
                parts = tuple(phrase.casefold().split())
                if not parts or parts in own:
                    continue
                if listed.phrase_ends_at_head(parts) or listed.phrase_ends_at_head(parts, others=True):
                    return entity
    return None


def names_entity(
    question: str,
    view: MatcherView,
    *,
    by: str = "subject",
    language: str | None = None,
    others: bool = False,
    listed: ListedNouns | None = None,
) -> bool:
    """Whether ``question`` names ``view``'s entity, by a declared subject (``by="subject"``) or its member table.

    Only the noun phrase the question counts or lists can name an entity ("how many CUSTOMERS", "list the top 5
    CUSTOMERS by spend"; see ``listed_nouns``), so a word elsewhere ("in ORDER of signup date") names nothing. Words are
    compared as spaCy compares them, up to inflection (``lexicon.same_word``: "customers" names "customer"), and a table
    name is split into its words (``customer_orders`` is "customer orders").
    """
    return bool(naming_phrases(question, view, language, by=(by,), others=others, listed=listed))


def naming_phrases(
    question: str,
    view: MatcherView,
    language: str | None = None,
    *,
    by: tuple[str, ...] = ("subject", "table"),
    others: bool = False,
    taken: frozenset[tuple[int, int]] = frozenset(),
    listed: ListedNouns | None = None,
) -> frozenset[tuple[str, ...]]:
    """The phrases (a declared subject, the member table's words) by which ``question`` names ``view``'s entity.

    Read as ``names_entity`` reads them; ``others`` reads the other nouns of the listed phrase instead of its heads.
    A phrase strictly inside a longer ``taken`` span (of the listed words) names nothing. ``listed`` is the noun the
    model matcher read; without it the question is parsed.
    """
    lang = language or lexicon.active().language
    listed = listed or listed_nouns(question, lang)
    found: set[tuple[str, ...]] = set()
    with lexicon.using(lang):
        for space in (d.member_space for d in view.definitions if d.member_space is not None):
            phrases = [*(space.subject if "subject" in by else ())]
            if "table" in by:
                phrases.append(" ".join(identifier_words(space.source_table.rsplit(".", 1)[-1])))
            for phrase in phrases:
                parts = tuple(phrase.casefold().split())
                if parts and listed.phrase_ends_at_head(parts, others=others, inside=taken):
                    found.add(parts)
    return frozenset(found)


def _phrase_spans(
    words: tuple[str, ...], view: MatcherView, call: ResolvedCall, language: str
) -> frozenset[tuple[int, int]]:
    """Where in ``words`` (as ``(start, end)``) a phrase (name, synonym, trigger) of a definition ``call`` uses stands.

    Words compare as the matcher compares them (``lexicon.same_word``, up to inflection). Only a phrase of two or more
    words can hold another entity's noun: a one-word phrase equal to that noun is a collision, not a claim on it.
    """
    used = {c.metric.name for c in call.every_condition()} | {call.measure or ""}
    out: set[tuple[int, int]] = set()
    with lexicon.using(language):
        for d in view.definitions:
            if d.fragment is None or d.fragment.name not in used:
                continue
            for phrase in definition_terms(d.name, d.triggers, d.synonyms):
                parts = words_of(phrase)
                for i in range(len(words) - len(parts) + 1) if len(parts) > 1 else ():
                    if all(lexicon.same_word(w, p) for w, p in zip(words[i : i + len(parts)], parts, strict=True)):
                        out.add((i, i + len(parts)))
    return frozenset(out)


# How much of the decline reasons the trace keeps: each part (one entity's reason, or the sentence naming the entity
# asked for) up to the first bound, so a long one never pushes another out, and all of them up to the second. The
# second is the trace's own bound on a detail string (``MAX_TRACE_DETAIL_CHARS``), so the trace step and a no-result
# answer give the same words, uncut; the parts come most important first (the sentence, then the named entity's own
# reason), so a shorter cut downstream (an error message cut at 500 characters) still keeps those two.
_REASON_CHARS_EACH = 240
_REASON_CHARS_ALL = MAX_TRACE_DETAIL_CHARS


@dataclass(frozen=True)
class _Decline:
    """Why one entity's view did not shape the question; ``public`` when ``why`` may name the physical schema."""

    entity: str
    why: str
    public: str | None = None


# How many names (entities, segments, metrics) one list of a decline reason spells out before "and N more".
DECLINE_LIST_MAX_ENV = "TIER1_DECLINE_LIST_MAX"
DECLINE_LIST_MAX_DEFAULT = 5


@functools.cache
def _list_cap(raw: str) -> int:
    """The list cap a ``TIER1_DECLINE_LIST_MAX`` value gives; read (and a malformed value logged) once per value."""
    del raw  # the cache key: env_count reads the same value from the environment
    return max(1, env_count(DECLINE_LIST_MAX_ENV, DECLINE_LIST_MAX_DEFAULT))


def decline_list_max() -> int:
    """How many names one list of a decline reason spells out (``TIER1_DECLINE_LIST_MAX``, default 5, at least 1)."""
    return _list_cap(os.environ.get(DECLINE_LIST_MAX_ENV, ""))


def named_list(names: list[str]) -> str:
    """``names`` joined for a decline reason, at most ``TIER1_DECLINE_LIST_MAX`` of them, then how many more."""
    cap = decline_list_max()
    shown = ", ".join(names[:cap])
    return f"{shown} and {len(names) - cap} more" if len(names) > cap else shown


def call_summary(call: Mapping[str, Any]) -> str:
    """What a composed EvaluateMetrics call asks, in a few words: "count of genreInterest", "average_visits by plan"."""
    segments = [
        f"not {s.get('segment')}" if s.get("polarity") == "exclude" else str(s.get("segment"))
        for s in call.get("segments") or ()
        if isinstance(s, Mapping)
    ]
    groups = [str(g.get("field")) for g in call.get("groupBy") or () if isinstance(g, Mapping)]
    metrics = [str(m) for m in call.get("metrics") or ()]
    head = named_list(metrics) if metrics else str(call.get("read") or "answer")
    out = f"{head} of {named_list(segments)}" if segments else head
    return f"{out} by {named_list(groups)}" if groups else out


def _entity_reasons(
    declines: list[_Decline],
    first: str | None = None,
    *,
    only: str | None = None,
    but: str | None = None,
    public: bool = False,
) -> list[str]:
    """Each declined entity's reason as "entity: why", ``first``'s ahead of the others (otherwise in view order).

    ``only`` keeps one entity's, ``but`` drops one; ``public`` gives the reasons that name no physical schema.
    """
    ordered = sorted(declines, key=lambda d: d.entity != first)  # stable: the rest keep the order views were tried
    kept = [d for d in ordered if (only is None or d.entity == only) and d.entity != but]
    return [f"{d.entity}: {d.public if public and d.public is not None else d.why}" for d in kept]


Calls = list[tuple[MatcherView, dict[str, Any], str]]


def _shaped(calls: Calls) -> list[dict[str, Any]]:
    """Each shaping entity's composed call, at most ``TIER1_DECLINE_LIST_MAX`` of them (the reason counts the rest)."""
    return [{"entity": v.entity, "call": call} for v, call, _ in calls[: decline_list_max()]]


def _named_decline(named: str, calls: Calls, declines: list[_Decline]) -> tuple[dict[str, Any], str]:
    """The decline when the question names an entity that shaped nothing: its own reason, then what the others shaped.

    The named entity is what was asked for; an entity that shaped the question answers it for other members. Returns
    the trace detail and the reason without physical-schema detail.
    """
    head = f"the question names {named}, which did not shape it"
    shaped = [
        f"{v.entity} shaped it ({call_summary(call)}), but the question does not ask for {v.entity} alone"
        for v, call, _ in calls
    ]

    def reason(public: bool) -> str:
        own = _entity_reasons(declines, only=named, public=public)
        return _reasons(head, *own, *shaped, *_entity_reasons(declines, but=named, public=public))

    return {"reason": reason(False), "named": named, "shaped": _shaped(calls)}, reason(True)


def _only_values(call: Mapping[str, Any]) -> bool:
    """Whether ``call`` asks nothing but value conditions: no fixed segment, breakdown or measure."""
    segments = [s for s in call.get("segments") or () if isinstance(s, Mapping)]
    return (
        bool(segments)
        and all(s.get("params") for s in segments)
        and not call.get("groupBy")
        and not call.get("metrics")
    )


def _unsettled_decline(calls: Calls, unsettled: list[_Decline], declines: list[_Decline]) -> tuple[dict[str, Any], str]:
    """The decline when a subject reads the question two ways and nothing names the subject that shaped it.

    The question is left unsettled: the reading of the first subject comes first, then what the one that shaped it would
    have answered.
    """
    names = [d.entity for d in unsettled]
    head = (
        f"{named_list(names)} reads the question two ways and the question names no subject, so answering "
        f"for the subject that shaped it would settle that for it"
    )
    shaped = [f"{v.entity} shaped it ({call_summary(call)})" for v, call, _ in calls]

    def reason(public: bool) -> str:
        own = [e for e in _entity_reasons(declines, public=public) if any(e.startswith(f"{n}: ") for n in names)]
        return _reasons(head, *own, *shaped)

    return {"reason": reason(False), "entities": names[: decline_list_max()], "shaped": _shaped(calls)}, reason(True)


def _ambiguous(calls: Calls, declines: list[_Decline]) -> tuple[dict[str, Any], str]:
    """Two or more entities shaped the question and it names none of them (or several): which one is not known."""
    names = [v.entity for v, _, _ in calls]
    head = f"{named_list(names)} each shaped the question; the question does not say which entity it asks for"
    shaped = [f"{v.entity} shaped it ({call_summary(call)})" for v, call, _ in calls]
    detail = {
        "reason": _reasons(head, *shaped, *_entity_reasons(declines)),
        "entities": names[: decline_list_max()],
        "candidates": _shaped(calls),
    }
    return detail, _reasons(head, *shaped, *_entity_reasons(declines, public=True))


def _reasons(*parts: str) -> str:
    """The decline reasons for the trace, each cut to its own bound before they are joined."""
    kept = [p if len(p) <= _REASON_CHARS_EACH else p[: _REASON_CHARS_EACH - 1] + "…" for p in parts if p]
    return "; ".join(kept)[:_REASON_CHARS_ALL]


def _decline_ambiguity(*declines: _Decline) -> Ambiguity | None:
    """The first ambiguity the declines state (each read by the reason a caller sees), or None."""
    for d in declines:
        if (found := ambiguity_of(d.public if d.public is not None else d.why)) is not None:
            return found
    return None


def _entity_nouns(views: Sequence[MatcherView]) -> tuple[str, ...]:
    """Every phrase by which a question can name one of ``views``' entities: subject nouns and member table words."""
    out: list[str] = []
    for view in views:
        for space in (d.member_space for d in view.definitions if d.member_space is not None):
            out += [*space.subject, " ".join(identifier_words(space.source_table.rsplit(".", 1)[-1]))]
        for subjects in view.unviewed.values():
            out += subjects
    return tuple(dict.fromkeys(p for p in out if p))


def _named_views(
    question: str, views: Sequence[MatcherView], language: str, listed: ListedNouns | None = None
) -> set[str]:
    """The entities the question asks for by a subject noun or its member table ("how many HOUSEMATES ...")."""
    return {
        v.entity
        for v in views
        if names_entity(question, v, by="subject", language=language, listed=listed)
        or names_entity(question, v, by="table", language=language, listed=listed)
    }


def _shared_ambiguity(declines: list[_Decline]) -> Ambiguity | None:
    """The one ambiguity every entity declined for, when no subject was asked for; None when any declined otherwise.

    With no subject named, an ambiguity of one entity alone does not say the question is ambiguous: another entity
    may be the one meant, and it declined for another reason. Each entity's own ``t1.match`` step is typed either way.
    """
    found = [_decline_ambiguity(d) for d in declines]
    if not found or any(a is None for a in found) or len(set(found)) != 1:
        return None
    return found[0]


def _record(
    trace: TraceCollector,
    started: float,
    status: str,
    detail: dict[str, Any],
    *,
    recognised: bool = False,
    public: str | None = None,
    ambiguity: Ambiguity | None = None,
) -> GovernedOutcome:
    """Record the ``t1.governed_match`` step; the outcome carries its reason, and ``public`` (no physical schema).

    A decline for an ambiguity is recorded as ``ambiguous``, with the ambiguity typed in the detail and the outcome.
    """
    typed = ambiguity.as_detail() if ambiguity is not None else None
    if typed is not None:
        status = "ambiguous"
        detail = {**detail, "ambiguity": typed}
    trace.record(StepId.T1_GOVERNED_MATCH, status, int((time.perf_counter() - started) * 1000), detail=detail)
    reason = detail.get("reason")
    if not isinstance(reason, str) or not reason:
        return GovernedOutcome(recognised=recognised, ambiguity=typed)
    decline = {"status": status, "reason": reason, "public": public if public is not None else reason}
    return GovernedOutcome(recognised=recognised, decline=decline, ambiguity=typed)


__all__ = [
    "REFUSAL_POLICY_ENV",
    "GovernedCatalogReader",
    "GovernedOutcome",
    "GovernedRefusal",
    "GovernedTier1",
    "refusal_policy",
]
