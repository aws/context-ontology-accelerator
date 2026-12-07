# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for list_datasources in induce_catalog — new sources table schema and filtering."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from coa_common.constants import RESOURCE_PREFIX


def _make_request(table_items: list[dict]) -> tuple[MagicMock, MagicMock]:
    """Build a mock FastAPI request with a DynamoDB table returning the given items."""
    mock_table = MagicMock()
    mock_table.scan.return_value = {"Items": table_items}

    mock_resource = MagicMock()
    mock_resource.Table.return_value = mock_table

    request = MagicMock()
    request.app.state.config = {
        "smus_datasources_table": f"{RESOURCE_PREFIX}-dev-sources",
        "smus_region": "us-east-1",
    }
    return request, mock_resource


@pytest.mark.unit
class TestListDatasourcesFiltering:
    """Tests that list_datasources correctly filters to DATABASE sources only."""

    def test_includes_glue_database_source(self):
        from coa_ontology.induce_catalog import list_datasources

        request, mock_resource = _make_request(
            [
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#abc",
                    "name": "my-db",
                    "status": "APPROVED",
                    "sourceType": "DATABASE",
                    "sourceSubType": "GLUE_DATABASE",
                    "tablesDiscovered": 5,
                    "tablesApproved": 3,
                    "namespaceId": "ns1",
                },
            ]
        )

        with patch("boto3.resource", return_value=mock_resource):
            result = list_datasources(request, "ns1")

        assert len(result) == 1
        assert result[0]["datasourceId"] == "abc"
        assert result[0]["sourceType"] == "DATABASE"

    def test_excludes_rdf_sparql_graph_source(self):
        """A graph source has no tables to induce from; its classes are imported."""
        from coa_ontology.induce_catalog import list_datasources

        request, mock_resource = _make_request(
            [
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#graph1",
                    "name": "support-graph",
                    "status": "APPROVED",
                    "sourceType": "DATABASE",
                    "sourceSubType": "RDF_SPARQL",
                    "namespaceId": "ns1",
                },
            ]
        )

        with patch("boto3.resource", return_value=mock_resource):
            result = list_datasources(request, "ns1")

        assert result == []

    @pytest.mark.parametrize(
        ("sk", "name", "source_sub_type", "tables_discovered", "tables_approved", "expected"),
        [
            pytest.param("SRC#jdbc1", "jdbc-db", "JDBC_DATABASE", 10, 10, "jdbc1", id="includes_jdbc_database_source"),
            # The DATABASE sub-types are an inline literal tuple here rather than the
            pytest.param(
                "SRC#conn1", "acme-sap", "CUSTOM_CONNECTOR", 4, 4, "conn1", id="includes_custom_connector_source"
            ),
            # Missing this sub-type fails CLOSED: the source never appears in the workbench's
            pytest.param(
                "SRC#dbx1",
                "acme-databricks",
                "DATABRICKS_SQL_WAREHOUSE",
                6,
                6,
                "dbx1",
                id="includes_databricks_sql_warehouse_source",
            ),
        ],
    )
    def test_list_datasources(self, sk, name, source_sub_type, tables_discovered, tables_approved, expected):
        from coa_ontology.induce_catalog import list_datasources

        request, mock_resource = _make_request(
            [
                {
                    "PK": "NS#ns1",
                    "SK": sk,
                    "name": name,
                    "status": "APPROVED",
                    "sourceType": "DATABASE",
                    "sourceSubType": source_sub_type,
                    "tablesDiscovered": tables_discovered,
                    "tablesApproved": tables_approved,
                    "namespaceId": "ns1",
                },
            ]
        )

        with patch("boto3.resource", return_value=mock_resource):
            result = list_datasources(request, "ns1")

        assert len(result) == 1
        assert result[0]["datasourceId"] == expected

    @pytest.mark.parametrize(
        ("sk", "name", "status", "source_type", "source_sub_type", "tables_discovered", "tables_approved"),
        [
            # An unrecognised DATABASE sub-type is dropped rather than induced on a guess.
            pytest.param(
                "SRC#future1",
                "not-yet-supported",
                "APPROVED",
                "DATABASE",
                "SOME_FUTURE_WAREHOUSE",
                1,
                1,
                id="excludes_an_unknown_database_sub_type",
            ),
            pytest.param("SRC#doc1", "my-docs", "COMPLETED", "DOCUMENTS", "S3", 0, 0, id="excludes_document_s3_source"),
            pytest.param(
                "SRC#up1", "upload", "COMPLETED", "DOCUMENTS", "LOCAL_UPLOAD", 0, 0, id="excludes_local_upload_source"
            ),
        ],
    )
    def test_list_datasources_table(
        self, sk, name, status, source_type, source_sub_type, tables_discovered, tables_approved
    ):
        from coa_ontology.induce_catalog import list_datasources

        request, mock_resource = _make_request(
            [
                {
                    "PK": "NS#ns1",
                    "SK": sk,
                    "name": name,
                    "status": status,
                    "sourceType": source_type,
                    "sourceSubType": source_sub_type,
                    "tablesDiscovered": tables_discovered,
                    "tablesApproved": tables_approved,
                    "namespaceId": "ns1",
                },
            ]
        )

        with patch("boto3.resource", return_value=mock_resource):
            result = list_datasources(request, "ns1")

        assert result == []

    def test_mixed_sources_only_returns_database(self):
        from coa_ontology.induce_catalog import list_datasources

        request, mock_resource = _make_request(
            [
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#db1",
                    "name": "glue-db",
                    "status": "APPROVED",
                    "sourceType": "DATABASE",
                    "sourceSubType": "GLUE_DATABASE",
                    "tablesDiscovered": 10,
                    "tablesApproved": 8,
                    "namespaceId": "ns1",
                },
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#doc1",
                    "name": "s3-docs",
                    "status": "COMPLETED",
                    "sourceType": "DOCUMENTS",
                    "sourceSubType": "S3",
                    "tablesDiscovered": 0,
                    "tablesApproved": 0,
                    "namespaceId": "ns1",
                },
                {
                    "PK": "NS#ns1",
                    "SK": "SRC#db2",
                    "name": "jdbc-db",
                    "status": "APPROVED",
                    "sourceType": "DATABASE",
                    "sourceSubType": "JDBC_DATABASE",
                    "tablesDiscovered": 5,
                    "tablesApproved": 5,
                    "namespaceId": "ns1",
                },
            ]
        )

        with patch("boto3.resource", return_value=mock_resource):
            result = list_datasources(request, "ns1")

        assert len(result) == 2
        ids = {r["datasourceId"] for r in result}
        assert ids == {"db1", "db2"}

    def test_returns_empty_when_no_table_configured(self):
        """Returns empty list when table name is not configured."""
        from coa_ontology.induce_catalog import list_datasources

        request = MagicMock()
        request.app.state.config = {}

        result = list_datasources(request, "ns1")

        assert result == []
