# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The console's pasted YAML reads to the values the server's strict loader reads, where YAML 1.1 differs.

tests/unit/fixtures/yaml-parity.json holds texts whose values YAML 1.1 types differently from YAML 1.2 (octal
010, sexagesimal 1:30, a date, on) and the value the server reads for each. The console's paste is pinned to the
same values (packages/web-app/src/pages/definition-paste.test.ts); this pins the server side.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

import pytest
from coa_metrics.api.import_metrics import handler as import_handler
from coa_metrics.ossie import load

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[4]
PARITY = json.loads((REPO / "tests" / "unit" / "fixtures" / "yaml-parity.json").read_text(encoding="utf-8"))
CASES: list[dict[str, Any]] = PARITY["cases"]
REFUSED: list[dict[str, Any]] = PARITY["refused"]
CONSOLE_REFUSED: list[dict[str, Any]] = PARITY["consoleRefused"]


def _record_import_refuses_as_unreadable(text: str) -> bool:
    """Whether the unified metric-record reader refuses text before any record is checked."""
    event = {
        "pathParameters": {"namespaceId": "NS"},
        "body": json.dumps({"documentFormat": "metric-records", "content": text}),
    }
    response = import_handler(event, None)
    return response["statusCode"] == 400 and json.loads(response["body"]).get("code") == "unreadable_file"


def _jsonable(value: Any) -> Any:
    """The value as the fixture writes it: a date as {"date": ISO}, a non-text key as JSON."""
    if isinstance(value, (datetime.date, datetime.datetime)):
        return {"date": value.isoformat()}
    if isinstance(value, dict):
        return {k if isinstance(k, str) else json.dumps(k): _jsonable(v) for k, v in value.items()}
    return value


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_the_server_reads_each_value_as_the_fixture_says(case: dict[str, Any]) -> None:
    assert _jsonable(load(case["text"])[case["field"]]) == case["value"]
    if case.get("recordReader") == "refused":
        assert _record_import_refuses_as_unreadable(case["text"])


@pytest.mark.parametrize("case", REFUSED, ids=[c["name"] for c in REFUSED])
def test_the_servers_record_reader_refuses_each_refused_text(case: dict[str, Any]) -> None:
    assert _record_import_refuses_as_unreadable(case["text"])


@pytest.mark.parametrize("case", CONSOLE_REFUSED, ids=[c["name"] for c in CONSOLE_REFUSED])
def test_the_server_reads_each_text_the_console_refuses_rather_than_change(case: dict[str, Any]) -> None:
    assert isinstance(load(case["text"]), dict)
