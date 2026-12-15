# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Metric-service unit test configuration."""

from __future__ import annotations

import os
from typing import Any

import pytest

# Required by coa_common.response (lazy check at api_response() call time).
# Set before any handler imports so api_response() can build CORS headers for responses.
os.environ.setdefault("ALLOWED_ORIGIN", "https://test.example.com")

import structlog
from coa_common import logging as coa_logging
from coa_common.governed_model.metrics import decode_metric
from coa_common.governed_model.refusals import DUPLICATE_NAME, ModelError
from coa_metrics import export_report, governed_store, metric_grant, metric_grant_names, metric_reader, neptune_client
from coa_metrics.api import create_metric, export_osi, import_osi, import_worker, metric_records, update_metric

# ``setup_logging`` caches each logger on its first use. A module logger first used by one test then keeps that test's
# processor chain for the rest of the session, so a later test's ``capture_logs`` sees none of its events, and whether
# it passes depends on test order. In tests, loggers are never cached: each call reads the current configuration.
_setup_logging = coa_logging.setup_logging


def _setup_logging_uncached(*args: Any, **kwargs: Any) -> None:
    _setup_logging(*args, **kwargs)
    structlog.configure(cache_logger_on_first_use=False)


coa_logging.setup_logging = _setup_logging_uncached  # handlers imported from here on call this one
structlog.configure(cache_logger_on_first_use=False)  # the handlers imported above already called the original


@pytest.fixture
def job_role_policies(monkeypatch: pytest.MonkeyPatch) -> None:
    from coa_authorization import policy_loader
    from coa_authorization.policy_evaluator import load_seed_policies

    monkeypatch.setenv("ROLES_TABLE_NAME", "test-roles")
    monkeypatch.setattr(policy_loader, "load_policies_for_roles", lambda *_: load_seed_policies())


@pytest.fixture
def no_data_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    """For tests that stub the metric grant read: the table and column grant restricts nothing."""
    monkeypatch.setattr(metric_grant, "data_profile", lambda *_: None)


@pytest.fixture(autouse=True)
def _empty_metric_identity_index(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """External key lookup is empty for handler tests, unless they select its transport or a real local store."""
    if any(name in request.fixturenames for name in ("real_metric_identity_index", "neptune", "store")):
        return
    monkeypatch.setattr(metric_grant_names, "current_targets", lambda namespace, keys: {})


@pytest.fixture
def real_metric_identity_index() -> None:
    """Select the real identity resolver, with a test-owned SPARQL transport."""


@pytest.fixture(autouse=True)
def _unrestricted_metric_grant(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every caller is unrestricted unless a test is marked ``real_metric_grants``.

    The handler tests predate the allowedMetrics grant and build events without the authorizer's identity; the
    grant itself is tested in test_allowed_metrics.py, which reads it for real over a stubbed DynamoDB. An import job's
    recorded grant (``from_record``) is unrestricted here too, for the worker tests that seed jobs without one.
    """
    if request.node.get_closest_marker("real_metric_grants"):
        return

    def unrestricted(event: dict, namespace: str, surface: str) -> metric_grant.MetricGrant:
        return metric_grant.MetricGrant(surface=surface, namespace=namespace, allowed=None, strict=True)

    def unrestricted_job(record: object, namespace: str, surface: str) -> metric_grant.MetricGrant:
        return metric_grant.MetricGrant(surface=surface, namespace=namespace, allowed=None, strict=True)

    monkeypatch.setattr(metric_grant, "for_caller", unrestricted)
    monkeypatch.setattr(metric_grant, "from_record", unrestricted_job)


@pytest.fixture(autouse=True)
def _active_namespace(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The import worker reads its namespace's status before each chunk; it is ACTIVE unless a test is marked
    ``real_namespace_status``."""
    if request.node.get_closest_marker("real_namespace_status"):
        return
    monkeypatch.setattr(import_worker, "namespace_status", lambda namespace_id: "ACTIVE")


@pytest.fixture(autouse=True)
def _no_governed_envelope_on_legacy_delete(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The legacy deletes also delete the governed metrics of the same names (D1). Tests that mock the legacy
    client alone have no governed store to read; tests on the local SPARQL engine (the ``neptune`` fixture) run it."""
    if "neptune" in request.fixturenames:
        return
    monkeypatch.setattr("coa_metrics.api.governed_deletes.delete_envelopes", lambda namespace, names, batch=None: set())


@pytest.fixture(autouse=True)
def _empty_export_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every export reads the namespace's objects for its losses and withheld count (B3). A test that mocks the metric
    client alone has no store to read (no endpoint), so its exports report nothing lost and nothing withheld; a test
    on a local SPARQL store reads it for real (test_export_losses_every_format.py, test_metric_records.py)."""
    nothing = export_report.Namespace({}, 0)
    read, read_namespace = export_report.read, export_report.read_namespace

    def unless_no_store(function: Any) -> Any:
        def call(*args: Any) -> export_report.Namespace:
            try:
                return function(*args)
            except RuntimeError as exc:
                if "NEPTUNE_ENDPOINT not set" not in str(exc):
                    raise
                return nothing

        return call

    monkeypatch.setattr(export_report, "read", unless_no_store(read))
    monkeypatch.setattr(export_report, "read_namespace", unless_no_store(read_namespace))


class _MetricClientWriter:
    """The one writer as a test that mocks the metric client sees it: no governed store, writes to that client.

    A handler test that mocks ``_get_neptune`` alone has no governed store (no endpoint): no governed metric holds a
    name, and the write is the mocked client's create or update, as before the one writer. Tests on a local SPARQL
    store (the ``neptune`` fixture, ``golden_compat.local_store``) run the real writer.
    """

    def __init__(self, module: Any, namespace: str) -> None:
        self.module, self.namespace = module, namespace
        self.written: dict[str, tuple[Any, str]] = {}

    def model(self, name: str) -> dict[str, Any] | None:
        """The metric this double wrote as a read answers it (``model``): its governed document, under its id."""
        if name not in self.written:
            return None
        metric, principal = self.written[name]
        document = governed_store.governed_request(metric)
        governed = decode_metric(document, governed_store.metric_store_id(self.namespace, name), (principal, principal))
        return metric_reader._from_envelope(governed).shape

    def governed(self, name: str) -> None:
        return None

    def definition(self, name: str) -> None:
        return None

    def stored(self, name: str) -> tuple[Any, list[Any]]:
        return self.module._get_neptune().get_metric(self.namespace, name), []

    def create(self, metric: Any, principal: str) -> None:
        self.written[metric.name] = (metric, principal)
        if self.module is import_worker:  # the worker is handed its (mocked) client; the double writes nowhere
            return
        try:
            self.module._get_neptune().create_metric(self.namespace, metric)
        except neptune_client.MetricNameTakenError as exc:
            raise ModelError(DUPLICATE_NAME, f"metric {metric.name!r} already exists") from exc

    def save(self, metric: Any, principal: str, snapshot: Any = None) -> str:
        self.written[metric.name] = (metric, principal)
        if self.module is import_worker:
            return "updated"
        client = self.module._get_neptune()
        if self.module is import_osi and client.get_metric(self.namespace, metric.name) is None:
            self.create(metric, principal)
            return "created"
        client.update_metric(self.namespace, metric.name, metric)
        return "updated"

    def write_all(self, metrics: list[Any], principal: str) -> list[tuple[int, ModelError]]:
        refused = []
        for index, metric in enumerate(metrics):
            try:
                self.create(metric, principal)
            except ModelError as err:
                refused.append((index, err))
        return refused


@pytest.fixture(autouse=True)
def _client_writer_without_a_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handlers' one writer, or the mocked client's writes when there is no store (``_MetricClientWriter``)."""
    for module in (create_metric, update_metric, import_osi, import_worker, metric_records):

        def writer(namespace: str, module: Any = module, real: Any = module._writer) -> Any:
            try:
                return real(namespace)
            except RuntimeError as exc:
                if "NEPTUNE_ENDPOINT not set" not in str(exc):
                    raise
                return _MetricClientWriter(module, namespace)

        monkeypatch.setattr(module, "_writer", writer)


@pytest.fixture(autouse=True)
def _no_fragment_envelopes_without_a_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """ExportOsi also reads the governed fragment metrics. A test that mocks the metric client alone has no governed
    store (no endpoint): it holds none. A test on a local SPARQL store reads them for real."""
    read = export_osi._fragments

    def unless_no_store(namespace: str, names: list[str] | None) -> list[Any]:
        try:
            return read(namespace, names)
        except RuntimeError as exc:
            if "NEPTUNE_ENDPOINT not set" not in str(exc):
                raise
            return []

    monkeypatch.setattr(export_osi, "_fragments", unless_no_store)
