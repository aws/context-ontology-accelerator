# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A write answers within the publish budget however slow the search index is; the write itself stands.

API Gateway gives up at 29 s: a create that waited on OpenSearch past that answered 504 although the metric was saved.
The slow index here is the real metric client over an AOSS whose every call runs to the timeout it is given.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics import opensearch_client, publication
from coa_metrics.api import bulk_delete_metrics, create_metric, delete_metric, import_osi, update_metric
from coa_metrics.opensearch_client import MetricOpenSearchClient
from coa_metrics.source_status import PERMISSIVE_ENV, SourceValidationUnavailableError
from opensearchpy.exceptions import ConnectionTimeout

from .test_create_metric import _make_event as _create_event
from .test_create_metric import _valid_body
from .test_import_osi import MINIMAL_OSI_CONTENT
from .test_import_osi import _make_event as _import_event
from .test_update_delete_metrics import _existing_metric, _make_delete_event, _make_update_event, _valid_update_body

pytestmark = pytest.mark.unit

BUDGET_S = 0.3
WITHIN = BUDGET_S + 0.7  # scheduling slack


class HungAoss:
    """Every call waits out the timeout it is given, then times out."""

    def __init__(self) -> None:
        self.raw = MagicMock()
        self.raw.bulk.side_effect = self._hang
        self.raw.search.side_effect = self._hang

    def ensure_index(self, index: str) -> str:
        return index

    def raw_client(self) -> MagicMock:
        return self.raw

    @staticmethod
    def _hang(*_args: Any, request_timeout: float, **_kwargs: Any) -> None:
        time.sleep(request_timeout)
        raise ConnectionTimeout("TIMEOUT", "read timed out", Exception())


@pytest.fixture(autouse=True)
def _short_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(publication.BUDGET_ENV, str(BUDGET_S))
    monkeypatch.setenv(PERMISSIVE_ENV, "true")


@pytest.fixture
def hung() -> Iterator[MetricOpenSearchClient]:
    client = MetricOpenSearchClient()
    client._client = HungAoss()  # type: ignore[assignment]
    embedder = MagicMock()
    embedder.embed_documents.side_effect = lambda texts: [[0.1] for _ in texts]
    with patch.object(opensearch_client, "_make_embedder", return_value=embedder):
        yield client


@pytest.fixture
def log() -> Iterator[MagicMock]:
    with patch.object(publication, "logger") as logger:
        yield logger


def _timed(call: Any) -> tuple[dict[str, Any], float]:
    started = time.monotonic()
    response = call()
    return response, time.monotonic() - started


def _failed(log: MagicMock, label: str, step: str) -> None:
    """The index step was logged as failed: timed out, or not started once the budget was spent."""
    assert any(c.args == (f"{label}_failed",) and c.kwargs["step"] == step for c in log.warning.call_args_list)


WRITES = {
    "create": (create_metric, lambda: _create_event(body=_valid_body()), 201),
    "update": (update_metric, lambda: _make_update_event(body=_valid_update_body()), 200),
    "delete": (delete_metric, _make_delete_event, 204),
}


@pytest.mark.parametrize("write", WRITES)
def test_a_write_answers_within_the_budget_with_its_event_sent_while_the_index_hangs(
    write: str, hung: MetricOpenSearchClient, log: MagicMock
) -> None:
    module, event, status = WRITES[write]
    with (
        patch.object(module, "_get_neptune") as neptune,
        patch.object(module, "_get_eventbridge") as eventbridge,
        patch.object(module, "_get_opensearch", return_value=hung),
    ):
        neptune.return_value.get_metric.return_value = None if write == "create" else _existing_metric()
        eventbridge.return_value.put_events.return_value = {"FailedEntryCount": 0}
        response, elapsed = _timed(lambda: module.handler(event(), None))
    assert response["statusCode"] == status and elapsed < WITHIN, (response, elapsed)
    (entry,) = eventbridge.return_value.put_events.call_args.kwargs["Entries"]
    assert json.loads(entry["Detail"])["action"] == write.upper()
    _failed(log, *(("opensearch_delete", "search") if write == "delete" else ("opensearch_embed", "bulk_write")))


@patch.object(bulk_delete_metrics, "_get_neptune")
def test_a_bulk_delete_waits_one_budget_in_all_while_the_index_hangs(
    neptune: MagicMock, hung: MetricOpenSearchClient, log: MagicMock
) -> None:
    neptune.return_value.delete_metric.return_value = True
    names = [f"metric_{i}" for i in range(5)]
    event = {
        "pathParameters": {"namespaceId": "ns-1"},
        "queryStringParameters": {"view": "metrics"},
        "body": json.dumps({"names": names}),
    }
    with patch.object(bulk_delete_metrics, "_get_opensearch", return_value=hung):
        response, elapsed = _timed(lambda: bulk_delete_metrics.handler(event, None))
    assert response["statusCode"] == 200 and elapsed < WITHIN, elapsed
    assert json.loads(response["body"])["deleted"] == 5
    assert hung._client.raw.search.call_count == 1  # type: ignore[union-attr]
    _failed(log, "opensearch_delete", "search")


@patch.object(import_osi, "_get_neptune")
def test_an_osi_import_answers_within_the_budget_and_names_the_metric_not_yet_searchable(
    neptune: MagicMock, hung: MetricOpenSearchClient, log: MagicMock
) -> None:
    neptune.return_value.get_metric.return_value = None
    with patch.object(import_osi, "_get_opensearch", return_value=hung):
        response, elapsed = _timed(lambda: import_osi.handler(_import_event(MINIMAL_OSI_CONTENT), None))
    assert response["statusCode"] == 200 and elapsed < WITHIN, elapsed
    body = json.loads(response["body"])
    assert body["metricsCreated"] == 1
    assert any(w.startswith("Metric 'simple_count': search indexing delayed") for w in body["warnings"])
    neptune.return_value.create_metric.assert_called_once()


TWO_METRICS = MINIMAL_OSI_CONTENT + MINIMAL_OSI_CONTENT.split("metrics:\n", 1)[1].replace("simple_count", "second")


@patch.object(import_osi, "_get_opensearch")
@patch.object(import_osi, "_get_neptune")
def test_an_osi_import_that_stops_with_503_still_indexes_the_metrics_it_wrote(
    neptune: MagicMock, opensearch: MagicMock
) -> None:
    neptune.return_value.get_metric.return_value = None
    opensearch.return_value.embed_metrics.return_value = []
    unavailable = SourceValidationUnavailableError("catalog down")
    with patch.object(import_osi, "check_source_approved", side_effect=[None, unavailable]):
        response = import_osi.handler(_import_event(TWO_METRICS), None)
    assert response["statusCode"] == 503
    neptune.return_value.create_metric.assert_called_once()
    (call,) = opensearch.return_value.embed_metrics.call_args_list
    assert [metric.name for metric in call.args[1]] == ["simple_count"]
