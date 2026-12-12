# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Concurrency and bound of ``BaselineLexicalRetriever``'s engine cache (#1440).

``_get_engine`` runs on the retriever's thread pool, so two first requests for
the same (tenant, strategy) can arrive together. Each engine must be built once,
a failed build must not be cached, a slow build must not hold up other keys, and
the cache must stay within its bound.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from coa_common.constants import to_graphrag_tenant_id
from coa_serve.lexical import baseline_retriever
from coa_serve.lexical.strategies import RetrieverStrategy

from .lexical_helpers import make_baseline_retriever, make_strategy_spec

pytestmark = pytest.mark.unit

_NAMESPACE_A = "aaaaaaaa-1111-4222-8333-444444444444"
_NAMESPACE_B = "bbbbbbbb-2222-4333-8444-555555555555"
_NAMESPACE_C = "cccccccc-3333-4444-8555-666666666666"

# How long a test waits for a thread to reach a point or finish. Generous because
# the first ``_get_engine`` in a process imports graphrag-toolkit modules, which
# can take several seconds; a wait returns as soon as its condition holds.
_WAIT_S = 30.0
# How long a blocked build holds before giving up on its own. Longer than
# ``_WAIT_S`` so a request wrongly stuck behind a blocked build is still stuck
# when the test checks it; every test releases its builds well before this.
_HOLD_S = 120.0


@pytest.fixture(autouse=True)
def _stub_store_factories():
    """Stub the toolkit store factories ``_get_engine`` imports lazily."""
    with (
        patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory"),
        patch("graphrag_toolkit.lexical_graph.storage.VectorStoreFactory"),
    ):
        yield


class _BlockingBuild:
    """``build_engine`` stub that records each call and blocks until released."""

    def __init__(self, *, fail_first: bool = False) -> None:
        self.calls: list[str | None] = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self._fail_first = fail_first
        self._lock = threading.Lock()

    def __call__(self, graph_store, vector_store, *, tenant_id, filter_config=None):
        with self._lock:
            self.calls.append(tenant_id)
            first = len(self.calls) == 1
        self.entered.set()
        self.release.wait(_HOLD_S)
        if first and self._fail_first:
            raise RuntimeError("engine build failed")
        return object()


@contextmanager
def _signal_when_a_request_waits() -> Iterator[threading.Event]:
    """Yield an event set when a request starts waiting on another's build."""
    waiting = threading.Event()

    class _WatchedFuture(Future):
        def result(self, timeout=None):
            waiting.set()
            return super().result(timeout)

    with patch.object(baseline_retriever, "Future", _WatchedFuture):
        yield waiting


def _start(fn: Callable[[], object]) -> tuple[threading.Thread, dict[str, object]]:
    """Run ``fn`` on a daemon thread; its return value or exception lands in the dict."""
    outcome: dict[str, object] = {}

    def target() -> None:
        try:
            outcome["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - handed back to the test
            outcome["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, outcome


def test_concurrent_first_requests_build_one_engine():
    """The reproduction in #1440: two threads, same namespace and strategy, a
    build that takes time. The build runs once and both callers get its engine."""
    build = _BlockingBuild()
    spec = make_strategy_spec(build_engine=build)
    retriever = make_baseline_retriever(strategy=spec)

    first, first_outcome = _start(lambda: retriever._get_engine(_NAMESPACE_A, spec))
    assert build.entered.wait(_WAIT_S)
    second, second_outcome = _start(lambda: retriever._get_engine(_NAMESPACE_A, spec))
    # Give the second request time to reach the build if nothing holds it back.
    time.sleep(0.2)
    build.release.set()
    first.join(_WAIT_S)
    second.join(_WAIT_S)

    assert not first.is_alive() and not second.is_alive()
    assert build.calls == [to_graphrag_tenant_id(_NAMESPACE_A)]
    assert first_outcome["value"] is second_outcome["value"]
    assert retriever._engines[(to_graphrag_tenant_id(_NAMESPACE_A), spec.name)].engine is first_outcome["value"]


def test_slow_build_does_not_hold_up_another_key():
    """A build in progress for one (tenant, strategy) does not block a request
    for a different key. The old cache had no lock, so this also passed before
    #1440; it guards the fix against holding the cache lock during a build."""
    slow = _BlockingBuild()
    slow_spec = make_strategy_spec(RetrieverStrategy.CHUNK_BASED_SEMANTIC, build_engine=slow)
    fast_engine = object()
    fast_spec = make_strategy_spec(
        RetrieverStrategy.TRAVERSAL,
        build_engine=lambda graph_store, vector_store, *, tenant_id, filter_config=None: fast_engine,
    )
    retriever = make_baseline_retriever(strategy=slow_spec)

    slow_thread, _ = _start(lambda: retriever._get_engine(_NAMESPACE_A, slow_spec))
    try:
        assert slow.entered.wait(_WAIT_S)
        fast_thread, fast_outcome = _start(lambda: retriever._get_engine(_NAMESPACE_A, fast_spec))
        fast_thread.join(_WAIT_S)

        assert not fast_thread.is_alive(), "request for another key waited on a slow build"
        assert fast_outcome["value"] is fast_engine
        assert slow_thread.is_alive()
    finally:
        slow.release.set()
        slow_thread.join(_WAIT_S)


def test_request_waiting_on_a_stalled_build_times_out_and_the_build_still_lands():
    """A request waiting on another request's build gives up after the
    retriever's timeout instead of holding its worker thread for as long as the
    build takes, and the build still caches its engine when it finishes."""
    build = _BlockingBuild()
    spec = make_strategy_spec(build_engine=build)
    retriever = make_baseline_retriever(strategy=spec, timeout_s=0.2)

    first, first_outcome = _start(lambda: retriever._get_engine(_NAMESPACE_A, spec))
    try:
        assert build.entered.wait(_WAIT_S)
        with pytest.raises(TimeoutError):
            retriever._get_engine(_NAMESPACE_A, spec)
        assert first.is_alive()
    finally:
        build.release.set()
        first.join(_WAIT_S)

    assert not first.is_alive()
    assert retriever._get_engine(_NAMESPACE_A, spec) is first_outcome["value"]
    assert len(build.calls) == 1


def test_failed_build_is_not_cached():
    """A build that raises leaves nothing in the cache; the next call builds again."""
    engine = object()
    attempts: list[str | None] = []

    def flaky_build(graph_store, vector_store, *, tenant_id, filter_config=None):
        attempts.append(tenant_id)
        if len(attempts) == 1:
            raise RuntimeError("engine build failed")
        return engine

    spec = make_strategy_spec(build_engine=flaky_build)
    retriever = make_baseline_retriever(strategy=spec)

    with pytest.raises(RuntimeError, match="engine build failed"):
        retriever._get_engine(_NAMESPACE_A, spec)
    assert len(retriever._engines) == 0

    assert retriever._get_engine(_NAMESPACE_A, spec) is engine
    assert len(attempts) == 2


def test_request_waiting_on_a_failed_build_gets_the_error_and_a_later_call_retries():
    """A request that waited on a build that then failed gets that build's error
    instead of hanging, and the failure is not cached for the next request."""
    build = _BlockingBuild(fail_first=True)
    spec = make_strategy_spec(build_engine=build)
    retriever = make_baseline_retriever(strategy=spec)

    with _signal_when_a_request_waits() as waiting:
        first, first_outcome = _start(lambda: retriever._get_engine(_NAMESPACE_A, spec))
        assert build.entered.wait(_WAIT_S)
        second, second_outcome = _start(lambda: retriever._get_engine(_NAMESPACE_A, spec))
        # Fail the build only once the second request is waiting on it.
        assert waiting.wait(_WAIT_S)
        build.release.set()
        first.join(_WAIT_S)
        second.join(_WAIT_S)

    assert not first.is_alive() and not second.is_alive()
    assert isinstance(first_outcome["error"], RuntimeError)
    assert isinstance(second_outcome["error"], RuntimeError)
    assert len(build.calls) == 1

    engine = retriever._get_engine(_NAMESPACE_A, spec)
    assert len(build.calls) == 2
    assert retriever._engines[(to_graphrag_tenant_id(_NAMESPACE_A), spec.name)].engine is engine


def test_cache_drops_the_least_recently_used_engine_beyond_its_bound():
    """The cache keeps at most ``_ENGINE_CACHE_MAX_ENTRIES`` engines and drops the
    least recently used one; a dropped key is built again on its next request."""
    built: list[str | None] = []

    def build(graph_store, vector_store, *, tenant_id, filter_config=None):
        built.append(tenant_id)
        return object()

    spec = make_strategy_spec(build_engine=build)
    retriever = make_baseline_retriever(strategy=spec)
    tenant_a, tenant_b, tenant_c = (to_graphrag_tenant_id(ns) for ns in (_NAMESPACE_A, _NAMESPACE_B, _NAMESPACE_C))

    with patch.object(baseline_retriever, "_ENGINE_CACHE_MAX_ENTRIES", 2):
        engine_a = retriever._get_engine(_NAMESPACE_A, spec)
        engine_b = retriever._get_engine(_NAMESPACE_B, spec)
        # A cache hit makes A the most recently used, so B is the one dropped.
        assert retriever._get_engine(_NAMESPACE_A, spec) is engine_a
        retriever._get_engine(_NAMESPACE_C, spec)

        assert len(retriever._engines) == 2
        assert (tenant_b, spec.name) not in retriever._engines
        assert retriever._get_engine(_NAMESPACE_A, spec) is engine_a
        assert retriever._get_engine(_NAMESPACE_B, spec) is not engine_b

    assert built == [tenant_a, tenant_b, tenant_c, tenant_b]
    assert len(retriever._engines) == 2


def test_changed_view_rebuilds_on_the_same_stores_in_one_entry():
    """A request under another committed-run view replaces the key's engine,
    built on the cached stores, instead of adding a second cache entry."""
    stores: list[tuple[object, object]] = []

    def build(graph_store, vector_store, *, tenant_id, filter_config=None):
        stores.append((graph_store, vector_store))
        return object()

    spec = make_strategy_spec(build_engine=build)
    retriever = make_baseline_retriever(strategy=spec)
    view_1 = SimpleNamespace(fingerprint="v1", summary=dict)
    view_2 = SimpleNamespace(fingerprint="v2", summary=dict)

    with (
        patch("coa_serve.lexical.run_filter.filter_config_for", return_value=None),
        patch("graphrag_toolkit.lexical_graph.storage.GraphStoreFactory") as graph_factory,
    ):
        graph_factory.for_graph_store.side_effect = lambda uri: object()
        engine_1 = retriever._get_engine(_NAMESPACE_A, spec, view_1)
        assert retriever._get_engine(_NAMESPACE_A, spec, view_1) is engine_1
        engine_2 = retriever._get_engine(_NAMESPACE_A, spec, view_2)

    assert engine_2 is not engine_1
    assert graph_factory.for_graph_store.call_count == 1
    assert len(stores) == 2 and stores[0][0] is stores[1][0]
    assert len(retriever._engines) == 1
    assert retriever._engines[(to_graphrag_tenant_id(_NAMESPACE_A), spec.name)].engine is engine_2
