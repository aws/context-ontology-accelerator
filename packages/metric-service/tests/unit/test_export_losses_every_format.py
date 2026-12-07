# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Nothing an export can't carry disappears silently.

Every export answers, beside its file, ``losses`` naming each readable object of the namespace the file doesn't
hold (``{object, path, reason, message}``, the reason naming the format that does carry it), and ``withheld``
counting the objects the caller's grant hides, of any kind, never naming them. Both are members of the response,
never of the file: OSI 1.0 and the pinned Ossie are fixed formats.

The namespace holds the graph demo's objects (a dataset, an entity, four segments), an SQL dataset with a governed
metric, and two legacy metrics (a SQL one and a fragment one). Every object is in the file or in the losses; under a
grant permitting order_count and revenue, the five objects it hides are counted and named nowhere.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from coa_metrics import metric_grant
from coa_metrics.api import create_metric

from .governed_fixtures import FRAGMENT_RECORD, SQL_RECORD, _mixed, _send
from .interchange_fixtures import dispatch
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

NS = "N1"
EVERY_OBJECT = {
    "dataset:households",
    "entity:household",
    "segment:appAffinity",
    "segment:brandAffinity",
    "segment:genreAffinity",
    "segment:networkAffinity",
    "dataset:orders",
    "metric:revenue",
    "metric:order_count",
    "metric:affinity_to",
}
HIDDEN = {
    "metric:affinity_to",
    "segment:appAffinity",
    "segment:brandAffinity",
    "segment:genreAffinity",
    "segment:networkAffinity",
}
RESTRICTED = metric_grant.MetricGrant("Export", NS, frozenset({"order_count", "revenue"}), True)


def _names(items: Any, kind: str) -> set[str]:
    return {f"{kind}:{item['name']}" for item in items or [] if isinstance(item, dict) and "name" in item}


def _osi(content: str) -> set[str]:
    return _names(yaml.safe_load(content).get("metrics"), "metric")


def _ossie(content: str) -> set[str]:
    document = json.loads(content)
    held = _names(document.get("metrics"), "metric")
    for dataset in document.get("datasets") or []:
        held |= {f"dataset:{dataset['name']}"} if isinstance(dataset, dict) else set()
    return held


def _coa_native(content: str) -> set[str]:
    return {f"{d['kind']}:{d['document'].get('name')}" for d in json.loads(content)["documents"]}


def _records(content: str) -> set[str]:
    return _names(json.loads(content).get("metrics"), "metric")


EXPORTS: dict[str, tuple[str, Callable[[str], set[str]]]] = {
    "osi": ("/namespaces/{namespaceId}/export-osi", _osi),
    "ossie": ("/namespaces/{namespaceId}/export-metrics?documentFormat=ossie", _ossie),
    "coa-native": ("/namespaces/{namespaceId}/export-metrics?documentFormat=coa-native", _coa_native),
    "metric-records": ("/namespaces/{namespaceId}/export-metrics?documentFormat=metric-records", _records),
}


@pytest.fixture()
def workspace() -> Iterator[None]:
    _mixed(NS)
    with (
        patch.object(create_metric, "_neptune", None),
        patch.object(create_metric, "_get_opensearch", return_value=MagicMock()),
        patch.object(create_metric, "_get_eventbridge", return_value=MagicMock()),
        patch.dict("os.environ", {"ALLOW_PERMISSIVE_SOURCE_LOOKUP": "true"}),
    ):
        for record in (SQL_RECORD, FRAGMENT_RECORD):
            assert _send("POST", "/namespaces/{namespaceId}/metrics", NS, record)[0] == 201
    yield


def _synthesized(answer: dict[str, Any]) -> set[str]:
    """Datasets an Ossie file writes so its metrics have a table: file artifacts, not objects of the namespace."""
    return {loss["object"] for loss in answer.get("losses") or [] if loss["reason"] == "synthesized_dataset"}


def _object_losses(answer: dict[str, Any]) -> set[str]:
    """The losses that name whole objects (a dataset's fields ride with their dataset)."""
    return {loss["object"] for loss in answer.get("losses") or [] if not loss["object"].startswith("field:")}


@pytest.mark.parametrize("name", sorted(EXPORTS))
def test_every_object_is_in_the_file_or_named_in_the_losses(workspace: None, name: str) -> None:
    route, held = EXPORTS[name]
    status, answer = _send("GET", route, NS)
    assert status == 200, answer
    assert _synthesized(answer) == set(), answer.get("losses")  # every metric's table has its dataset here
    carried = held(answer["content"])
    assert carried | _object_losses(answer) == EVERY_OBJECT, (name, sorted(carried), answer.get("losses"))
    assert not carried & _object_losses(answer)
    assert all(loss["reason"] and loss["message"] for loss in answer["losses"])
    assert answer["withheld"] == 0


@pytest.mark.parametrize("name", sorted(EXPORTS))
def test_hidden_objects_are_neither_counted_nor_named(
    workspace: None, name: str, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    """Named nowhere: not in the file, the losses or any other member, nor in a log line (stdlib or structlog's)."""
    route, held = EXPORTS[name]
    capsys.readouterr()
    with patch.object(metric_grant, "for_caller", return_value=RESTRICTED):
        status, answer = _send("GET", route, NS)
    assert status == 200, answer
    assert (held(answer["content"]) - _synthesized(answer)) | _object_losses(answer) == EVERY_OBJECT - HIDDEN
    assert answer["withheld"] == 0
    printed = capsys.readouterr()
    text = json.dumps(answer) + caplog.text + printed.out + printed.err
    for hidden in HIDDEN:
        assert hidden.split(":", 1)[1] not in text, (name, hidden)


@pytest.mark.parametrize("name", sorted(EXPORTS))
def test_the_losses_and_the_count_are_members_of_the_response_not_of_the_file(workspace: None, name: str) -> None:
    """The file keeps its own fixed format (OSI 1.0, the pinned Ossie, COA-native, the record file)."""
    route, _ = EXPORTS[name]
    with patch.object(metric_grant, "for_caller", return_value=RESTRICTED):
        content = _send("GET", route, NS)[1]["content"]
    document = yaml.safe_load(content) if name == "osi" else json.loads(content)
    assert "losses" not in document and "withheld" not in document


@pytest.mark.parametrize("name", sorted(EXPORTS))
def test_an_unreadable_namespace_still_exports_the_file_and_says_the_report_is_unknown(
    workspace: None, name: str
) -> None:
    """The file is answered as before; the report says it can't tell, and never guesses a count."""
    route, _ = EXPORTS[name]
    before = _send("GET", route, NS)[1]
    with patch("coa_metrics.export_report._metric_store", side_effect=RuntimeError("Neptune unavailable")):
        status, answer = _send("GET", route, NS)
    assert status == 200, answer
    assert answer["content"] == before["content"]
    if name == "osi":
        assert answer["withheld"] is None  # legacy ExportOsi remains unchanged
    else:
        assert "withheld" not in answer  # unified ExportMetrics omits the non-nullable member when unknown
    (unknown,) = [loss for loss in answer["losses"] if loss["reason"] == "unavailable"]
    assert unknown["object"] == "governed store" and unknown["message"]


@pytest.mark.parametrize("name", sorted(EXPORTS))
def test_a_grant_that_cannot_be_read_is_still_503(workspace: None, name: str) -> None:
    route, _ = EXPORTS[name]
    refused = metric_grant.GrantRefusedError("grant_read_failed", {"statusCode": 503, "body": '{"message": "x"}'})
    with patch.object(metric_grant, "for_caller", side_effect=refused):
        response = dispatch(
            {
                "httpMethod": "GET",
                "resource": route,
                "pathParameters": {"namespaceId": NS},
                "queryStringParameters": None,
                "requestContext": {"authorizer": {"principalId": "demo-admin"}},
            },
            None,
        )
    assert response["statusCode"] == 503
