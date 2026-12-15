# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Where one ``match`` call spent its time: the deterministic reading, and the model call when one was made.

The matcher contract returns a call or a decline, nothing about time. A caller that wants the split (the governed
route's trace) opens a :class:`MatchTiming` with :func:`measuring`; each matcher mode that runs inside it adds its own
part, so the cascade needs no knowledge of it and a matcher run outside any ``measuring`` block records nothing.
"""

from __future__ import annotations

import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class MatchTiming:
    """What ran during one ``match``: the deterministic reading, the model matcher, and the model call itself."""

    spacy_ms: int | None = None  # None: the deterministic matcher did not run
    llm_matcher_ran: bool = False  # the model matcher was asked (it may still decline before calling the model)
    # The model call alone (prompt, Bedrock, parse); None: the model was not called. It is set, with the time spent,
    # when the call raised too (a throttled or failed call was still made), so ``model_called`` is true then.
    llm_ms: int | None = None
    # How many entities the model call read at once (1 when it read this entity alone); 0 when no call was made.
    model_entities: int = 0

    @property
    def model_called(self) -> bool:
        """Whether a model call was made."""
        return self.llm_ms is not None

    def matcher(self) -> str:
        """The mode that read the question: ``spacy``, ``llm``, or ``cascade→llm`` (spaCy declined, the model read)."""
        if self.llm_matcher_ran and self.spacy_ms is not None:
            return "cascade→llm"
        return "llm" if self.llm_matcher_ran else "spacy"


# The timings the matchers running now add to: one per entity being read, several while one model call reads them all.
_current: ContextVar[tuple[MatchTiming, ...]] = ContextVar("tier1_match_timing", default=())


@contextmanager
def measuring(timing: MatchTiming | None = None) -> Iterator[MatchTiming]:
    """Open ``timing`` (a new :class:`MatchTiming` when None) for the matchers run inside this block to add to."""
    timing = timing if timing is not None else MatchTiming()
    with measuring_each((timing,)):
        yield timing


@contextmanager
def measuring_each(timings: Sequence[MatchTiming]) -> Iterator[None]:
    """Add what runs inside this block to every one of ``timings``: one model call that reads several entities."""
    token = _current.set(tuple(timings))
    try:
        yield
    finally:
        _current.reset(token)


def elapsed_ms(started: float) -> int:
    """Whole milliseconds since ``started`` (a ``time.perf_counter()`` reading)."""
    return int((time.perf_counter() - started) * 1000)


def note_spacy(started: float) -> None:
    """Record the deterministic matcher's time, when a ``measuring`` block is open."""
    spent = elapsed_ms(started)
    for timing in _current.get():
        timing.spacy_ms = (timing.spacy_ms or 0) + spent


def note_llm_matcher() -> None:
    """Record that the model matcher was asked, when a ``measuring`` block is open."""
    for timing in _current.get():
        timing.llm_matcher_ran = True


def note_model_call(started: float) -> None:
    """Record the model call's time, when a ``measuring`` block is open."""
    spent, readers = elapsed_ms(started), _current.get()
    for timing in readers:
        timing.llm_ms = (timing.llm_ms or 0) + spent
        timing.model_entities = max(timing.model_entities, len(readers))


__all__ = [
    "MatchTiming",
    "elapsed_ms",
    "measuring",
    "measuring_each",
    "note_llm_matcher",
    "note_model_call",
    "note_spacy",
]
