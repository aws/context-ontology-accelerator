# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""TtlLruCache.peek: a read that neither touches the LRU order nor drops an expired entry."""

from __future__ import annotations

import pytest
from coa_common.ttl_cache import TtlLruCache

pytestmark = pytest.mark.unit


def test_peek_absent_key_returns_none():
    assert TtlLruCache[str, int](ttl_s=10, max_size=2).peek("a") is None


def test_peek_fresh_entry_returns_value_without_touching_lru_order():
    cache = TtlLruCache[str, int](ttl_s=10, max_size=2)
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.peek("a") == 1  # no LRU touch: "a" stays the eviction candidate
    cache.set("c", 3)
    assert cache.get("a") is None
    assert cache.get("b") == 2


def test_peek_expired_entry_returns_none_and_keeps_the_entry_for_get_to_evict():
    now = [0.0]
    evicted: list[int] = []
    cache = TtlLruCache[str, int](ttl_s=5, max_size=2, time_fn=lambda: now[0], on_evict=evicted.append)
    cache.set("a", 1)
    now[0] = 6.0
    assert cache.peek("a") is None
    assert evicted == [] and len(cache) == 1
    assert cache.get("a") is None
    assert evicted == [1] and len(cache) == 0
