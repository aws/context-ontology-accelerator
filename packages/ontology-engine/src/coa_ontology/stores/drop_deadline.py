# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A deadline for an ontology delete's graph drop.

A graph store cannot check who asks for a drop, so a delete fences its own by time: it refreshes its namespace lock,
then sends the drop only before a deadline well inside the lock's stale threshold. A delete whose lock was taken over
(only once that threshold passed after its last refresh) can no longer send it. The graph stores call
:func:`check_drop_deadline` before each attempt of a SPARQL update or an openCypher query, so within
:func:`drop_deadline` every one of those is refused once the deadline has passed, not only the drop; outside it there
is no deadline.
"""

from __future__ import annotations

import contextlib
import contextvars
import time
from collections.abc import Iterator

_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("drop_deadline", default=None)


class DropDeadlinePassed(Exception):
    """A graph drop came after the deadline :func:`drop_deadline` set, so it was not sent."""


def drop_clock() -> float:
    """The clock drop deadlines are set and checked on (seconds since the epoch)."""
    return time.time()


@contextlib.contextmanager
def drop_deadline(deadline: float) -> Iterator[None]:
    """Within the block, the graph stores send a SPARQL update or an openCypher query only before ``deadline``.

    ``deadline`` is :func:`drop_clock` time.
    """
    token = _DEADLINE.set(deadline)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def check_drop_deadline() -> None:
    """Raise :class:`DropDeadlinePassed` when the deadline of the enclosing :func:`drop_deadline` has passed."""
    deadline = _DEADLINE.get()
    if deadline is not None and drop_clock() > deadline:
        raise DropDeadlinePassed
