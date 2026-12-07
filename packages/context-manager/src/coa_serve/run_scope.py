# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The request's committed-run view.

The entrypoint binds one :class:`RunScope` per request. The first document
reader that needs the view reads the namespace's source items, and every later
reader in the request reuses that snapshot, so one answer never mixes two views.
Readers get it here instead of every call path threading a parameter through,
as with the namespace language (:mod:`.namespace_language`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

import structlog
from coa_common.metrics import emit_metric
from coa_common.run_visibility import RunVisibility, VisibilityStatus

logger = structlog.get_logger(__name__)

_METRIC_NAMESPACE = "COA/Serve"

# ``degradedSources`` reason, and its client-safe detail, for a document reader
# that returned nothing because the namespace's source inventory is unavailable.
SOURCE_INVENTORY_UNAVAILABLE = "source_inventory_unavailable"
SOURCE_INVENTORY_UNAVAILABLE_DETAIL = "the namespace's source list could not be read; no document results were returned"

ViewReader = Callable[[str], Awaitable[RunVisibility]]


class RunScope:
    """One request's committed-run view, read on first use and then fixed."""

    def __init__(self, namespace: str, read_view: ViewReader) -> None:
        """Bind the request namespace and the coroutine that reads its view."""
        self.namespace = namespace
        self._read_view = read_view
        self._view: RunVisibility | None = None
        self._lock = asyncio.Lock()

    async def view(self) -> RunVisibility:
        """The view, read once per request; a failed read stays unavailable."""
        if self._view is None:
            async with self._lock:
                if self._view is None:
                    self._view = await self._read()
        return self._view

    async def _read(self) -> RunVisibility:
        try:
            view = await self._read_view(self.namespace)
        except Exception as exc:  # the reader raises only on a programming error; fail closed
            logger.error("run_visibility_reader_failed", namespace=self.namespace, exc_info=exc)
            view = RunVisibility.unavailable(f"source items read failed: {type(exc).__name__}")
        if view.status is VisibilityStatus.UNAVAILABLE:
            _report_unavailable(self.namespace, view.reason)
        return view


_scope: ContextVar[RunScope | None] = ContextVar("coa_serve_run_scope", default=None)
# Set once at startup when the deployment has a sources table. Then a document
# reader that runs outside a request scope fails closed instead of reading
# every run.
_scope_required = False


def require_run_scope(required: bool) -> None:
    """Make readers outside a request scope fail closed (``True``) or read unfiltered."""
    global _scope_required
    _scope_required = required


def bind_run_scope(namespace: str, read_view: ViewReader) -> None:
    """Bind this request's scope. Tasks spawned afterwards inherit it."""
    _scope.set(RunScope(namespace, read_view))


def unbind_run_scope() -> None:
    """Remove the scope, so a later request on the same task cannot reuse it."""
    _scope.set(None)


async def request_run_visibility(namespace: str) -> RunVisibility | None:
    """The view for ``namespace`` in this request; ``None`` means read unfiltered.

    ``None`` is returned only when no scope is bound and none is required. A
    missing required scope, or a reader for a namespace other than the
    request's, gets an unavailable view.
    """
    scope = _scope.get()
    if scope is None:
        if not _scope_required:
            return None
        _report_unavailable(namespace, "document reader ran outside a request scope")
        return RunVisibility.unavailable("no request scope")
    if namespace != scope.namespace:
        _report_unavailable(namespace, "reader namespace differs from the request namespace")
        return RunVisibility.unavailable("reader namespace differs from the request namespace")
    return await scope.view()


def _report_unavailable(namespace: str, reason: str) -> None:
    logger.warning(SOURCE_INVENTORY_UNAVAILABLE, namespace=namespace, reason=reason)
    emit_metric(_METRIC_NAMESPACE, "SourceInventoryUnavailable", 1, "Count")
