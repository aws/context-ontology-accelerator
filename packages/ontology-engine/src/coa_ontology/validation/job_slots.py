# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A non-blocking per-process cap on running validation jobs."""

import logging
import time
from threading import Lock

from coa_common.settings import env_count

_log = logging.getLogger(__name__)

# Upper bound on a configured pool size: a typo (40 for 4) must not admit more
# validation jobs, each with its own HermiT JVM, than a task can hold (#1262).
_MAX_JOB_LIMIT = 16


def limit_from_env(name: str, default: int) -> int:
    """Read a pool size from the environment variable ``name``.

    Returns:
        A whole number from 1 to 16, otherwise ``default``. A rejected value is
        logged, never raised, so a typo cannot stop the engine from starting.
    """
    value = env_count(name, default)
    if not 1 <= value <= _MAX_JOB_LIMIT:
        _log.warning(
            "job_limit_rejected setting=%s value=%d allowed=1..%d using=%d", name, value, _MAX_JOB_LIMIT, default
        )
        return default
    return value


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
