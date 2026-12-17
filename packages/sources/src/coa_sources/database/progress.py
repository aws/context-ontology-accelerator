# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Progress logging for long discovery phases, with the Lambda's remaining time.

Discovery runs inside one Lambda invocation with a hard 900 s ceiling. When it is
killed at that ceiling, nothing after the kill is logged, so the only record of
where the time went is what was logged before it. ``PhaseProgress`` writes a line
every ``every`` items with done/total, elapsed seconds and, when the handler has
registered one, the Lambda's remaining seconds.

The remaining-time source is process-wide (one invocation runs at a time in a
Lambda container) and is set by the handler from
``context.get_remaining_time_in_millis``; outside Lambda it is unset and the
lines show ``remaining_s=None``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

_remaining_ms: Callable[[], int] | None = None

DEFAULT_EVERY = 500


def set_remaining_time_source(fn: Callable[[], int] | None) -> None:
    """Register (or clear, with ``None``) the callable returning remaining ms."""
    global _remaining_ms
    _remaining_ms = fn


def remaining_s() -> float | None:
    """Seconds left in the current invocation, or ``None`` when unknown."""
    if _remaining_ms is None:
        return None
    try:
        return round(_remaining_ms() / 1000, 1)
    except Exception:  # noqa: BLE001 - progress logging must never break the scan
        return None


class PhaseProgress:
    """Logs ``<phase> progress: done/total`` every ``every`` items, plus a start line.

    Not thread-safe by design: call ``advance`` from the thread that collects
    results (the ``as_completed`` loop), not from the worker threads.
    """

    def __init__(
        self,
        logger: logging.Logger,
        phase: str,
        total: int,
        *,
        every: int = DEFAULT_EVERY,
    ) -> None:
        """Start timing ``phase`` over ``total`` items and log the start line."""
        self._logger = logger
        self._phase = phase
        self._total = total
        self._every = max(1, every)
        self._done = 0
        self._start = time.monotonic()
        self._logger.info(
            "%s starting: total=%d remaining_s=%s",
            phase,
            total,
            remaining_s(),
        )

    @property
    def elapsed_s(self) -> float:
        """Seconds since the phase started."""
        return round(time.monotonic() - self._start, 1)

    def advance(self) -> None:
        """Count one finished item; log when it reaches a multiple of ``every``."""
        self._done += 1
        if self._done % self._every == 0:
            self._logger.info(
                "%s progress: done=%d total=%d elapsed_s=%s remaining_s=%s",
                self._phase,
                self._done,
                self._total,
                self.elapsed_s,
                remaining_s(),
            )
