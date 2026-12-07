# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The fragment metrics real clients hold are accepted unchanged by CreateMetric and by an edit's UpdateMetric.

The model's limits on fragment fields (identifier lengths, text lengths, list caps, number ranges) are newer than
the metrics already stored. So every fragment metric of the SQL demo namespace, as the console reads it
(a ListMetrics response recorded from the deployed console), must:

- create through CreateMetric as the console's create form sends it;
- read back through GetMetric with the same fragment;
- save through UpdateMetric as the console's edit form sends it (the stored fragment re-sent verbatim, as
  MetricForm.tsx's ``metricBody`` does), leaving the stored fragment as it was.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics.api.create_metric import _metric_to_dict
from coa_metrics.api.create_metric import handler as create_handler
from coa_metrics.api.fragment_mapping import fragment_to_dict
from coa_metrics.api.update_metric import handler as update_handler
from coa_metrics.source_status import PERMISSIVE_ENV

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[4]
_RECORDED = Path(__file__).resolve().parent / "fixtures" / "real_client_fragment_bodies" / "ListMetrics.55b0d5f3.json"
_LIVE = _ROOT / "packages/context-manager/tests/fixtures/c1_sql_affinity/bodies-live.json"
_NAMESPACE = "55b0d5f3-72aa-4c02-850f-901ccb2140b0"
# The fields the console's create and edit forms send (MetricForm.tsx), when the record has them.
_FORM_FIELDS = ("name", "description", "dataSourceId", "sourceTable", "returnType", "unit", "defaultTimeGrain")


def _seeds() -> list[dict]:
    return [m for m in json.loads(_RECORDED.read_text())["body"]["metrics"] if "fragment" in m]


def _form_body(record: dict) -> dict:
    return {**{k: record[k] for k in _FORM_FIELDS if k in record}, "fragment": record["fragment"]}


def _event(method: str, name: str | None = None, body: dict | None = None) -> dict:
    return {
        "httpMethod": method,
        "pathParameters": {"namespaceId": _NAMESPACE, **({"name": name} if name else {})},
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"authorizer": {"claims": {"email": "editor@example.com"}}},
    }


@pytest.fixture(autouse=True)
def _permissive_source_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PERMISSIVE_ENV, "true")


def test_the_seeds_are_the_demo_namespaces_stored_fragments() -> None:
    """The recorded console read holds the same fragments as the live GetMetric reads of the demo namespace."""
    live = {m["name"]: m["fragment"] for m in json.loads(_LIVE.read_text())["metrics"]}
    assert {m["name"]: m["fragment"] for m in _seeds()} == live
    assert len(live) == 4


@pytest.mark.parametrize("record", _seeds(), ids=lambda m: m["name"])
@patch("coa_metrics.api.update_metric._get_eventbridge")
@patch("coa_metrics.api.update_metric._get_opensearch")
@patch("coa_metrics.api.update_metric._get_neptune")
@patch("coa_metrics.api.get_metric._get_neptune")
@patch("coa_metrics.api.create_metric._get_eventbridge")
@patch("coa_metrics.api.create_metric._get_opensearch")
@patch("coa_metrics.api.create_metric._get_neptune")
def test_create_then_edit_accepts_the_stored_fragment_unchanged(
    create_neptune: MagicMock,
    _create_search: MagicMock,
    create_events: MagicMock,
    get_neptune: MagicMock,
    update_neptune: MagicMock,
    _update_search: MagicMock,
    update_events: MagicMock,
    record: dict,
) -> None:
    create_neptune.return_value.get_metric.return_value = None
    create_events.return_value.put_events.return_value = {}
    created = create_handler(_event("POST", body=_form_body(record)), None)
    assert created["statusCode"] == 201, created["body"]
    stored = create_neptune.return_value.create_metric.call_args[0][1]

    # the console reads a fragment metric's spec through view=model: the stored spec, as fragment_to_dict answers it
    metric = {**_metric_to_dict(stored), "fragment": fragment_to_dict(stored.fragment)}
    assert metric["fragment"] == record["fragment"]

    update_neptune.return_value.get_metric.return_value = stored
    update_events.return_value.put_events.return_value = {}
    saved = update_handler(_event("PUT", name=record["name"], body=_form_body(metric)), None)
    assert saved["statusCode"] == 200, saved["body"]
    assert fragment_to_dict(update_neptune.return_value.update_metric.call_args[0][2].fragment) == record["fragment"]


@pytest.mark.parametrize(
    "breach",
    [
        lambda f: {**f, "memberKey": "h." + "x" * 255},  # an identifier over 256 characters
        lambda f: {**f, "filters": [{**f["filters"][0], "param": ""}, *f["filters"][1:]]},  # an empty identifier
        lambda f: {**f, "parameters": f["parameters"] * 11},  # 22 parameters, over the cap of 20
    ],
    ids=["identifier-257", "empty-param", "22-parameters"],
)
@patch("coa_metrics.api.create_metric._get_neptune")
def test_the_same_path_refuses_a_body_outside_the_limits(create_neptune: MagicMock, breach) -> None:
    """The control: this path applies the model's limits, so the accepted seeds above are within them."""
    create_neptune.return_value.get_metric.return_value = None
    record = _seeds()[0]
    body = {**_form_body(record), "fragment": breach(record["fragment"])}
    assert create_handler(_event("POST", body=body), None)["statusCode"] == 400
    create_neptune.return_value.create_metric.assert_not_called()
