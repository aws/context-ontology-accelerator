# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for AthenaQueryExecutor."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlglot
from coa_common.constants import (
    CONNECTOR_BACKED_SUB_TYPES,
    DATABASE_SUB_TYPES,
    GRAPH_BACKED_SUB_TYPES,
    RESOURCE_PREFIX,
    DatabaseSubType,
)
from coa_serve.clients.athena import (
    _CATALOG_PATH_LABELS,
    AthenaQueryError,
    AthenaQueryExecutor,
)
from coa_serve.clients.sources_registry import SQLNamespaceScope
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall, UnsafeSQLError
from coa_serve.tier2.table_qualifier import real_tables


@pytest.mark.unit
class TestAthenaValidation:
    """Test namespace validation and SQL safety (via centralized firewall)."""

    async def test_workgroup_prefix(self):
        with patch("boto3.client"), patch("boto3.resource"):
            executor = AthenaQueryExecutor(workgroup_prefix="custom-", sources_table="t")
        executor._sources.resolve_workgroup = AsyncMock(return_value=None)
        assert await executor._resolve_workgroup("demo") == "custom-demo"


@pytest.mark.unit
class TestAthenaExecution:
    """Test query execution (mocked boto3)."""

    async def test_execute_success(self):
        with patch("boto3.client") as mock_boto:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena

            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-123"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {
                        "ColumnInfo": [
                            {"Name": "id", "Type": "bigint"},
                            {"Name": "name", "Type": "varchar"},
                        ]
                    },
                    "Rows": [
                        {"Data": [{"VarCharValue": "id"}, {"VarCharValue": "name"}]},  # header
                        {"Data": [{"VarCharValue": "1"}, {"VarCharValue": "Alice"}]},
                        {"Data": [{"VarCharValue": "2"}, {"VarCharValue": "Bob"}]},
                    ],
                }
            }

            with patch("boto3.resource"):
                executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")
            result = await executor.execute(
                "SELECT id, name FROM users",
                namespace="demo",
                database="mydb",
            )

            assert result.row_count == 2
            assert result.columns == ["id", "name"]
            assert result.rows[0]["id"] == "1"  # rows stay strings for existing consumers
            assert result.rows[0]["name"] == "Alice"
            assert result.column_types == {"id": "bigint", "name": "varchar"}
            assert result.truncated is False

    async def test_the_result_names_the_statement_athena_ran(self):
        """The console showed the SQL from before the executor capped it."""
        with patch("boto3.client") as mock_boto, patch("boto3.resource"):
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-1"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {"ResultSetMetadata": {"ColumnInfo": [{"Name": "id"}]}, "Rows": []}
            }
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")
            result = await executor.execute("SELECT id FROM person", namespace="demo", database="db", max_rows=1001)

        sent = mock_athena.start_query_execution.call_args.kwargs["QueryString"]
        assert result.sql == sent and sent.endswith("LIMIT 1001")

    async def test_invalid_timeout_raises(self):
        with patch("boto3.client"), patch("boto3.resource"):
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")

        with pytest.raises(ValueError, match="timeout_seconds must be 1-300"):
            await executor.execute(
                "SELECT 1",
                namespace="demo",
                timeout_seconds=0,
            )

        with pytest.raises(ValueError, match="timeout_seconds must be 1-300"):
            await executor.execute(
                "SELECT 1",
                namespace="demo",
                timeout_seconds=400,
            )

    async def test_invalid_sql_raises(self):
        with patch("boto3.client"), patch("boto3.resource"):
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")

        with pytest.raises(UnsafeSQLError):
            await executor.execute(
                "DROP TABLE users",
                namespace="demo",
            )

    async def test_prepared_statement_is_submitted_byte_for_byte(self):
        prepared = 'SELECT V1_t."amount" AS "v1" FROM "cat"."sales"."orders" AS V1_t ORDER BY V1_t."amount" LIMIT 7'
        with patch("boto3.client") as mock_boto, patch("boto3.resource"):
            athena_client = MagicMock()
            mock_boto.return_value = athena_client
            athena_client.start_query_execution.return_value = {"QueryExecutionId": "qid-prepared"}
            athena_client.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            athena_client.get_query_results.return_value = {
                "ResultSet": {"ResultSetMetadata": {"ColumnInfo": []}, "Rows": []}
            }
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")
        executor._sources.sql_namespace_scope = AsyncMock(
            return_value=SQLNamespaceScope(
                native_databases=frozenset(),
                federated_catalog_schemas=frozenset({("cat", "sales")}),
            )
        )

        await executor.execute(prepared, namespace="demo", max_rows=7)

        assert athena_client.start_query_execution.call_args.kwargs["QueryString"] == prepared
        executor._sources.sql_namespace_scope.assert_awaited_once_with("demo", fresh=True)

    async def test_foreign_qualified_database_is_denied_before_submission(self):
        with patch("boto3.client") as mock_boto, patch("boto3.resource"):
            athena_client = MagicMock()
            mock_boto.return_value = athena_client
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")

        executor._sources.sql_namespace_scope = AsyncMock(
            return_value=SQLNamespaceScope(
                native_databases=frozenset({"tenant_a_db"}),
                federated_catalog_schemas=frozenset(),
            )
        )
        with pytest.raises(AthenaQueryError, match="outside the requested namespace"):
            await executor.execute(
                "SELECT * FROM AwsDataCatalog.tenant_b_db.customers",
                namespace="tenant-a",
                database="tenant_a_db",
            )

        athena_client.start_query_execution.assert_not_called()

    async def test_qualified_database_is_denied_when_namespace_scope_is_unavailable(self):
        with patch("boto3.client") as mock_boto, patch("boto3.resource"):
            athena_client = MagicMock()
            mock_boto.return_value = athena_client
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")

        executor._sources.sql_namespace_scope = AsyncMock(return_value=None)
        with pytest.raises(AthenaQueryError, match="Unable to verify SQL references"):
            await executor.execute(
                "SELECT * FROM AwsDataCatalog.tenant_a_db.customers",
                namespace="tenant-a",
                database="tenant_a_db",
            )

        athena_client.start_query_execution.assert_not_called()

    async def test_table_function_is_refused_by_the_namespace_scope_check(self):
        # Behind validate(): the scope check no longer skips a statement whose only
        # catalog is named inside a pass-through call.
        with patch("boto3.client") as mock_boto, patch("boto3.resource"):
            athena_client = MagicMock()
            mock_boto.return_value = athena_client
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")

        executor._sources.sql_namespace_scope = AsyncMock(
            return_value=SQLNamespaceScope(
                native_databases=frozenset({"tenant_a_db"}), federated_catalog_schemas=frozenset()
            )
        )
        with pytest.raises(AthenaQueryError, match="outside the requested namespace"):
            await executor._authorize_qualified_references(
                "SELECT * FROM TABLE(pg.system.query(query => 'SELECT ssn FROM hr.salaries'))",
                "tenant-a",
                "AwsDataCatalog",
            )
        executor._sources.sql_namespace_scope.assert_awaited_once()

    async def test_table_function_is_refused_before_submission(self):
        with patch("boto3.client") as mock_boto, patch("boto3.resource"):
            athena_client = MagicMock()
            mock_boto.return_value = athena_client
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t")

        with pytest.raises(UnsafeSQLError, match="TableFunction"):
            await executor.execute(
                "SELECT o.id FROM orders o CROSS JOIN TABLE(system.query(query => 'SELECT 1')) t",
                namespace="tenant-a",
                database="tenant_a_db",
            )
        athena_client.start_query_execution.assert_not_called()


@pytest.mark.unit
class TestTableAliasDisambiguation:
    """Test _disambiguate_table_aliases.

    ``ONTOP_SQL`` is the real statement Ontop generated for a question about the
    largest orders against a custom-connector source. It failed against a live
    LAMBDA catalog with ``TYPE_MISMATCH: line 1:285: Expression V1 is not of
    type ROW``.
    """

    ONTOP_SQL = (
        'SELECT V1."order_id" AS "order_id1m11", V1."order_ts" AS "order_ts1m16", '
        'CAST(V1."total_amount" AS DOUBLE) AS "v1" FROM "orders" AS V1 '
        'WHERE V1."total_amount" IS NOT NULL '
        'ORDER BY CAST(V1."total_amount" AS DOUBLE) DESC LIMIT 10'
    )

    def test_renames_the_table_alias_that_collides_with_a_projection_alias(self):
        result = AthenaQueryExecutor._disambiguate_table_aliases(self.ONTOP_SQL)
        # The projection alias must survive: callers bind result columns by name,
        # so renaming that side instead would break them.
        assert '"v1"' in result
        # No bare V1 qualifier may remain in any case, or ORDER BY still resolves
        # it to the projection alias.
        assert "V1." not in result

    def test_keeps_every_column_bound_to_its_renamed_table(self):
        result = AthenaQueryExecutor._disambiguate_table_aliases(self.ONTOP_SQL)
        # Every reference must move together; a partial rename yields "column
        # cannot be resolved" rather than a clean failure. Asserted as a count
        # conservation rather than a literal, so the test states the invariant
        # instead of restating the fixture.
        qualified_before = self.ONTOP_SQL.count("V1.")
        assert result.count("V1_t.") == qualified_before
        assert result.lower().count("total_amount") == self.ONTOP_SQL.lower().count("total_amount")
        assert "order_id" in result and "order_ts" in result

    @pytest.mark.parametrize(
        "case_sql",
        [
            pytest.param(
                'SELECT V1."amount" AS "v0" FROM "orders" AS V1 ORDER BY V1."amount" DESC',
                id="no_collision_leaves_sql_untouched",
            ),
            pytest.param("NOT VALID SQL {{{", id="invalid_sql_returns_original"),
            pytest.param('SELECT "amount" AS "v1" FROM "orders"', id="unaliased_tables_are_left_alone"),
        ],
    )
    def test_no_collision_leaves_sql_untouched_cases(self, case_sql):
        # V1 vs v0 — the numbers do not meet, so nothing needs repairing.
        sql = case_sql
        assert AthenaQueryExecutor._disambiguate_table_aliases(sql) == sql

    def test_collision_is_detected_across_case(self):
        # Trino folds identifiers regardless of quoting, so "V1" and "v1" are one
        # name to it even though they differ as Python strings.
        sql = 'SELECT CAST(v1."amount" AS DOUBLE) AS "V1" FROM "orders" AS v1 ORDER BY v1."amount"'
        assert AthenaQueryExecutor._disambiguate_table_aliases(sql) != sql

    def test_generated_alias_avoids_a_second_collision(self):
        # A table already aliased V1_t must not be collided with by the rename.
        sql = (
            'SELECT CAST(V1."amount" AS DOUBLE) AS "v1", V1_t."x" AS "c" '
            'FROM "orders" AS V1 JOIN "other" AS V1_t ON V1."id" = V1_t."id"'
        )
        result = AthenaQueryExecutor._disambiguate_table_aliases(sql)
        assert "v1_t1" in result.lower()

    def test_multiple_colliding_aliases_are_each_renamed(self):
        sql = (
            'SELECT CAST(V1."a" AS DOUBLE) AS "v1", CAST(V2."b" AS DOUBLE) AS "v2" '
            'FROM "x" AS V1 JOIN "y" AS V2 ON V1."id" = V2."id"'
        )
        result = AthenaQueryExecutor._disambiguate_table_aliases(sql)
        assert "V1." not in result
        assert "V2." not in result

    def test_nested_distinct_aliases_are_repaired_within_each_select_scope(self):
        sql = (
            'SELECT V1."outer_amount" AS "v1" FROM "outer_orders" AS V1 '
            'WHERE EXISTS (SELECT V2."inner_id" AS "v2" FROM "inner_orders" AS V2 '
            'WHERE V2."outer_id" = V1."outer_id") ORDER BY V1."outer_amount"'
        )
        prepared = AthenaQueryExecutor.prepare_sql(sql, 7)

        assert 'V1_t."outer_amount"' in prepared
        assert 'V2_t."inner_id"' in prepared
        assert 'V2_t."outer_id" = V1_t."outer_id"' in prepared
        assert prepared.upper().count("LIMIT 7") == 1
        assert AthenaQueryExecutor.prepare_sql(prepared, 7) == prepared

    def test_nested_alias_reuse_is_repaired_within_each_select_scope(self):
        sql = (
            'SELECT V1."outer_amount" AS "v1" FROM "outer_orders" AS V1 '
            'WHERE EXISTS (SELECT V1."inner_id" AS "v1" FROM "inner_orders" AS V1 '
            'WHERE V1."outer_id" = V1."inner_id") ORDER BY V1."outer_amount"'
        )
        prepared = AthenaQueryExecutor.prepare_sql(sql, 7)

        assert prepared == (
            'SELECT V1_t."outer_amount" AS "v1" FROM "outer_orders" AS V1_t '
            'WHERE EXISTS(SELECT V1_t."inner_id" AS "v1" FROM "inner_orders" AS V1_t '
            'WHERE V1_t."outer_id" = V1_t."inner_id") ORDER BY V1_t."outer_amount" LIMIT 7'
        )
        assert prepared.upper().count("LIMIT 7") == 1
        assert AthenaQueryExecutor.prepare_sql(prepared, 7) == prepared


@pytest.mark.unit
class TestFederationFailureExplanation:
    """Test _explain_federation_failure."""

    @pytest.mark.parametrize(
        ("case_exc", "expected_text", "case_expected_text", "case_expected_text_2", "case_expected_text_3"),
        [
            pytest.param(
                "Athena query FAILED: Insufficient permissions to execute the query.",
                "lambda:InvokeFunction",
                "serve runtime role",
                "coa:connector",
                "scldevds_abc123",
                id="invoke_denial_names_the_grant_and_the_role",
            ),
            # SSE-KMS with a tagged key is mandatory, so the hint must name both.
            pytest.param(
                "Athena query FAILED: Access Denied (Service: Amazon S3; Status Code: 403; "
                "Error Code: AccessDenied; Request ID: ABC)",
                "s3:GetObject",
                "connectors/<connectorId>/spills/",
                "coa:connector-spill",
                "kms:Decrypt",
                id="spill_denial_names_the_bucket_policy_and_prefix",
            ),
        ],
    )
    def test_invoke_denial_names_the_grant_and_the_role_cases(
        self, case_exc, expected_text, case_expected_text, case_expected_text_2, case_expected_text_3
    ):
        exc = AthenaQueryError(case_exc)
        result = AthenaQueryExecutor._explain_federation_failure(exc, "scldevds_abc123")
        assert expected_text in str(result)
        assert case_expected_text in str(result)
        assert case_expected_text_2 in str(result)
        assert case_expected_text_3 in str(result)

    def test_the_original_message_is_preserved(self):
        # Operators grep for Athena's own wording, and the request id is the only
        # handle AWS support can act on — neither may be dropped.
        exc = AthenaQueryError("Athena query FAILED: Access Denied (Service: Amazon S3; Request ID: XYZ789)")
        assert "Request ID: XYZ789" in str(AthenaQueryExecutor._explain_federation_failure(exc, "cat"))

    def test_glue_native_path_is_untouched(self):
        # No catalog means no federation, so the connector hints would be wrong.
        exc = AthenaQueryError("Athena query FAILED: Insufficient permissions to execute the query.")
        assert AthenaQueryExecutor._explain_federation_failure(exc, "") is exc

    def test_unrecognised_failures_pass_through_unchanged(self):
        # Guessing a cause for a syntax error would send the reader to IAM for a
        # problem that is in their query.
        exc = AthenaQueryError("Athena query FAILED: SYNTAX_ERROR: line 1:8: mismatched input")
        assert AthenaQueryExecutor._explain_federation_failure(exc, "scldevds_abc123") is exc


@pytest.mark.unit
class TestFullyQualifiedSQLSkipsCatalogResolution:
    """Cross-catalog SQL must reach Athena verbatim.

    A statement whose every table carries its own catalog is context-independent
    (verified live: it succeeds with a nonexistent context Database and with no
    context at all), so resolving ONE catalog for it is meaningless.
    """

    def _mock_athena(self, mock_boto):
        mock_athena = MagicMock()
        mock_boto.return_value = mock_athena
        mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-xcat"}
        mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
        mock_athena.get_query_results.return_value = {
            "ResultSet": {
                "ResultSetMetadata": {"ColumnInfo": [{"Name": "cnt"}]},
                "Rows": [{"Data": [{"VarCharValue": "cnt"}]}, {"Data": [{"VarCharValue": "7"}]}],
            }
        }
        return mock_athena

    @staticmethod
    async def _qualified_sql() -> str:
        """The cross-catalog statement as the qualifier actually writes it.

        Built through ``qualify_cross_source_sql`` so the test tracks the qualifier's real output.
        """
        from coa_serve.tier2.table_qualifier import qualify_cross_source_sql

        sources = {
            "src-pg": {"athenaDataCatalogName": "pg_cat", "discoveredSchemas": ["public"]},
            "src-glue": {"glueDatabaseName": "insurance"},
        }
        registry = AsyncMock()
        registry.get_source.side_effect = lambda namespace, data_source_id: sources.get(data_source_id, {})
        routing = {
            "claims": {"datasourceId": "src-pg", "sourceSchema": "public"},
            "policies": {"datasourceId": "src-glue", "sourceSchema": "insurance"},
        }
        return await qualify_cross_source_sql(
            "SELECT COUNT(*) AS cnt FROM claims a JOIN policies b ON a.id = b.claim_id",
            routing,
            registry,
            namespace="ns-123",
        )

    async def test_cross_catalog_sql_is_not_rewritten(self):
        sql = await self._qualified_sql()
        # Guard the fixture itself: if the qualifier stopped producing 3-part names
        # the assertions below would be vacuous rather than failing.
        assert '"pg_cat"."public".claims' in sql and '"awsdatacatalog"."insurance".policies' in sql, sql
        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = self._mock_athena(mock_boto)
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            mock_table.get_item.return_value = {"Item": None}
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="coa-sources")

        # Namespace-scope authorization runs on every qualified reference, so grant a
        # scope covering exactly the two refs the qualifier wrote; the verbatim
        # invariant below is then what is under test.
        executor._sources.sql_namespace_scope = AsyncMock(
            return_value=SQLNamespaceScope(
                native_databases=frozenset({"insurance"}),
                federated_catalog_schemas=frozenset({("pg_cat", "public")}),
            )
        )

        await executor.execute(sql, namespace="ns-123")

        sent = mock_athena.start_query_execution.call_args[1]["QueryString"]
        # Verbatim: every table reference the qualifier wrote survives untouched.
        for table in real_tables(sqlglot.parse_one(sql, dialect="trino")):
            assert table.sql(dialect="trino") in sent, f"{table.sql(dialect='trino')} was rewritten. sent={sent!r}"
        # No catalog RESOLUTION was needed to route it: the source-metadata table is
        # never queried to pick a single (catalog, database) for the statement.
        # (sql_namespace_scope above is authorization, not routing, and is mocked.)
        mock_table.query.assert_not_called()

    async def test_bare_sql_still_resolves_a_catalog(self):
        """The unqualified path is untouched — it still consults the registry."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = self._mock_athena(mock_boto)
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            source = {
                "sourceId": "S1",
                "sourceType": "DATABASE",
                "athenaDataCatalogName": "scldevds_abc123",
                "discoveredSchemas": ["public"],
                "queryable": True,
                "status": "ACTIVE",
                "configuration": json.dumps({}),
            }
            mock_table.query.return_value = {"Items": [source]}
            mock_table.get_item.side_effect = lambda **kwargs: (
                {"Item": source} if kwargs.get("ConsistentRead") is True else {"Item": None}
            )
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="coa-sources")

        await executor.execute("SELECT COUNT(*) AS cnt FROM claims", namespace="ns-123")

        ctx = mock_athena.start_query_execution.call_args[1]["QueryExecutionContext"]
        assert ctx["Catalog"] == "scldevds_abc123"
        assert ctx["Database"] == "public"
        assert any(call.kwargs.get("ConsistentRead") is True for call in mock_table.get_item.call_args_list)


@pytest.mark.unit
class TestFederatedCatalogResolution:
    """Test that federated catalog sources route correctly."""

    async def test_federated_source_uses_discovered_schemas(self):
        """When athenaDataCatalogName + discoveredSchemas set, uses first discovered schema."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            source = {
                "sourceId": "S1",
                "sourceType": "DATABASE",
                "athenaDataCatalogName": "scldevds_abc123",
                "discoveredSchemas": ["public", "analytics"],
                "queryable": True,
                "status": "ACTIVE",
                "configuration": json.dumps({"schemaName": "ignored"}),
            }
            mock_table.query.return_value = {"Items": [source]}
            mock_table.get_item.side_effect = lambda **kwargs: (
                {"Item": source}
                if kwargs.get("ConsistentRead") is True
                else {"Item": {"athenaWorkgroupName": f"{RESOURCE_PREFIX}-dev-ns-123"}}
            )
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-fed"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "cnt"}]},
                    "Rows": [
                        {"Data": [{"VarCharValue": "cnt"}]},
                        {"Data": [{"VarCharValue": "42"}]},
                    ],
                }
            }

            executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources", sources_registry=None)
            executor._sources._table_name = "coa-sources"

        result = await executor.execute(
            "SELECT COUNT(*) FROM income",
            namespace="ns-123",
        )

        call_kwargs = mock_athena.start_query_execution.call_args[1]
        assert call_kwargs["QueryExecutionContext"]["Catalog"] == "scldevds_abc123"
        assert call_kwargs["QueryExecutionContext"]["Database"] == "public"
        assert result.row_count == 1
        assert any(call.kwargs.get("ConsistentRead") is True for call in mock_table.get_item.call_args_list)

    async def test_not_queryable_source_is_refused(self):
        """When queryable is explicitly False, no query is submitted."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            mock_table.query.return_value = {
                "Items": [
                    {
                        "sourceType": "DATABASE",
                        "athenaDataCatalogName": "scldevds_abc123",
                        "queryable": False,
                        "configuration": json.dumps({}),
                    }
                ]
            }
            mock_table.get_item.return_value = {"Item": None}
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-nq"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "x"}]},
                    "Rows": [{"Data": [{"VarCharValue": "x"}]}],
                }
            }

            with patch.dict("os.environ", {"ATHENA_DATABASE": "fallback_db"}):
                executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources")

        with pytest.raises(AthenaQueryError, match="source is not queryable"):
            await executor.execute("SELECT 1 as x", namespace="ns-123")
        mock_athena.start_query_execution.assert_not_called()

    @pytest.mark.parametrize("status", ["DELETING", "DELETE_FAILED"])
    async def test_leaving_source_is_refused(self, status):
        """A source being deleted (DELETING / DELETE_FAILED) is not addressed on the
        Athena federation route even while its row lingers queryable."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            mock_table.query.return_value = {
                "Items": [
                    {
                        "sourceType": "DATABASE",
                        "athenaDataCatalogName": "scldevds_abc123",
                        "queryable": True,
                        "status": status,
                        "configuration": json.dumps({}),
                    }
                ]
            }
            mock_table.get_item.return_value = {"Item": None}
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-leaving"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "x"}]},
                    "Rows": [{"Data": [{"VarCharValue": "x"}]}],
                }
            }

            with patch.dict("os.environ", {"ATHENA_DATABASE": "fallback_db"}):
                executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources")

        with pytest.raises(AthenaQueryError, match="source is not queryable"):
            await executor.execute("SELECT 1 as x", namespace="ns-123")
        mock_athena.start_query_execution.assert_not_called()

    async def test_glue_source_uses_athena_database(self):
        """Glue native source uses athenaDatabase field."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            source = {
                "sourceId": "src-glue",
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "athenaDatabase": "my_glue_db",
                "queryable": True,
                "configuration": json.dumps({"databaseName": "ignored"}),
            }
            mock_table.query.return_value = {"Items": [source]}
            mock_table.get_item.return_value = {"Item": source}
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-g"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "x"}]},
                    "Rows": [{"Data": [{"VarCharValue": "x"}]}],
                }
            }

            executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources")

        await executor.execute("SELECT 1", namespace="ns-123", data_source_id="src-glue")

        call_kwargs = mock_athena.start_query_execution.call_args[1]
        assert call_kwargs["QueryExecutionContext"]["Database"] == "my_glue_db"
        assert call_kwargs["QueryExecutionContext"]["Catalog"] == "AwsDataCatalog"


@pytest.mark.unit
class TestAthenaDatabaseResolution:
    """Test per-namespace database resolution via SourcesRegistry."""

    async def test_uses_resolved_database_from_ddb(self):
        """When data_source_id resolves to a database, that database is used in the query."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            source = {
                "sourceId": "src-456",
                "sourceType": "DATABASE",
                "queryable": True,
                "configuration": json.dumps({"databaseName": "bird_test_db_catalog"}),
            }
            mock_table.query.return_value = {"Items": [source]}
            mock_table.get_item.return_value = {"Item": source}
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-1"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "count"}]},
                    "Rows": [
                        {"Data": [{"VarCharValue": "count"}]},
                        {"Data": [{"VarCharValue": "42"}]},
                    ],
                }
            }

            executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources")

        await executor.execute(
            "SELECT count(*) as count FROM bird_public_claim",
            namespace="ns-123",
            data_source_id="src-456",
        )

        call_kwargs = mock_athena.start_query_execution.call_args[1]
        assert call_kwargs["QueryExecutionContext"]["Database"] == "bird_test_db_catalog"

    async def test_empty_id_multi_database_source_bare_sql_refuses(self):
        """With an empty data_source_id and >=2 DATABASE sources, a bare
        (unqualified) statement must be REFUSED, not silently pinned to the first
        DATABASE source (which ran same-named tables against the wrong database)."""
        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            # Three DATABASE sources sharing a `customers` table — the same-name shape.
            mock_table.query.return_value = {
                "Items": [
                    {"sourceType": "DATABASE", "glueDatabaseName": "analytics", "queryable": True},
                    {"sourceType": "DATABASE", "glueDatabaseName": "sales", "queryable": True},
                    {"sourceType": "DATABASE", "glueDatabaseName": "billing", "queryable": True},
                ]
            }
            mock_table.get_item.return_value = {"Item": None}
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="coa-sources")

        with pytest.raises(AthenaQueryError, match="ambiguous source"):
            await executor.execute("SELECT COUNT(*) FROM customers", namespace="ns-tri", data_source_id="")
        # Never dispatched to Athena — refused before start_query_execution.
        mock_athena.start_query_execution.assert_not_called()

    async def test_empty_id_single_database_source_bare_sql_still_pins(self):
        """No regression: with exactly ONE DATABASE source, an empty id + bare SQL
        still resolves to that sole source (the legitimate single-source case)."""
        import json

        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            mock_table.query.return_value = {
                "Items": [
                    {
                        "sourceType": "DATABASE",
                        "glueDatabaseName": "only_db",
                        "queryable": True,
                        "configuration": json.dumps({}),
                    }
                ]
            }
            mock_table.get_item.return_value = {"Item": None}
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-solo"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "c"}]},
                    "Rows": [{"Data": [{"VarCharValue": "c"}]}],
                }
            }
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="coa-sources")

        await executor.execute("SELECT COUNT(*) AS c FROM customers", namespace="ns-solo", data_source_id="")
        ctx = mock_athena.start_query_execution.call_args[1]["QueryExecutionContext"]
        assert ctx["Database"] == "only_db"

    async def test_empty_id_multi_source_but_fully_qualified_sql_does_not_raise(self):
        """No regression: with an empty data_source_id and >=2 DATABASE
        sources, a FULLY catalog-qualified statement must still run (via the
        neutral-context path) — the same-name refusal applies ONLY to bare SQL, since
        qualified names are context-independent and route themselves."""
        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            # >=2 DATABASE sources — the same ambiguous namespace as the refuse test.
            mock_table.query.return_value = {
                "Items": [
                    {"sourceType": "DATABASE", "glueDatabaseName": "analytics", "queryable": True},
                    {"sourceType": "DATABASE", "glueDatabaseName": "billing", "queryable": True},
                ]
            }
            mock_table.get_item.return_value = {"Item": None}
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-q"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "c"}]},
                    "Rows": [{"Data": [{"VarCharValue": "c"}]}],
                }
            }
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="coa-sources")
            # sql_namespace_scope covers the two qualified refs so authorization passes.
            executor._sources.sql_namespace_scope = AsyncMock(
                return_value=SQLNamespaceScope(
                    native_databases=frozenset({"analytics", "billing"}),
                    federated_catalog_schemas=frozenset(),
                )
            )

        # Fully qualified across two databases of AwsDataCatalog, empty id → must NOT raise.
        await executor.execute(
            'SELECT COUNT(*) AS c FROM "awsdatacatalog"."analytics".customers a '
            'JOIN "awsdatacatalog"."billing".invoices b ON a.id = b.cid',
            namespace="ns-tri",
            data_source_id="",
        )
        # Neutral context: no single database pinned.
        ctx = mock_athena.start_query_execution.call_args[1]["QueryExecutionContext"]
        assert ctx["Database"] == executor._default_database

    async def test_refuses_when_the_requested_source_is_missing(self):
        """An unresolved source must not run against the root catalog's default database."""
        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            mock_table.get_item.return_value = {"Item": None}
            mock_table.query.return_value = {"Items": []}
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-2"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "x"}]},
                    "Rows": [{"Data": [{"VarCharValue": "x"}]}],
                }
            }

            with patch.dict("os.environ", {"ATHENA_DATABASE": "fallback_db"}):
                executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources")

            with pytest.raises(AthenaQueryError, match="source.*not found"):
                await executor.execute(
                    "SELECT 1 as x",
                    namespace="ns-123",
                    data_source_id="missing-source",
                )

        mock_athena.start_query_execution.assert_not_called()

    async def test_refuses_when_source_inventory_is_unavailable(self):
        sources = MagicMock()
        sources.available = False
        with patch("boto3.client"):
            executor = AthenaQueryExecutor(region="us-west-2", sources_registry=sources)

        with pytest.raises(AthenaQueryError, match="source inventory is unavailable"):
            await executor._resolve_catalog_and_database("ns-123", "S1", "")

    async def test_refuses_an_explicit_source_when_inventory_is_truncated(self):
        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            mock_table.query.return_value = {
                "Items": [
                    {
                        "sourceId": "S1",
                        "sourceType": "DATABASE",
                        "queryable": True,
                        "athenaDatabase": "sales",
                    }
                ],
                "LastEvaluatedKey": {"PK": "NS#ns-123", "SK": "SRC#S1"},
            }
            mock_table.get_item.return_value = {
                "Item": {
                    "sourceId": "S1",
                    "sourceType": "DATABASE",
                    "queryable": True,
                    "athenaDatabase": "sales",
                }
            }
            executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources")

        with pytest.raises(AthenaQueryError, match="inventory.*incomplete"):
            await executor.execute(
                "SELECT COUNT(*) FROM orders",
                namespace="ns-123",
                data_source_id="S1",
            )
        mock_athena.start_query_execution.assert_not_called()

    async def test_refuses_source_without_database_metadata_before_submission(self):
        sources = MagicMock()
        sources.available = True
        source = {"sourceId": "S1", "sourceType": "DATABASE", "queryable": True}
        sources.admission_source_inventory = AsyncMock(return_value=[source])
        sources.admission_source = AsyncMock(return_value=source)
        sources.parse_configuration.return_value = {}
        with patch("boto3.client") as mock_boto:
            executor = AthenaQueryExecutor(region="us-west-2", sources_registry=sources)

        with pytest.raises(AthenaQueryError, match="database metadata"):
            await executor.execute("SELECT COUNT(*) FROM orders", namespace="ns-123", data_source_id="S1")
        mock_boto.return_value.start_query_execution.assert_not_called()

    @pytest.mark.parametrize(
        "source",
        [
            {"sourceId": "other", "sourceType": "DATABASE", "queryable": True, "athenaDatabase": "sales"},
            {"sourceId": "S1", "sourceType": "DATABASE", "athenaDatabase": "sales"},
        ],
        ids=["source-id-mismatch", "queryable-unknown"],
    )
    async def test_refuses_unproven_explicit_source_identity_or_queryable_state(self, source):
        sources = MagicMock()
        sources.available = True
        sources.admission_source_inventory = AsyncMock(return_value=[source])
        sources.admission_source = AsyncMock(return_value=source)
        with patch("boto3.client"):
            executor = AthenaQueryExecutor(region="us-west-2", sources_registry=sources)

        with pytest.raises(AthenaQueryError):
            await executor._resolve_catalog_and_database("ns-123", "S1", "")

    @pytest.mark.parametrize(
        "source",
        [
            {"sourceId": "S1", "queryable": False},
            {"sourceId": "S1", "queryable": True, "status": "DELETING"},
        ],
    )
    async def test_refuses_when_the_requested_source_is_not_queryable(self, source):
        sources = MagicMock()
        sources.available = True
        source = {"sourceType": "DATABASE", **source}
        sources.admission_source_inventory = AsyncMock(return_value=[source])
        sources.admission_source = AsyncMock(return_value=source)
        with patch("boto3.client"):
            executor = AthenaQueryExecutor(region="us-west-2", sources_registry=sources)

        with pytest.raises(AthenaQueryError, match="source is not queryable"):
            await executor._resolve_catalog_and_database("ns-123", "S1", "")

    async def test_cached_active_source_is_refused_when_strong_admission_read_is_leaving(self):
        cached = {
            "sourceId": "S1",
            "sourceType": "DATABASE",
            "queryable": True,
            "status": "ACTIVE",
            "athenaDatabase": "sales",
        }
        fresh = {**cached, "status": "DELETING"}
        sources = MagicMock()
        sources.available = True
        sources.admission_source_inventory = AsyncMock(return_value=[cached])
        sources.admission_source = AsyncMock(return_value=fresh)
        with patch("boto3.client"):
            executor = AthenaQueryExecutor(region="us-west-2", sources_registry=sources)

        with pytest.raises(AthenaQueryError, match="source is not queryable"):
            await executor._resolve_catalog_and_database("ns-123", "S1", "")

        sources.admission_source.assert_awaited_once_with("ns-123", "S1")

    async def test_unqualified_source_uniqueness_uses_uncached_admission_inventory(self):
        cached = {
            "sourceId": "S1",
            "sourceType": "DATABASE",
            "queryable": True,
            "status": "ACTIVE",
            "athenaDatabase": "sales",
        }
        added = {
            "sourceId": "S2",
            "sourceType": "DATABASE",
            "queryable": True,
            "status": "ACTIVE",
            "athenaDatabase": "sales_archive",
        }
        sources = MagicMock()
        sources.available = True
        sources.list_sources = AsyncMock(return_value=[cached])
        sources.admission_source_inventory = AsyncMock(return_value=[cached, added])
        sources.admission_source = AsyncMock(return_value=cached)
        sources.lookup_source = AsyncMock(return_value=cached)
        with patch("boto3.client"):
            executor = AthenaQueryExecutor(region="us-west-2", sources_registry=sources)

        with pytest.raises(AthenaQueryError, match="ambiguous source"):
            await executor._resolve_catalog_and_database("ns-123", "", "")

        sources.admission_source_inventory.assert_awaited_once_with("ns-123")
        sources.admission_source.assert_not_awaited()
        sources.list_sources.assert_not_awaited()
        sources.lookup_source.assert_not_awaited()

    async def test_explicit_database_param_skips_ddb(self):
        """When database param is passed explicitly, DDB is not queried."""
        with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table

            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-3"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.return_value = {
                "ResultSet": {
                    "ResultSetMetadata": {"ColumnInfo": [{"Name": "x"}]},
                    "Rows": [{"Data": [{"VarCharValue": "x"}]}],
                }
            }

            executor = AthenaQueryExecutor(region="us-west-2", sources_table="coa-sources")

        await executor.execute(
            "SELECT 1 as x",
            namespace="ns-123",
            database="explicit_db",
        )

        call_kwargs = mock_athena.start_query_execution.call_args[1]
        assert call_kwargs["QueryExecutionContext"]["Database"] == "explicit_db"
        mock_table.get_item.assert_not_called()


@pytest.mark.unit
class TestResultPagination:
    """Athena returns at most 1000 rows per call; results must page via NextToken.

    Regression coverage for the silent-truncation bug: `_get_results` issued a
    single GetQueryResults call and discarded `NextToken`, so every result set
    was capped at 999 rows (1000 minus the header) regardless of max_rows. It
    surfaced in benchmarking as four TPC-H queries returning exactly 999 rows.
    """

    @staticmethod
    def _page(start: int, count: int, *, header: bool, token: str | None):
        """Build one GetQueryResults page. The header row appears ONLY on page 1."""
        rows = []
        if header:
            rows.append({"Data": [{"VarCharValue": "id"}]})
        rows += [{"Data": [{"VarCharValue": str(i)}]} for i in range(start, start + count)]
        page = {"ResultSet": {"ResultSetMetadata": {"ColumnInfo": [{"Name": "id"}]}, "Rows": rows}}
        if token:
            page["NextToken"] = token
        return page

    async def _run(self, pages, max_rows):
        with patch("boto3.client") as mock_boto:
            mock_athena = MagicMock()
            mock_boto.return_value = mock_athena
            mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid"}
            mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            mock_athena.get_query_results.side_effect = pages
            with patch("boto3.resource"):
                ex = AthenaQueryExecutor(region="us-east-1", sources_table="t")
            res = await ex.execute("SELECT id FROM t", namespace="demo", database="db", max_rows=max_rows)
            return res, mock_athena

    async def test_follows_next_token_across_pages(self):
        """2500 rows across 3 pages must all be returned, not truncated at 999."""
        pages = [
            self._page(0, 1000, header=True, token="t1"),
            self._page(1000, 1000, header=False, token="t2"),
            self._page(2000, 500, header=False, token=None),
        ]
        res, mock_athena = await self._run(pages, 5000)

        assert res.row_count == 2500, f"expected all 2500 rows, got {res.row_count}"
        assert mock_athena.get_query_results.call_count == 3
        assert res.truncated is False
        # No row lost or duplicated at page boundaries.
        assert res.rows[0]["id"] == "0"
        assert res.rows[999]["id"] == "999"
        assert res.rows[1000]["id"] == "1000"
        assert res.rows[-1]["id"] == "2499"

    async def test_header_stripped_only_on_first_page(self):
        """Stripping rows[1:] on every page would drop one real row per page."""
        pages = [
            self._page(0, 3, header=True, token="t1"),
            self._page(3, 3, header=False, token=None),
        ]
        res, _ = await self._run(pages, 100)
        assert [r["id"] for r in res.rows] == ["0", "1", "2", "3", "4", "5"]

    async def test_stops_at_max_rows_and_flags_truncated(self):
        pages = [
            self._page(0, 1000, header=True, token="t1"),
            self._page(1000, 1000, header=False, token="t2"),
        ]
        res, mock_athena = await self._run(pages, 1500)
        assert res.row_count == 1500
        assert res.truncated is True
        assert mock_athena.get_query_results.call_count == 2

    async def test_single_page_needs_one_call(self):
        pages = [self._page(0, 5, header=True, token=None)]
        res, mock_athena = await self._run(pages, 1000)
        assert res.row_count == 5
        assert res.truncated is False
        assert mock_athena.get_query_results.call_count == 1

    async def test_empty_result_set(self):
        pages = [self._page(0, 0, header=True, token=None)]
        res, _ = await self._run(pages, 1000)
        assert res.row_count == 0
        assert res.truncated is False


@pytest.mark.unit
class TestInjectLimitTrailingComment:
    """Regression: a trailing ``-- comment`` line must not swallow the appended LIMIT.

    Every textual-append fallback in ``_inject_limit`` used to append
    `` LIMIT n`` to the last line. LLM-generated SQL frequently ends with a
    ``-- comment`` line, so the cap landed inside the comment: the query
    parsed fine server-side and executed WITHOUT the scan cap.
    """

    def test_no_limit_with_trailing_comment_appends_on_new_line(self):
        sql = "SELECT a FROM t\n-- assumption: default scope"
        out = AthenaQueryExecutor._inject_limit(sql, 1000)
        assert out.splitlines()[-1].strip() == "LIMIT 1000", out

    def test_parse_failure_with_trailing_comment_appends_on_new_line(self):
        sql = "NOT VALID SQL AT ALL\n-- trailing"
        out = AthenaQueryExecutor._inject_limit(sql, 500)
        assert out.splitlines()[-1].strip() == "LIMIT 500", out

    def test_normal_append_still_caps(self):
        out = AthenaQueryExecutor._inject_limit("SELECT a FROM t", 100)
        assert "LIMIT 100" in out

    def test_existing_outer_limit_within_cap_unchanged(self):
        sql = "SELECT a FROM t LIMIT 5"
        assert AthenaQueryExecutor._inject_limit(sql, 100) == sql


def _wire_source_row(mock_boto, mock_res, item):
    """Point a mocked Athena client and sources table at one DDB source row."""
    import json

    mock_athena = MagicMock()
    mock_boto.return_value = mock_athena
    mock_table = MagicMock()
    mock_res.return_value.Table.return_value = mock_table
    mock_table.query.return_value = {"Items": [{"configuration": json.dumps({}), **item}]}
    mock_table.get_item.return_value = {"Item": {"athenaWorkgroupName": f"{RESOURCE_PREFIX}-dev-ns-123"}}
    mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-conn"}
    mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
    mock_athena.get_query_results.return_value = {
        "ResultSet": {
            "ResultSetMetadata": {"ColumnInfo": [{"Name": "cnt"}]},
            "Rows": [{"Data": [{"VarCharValue": "cnt"}]}, {"Data": [{"VarCharValue": "7"}]}],
        }
    }
    return mock_athena


def _executor_for_source_row(item, scope=None):
    """Build an executor over a namespace holding one source row; return it and the client.

    Returns the Athena mock rather than its call kwargs, so a caller can assert
    ``start_query_execution`` was NOT called. ``scope`` pins
    ``SourcesRegistry.sql_namespace_scope``.
    """
    with patch("boto3.client") as mock_boto, patch("boto3.resource") as mock_res:
        mock_athena = _wire_source_row(mock_boto, mock_res, item)
        executor = AthenaQueryExecutor(region="us-east-1", sources_table="coa-sources")
        executor._sources._table_name = "coa-sources"
    if scope is not None:
        executor._sources.sql_namespace_scope = AsyncMock(return_value=scope)
    return executor, mock_athena


async def _start_query_kwargs(item, sql="SELECT COUNT(*) FROM orders"):
    """Run ``sql`` against a namespace holding one source row; return Athena's kwargs.

    Shared by the custom-connector and Databricks resolution suites so neither can
    drift from the other on how the source record reaches the executor.
    """
    executor, mock_athena = _executor_for_source_row(item)
    await executor.execute(sql, namespace="ns-123")
    return mock_athena.start_query_execution.call_args[1]


@pytest.mark.unit
class TestCustomConnectorCatalogResolution:
    """A custom-connector source resolves its own Lambda-backed catalog."""

    async def _execute(self, item, sql="SELECT COUNT(*) FROM orders"):
        return await _start_query_kwargs(item, sql)

    async def test_uses_the_lambda_catalog_and_discovered_database(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "CUSTOM_CONNECTOR",
                "athenaDataCatalogName": "coadevds_abc123",
                "athenaDatabase": "widgets",
                "discoveredSchemas": ["widgets"],
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "coadevds_abc123"
        assert kwargs["QueryExecutionContext"]["Database"] == "widgets"

    # `widgets_orders` is a real table its connector exposes; `orders` is not.
    async def test_does_not_rewrite_a_table_name_that_starts_with_the_database(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "CUSTOM_CONNECTOR",
                "athenaDataCatalogName": "coadevds_abc123",
                "athenaDatabase": "widgets",
                "discoveredSchemas": ["widgets"],
                "queryable": True,
            },
            sql="SELECT COUNT(*) FROM widgets_orders",
        )
        assert "widgets_orders" in kwargs["QueryString"]

    async def test_does_not_rewrite_a_table_name_containing_the_database_in_the_middle(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "CUSTOM_CONNECTOR",
                "athenaDataCatalogName": "coadevds_abc123",
                "athenaDatabase": "widgets",
                "discoveredSchemas": ["widgets"],
                "queryable": True,
            },
            sql="SELECT COUNT(*) FROM daily_widgets_orders",
        )
        assert "daily_widgets_orders" in kwargs["QueryString"]

    # Reachable when a scan discovers zero tables (an over-narrow filter, or a
    # connector exposing none). Falling back to a hardcoded "public" would target
    # a database that has nothing to do with this connector.
    async def test_falls_back_to_the_configured_database_when_none_were_discovered(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "CUSTOM_CONNECTOR",
                "athenaDataCatalogName": "coadevds_abc123",
                "athenaDatabase": "widgets",
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Database"] == "widgets"

    async def test_a_custom_connector_without_the_system_attribute_resolves_and_is_not_rewritten(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "CUSTOM_CONNECTOR",
                "athenaCatalog": "coadevds_abc123",
                "athenaDatabase": "widgets",
                "discoveredSchemas": ["widgets"],
                "queryable": True,
            },
            sql="SELECT COUNT(*) FROM widgets_orders",
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "coadevds_abc123"
        assert kwargs["QueryExecutionContext"]["Database"] == "widgets"
        assert "widgets_orders" in kwargs["QueryString"]

    async def test_a_federated_jdbc_source_without_discovered_schema_is_refused(self):
        executor, mock_athena = _executor_for_source_row(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "JDBC_DATABASE",
                "athenaDataCatalogName": "coadevds_abc123",
                "queryable": True,
            }
        )
        with pytest.raises(AthenaQueryError, match="database metadata"):
            await executor.execute("SELECT COUNT(*) FROM orders", namespace="ns-123")
        mock_athena.start_query_execution.assert_not_called()

    # A JDBC source's configured `databaseName` is its DATABASE, while the federated
    # catalog is keyed by SCHEMA — so the configured-database fallback that serves the
    # other two kinds must not divert this one to `postgres`.
    async def test_a_federated_jdbc_source_does_not_treat_database_name_as_schema(self):
        executor, mock_athena = _executor_for_source_row(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "JDBC_DATABASE",
                "athenaDataCatalogName": "coadevds_abc123",
                "athenaDatabase": "postgres",
                "queryable": True,
            }
        )
        with pytest.raises(AthenaQueryError, match="database metadata"):
            await executor.execute("SELECT COUNT(*) FROM orders", namespace="ns-123")
        mock_athena.start_query_execution.assert_not_called()


@pytest.mark.unit
class TestDatabricksCatalogResolution:
    """A Databricks SQL Warehouse source must be resolved exactly as a custom connector is.

    Mirrors every case in ``TestCustomConnectorCatalogResolution``.
    """

    _SUB_TYPE = "DATABRICKS_SQL_WAREHOUSE"

    async def _execute(self, item, sql="SELECT COUNT(*) FROM orders"):
        return await _start_query_kwargs(item, sql)

    async def test_databricks_uses_the_lambda_catalog_and_discovered_database(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": self._SUB_TYPE,
                "athenaDataCatalogName": "coadevds_dbx123",
                "athenaDatabase": "sales",
                "discoveredSchemas": ["sales"],
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "coadevds_dbx123"
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    # `sales_orders` contains its own schema name and must reach the warehouse as is.
    @pytest.mark.parametrize(
        ("sql", "expected_text"),
        [
            pytest.param(
                "SELECT COUNT(*) FROM sales_orders",
                "sales_orders",
                id="databricks_table_name_containing_its_schema_name_is_not_rewritten",
            ),
            pytest.param(
                "SELECT COUNT(*) FROM daily_sales_orders",
                "daily_sales_orders",
                id="databricks_table_name_with_its_schema_name_in_the_middle_is_not_rewritten",
            ),
        ],
    )
    async def test_databricks_table_name(self, sql, expected_text):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": self._SUB_TYPE,
                "athenaDataCatalogName": "coadevds_dbx123",
                "athenaDatabase": "sales",
                "discoveredSchemas": ["sales"],
                "queryable": True,
            },
            sql=sql,
        )
        assert expected_text in kwargs["QueryString"]
        assert '"orders"' not in kwargs["QueryString"]

    @pytest.mark.parametrize(
        ("value_5", "athena_database", "expected"),
        [
            pytest.param(
                "athenaDatabase",
                "sales",
                "sales",
                id="databricks_falls_back_to_the_configured_database_when_none_were_discovered",
            ),
            pytest.param(
                "configuration",
                '{"databaseName": "coa_dbx_test"}',
                "coa_dbx_test",
                id="databricks_falls_back_to_its_configured_database_not_public",
            ),
        ],
    )
    async def test_databricks_falls_back_to(self, value_5, athena_database, expected):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": self._SUB_TYPE,
                "athenaDataCatalogName": "coadevds_dbx123",
                value_5: athena_database,
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Database"] == expected

    async def test_a_databricks_source_without_the_system_attribute_resolves_and_is_not_rewritten(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": self._SUB_TYPE,
                "athenaCatalog": "coadevds_dbx123",
                "athenaDatabase": "sales",
                "discoveredSchemas": ["sales"],
                "queryable": True,
            },
            sql="SELECT COUNT(*) FROM sales_orders",
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "coadevds_dbx123"
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"
        assert "sales_orders" in kwargs["QueryString"]

    async def test_databricks_source_that_is_not_queryable_is_refused(self):
        executor, mock_athena = _executor_for_source_row(
            {
                "sourceType": "DATABASE",
                "sourceSubType": self._SUB_TYPE,
                "athenaDataCatalogName": "coadevds_dbx123",
                "athenaDatabase": "sales",
                "discoveredSchemas": ["sales"],
                "queryable": False,
            }
        )
        with pytest.raises(AthenaQueryError, match="source is not queryable"):
            await executor.execute("SELECT COUNT(*) FROM orders", namespace="ns-123")
        mock_athena.start_query_execution.assert_not_called()

    # The log is the only place this resolution is observable in a deployment, so the
    # two connector-backed sub-types must not share a label.
    async def test_the_resolution_log_names_the_sub_type(self):
        with patch("coa_serve.clients.athena.logger") as mock_logger:
            await self._execute(
                {
                    "sourceType": "DATABASE",
                    "sourceSubType": self._SUB_TYPE,
                    "athenaDataCatalogName": "coadevds_dbx123",
                    "discoveredSchemas": ["sales"],
                    "queryable": True,
                }
            )
        paths = [c.kwargs.get("path") for c in mock_logger.info.call_args_list if c.args[:1] == ("catalog_resolution",)]
        assert paths == ["databricks_sql_warehouse"]

    async def test_a_custom_connector_still_logs_its_own_label(self):
        with patch("coa_serve.clients.athena.logger") as mock_logger:
            await self._execute(
                {
                    "sourceType": "DATABASE",
                    "sourceSubType": "CUSTOM_CONNECTOR",
                    "athenaDataCatalogName": "coadevds_abc123",
                    "discoveredSchemas": ["widgets"],
                    "queryable": True,
                }
            )
        paths = [c.kwargs.get("path") for c in mock_logger.info.call_args_list if c.args[:1] == ("catalog_resolution",)]
        assert paths == ["custom_connector"]


@pytest.mark.unit
class TestDatabricksQualifiedReferenceScope:
    """The POSITIVE half of the namespace-qualifier check, through the executor.

    Without it, "denied" would satisfy every scope test in the suite: what is asserted is
    that given the pair a scanned Databricks source contributes, a correctly-qualified
    query reaches Athena.
    """

    _SOURCE_ROW = {
        "sourceType": "DATABASE",
        "sourceSubType": "DATABRICKS_SQL_WAREHOUSE",
        "athenaDataCatalogName": "coadevds_dbx1",
        "athenaDatabase": "coa_dbx_test",
        "discoveredSchemas": ["coa_dbx_test"],
        "queryable": True,
    }
    _QUALIFIED_SQL = "SELECT COUNT(*) FROM coadevds_dbx1.coa_dbx_test.sales_orders"

    async def test_a_qualified_query_within_the_namespace_scope_is_allowed(self):
        executor, mock_athena = _executor_for_source_row(
            self._SOURCE_ROW,
            scope=SQLNamespaceScope(
                native_databases=frozenset(),
                federated_catalog_schemas=frozenset({("coadevds_dbx1", "coa_dbx_test")}),
            ),
        )

        await executor.execute(self._QUALIFIED_SQL, namespace="ns-123")

        mock_athena.start_query_execution.assert_called_once()
        submitted = mock_athena.start_query_execution.call_args[1]["QueryString"]
        # The qualifier and the table name survive to Athena.
        assert "coadevds_dbx1" in submitted
        assert "sales_orders" in submitted

    async def test_the_same_query_is_denied_when_the_pair_is_missing_from_the_scope(self):
        """The scope pair is what allows it, not the sub-type and not the catalog name:
        same SQL and source row, with only ``discoveredSchemas``' contribution removed.
        """
        executor, mock_athena = _executor_for_source_row(
            self._SOURCE_ROW,
            scope=SQLNamespaceScope(native_databases=frozenset(), federated_catalog_schemas=frozenset()),
        )

        with pytest.raises(AthenaQueryError, match="outside the requested namespace"):
            await executor.execute(self._QUALIFIED_SQL, namespace="ns-123")

        mock_athena.start_query_execution.assert_not_called()

    async def test_a_foreign_databricks_catalog_is_denied(self):
        """A Lambda-backed catalog is the first per-tenant catalog an injected qualifier
        could usefully target, and the first that resolves a credential."""
        executor, mock_athena = _executor_for_source_row(
            self._SOURCE_ROW,
            scope=SQLNamespaceScope(
                native_databases=frozenset(),
                federated_catalog_schemas=frozenset({("coadevds_dbx1", "coa_dbx_test")}),
            ),
        )

        with pytest.raises(AthenaQueryError, match="outside the requested namespace"):
            await executor.execute("SELECT COUNT(*) FROM coadevds_dbx2.other_tenant.sales_orders", namespace="ns-123")

        mock_athena.start_query_execution.assert_not_called()


@pytest.mark.unit
class TestLegacySystemCatalogGlueRows:
    """A native Glue row carrying the SYSTEM catalog attribute — a legacy shape.

    `POST /sources` used to copy the caller's `glueConfiguration.athenaDataCatalogName`
    into the top-level attribute and no longer does, so rows written before that change
    still carry one.

    Such a row reaches serve's federated arm with `caller_declared` False, so it is the one
    shape that keying the configured-database fallback on the connector-backed set alone
    would change: with a zero-table scan it would start resolving `public`, which names
    nothing in its catalog.
    """

    async def _execute(self, item, sql="SELECT COUNT(*) FROM orders"):
        return await _start_query_kwargs(item, sql)

    async def test_a_zero_table_scan_keeps_its_configured_glue_database(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "athenaDataCatalogName": "legacy_seeded_catalog",
                "athenaDatabase": "sales",
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "legacy_seeded_catalog"
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    async def test_a_zero_table_scan_falls_back_to_the_configuration_blob(self):
        """Same row without `athenaDatabase` — the Glue database is read from the blob."""
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "athenaDataCatalogName": "legacy_seeded_catalog",
                "configuration": '{"databaseName": "sales"}',
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    async def test_a_row_with_no_sub_type_at_all_keeps_its_configured_database(self):
        """A row predating the `sourceSubType` attribute must not be reclassified as
        federated JDBC and sent to `public`."""
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "athenaDataCatalogName": "legacy_seeded_catalog",
                "athenaDatabase": "sales",
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    async def test_an_unrecognised_sub_type_without_discovered_schema_is_refused(self):
        executor, mock_athena = _executor_for_source_row(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "SOME_FUTURE_WAREHOUSE",
                "athenaDataCatalogName": "coadevds_future1",
                "athenaDatabase": "whatever",
                "queryable": True,
            }
        )
        with pytest.raises(AthenaQueryError, match="database metadata"):
            await executor.execute("SELECT COUNT(*) FROM orders", namespace="ns-123")
        mock_athena.start_query_execution.assert_not_called()


@pytest.mark.unit
class TestNestedGlueCatalogResolution:
    """A native Glue source whose database lives in a non-root catalog is addressed
    through that nested catalog, read from `athenaCatalog`.

    It is NOT read from `athenaDataCatalogName`: that attribute is system-managed and
    DELETE runs a Lake-Formation-admin teardown against the name it finds there, so a
    caller-declared catalog is deliberately kept out of it (see
    `database_routes._create_database_source`).
    """

    async def _execute(self, item, sql="SELECT COUNT(*) FROM orders"):
        return await _start_query_kwargs(item, sql)

    async def test_uses_the_declared_nested_catalog(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "athenaCatalog": "customer_fed_cat",
                "athenaDatabase": "sales",
                "discoveredSchemas": ["sales"],
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "customer_fed_cat"
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    async def test_falls_back_to_the_configured_database_when_none_were_discovered(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "athenaCatalog": "customer_fed_cat",
                "athenaDatabase": "sales",
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "customer_fed_cat"
        # Not "public" — that is the federated-JDBC default and names nothing here.
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    # Every DATABASE source records `athenaCatalog`, and for most it is the root
    # catalog. That means "no nested catalog", so it must not be sent as one — and
    # the source must stay on the Glue-native path.
    async def test_the_root_catalog_is_not_treated_as_a_nested_one(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "athenaCatalog": "AwsDataCatalog",
                "athenaDatabase": "sales",
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "AwsDataCatalog"
        assert kwargs["QueryExecutionContext"]["Database"] == "sales"

    # A source with no catalog information at all still resolves its database from
    # the configuration blob.
    async def test_a_source_with_no_catalog_falls_back_to_the_configured_database(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "configuration": '{"databaseName": "configured_db"}',
                "queryable": True,
            }
        )
        assert kwargs["QueryExecutionContext"]["Catalog"] == "AwsDataCatalog"
        assert kwargs["QueryExecutionContext"]["Database"] == "configured_db"

    # `sales_orders` in database `sales` is a real table, not a prefixed alias for `orders`.
    async def test_a_nested_glue_source_is_not_rewritten(self):
        kwargs = await self._execute(
            {
                "sourceType": "DATABASE",
                "sourceSubType": "GLUE_DATABASE",
                "athenaCatalog": "customer_fed_cat",
                "athenaDatabase": "sales",
                "discoveredSchemas": ["sales"],
                "queryable": True,
            },
            sql="SELECT COUNT(*) FROM sales_orders",
        )
        assert "sales_orders" in kwargs["QueryString"]


@pytest.mark.unit
def test_every_database_sub_type_but_native_glue_has_a_catalog_resolution_label():
    """A sub-type missing from ``_CATALOG_PATH_LABELS`` logs as ``glue_nested`` via the
    ``.get`` default with nothing raised, so this is the only tripwire possible.
    ``glue_nested`` is right for exactly two shapes: a native Glue source in a nested
    catalog, and a row with no ``sourceSubType``. A graph source has no Athena catalog
    and never reaches this resolver, so it needs no label.
    """
    unlabelled = (
        DATABASE_SUB_TYPES - set(_CATALOG_PATH_LABELS) - {DatabaseSubType.GLUE_DATABASE.value} - GRAPH_BACKED_SUB_TYPES
    )
    assert not unlabelled, (
        f"DATABASE sub-type(s) {sorted(unlabelled)} have no catalog_resolution label and would log as "
        "'glue_nested'. Add each to _CATALOG_PATH_LABELS in coa_serve.clients.athena."
    )
    assert set(_CATALOG_PATH_LABELS) >= CONNECTOR_BACKED_SUB_TYPES


async def _until(predicate, timeout: float = 2.0) -> None:
    """Wait for a background executor call to land (the stop is submitted, not awaited)."""
    import asyncio

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate() and loop.time() < deadline:
        await asyncio.sleep(0.02)


@pytest.mark.unit
class TestAthenaStopsAbandonedQueries:
    """A query nobody waits for any more is stopped, so it frees its slot of the account quota."""

    def _executor(self, state: str):
        mock_athena = MagicMock()
        mock_athena.start_query_execution.return_value = {"QueryExecutionId": "qid-run"}
        mock_athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": state}}}
        mock_athena.get_query_results.return_value = {
            "ResultSet": {
                "ResultSetMetadata": {"ColumnInfo": [{"Name": "n"}]},
                "Rows": [{"Data": [{"VarCharValue": "n"}]}],
            }
        }
        with patch("boto3.client", return_value=mock_athena), patch("boto3.resource"):
            # Stopping is opt-in (``stop_on_timeout``); serve opts in, as this does.
            executor = AthenaQueryExecutor(region="us-east-1", sources_table="t", stop_on_timeout=True)
        return executor, mock_athena

    async def test_timeout_stops_the_query(self):
        from coa_serve.clients.athena import AthenaTimeoutError

        executor, athena = self._executor("RUNNING")
        with pytest.raises(AthenaTimeoutError):
            await executor.execute("SELECT 1 AS n", namespace="demo", database="mydb", timeout_seconds=1)

        await _until(lambda: athena.stop_query_execution.called)
        athena.stop_query_execution.assert_called_once_with(QueryExecutionId="qid-run")

    async def test_a_caller_that_stops_waiting_stops_the_query(self):
        import asyncio

        executor, athena = self._executor("RUNNING")
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                executor.execute("SELECT 1 AS n", namespace="demo", database="mydb", timeout_seconds=30),
                timeout=0.5,
            )

        await _until(lambda: athena.stop_query_execution.called)
        athena.stop_query_execution.assert_called_once_with(QueryExecutionId="qid-run")

    async def test_a_failed_stop_does_not_hide_the_timeout(self):
        from coa_serve.clients.athena import AthenaTimeoutError

        executor, athena = self._executor("RUNNING")
        athena.stop_query_execution.side_effect = RuntimeError("AccessDenied")
        with pytest.raises(AthenaTimeoutError):
            await executor.execute("SELECT 1 AS n", namespace="demo", database="mydb", timeout_seconds=1)
        await _until(lambda: athena.stop_query_execution.called)

    async def test_a_finished_query_is_not_stopped(self):
        executor, athena = self._executor("SUCCEEDED")
        await executor.execute("SELECT 1 AS n", namespace="demo", database="mydb", timeout_seconds=5)
        athena.stop_query_execution.assert_not_called()


def _federated_jdbc_row(schema: str) -> dict[str, object]:
    return {
        "sourceType": "DATABASE",
        "sourceSubType": "JDBC_DATABASE",
        "athenaDataCatalogName": "coadevds_abc123",
        "discoveredSchemas": [schema],
        "queryable": True,
    }


def _sent_tables(mock_athena: MagicMock) -> set[str]:
    sent = mock_athena.start_query_execution.call_args[1]["QueryString"]
    return {t.name for t in real_tables(sqlglot.parse_one(sent, dialect="trino"))}


@pytest.mark.unit
class TestFederatedJdbcTableNames:
    """A federated JDBC query reaches Athena naming the tables the firewall authorized."""

    @pytest.mark.parametrize(
        ("schema", "table"),
        [("public", "public_holidays"), ("sales", "sales_orders"), ("public", "daily_public_events")],
    )
    async def test_execute_table_name_containing_schema_sent_unchanged(self, schema, table):
        executor, mock_athena = _executor_for_source_row(_federated_jdbc_row(schema))

        await executor.execute(f"SELECT COUNT(*) FROM {table}", namespace="ns-123")

        assert _sent_tables(mock_athena) == {table}

    async def test_execute_firewall_allowed_query_runs_against_the_authorized_table(self):
        # The firewall allows this because `public_customers` has no denylist entry.
        sql = "SELECT ssn FROM public_customers"
        result = SQLFirewall(cedar_authorizer=NullCedarAuthorizer()).evaluate(
            sql, profile={"columnDenylist": {"customers": ["ssn"]}}, namespace="ns-123"
        )
        assert not result.denied, result.reason
        executor, mock_athena = _executor_for_source_row(_federated_jdbc_row("public"))

        await executor.execute(result.authorized_sql, namespace="ns-123")

        assert _sent_tables(mock_athena) == {"public_customers"}
