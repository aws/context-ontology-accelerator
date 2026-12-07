# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Request deadline shared by synchronous read workers and their paginated transports."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_read_budget: ContextVar[Callable[[], float] | None] = ContextVar("request_read_budget", default=None)


@contextmanager
def read_deadline(remaining_s: Callable[[], float]) -> Iterator[None]:
    """Carry a request's remaining time through each read performed by its worker."""
    token = _read_budget.set(remaining_s)
    try:
        yield
    finally:
        _read_budget.reset(token)


def check_read_deadline() -> float | None:
    """Return the active budget, raising before another read starts after expiry."""
    clock = _read_budget.get()
    if clock is None:
        return None
    remaining = clock()
    if remaining <= 0:
        raise TimeoutError("request read deadline exhausted")
    return remaining
