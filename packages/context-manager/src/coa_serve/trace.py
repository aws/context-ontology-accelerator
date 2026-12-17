# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Processing trace collection — passed through the pipeline.

Supports an optional async callback (``on_record``) that fires for each
recorded step, enabling progressive SSE emission of trace events.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence

import structlog

from .models import TraceStep

logger = structlog.get_logger(__name__)

OnRecordCallback = Callable[[TraceStep], Awaitable[None]]


def client_error_detail(exc: BaseException, **extra: object) -> dict[str, object]:
    """Build a trace-step ``detail`` for a caught exception that is safe to return to a client.

    Trace steps are serialized into API responses and SSE events, so the
    exception MESSAGE must not go here: a botocore, Neptune or SQL-engine message
    routinely names ARNs, account IDs, hostnames and schema objects (CWE-209).
    Truncation does not help — the sensitive part is usually at the front. Only
    the exception type is surfaced; log the full message at the call site.
    """
    return {"error": type(exc).__name__, **extra}


class TraceCollector:
    """Collects TraceStep entries as the pipeline progresses."""

    def __init__(self, on_record: OnRecordCallback | None = None) -> None:
        """Initialize an empty collector and start the wall-clock timer.

        Args:
            on_record: Optional async callback invoked for each recorded step,
                used by the SSE emitter for progressive delivery.
        """
        self._steps: list[TraceStep] = []
        self._start_time = time.perf_counter()
        self._on_record = on_record
        self._pending_tasks: list[asyncio.Task] = []

    def record(
        self,
        step: str,
        status: str,
        duration_ms: int,
        detail: str | dict | None = None,
        tool_used: str | None = None,
        parallel_group: str | None = None,
        wall_ms: int | None = None,
        graph_seed_mode: str | None = None,
        conformance_warnings: list[dict] | None = None,
        flagged_rows: list[int] | None = None,
        flagged_row_count: int | None = None,
        message: str | None = None,
    ) -> TraceStep:
        """Append a trace step and fire the on_record callback if configured.

        Args:
            step: Step identifier (see StepId).
            status: Step outcome (e.g. ``ok``, ``error``, ``skipped``).
            duration_ms: Step duration in milliseconds.
            detail: Optional human-readable detail or structured payload.
            tool_used: Optional name of the upstream tool exercised by the step.
            parallel_group: Optional group label for concurrent child steps.
            wall_ms: Optional wall-clock elapsed time for a parallel group.
            graph_seed_mode: Optional label for how the graph_traverse step
                obtained its seeds ('uri_hop' or 'keyword').
            conformance_warnings: Optional per-row SHACL conformance warnings
                attached to a ``shacl_validate`` step.
            flagged_rows: Optional positions of every flagged result row (capped),
                kept apart from the capped ``conformance_warnings``.
            flagged_row_count: Optional total of distinct flagged rows.
            message: Optional plain-language summary, returned to every caller,
                so it must never name a table, column, query or ontology term.

        Returns:
            The recorded step.
        """
        ts = TraceStep(
            step=step,
            status=status,
            duration_ms=duration_ms,
            detail=detail,
            message=message,
            tool_used=tool_used,
            parallel_group=parallel_group,
            wall_ms=wall_ms,
            graph_seed_mode=graph_seed_mode,
            conformance_warnings=conformance_warnings,
            flagged_rows=flagged_rows,
            flagged_row_count=flagged_row_count,
        )
        self._steps.append(ts)
        self._fire_callback(ts)
        return ts

    def add_dicts(self, steps: Sequence[dict]) -> None:
        """Ingest trace steps returned as dicts by downstream modules."""
        for s in steps:
            step = s.get("step", "unknown")
            status = s.get("status", "unknown")
            if not step or not status:
                continue
            ts = TraceStep(
                step=step,
                status=status,
                duration_ms=s.get("durationMs", 0),
                detail=s.get("detail"),
                message=s.get("message"),
                tool_used=s.get("toolUsed"),
                parallel_group=s.get("parallelGroup"),
                wall_ms=s.get("wallMs"),
                graph_seed_mode=s.get("graphSeedMode"),
                conformance_warnings=s.get("conformanceWarnings"),
                flagged_rows=s.get("flaggedRows"),
                flagged_row_count=s.get("flaggedRowCount"),
            )
            self._steps.append(ts)
            self._fire_callback(ts)

    def absorb(self, other: TraceCollector) -> None:
        """Append ``other``'s steps, in order, as if they had been recorded here.

        Each step fires this collector's ``on_record`` callback, so steps a
        compound part or task step recorded into its own unstreamed collector
        reach the client only when the caller absorbs them.
        """
        for ts in other.steps:
            self._steps.append(ts)
            self._fire_callback(ts)

    async def flush(self) -> None:
        """Await all pending on_record callback tasks.

        Call this before emitting a terminal event (e.g. done) to guarantee
        all step events have been sent to the client.
        """
        if not self._pending_tasks:
            return
        results = await asyncio.gather(*self._pending_tasks, return_exceptions=True)
        self._pending_tasks.clear()
        for r in results:
            if isinstance(r, Exception):
                logger.warning("trace_emit_failed", error=type(r).__name__, message=str(r))

    def discard(self) -> None:
        """Cancel pending on_record callback tasks without delivering them.

        Use on error paths where the trace steps recorded so far MUST NOT
        reach the client — chiefly, authorization denials (``AccessDeniedError``)
        where a T1_FIREWALL step's detail names the restricted tables in
        the deny reason. Calling ``flush()`` on that path emits those step
        events to the SSE stream before the 403 error event and lets any
        authenticated caller enumerate restricted table names.

        Best-effort: a task already executing may still complete, but tasks
        scheduled via ``loop.create_task`` do not run until the current
        coroutine yields, so record → raise → discard cancels before delivery.
        """
        for task in self._pending_tasks:
            if not task.done():
                task.cancel()
        self._pending_tasks.clear()

    def _fire_callback(self, ts: TraceStep) -> None:
        """Fire the on_record callback as a tracked background task."""
        if not self._on_record:
            return
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._safe_callback(ts))
            self._pending_tasks.append(task)
        except RuntimeError:
            # No running event loop — skip (e.g., called from sync test context)
            pass

    async def _safe_callback(self, ts: TraceStep) -> None:
        """Execute callback with exception safety."""
        try:
            await self._on_record(ts)  # type: ignore[misc]
        except Exception:
            logger.debug("trace_on_record_callback_failed", step=ts.step)

    @property
    def steps(self) -> list[TraceStep]:
        """Return a copy of the recorded steps (untruncated, for logging)."""
        return list(self._steps)

    @property
    def steps_serializable(self) -> list[dict]:
        """Return trace steps with detail values truncated for client responses.

        Use this when serializing traces into API responses. Logger calls
        should use ``.steps`` (untruncated) for CloudWatch.
        Truncation is handled by TraceStep's field_serializer (triggered by model_dump).
        """
        return [s.model_dump(by_alias=True, exclude_none=True) for s in self._steps]

    @property
    def total_ms(self) -> int:
        """Return elapsed milliseconds since the collector was created."""
        return int((time.perf_counter() - self._start_time) * 1000)
