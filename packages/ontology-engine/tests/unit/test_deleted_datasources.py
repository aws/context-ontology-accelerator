# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``induce_catalog.deleted_datasources``: which datasources are deleted or being deleted from the namespace.

The version publish names them instead of reporting their tables as missing from the catalog, so a
datasource is reported only when the sources table says for certain that it has no row, or that its row
is ``DELETING`` or ``DELETE_FAILED``.
"""

from __future__ import annotations

import boto3
import pytest
from coa_common import namespace_resolver
from coa_ontology import induce_catalog

pytestmark = pytest.mark.unit

NS_ID = "0b0c4f4e-6a8f-4d55-9c3e-1d2a3b4c5d6e"
LIVE = "5f1d2c3b-0a9e-4b8c-8d7e-6f5a4b3c2d1e"
GONE = "9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c6b"


def _table(name: str):
    return boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName=name,
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture
def sources(monkeypatch):
    """The SMUS deployment's namespaces and sources tables, holding one namespace with one source (``LIVE``)."""
    from moto import mock_aws

    monkeypatch.setenv("CATALOG_SOURCE", "smus")
    monkeypatch.setenv("NAMESPACES_TABLE", "namespaces")
    monkeypatch.setenv("SOURCES_TABLE", "sources")
    monkeypatch.delenv("DATASOURCES_TABLE", raising=False)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setattr(namespace_resolver, "_RESOLVE_CACHE", {})
    with mock_aws():
        _table("namespaces").put_item(Item={"PK": f"NS#{NS_ID}", "SK": "METADATA", "dataZoneProjectId": "p-1"})
        table = _table("sources")
        table.put_item(Item={"PK": f"NS#{NS_ID}", "SK": f"SRC#{LIVE}", "status": "APPROVED"})
        yield table


def test_reports_the_datasources_with_no_row_in_the_namespace(sources):
    assert induce_catalog.deleted_datasources([LIVE, f"DS#{GONE}", f"SRC#{GONE}"], namespace=NS_ID) == [GONE]


@pytest.mark.parametrize("status", ["DELETING", "DELETE_FAILED"])
def test_reports_a_datasource_whose_row_is_being_deleted(sources, status):
    # DeleteSource sets the row to DELETING, the deletion deletes it last, and a failed cleanup leaves DELETE_FAILED.
    sources.put_item(Item={"PK": f"NS#{NS_ID}", "SK": f"SRC#{GONE}", "status": status})
    assert induce_catalog.deleted_datasources([LIVE, GONE], namespace=NS_ID) == [GONE]


@pytest.mark.parametrize("status", ["APPROVED", "SCANNING", "PENDING_REVIEW", "RESCAN_REVIEW", "SCAN_FAILED"])
def test_a_datasource_in_any_other_status_is_not_reported(sources, status):
    sources.put_item(Item={"PK": f"NS#{NS_ID}", "SK": f"SRC#{GONE}", "status": status})
    assert induce_catalog.deleted_datasources([GONE], namespace=NS_ID) == []


def test_a_row_under_another_namespace_does_not_count(sources):
    sources.put_item(Item={"PK": "NS#another-namespace", "SK": f"SRC#{GONE}", "status": "APPROVED"})
    assert induce_catalog.deleted_datasources([GONE], namespace=NS_ID) == [GONE]


def test_a_mock_datasource_is_not_looked_up(sources):
    assert induce_catalog.deleted_datasources(["ds-pc-insurance-mock"], namespace=NS_ID) == []


def test_the_datasources_table_setting_stands_in_for_an_unset_sources_table(sources, monkeypatch):
    monkeypatch.delenv("SOURCES_TABLE")
    monkeypatch.setenv("DATASOURCES_TABLE", "sources")
    assert induce_catalog.deleted_datasources([LIVE, GONE], namespace=NS_ID) == [GONE]


@pytest.mark.parametrize(
    ("variable", "value"),
    [("CATALOG_SOURCE", "http"), ("SOURCES_TABLE", ""), ("NAMESPACES_TABLE", "")],
    ids=["http-catalog", "no-sources-table", "no-namespaces-table"],
)
def test_nothing_is_reported_without_the_sources_table_the_catalog_read_uses(sources, monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    assert induce_catalog.deleted_datasources([GONE], namespace=NS_ID) == []


def test_nothing_is_reported_when_the_namespace_does_not_resolve(sources, caplog):
    assert induce_catalog.deleted_datasources([GONE], namespace="no-such-namespace") == []
    assert "namespace no-such-namespace could not be resolved" in caplog.text


def test_a_row_that_cannot_be_read_is_not_reported(sources, monkeypatch, caplog):
    monkeypatch.setenv("SOURCES_TABLE", "missing-table")
    assert induce_catalog.deleted_datasources([GONE], namespace=NS_ID) == []
    assert f"source {GONE} could not be read" in caplog.text
