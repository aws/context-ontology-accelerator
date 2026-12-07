# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A governed flush whose update request fails in transport leaves the failure in the logs.

After a transport error the store reads back whether the update applied anyway (its response was lost). Either
outcome, and a failure of that read-back itself, must be logged with its traceback; otherwise a lost response
or an unreachable store leaves no trace server-side.
"""

from __future__ import annotations

from typing import Any

import pytest
import structlog
from coa_metrics import governed_store
from coa_metrics.governed_store import NeptuneEnvelopeStore

pytestmark = pytest.mark.unit

NS = "N1"


def _store(monkeypatch: pytest.MonkeyPatch, committed: list[bool]) -> NeptuneEnvelopeStore:
    """A store with one dirty key whose SPARQL seams are stubbed; ``committed`` answers each read-back."""
    store = object.__new__(NeptuneEnvelopeStore)
    store._dirty = {(NS, "metric", "m1")}
    store._namespaces = [NS]
    store._catalog_revisions = {NS: 1}
    store._clean = None
    for name, value in {
        "_refuse_corrupt_catalog": None,
        "_released_legacy_names": set(),
        "_refuse_foreign_legacy_subject": None,
        "_refuse_held_governed_name": None,
        "_free_name_conditions": "",
        "_per_key": False,
        "_deletes": [],
        "_inserts": [],
        "_fresh_subject_conditions": "",
        "_guard": "",
        "_advance": [],
        "_settle_journal": None,
        "restore": None,
    }.items():
        monkeypatch.setattr(store, name, lambda *_, value=value: value)
    monkeypatch.setattr(store, "_committed", lambda *_: committed.pop(0))

    def lost(update: str) -> None:
        raise ConnectionResetError("connection reset by peer")

    monkeypatch.setattr(governed_store.nc, "_sparql_update", lost)
    return store


def _events(logs: list[dict[str, Any]], event: str) -> list[dict[str, Any]]:
    return [log for log in logs if log["event"] == event]


def test_an_update_applied_despite_a_lost_response_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(monkeypatch, committed=[True, True])
    with structlog.testing.capture_logs() as logs:
        store.flush()
    (logged,) = _events(logs, "governed_flush_transport_error")
    assert logged["applied"] is True and logged["error"] == "ConnectionResetError"
    assert "exc_info" not in logged and "reset by peer" not in str(logged)


def test_an_update_that_did_not_apply_is_logged_and_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(monkeypatch, committed=[False])
    with structlog.testing.capture_logs() as logs, pytest.raises(ConnectionResetError):
        store.flush()
    (logged,) = _events(logs, "governed_flush_transport_error")
    assert logged["applied"] is False


def test_a_failed_read_back_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(monkeypatch, committed=[])

    def unreadable(*_: Any) -> bool:
        raise TimeoutError("read timed out")

    monkeypatch.setattr(store, "_committed", unreadable)
    with structlog.testing.capture_logs() as logs, pytest.raises(ConnectionResetError):
        store.flush()
    (logged,) = _events(logs, "governed_flush_verify_failed")
    assert logged["error"] == "TimeoutError" and "exc_info" not in logged
