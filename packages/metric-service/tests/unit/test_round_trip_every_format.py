# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Every interchange format round-trips: export, import into an empty namespace, export again, the same content.

Ids, timestamps and authorship are ignored; nothing else is. The workspaces are the compatibility suite's demos
(golden_compat.DEMOS) for Ossie 0.2 (SQL) and COA-native (SPARQL), the OSI 1.0 namespace with a fragment metric,
and the same metrics as a metric-record file. Run over a local SPARQL store behind the real routes.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from coa_metrics.api import create_metric

from . import golden_compat
from .golden_compat import local_store, send

pytestmark = [pytest.mark.unit]

_AUTHORSHIP = re.compile(
    r"^(defined_?by|updated_?by|created_?by|author|effective_?from|created_?at|updated_?at)$", re.I
)


def _ignoring_ids_times_and_authors(text: str) -> Any:
    """The export as data, with ids numbered by first appearance, today's dates, and authorship fields dropped."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = yaml.safe_load(text)

    def strip(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items() if not _AUTHORSHIP.match(str(k))}
        if isinstance(value, list):
            return [strip(v) for v in value]
        return value

    return golden_compat.normalised({"export": strip(data)})


def _record_file_workspace() -> None:
    from .governed_fixtures import FRAGMENT_RECORD, SQL_RECORD

    for record in (SQL_RECORD, FRAGMENT_RECORD):
        status, body = send("POST", "/namespaces/{namespaceId}/metrics", record)
        assert status == 201, body


def _osi_workspace() -> None:
    from coa_metrics.neptune_client import MetricNeptuneClient

    from .test_osi_fragment_roundtrip import _fragment_metric

    client = MetricNeptuneClient()
    client.create_metric(golden_compat.NAMESPACE, _fragment_metric())
    client.create_metric(golden_compat.NAMESPACE, golden_compat._plain_metric())


FORMATS: dict[str, tuple[Callable[[], None], str, str]] = {  # name: (workspace, export route, import route)
    **{
        name: (build, route, golden_compat.ROUTES[golden_compat.format_of(name)])
        for name, (build, route) in golden_compat.DEMOS.items()
    },
    "osi-1.0-fragments": (_osi_workspace, "export-osi", golden_compat.ROUTES["osi"]),
    "coa-metric-records": (
        _record_file_workspace,
        "export-metrics?documentFormat=metric-records",
        "/namespaces/{namespaceId}/import-metrics?documentFormat=metric-records",
    ),
}


@contextlib.contextmanager
def _store() -> Iterator[None]:
    with (
        local_store(),
        patch.object(create_metric, "_neptune", None),
        patch.object(create_metric, "_get_opensearch", return_value=MagicMock()),
        patch.object(create_metric, "_get_eventbridge", return_value=MagicMock()),
    ):
        yield


@pytest.mark.parametrize("name", sorted(FORMATS))
def test_export_import_export_gives_the_same_content(name: str) -> None:
    build, export_route, import_route = FORMATS[name]
    with _store():
        build()
        first = golden_compat._export(export_route)
    with _store():
        status, report = send("POST", import_route, {"content": first})
        assert status == 200, report
        second = golden_compat._export(export_route)
    exported = _ignoring_ids_times_and_authors(first)
    assert json.dumps(exported).count('"name"') >= 2, first  # the workspace's objects, not an empty file
    assert _ignoring_ids_times_and_authors(second) == exported
