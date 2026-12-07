# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the custom-connector → namespace binding at source-create.

A ``CUSTOM_CONNECTOR`` create must refuse a connector Lambda that is not tagged
for the calling namespace BEFORE any source row is stored or any Athena data
catalog is registered. The verdict rules themselves are covered in
tests/unit/database/test_connector_binding.py; here we assert the create path
wires them in — the 403, the absence of side effects on refusal, and the stripped
qualifier reaching ListTags.

Imports go through sources_handler first to resolve the documented circular
import with database_routes (see test_database_routes.py).
"""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("SOURCES_TABLE", "test-sources")
os.environ.setdefault("SOURCE_SCAN_JOBS_TABLE", "test-scan-jobs")
os.environ.setdefault("NAMESPACES_TABLE", "test-namespaces")
os.environ.setdefault("SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue")
os.environ.setdefault("SMUS_DOMAIN_ID", "test-domain-id")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import coa_sources.api.sources_handler  # noqa: F401, I001
import coa_sources.api.database_routes as _dr  # noqa: E402, I001
import coa_sources.database.connector_binding as _cb  # noqa: E402, I001
from coa_common.constants import namespace_tag_key  # noqa: E402
from tests.unit.conftest import dao_double  # noqa: E402

_DR = "coa_sources.api.database_routes"
_TAG = namespace_tag_key()
_NS = "550e8400-e29b-41d4-a716-446655440000"
_OTHER_NS = "660e8400-e29b-41d4-a716-446655440001"
_ACCOUNT = "111122223333"
_ARN = f"arn:aws:lambda:us-east-1:{_ACCOUNT}:function:acme-connector"


def _parse(result):
    return result["statusCode"], json.loads(result["body"]) if result.get("body") else {}


def _req(connector_function_arn=_ARN, database_name="widgets"):
    req = MagicMock()
    req.name = "my-connector"
    req.glue_configuration = None
    req.jdbc_configuration = None
    req.databricks_sql_warehouse_configuration = None
    req.sparql_configuration = None
    req.metadata_enrichment_enabled = None
    req.custom_connector_configuration = MagicMock()
    req.custom_connector_configuration.connector_function_arn = connector_function_arn
    req.custom_connector_configuration.database_name = database_name
    req.custom_connector_configuration.to_dict.return_value = {
        "connectorFunctionArn": connector_function_arn,
        "databaseName": database_name,
    }
    return req


def _source_puts(mock_dao) -> list[dict]:
    return [c.args[0] for c in mock_dao.put.call_args_list if str(c.args[0].get("SK", "")).startswith("SRC#")]


def _tags(monkeypatch, tags):
    monkeypatch.setattr(_cb, "list_function_tags", lambda function_arn, region: tags)


def _create(req, namespace_id=_NS):
    """Run ``_create_database_source`` with mocked AWS side effects.

    Returns ``(status, body, dao, register)`` so a test can assert both the status
    and whether a row/catalog was created.
    """
    mock_dao = dao_double()
    register = MagicMock()
    with (
        patch(f"{_DR}._get_dao", return_value=mock_dao),
        patch(f"{_DR}._get_scan_dao", return_value=dao_double()),
        patch(f"{_DR}._get_sqs", return_value=MagicMock()),
        patch(f"{_DR}.register_lambda_catalog", register),
        patch(f"{_DR}.delete_lambda_catalog", MagicMock()),
        patch(f"{_DR}.adjust_namespace_source_count"),
    ):
        status, body = _parse(_dr._create_database_source(req, namespace_id, namespace_language="en"))
    return status, body, mock_dao, register


@pytest.mark.unit
class TestCreateCustomConnectorBinding:
    def test_unbound_connector_returns_403_stores_no_row_registers_no_catalog(self, monkeypatch):
        _tags(monkeypatch, {_TAG: _OTHER_NS})
        status, body, dao, register = _create(_req())
        assert status == 403
        assert _TAG in body["error"] and _NS in body["error"]
        assert _ACCOUNT not in body["error"]
        assert _source_puts(dao) == []
        register.assert_not_called()

    def test_tag_that_cannot_be_read_is_a_refusal(self, monkeypatch):
        def _raise(function_arn, region):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "ListTags")

        monkeypatch.setattr(_cb, "list_function_tags", _raise)
        status, _, dao, register = _create(_req())
        assert status == 403
        assert _source_puts(dao) == []
        register.assert_not_called()

    def test_bound_connector_creates_the_source_and_registers_the_catalog(self, monkeypatch):
        _tags(monkeypatch, {_TAG: _NS})
        status, _, dao, register = _create(_req())
        assert status == 202
        assert len(_source_puts(dao)) == 1
        register.assert_called_once()

    def test_a_shared_connector_binds_each_listed_namespace(self, monkeypatch):
        _tags(monkeypatch, {_TAG: f"{_OTHER_NS} {_NS}"})
        status, _, dao, _ = _create(_req())
        assert status == 202
        assert len(_source_puts(dao)) == 1

    def test_the_qualifier_is_stripped_before_the_tag_is_read(self, monkeypatch):
        calls: list[str] = []

        def _list(function_arn, region):
            calls.append(function_arn)
            return {_TAG: _NS}

        monkeypatch.setattr(_cb, "list_function_tags", _list)
        status, _, _, _ = _create(_req(connector_function_arn=_ARN + ":PROD"))
        assert status == 202
        # ListTags saw the UNQUALIFIED ARN, since tags are on the function.
        assert calls == [_ARN]

    def test_a_second_namespace_cannot_attach_a_connector_bound_only_to_the_first(self, monkeypatch):
        """The exit-criteria scenario: a connector tagged only for the first
        namespace is refused when a second namespace names it, with no row stored
        and no catalog registered."""
        _tags(monkeypatch, {_TAG: _NS})  # bound to the FIRST namespace only
        status, _, dao, register = _create(_req(), namespace_id=_OTHER_NS)
        assert status == 403
        assert _source_puts(dao) == []
        register.assert_not_called()
