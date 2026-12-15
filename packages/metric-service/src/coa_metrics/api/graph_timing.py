# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Where one graph EvaluateMetrics/CompileMetrics call spends its time, logged as one INFO line.

``begin`` opens a :class:`CallTiming` for the call (a context variable, so the code between the handler and the graph
engine adds to it without being handed it); ``phase`` times a block into a named part; ``timed_engine`` wraps the
graph source's executor so the Neptune calls are summed and counted; ``finish`` logs ``graph_evaluate_timing`` once,
and only for a call that took the graph route. Outside a ``begin`` every helper is a no-op, so no caller needs a guard.

The parts (milliseconds, whole call ``total_ms``):

- ``authorize_ms`` - the caller's grant (``metric_grant.for_caller``);
- ``catalog_load_ms`` - the one read of the namespace's governed catalog;
- ``source_ms`` - the registered graph source: its registry read and the catalog files written for the engine;
- ``engine_ms`` - the graph engine's own call, and inside it ``neptune_ms`` over ``neptune_calls`` executor calls;
  ``compile_guard_ms`` is the rest (compiling, the query guard, row handling): the engine does not report them apart;
- ``decode_ms`` - turning the engine's answer into the wire answer.

The line names the namespace and counts and times only: no query text, no segment or member names.
"""

from __future__ import annotations

import threading
import time
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

EVENT = "graph_evaluate_timing"


@dataclass
class CallTiming:
    """One call's parts, in milliseconds, filled in as the call runs."""

    surface: str
    namespace: str
    started: float = field(default_factory=time.perf_counter)
    parts: dict[str, float] = field(default_factory=dict)
    neptune_calls: int = 0
    graph: bool = False  # the call took the graph route: only such a call logs
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)  # the engine may call from a worker thread

    def add(self, name: str, seconds: float) -> None:
        """Add ``seconds`` to part ``name``."""
        with self.lock:
            self.parts[name] = self.parts.get(name, 0.0) + seconds * 1000.0

    def count_neptune_call(self) -> None:
        """Count one executor call."""
        with self.lock:
            self.neptune_calls += 1


_current: ContextVar[CallTiming | None] = ContextVar("graph_call_timing", default=None)


def begin(surface: str, namespace: str) -> tuple[CallTiming, Any]:
    """Open the timing of one call; hand the result back to :func:`finish`."""
    timing = CallTiming(surface, namespace)
    return timing, _current.set(timing)


def mark_graph() -> None:
    """Record that the call took the graph route, so it logs its timing."""
    timing = _current.get()
    if timing is not None:
        timing.graph = True


@contextmanager
def phase(name: str) -> Iterator[None]:
    """Time the block into part ``name`` (parts of the same name add up)."""
    timing = _current.get()
    if timing is None:
        yield
        return
    began = time.perf_counter()
    try:
        yield
    finally:
        timing.add(name, time.perf_counter() - began)


class _TimedEngine:
    """The graph source's executor, its ``select`` calls summed into the call's ``neptune`` part and counted."""

    def __init__(self, engine: Any, timing: CallTiming) -> None:
        self._engine = engine
        self._timing = timing

    def __getattr__(self, name: str) -> Any:
        return getattr(self._engine, name)

    def select(self, *args: Any, **kwargs: Any) -> Any:
        """The wrapped engine's ``select``, timed."""
        began = time.perf_counter()
        try:
            return self._engine.select(*args, **kwargs)
        finally:
            self._timing.add("neptune", time.perf_counter() - began)
            self._timing.count_neptune_call()


def timed_engine(engine: Any) -> Any:
    """``engine`` with its calls timed into the open call timing; ``engine`` itself when none is open (or is None)."""
    timing = _current.get()
    return engine if timing is None or engine is None else _TimedEngine(engine, timing)


def finish(opened: tuple[CallTiming, Any], status: int | None) -> None:
    """Close the call's timing and, for a graph call, log it once at INFO."""
    timing, token = opened
    _current.reset(token)
    if not timing.graph:
        return
    parts = timing.parts
    engine = parts.get("engine", 0.0)
    neptune = parts.get("neptune", 0.0)

    def ms(value: float) -> float:
        return round(value, 1)

    try:  # a log line must never replace the response the call computed
        logger.info(
            EVENT,
            surface=timing.surface,
            namespace=timing.namespace,
            status=status,
            authorize_ms=ms(parts.get("authorize", 0.0)),
            catalog_load_ms=ms(parts.get("catalog_load", 0.0)),
            source_ms=ms(parts.get("source", 0.0)),
            engine_ms=ms(engine),
            compile_guard_ms=ms(max(0.0, engine - neptune)),
            neptune_ms=ms(neptune),
            neptune_calls=timing.neptune_calls,
            decode_ms=ms(parts.get("decode", 0.0)),
            total_ms=ms((time.perf_counter() - timing.started) * 1000.0),
        )
    except Exception as exc:  # logging boundary
        warnings.warn(f"{EVENT} not logged: {type(exc).__name__}", stacklevel=2)


__all__ = ["EVENT", "CallTiming", "begin", "finish", "mark_graph", "phase", "timed_engine"]
