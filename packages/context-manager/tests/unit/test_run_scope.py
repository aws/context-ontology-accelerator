# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The request's committed-run view: one read per request, shared by every reader."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_common.run_visibility import RunVisibility, VisibilityStatus, build_run_visibility
from coa_serve.run_scope import bind_run_scope, request_run_visibility, require_run_scope, unbind_run_scope
from structlog.testing import capture_logs

pytestmark = pytest.mark.unit

NS = "550e8400-e29b-41d4-a716-446655440000"
SRC = "4c3e4ba1-6a0f-4a49-8d52-abd6b42e2b22"
RUN = "11111111-1111-4111-8111-111111111111"
VIEW = build_run_visibility(
    [{"SK": f"SRC#{SRC}", "sourceId": SRC, "sourceType": "DOCUMENTS", "status": "COMPLETED", "committedRunId": RUN}]
)


@pytest.fixture(autouse=True)
def _no_scope_left_behind():
    unbind_run_scope()
    require_run_scope(False)
    yield
    unbind_run_scope()
    require_run_scope(False)


class _Reader:
    """A view reader that counts reads and can be held until released."""

    def __init__(self, view: RunVisibility | Exception = VIEW) -> None:
        self.view = view
        self.calls: list[str] = []
        self.release = asyncio.Event()
        self.release.set()

    async def __call__(self, namespace: str) -> RunVisibility:
        self.calls.append(namespace)
        await self.release.wait()
        if isinstance(self.view, Exception):
            raise self.view
        return self.view


async def test_request_run_visibility_no_scope_reads_unfiltered() -> None:
    assert await request_run_visibility(NS) is None


async def test_request_run_visibility_required_scope_missing_is_unavailable_and_counted() -> None:
    require_run_scope(True)

    with patch("coa_serve.run_scope.emit_metric") as metric:
        view = await request_run_visibility(NS)

    assert view is not None and view.status is VisibilityStatus.UNAVAILABLE
    metric.assert_called_once_with("COA/Serve", "SourceInventoryUnavailable", 1, "Count")


async def test_request_run_visibility_concurrent_readers_share_one_read() -> None:
    reader = _Reader()
    reader.release.clear()
    bind_run_scope(NS, reader)

    pending = [asyncio.ensure_future(request_run_visibility(NS)) for _ in range(5)]
    await asyncio.sleep(0)
    reader.release.set()
    views = await asyncio.gather(*pending)

    assert reader.calls == [NS]
    assert all(view is VIEW for view in views)


async def test_request_run_visibility_task_spawned_after_binding_sees_the_scope() -> None:
    bind_run_scope(NS, _Reader())

    assert await asyncio.create_task(request_run_visibility(NS)) is VIEW


async def test_request_run_visibility_other_namespace_is_unavailable_without_a_read() -> None:
    reader = _Reader()
    bind_run_scope(NS, reader)

    view = await request_run_visibility("0d0e8f3a-1b2c-4d5e-8f90-a1b2c3d4e5f6")

    assert view is not None and view.status is VisibilityStatus.UNAVAILABLE
    assert reader.calls == []


async def test_request_run_visibility_failed_read_stays_unavailable_and_is_counted_once() -> None:
    reader = _Reader(RuntimeError("boom"))
    bind_run_scope(NS, reader)

    with patch("coa_serve.run_scope.emit_metric") as metric:
        first = await request_run_visibility(NS)
        second = await request_run_visibility(NS)

    assert first is second and first.status is VisibilityStatus.UNAVAILABLE
    assert "RuntimeError" in first.reason and "boom" not in first.reason
    assert reader.calls == [NS]
    metric.assert_called_once_with("COA/Serve", "SourceInventoryUnavailable", 1, "Count")


async def test_request_run_visibility_reader_error_is_logged_with_its_cause() -> None:
    error = TypeError("wrong table object")
    bind_run_scope(NS, _Reader(error))

    with capture_logs() as logs, patch("coa_serve.run_scope.emit_metric"):
        view = await request_run_visibility(NS)

    assert view is not None and view.status is VisibilityStatus.UNAVAILABLE
    (failed,) = [entry for entry in logs if entry["event"] == "run_visibility_reader_failed"]
    assert failed["log_level"] == "error" and failed["namespace"] == NS and failed["exc_info"] is error


async def test_request_run_visibility_available_view_is_not_counted() -> None:
    bind_run_scope(NS, _Reader())

    with patch("coa_serve.run_scope.emit_metric") as metric:
        await request_run_visibility(NS)

    metric.assert_not_called()


# ── the entrypoint binds it ──────────────────────────────────────────


async def _invoke(payload: dict[str, Any]) -> list[Any]:
    from coa_serve.main import invoke

    return [item async for item in invoke(payload, None)]


def _registry(*, available: bool, view: RunVisibility = VIEW) -> MagicMock:
    registry = MagicMock()
    registry.available = available
    registry.namespace_exists = AsyncMock(return_value=True)
    registry.namespaces_configured = True
    registry.namespace_language = AsyncMock(return_value=None)
    registry.run_visibility = AsyncMock(return_value=view)
    return registry


@pytest.fixture
def _entrypoint(monkeypatch):
    import coa_serve.main as main_mod

    monkeypatch.setattr(main_mod, "_ensure_initialized", AsyncMock(return_value=None))
    monkeypatch.setattr(main_mod, "_authorize_namespace_access", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(main_mod, "_session_manager", None)
    monkeypatch.setattr(main_mod, "_session_metadata", None)
    seen: list[Any] = []

    async def resolve(*_args, **_kwargs):
        seen.append(await request_run_visibility(NS))
        seen.append(await request_run_visibility(NS))
        raise RuntimeError("stop after the readers")

    orchestrator = MagicMock()
    orchestrator.resolve = AsyncMock(side_effect=resolve)
    monkeypatch.setattr(main_mod, "_orchestrator", orchestrator)
    return main_mod, seen


@pytest.mark.parametrize("stream", [False, True], ids=["blocking", "streaming"])
async def test_invoke_namespace_request_binds_one_scope(_entrypoint, monkeypatch, stream) -> None:
    main_mod, seen = _entrypoint
    registry = _registry(available=True)
    monkeypatch.setattr(main_mod, "_sources_registry", registry)

    await _invoke({"query": "q", "namespace": NS, "stream": stream})

    assert seen == [VIEW, VIEW]
    registry.run_visibility.assert_awaited_once_with(NS)


async def test_invoke_no_sources_table_binds_no_scope(_entrypoint, monkeypatch) -> None:
    main_mod, seen = _entrypoint
    registry = _registry(available=False)
    monkeypatch.setattr(main_mod, "_sources_registry", registry)

    await _invoke({"query": "q", "namespace": NS})

    assert seen == [None, None]
    registry.run_visibility.assert_not_called()


async def test_invoke_earlier_scope_is_never_inherited(_entrypoint, monkeypatch) -> None:
    main_mod, seen = _entrypoint
    monkeypatch.setattr(main_mod, "_sources_registry", None)
    bind_run_scope(NS, _Reader())

    await _invoke({"query": "q", "namespace": NS})

    assert seen == [None, None]
