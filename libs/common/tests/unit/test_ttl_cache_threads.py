# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""TtlLruCache shared across threads (the SHACL validation workers share it)."""

from __future__ import annotations

import threading

import pytest
from coa_common.ttl_cache import TtlLruCache

pytestmark = pytest.mark.unit


def test_two_threads_reading_the_same_expired_entry_do_not_raise():
    """Both readers see the stale entry; without the lock the second delete raised KeyError."""
    first_in_clock = threading.Event()
    second_started = threading.Event()
    calls = {"n": 0}

    def clock() -> float:
        calls["n"] += 1
        if calls["n"] == 1:
            return 0.0  # the set()
        if calls["n"] == 2:
            # First reader has the entry. Wait until the second reader has it too
            # (it reaches the clock), which only happens without the lock; with
            # the lock the wait times out and the readers run one after the other.
            first_in_clock.set()
            second_started.wait(1)
        elif calls["n"] == 3:
            second_started.set()
        return 1000.0  # expired for everyone

    cache = TtlLruCache[str, str](ttl_s=1.0, max_size=4, time_fn=clock)
    cache.set("k", "v")
    errors: list[str] = []
    results: list[str | None] = []

    def read() -> None:
        try:
            results.append(cache.get("k"))
        except Exception as e:  # noqa: BLE001 — the race surfaced as KeyError
            errors.append(type(e).__name__)

    first = threading.Thread(target=read)
    first.start()
    assert first_in_clock.wait(2)
    second = threading.Thread(target=read)
    second.start()
    first.join(5)
    second.join(5)
    assert errors == []
    assert results == [None, None]
    assert len(cache) == 0


def test_on_evict_may_use_the_cache():
    cache: TtlLruCache[str, int]
    seen: list[int] = []

    def on_evict(value: int) -> None:
        seen.append(value)
        cache.get("b")  # would deadlock if called under the lock

    cache = TtlLruCache[str, int](ttl_s=100, max_size=1, on_evict=on_evict)
    cache.set("a", 1)
    cache.set("b", 2)
    assert seen == [1]
