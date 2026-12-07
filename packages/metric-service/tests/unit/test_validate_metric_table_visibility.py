# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ValidateMetric answers for a table the caller's grant does not show exactly as for a table that does not exist."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics import metric_grant
from coa_metrics.api.validate_metric import handler
from coa_metrics.lookups import ColumnMetadata, DataSourceLookup
from coa_metrics.source_status import PERMISSIVE_ENV

pytestmark = pytest.mark.unit

NS = "test-ns"
TABLES = {
    "orders": [ColumnMetadata("total_amount", "decimal"), ColumnMetadata("customer_ssn", "varchar")],
    "payroll": [ColumnMetadata("salary", "decimal")],
}
PROFILE = {"tableAllowlist": ["orders"], "columnDenylist": {"orders": ["customer_ssn"]}}


class _Catalog(DataSourceLookup):
    def data_source_exists(self, data_source_id: str) -> bool:
        return True

    def table_exists(self, data_source_id: str, table_name: str) -> bool:
        return table_name.lower() in TABLES

    def get_table_columns(self, data_source_id: str, table_name: str) -> list[ColumnMetadata] | None:
        return TABLES.get(table_name.lower())

    def known_tables(self, data_source_id: str) -> set[str]:
        return set(TABLES)


def _validate(table: str, column: str, profile: dict[str, Any] | None) -> list[dict[str, str]]:
    body = {
        "name": "m",
        "description": "a metric",
        "expression": {"dialects": [{"dialect": "TRINO", "expression": f"SELECT SUM({column}) FROM {table}"}]},
        "dataSourceId": "ds-1",
        "sourceTable": table,
    }
    event = {
        "httpMethod": "POST",
        "resource": "/namespaces/{namespaceId}/metrics/validate",
        "pathParameters": {"namespaceId": NS},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"email": "analyst@example.com"}},
    }
    grant = metric_grant.MetricGrant("ValidateMetric", NS, None, True, data_profile=profile)
    lookup = _Catalog()
    with (
        patch.dict("os.environ", {PERMISSIVE_ENV: ""}),
        patch.object(metric_grant, "for_caller", return_value=grant),
        patch("coa_metrics.source_status.build_validation_lookup", return_value=lookup),
        patch("coa_metrics.api.validate_metric.build_validation_lookup", return_value=lookup),
        patch.multiple(
            "coa_metrics.api.validate_metric",
            _get_data_source_lookup=MagicMock(return_value=lookup),
            _get_ontology_lookup=MagicMock(return_value=None),
            check_source_approved=MagicMock(return_value=None),
        ),
    ):
        response = handler(event, None)
    assert response["statusCode"] == 200, response
    return [
        {**w, "message": w["message"].replace(table, "<table>").replace(column, "<column>")}
        for w in json.loads(response["body"])["warnings"]
    ]


def test_a_table_outside_the_allowlist_reads_as_one_that_does_not_exist() -> None:
    hidden = _validate("payroll", "salary", PROFILE)
    absent = _validate("no_such_table", "salary", PROFILE)
    assert hidden == absent
    assert not any("payroll" in w["message"] for w in absent), absent  # nor is it listed among the known tables
    assert any(w["severity"] == "ERROR" and w["field"] == "sourceTable" for w in absent), absent


def test_a_denied_column_reads_as_one_that_does_not_exist() -> None:
    assert _validate("orders", "customer_ssn", PROFILE) == _validate("orders", "no_such_column", PROFILE)


def test_an_unrestricted_caller_still_learns_which_tables_exist() -> None:
    assert _validate("payroll", "salary", None) != _validate("no_such_table", "salary", None)
