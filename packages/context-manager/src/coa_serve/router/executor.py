# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Run a compound question's parts, or one task-plan layer, at the same time.

``run_parallel`` runs every leg through the ``run_leg`` callable the wiring step
binds to ``resolve(leg.text, namespace, nested=True)`` as the original principal,
so each leg gets its own preflight, searches, plan and authorization. Legs are
isolated: a leg that raises, or is still running at the deadline, becomes a
failed outcome and the other legs still answer. The outcomes keep the legs'
order. The task orchestrator reuses this for each layer of a task plan; a leg
that needs an earlier layer's answer gets it through its own text (bound before
the layer runs), since legs within one call never see each other's results.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum

import structlog

from ..deadline import Deadline

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Leg:
    """One part to run: its id (for ``sub_answers`` and the route log) and its question text."""

    id: str
    text: str


class LegStatus(StrEnum):
    """How a leg ended."""

    OK = "ok"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    # Set by the task orchestrator for a sub-question it did not run because a
    # sub-question it depends on gave no answer it could use (none, or nothing to
    # bind for a ``{sqN}`` placeholder); run_parallel never returns it.
    SKIPPED = "skipped"


@dataclass(frozen=True)
class LegOutcome[T]:
    """A leg and what it produced: a result, or why it has none.

    ``error`` is the exception's type name only. The message can carry query or
    data text, so it is neither kept nor logged: only the leg id and the type name
    are logged.
    """

    leg: Leg
    status: LegStatus
    result: T | None = None
    error: str = ""

    def __post_init__(self) -> None:
        """Reject an outcome whose status disagrees with its result or error."""
        if (self.status is LegStatus.OK) != (self.result is not None):
            raise ValueError("an ok leg has a result and any other leg has none")
        if self.status is not LegStatus.FAILED and self.error:
            raise ValueError("only a failed leg has an error type")


async def run_parallel[T](
    legs: Sequence[Leg],
    run_leg: Callable[[Leg], Awaitable[T]],
    *,
    deadline: Deadline,
) -> list[LegOutcome[T]]:
    """Run every leg concurrently and return one outcome per leg, in the legs' order.

    Never raises for a leg's failure: a leg that raises an ``Exception`` is
    ``FAILED`` and a leg still running when ``deadline`` runs out is cancelled and
    ``TIMED_OUT``. A ``TimeoutError`` the leg raises itself (a slow client) is a
    failure, not the deadline. Cancellation and ``BaseException`` (for example
    ``KeyboardInterrupt``) are not caught: when the caller is cancelled or one leg
    raises one, every leg still running is cancelled before it propagates, so no
    leg keeps spending budget. Leg ids must be unique: they name the parts in
    ``sub_answers``.
    """
    ids = [leg.id for leg in legs]
    if len(set(ids)) != len(ids):
        raise ValueError("leg ids must be unique")
    timeout = max(0.0, deadline.remaining_s())
    tasks = [asyncio.ensure_future(_run_one(leg, run_leg, timeout)) for leg in legs]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _run_one[T](leg: Leg, run_leg: Callable[[Leg], Awaitable[T]], timeout: float) -> LegOutcome[T]:
    budget = asyncio.timeout(timeout)
    try:
        async with budget:
            result = await run_leg(leg)
    except Exception as exc:  # noqa: BLE001 — one leg failing must not fail the others
        if isinstance(exc, TimeoutError) and budget.expired():
            logger.warning("parallel_leg_timed_out", leg_id=leg.id, timeout_s=timeout)
            return LegOutcome(leg=leg, status=LegStatus.TIMED_OUT)
        logger.warning("parallel_leg_failed", leg_id=leg.id, error_type=type(exc).__name__)
        return LegOutcome(leg=leg, status=LegStatus.FAILED, error=type(exc).__name__)
    return LegOutcome(leg=leg, status=LegStatus.OK, result=result)
