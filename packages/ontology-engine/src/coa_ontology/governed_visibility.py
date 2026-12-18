# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Whether the namespace's governed metrics are hidden from this request, per the API proxy's marker.

The proxy sets ``X-Coa-Governed-Metrics: hidden`` for a caller whose grant declares ``allowedMetrics``, and never
forwards a client's copy, so the mark can be trusted.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager

HEADER = "X-Coa-Governed-Metrics"
HIDDEN = "hidden"

_hidden: contextvars.ContextVar[bool] = contextvars.ContextVar("governed_metrics_hidden", default=False)


def hidden() -> bool:
    """Whether the governed metrics are hidden from this request."""
    return _hidden.get()


def visible_metrics[T](metrics: list[T]) -> tuple[list[T], bool]:
    """The governed metrics a response may list, and whether it left any out.

    A caller who may not see the governed metrics learns that a change would break some, not which or how many,
    as a write a hidden dependent blocks says only that it is in use.
    """
    return ([], bool(metrics)) if hidden() else (metrics, False)


def withheld(written_hidden: object) -> bool:
    """Whether this request may not read what a designer assistant turn wrote, by that turn's mark.

    A request that hides the governed metrics reads only what a turn that hid them too wrote (``written_hidden`` is
    True); anything else may name them, a record from before turns were marked included.
    """
    return hidden() and written_hidden is not True


@contextmanager
def marked(value: str | None) -> Iterator[None]:
    """Hide the governed metrics while the block runs when ``value`` is the hidden mark."""
    token = _hidden.set(value == HIDDEN)
    try:
        yield
    finally:
        _hidden.reset(token)
