# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A non-blocking per-process cap on running validation jobs."""

import time
from threading import Lock


class JobSlots:
    """Admit at most ``limit`` jobs at once and remember when each one started.

    A request takes a slot with ``try_acquire`` before it creates its job and
    is refused when none is free. The worker gives the slot back with
    ``release`` when the job ends. The start times let a refusal report how long
    the oldest job has held its slot, which tells an operator whether the pool
    is busy or held by a job that is not finishing.
    """

    def __init__(self, limit: int) -> None:
        """Create an empty pool.

        Args:
            limit: The number of jobs that may hold a slot at once.
        """
        self.limit = limit
        self._lock = Lock()
        self._started: dict[str, float] = {}

    def try_acquire(self, job_id: str) -> bool:
        """Take a slot for ``job_id`` without waiting.

        Args:
            job_id: The job that will hold the slot.

        Returns:
            ``True`` when a slot was free and is now held by ``job_id``.
        """
        with self._lock:
            if len(self._started) >= self.limit:
                return False
            self._started[job_id] = time.monotonic()
            return True

    def release(self, job_id: str) -> None:
        """Give back the slot held by ``job_id``.

        Args:
            job_id: A job that holds a slot.

        Raises:
            KeyError: When ``job_id`` holds no slot. A release without a
                matching acquire is a bug, so it is not ignored.
        """
        with self._lock:
            del self._started[job_id]

    def in_use(self) -> int:
        """Return the number of slots held now."""
        with self._lock:
            return len(self._started)

    def oldest_age_seconds(self) -> float:
        """Return how long the oldest job has held its slot, or 0 when none does."""
        with self._lock:
            if not self._started:
                return 0.0
            return time.monotonic() - min(self._started.values())
