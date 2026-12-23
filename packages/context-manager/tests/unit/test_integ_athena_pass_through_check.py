# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The table-function firewall suite's Athena check reads every query in the workgroup's history.

That check is what tells the suite a ``system.query`` statement reached Athena. Reading one page of 50
let a statement past the first page go unseen once the suite ran alongside other files, and an execution
Athena left unprocessed would go unseen the same way.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.unit

_SUITE = Path(__file__).resolve().parents[1] / "integ" / "test_table_function_firewall_integ.py"
if not _SUITE.exists():
    pytest.skip("tests/integ/ is absent from this checkout (public mirror)", allow_module_level=True)

_START = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
_PASS_THROUGH = "SELECT * FROM TABLE(system.query(query => 'select 1'))"


@pytest.fixture(scope="module")
def suite() -> Iterator[ModuleType]:
    """The integ suite, loaded once. Loading it puts tests/integ on sys.path as `fixtures`; undo that after."""
    saved_path, saved_fixtures = list(sys.path), sys.modules.get("fixtures")
    spec = importlib.util.spec_from_file_location("cm_integ_table_function_firewall", _SUITE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.path[:] = saved_path
        if saved_fixtures is None:
            sys.modules.pop("fixtures", None)
        else:
            sys.modules["fixtures"] = saved_fixtures


class _FakeAthena:
    """``list_query_executions`` in pages of ``page_size``, as Athena pages them, and their details.

    ``unprocessed`` lists ids that ``batch_get_query_execution`` leaves unprocessed, as many times each as given.
    """

    def __init__(self, executions: list[dict], page_size: int, unprocessed: list[str] | None = None) -> None:
        self.executions = {e["QueryExecutionId"]: e for e in executions}
        self.ids = [e["QueryExecutionId"] for e in executions]
        self.page_size = page_size
        self.unprocessed = list(unprocessed or [])

    def list_query_executions(self, WorkGroup: str, MaxResults: int, NextToken: str | None = None):  # noqa: N803
        start = int(NextToken or 0)
        page: dict[str, object] = {"QueryExecutionIds": self.ids[start : start + self.page_size]}
        if start + self.page_size < len(self.ids):
            page["NextToken"] = str(start + self.page_size)
        return page

    def batch_get_query_execution(self, QueryExecutionIds: list[str]):  # noqa: N803
        left = [i for i in QueryExecutionIds if i in self.unprocessed]
        for i in left:
            self.unprocessed.remove(i)
        return {
            "QueryExecutions": [self.executions[i] for i in QueryExecutionIds if i not in left],
            "UnprocessedQueryExecutionIds": [{"QueryExecutionId": i, "ErrorCode": "ThrottlingException"} for i in left],
        }


def _execution(n: int, query: str, submitted: datetime) -> dict:
    return {"QueryExecutionId": f"q{n}", "Query": query, "Status": {"SubmissionDateTime": submitted}}


def _with_athena(monkeypatch, suite: ModuleType, athena: _FakeAthena) -> None:
    monkeypatch.setattr(suite.boto3, "client", lambda *a, **k: athena)
    monkeypatch.setattr(suite, "_UNPROCESSED_RETRY_DELAY_SECONDS", 0)


def test_a_pass_through_past_the_first_page_is_found(monkeypatch, suite: ModuleType) -> None:
    executions = [_execution(n, "SELECT 1", _START + timedelta(seconds=n)) for n in range(suite._ATHENA_PAGE_SIZE)]
    executions += [
        _execution(900, _PASS_THROUGH, _START + timedelta(minutes=5)),
        _execution(901, "SELECT * FROM TABLE(system.query(query => 'old'))", _START - timedelta(minutes=5)),
    ]
    _with_athena(monkeypatch, suite, _FakeAthena(executions, suite._ATHENA_PAGE_SIZE))

    found = suite._athena_pass_through_queries(_START)

    assert [f["id"] for f in found] == ["q900"], "only the pass-through submitted since the start, on page 2"


def test_a_workgroup_too_long_to_read_fails_loudly(monkeypatch, suite: ModuleType) -> None:
    monkeypatch.setattr(suite, "_ATHENA_MAX_PAGES", 2)
    executions = [_execution(n, "SELECT 1", _START + timedelta(seconds=n)) for n in range(5)]
    _with_athena(monkeypatch, suite, _FakeAthena(executions, page_size=2))

    with pytest.raises(AssertionError, match="can't read them all"):
        suite._athena_pass_through_queries(_START)


def test_an_execution_unprocessed_once_is_read_on_the_retry(monkeypatch, suite: ModuleType) -> None:
    executions = [_execution(1, "SELECT 1", _START), _execution(2, _PASS_THROUGH, _START)]
    _with_athena(monkeypatch, suite, _FakeAthena(executions, page_size=50, unprocessed=["q2"]))

    assert [f["id"] for f in suite._athena_pass_through_queries(_START)] == ["q2"]


def test_an_execution_left_unprocessed_fails_loudly(monkeypatch, suite: ModuleType) -> None:
    executions = [_execution(1, "SELECT 1", _START), _execution(2, _PASS_THROUGH, _START)]
    _with_athena(monkeypatch, suite, _FakeAthena(executions, page_size=50, unprocessed=["q2", "q2"]))

    with pytest.raises(AssertionError, match=r"could not return.*q2.*ThrottlingException"):
        suite._athena_pass_through_queries(_START)
