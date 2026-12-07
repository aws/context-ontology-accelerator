# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for OSI import handler."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import EndpointConnectionError
from coa_metrics.api.import_osi import MAX_IMPORT_PARSE_BYTES, _osi_metric_to_definition, handler
from coa_metrics.api.import_s3_key import upload_key
from coa_metrics.osi_parser import (
    MAX_SQL_EXPRESSION_LENGTH,
    OsiAiContext,
    OsiCustomExtension,
    OsiDialectExpression,
    OsiDocument,
    OsiMetric,
    parse_osi_yaml,
)
from coa_metrics.source_status import PERMISSIVE_ENV

pytestmark = pytest.mark.unit

UPLOAD_ID = "0b6a4a9e-2f0e-4a59-9d7c-2b1f4f0d7a11"


@pytest.fixture(autouse=True)
def _permissive_source_lookup(monkeypatch: pytest.MonkeyPatch):
    """Bypass APPROVED-source enforcement in handler tests; the dedicated tests patch ``check_source_approved``."""
    monkeypatch.setenv(PERMISSIVE_ENV, "true")
    yield


VALID_OSI_CONTENT = """\
osi_spec_version: "1.0"
datasets:
  - name: orders_db
    data_source_id: ds-abc123
metrics:
  - name: monthly_revenue
    description: "Total revenue"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT SUM(total_amount) FROM orders"
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-abc123
          source_table: orders
          unit: currency
"""

MINIMAL_OSI_CONTENT = """\
osi_spec_version: "1.0"
metrics:
  - name: simple_count
    description: "Count of rows"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT COUNT(*) FROM orders"
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-abc123
          source_table: events
"""


def _make_event(content: str, namespace: str = "test-ns") -> dict:
    return {
        "httpMethod": "POST",
        "pathParameters": {"namespaceId": namespace},
        "body": json.dumps({"content": content}),
        "requestContext": {"authorizer": {"email": "test@example.com"}},
    }


def test_shipped_sample_parses_and_converts_every_metric() -> None:
    """The documented sample must be executable, not merely valid YAML."""
    sample_path = Path(__file__).parents[2] / "examples" / "sample-osi-import.yaml"
    result = parse_osi_yaml(sample_path.read_text())

    assert result.success, result.errors
    assert result.document is not None
    definitions = [
        _osi_metric_to_definition(metric, result.document, "sample-test") for metric in result.document.metrics
    ]
    assert len(definitions) == 3
    assert {definition.data_source_id for definition in definitions} == {"ds-warehouse-prod"}
    assert {definition.source_table for definition in definitions} == {"public.orders", "public.customers"}


class TestImportOsiHandler:
    """Tests for the import_osi handler function."""

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    @patch("coa_metrics.api.import_osi._get_lookup")
    def test_successful_import_creates_metric(self, mock_lookup, mock_neptune, mock_opensearch) -> None:
        lookup = MagicMock()
        lookup.data_source_exists.return_value = True
        mock_lookup.return_value = lookup

        neptune = MagicMock()
        neptune.get_metric.return_value = None  # Metric doesn't exist yet
        mock_neptune.return_value = neptune

        opensearch = MagicMock()
        mock_opensearch.return_value = opensearch

        event = _make_event(VALID_OSI_CONTENT)
        response = handler(event, None)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert body["datasetsResolved"] == 1
        assert body["metricsCreated"] == 1
        assert body["metricsUpdated"] == 0

        neptune.create_metric.assert_called_once()

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    @patch("coa_metrics.api.import_osi._get_lookup")
    def test_import_updates_existing_metric(self, mock_lookup, mock_neptune, mock_opensearch) -> None:
        lookup = MagicMock()
        lookup.data_source_exists.return_value = True
        mock_lookup.return_value = lookup

        neptune = MagicMock()
        neptune.get_metric.return_value = MagicMock(defined_by="steward@example.com", label=None)
        mock_neptune.return_value = neptune

        opensearch = MagicMock()
        mock_opensearch.return_value = opensearch

        event = _make_event(MINIMAL_OSI_CONTENT)
        response = handler(event, None)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert body["metricsCreated"] == 0
        assert body["metricsUpdated"] == 1
        assert body["warnings"] == [
            "Metric 'simple_count' overwritten (had existing metadata authored by steward@example.com)"
        ]

        neptune.update_metric.assert_called_once()

    def test_invalid_json_body(self) -> None:
        event = {
            "httpMethod": "POST",
            "pathParameters": {"namespaceId": "test"},
            "body": "not json",
            "requestContext": {"authorizer": {}},
        }
        response = handler(event, None)
        assert response["statusCode"] == 400

    def test_missing_content_field(self) -> None:
        event = {
            "httpMethod": "POST",
            "pathParameters": {"namespaceId": "test"},
            "body": json.dumps({"other": "field"}),
            "requestContext": {"authorizer": {}},
        }
        response = handler(event, None)
        assert response["statusCode"] == 400
        assert "content" in json.loads(response["body"])["message"]

    def test_invalid_osi_yaml(self) -> None:
        event = _make_event("{{invalid yaml")
        response = handler(event, None)
        assert response["statusCode"] == 400
        body = json.loads(response["body"])
        assert "parse errors" in body["message"]

    def test_oversized_expression_returns_400_before_import(self) -> None:
        expression = "SELECT 1 FROM orders WHERE " + ("x" * MAX_SQL_EXPRESSION_LENGTH)
        content = f"""\
osi_spec_version: "1.0"
metrics:
  - name: oversized
    description: "oversized expression"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "{expression}"
"""

        response = handler(_make_event(content), None)

        assert response["statusCode"] == 400
        body = json.loads(response["body"])
        assert f"at most {MAX_SQL_EXPRESSION_LENGTH} characters" in " ".join(body["errors"])

    @patch("coa_metrics.api.import_osi._get_lookup")
    def test_unresolved_dataset_returns_400(self, mock_lookup) -> None:
        lookup = MagicMock()
        lookup.data_source_exists.return_value = False
        mock_lookup.return_value = lookup

        event = _make_event(VALID_OSI_CONTENT)
        response = handler(event, None)

        assert response["statusCode"] == 400
        body = json.loads(response["body"])
        assert "resolution failed" in body["message"]


class TestOsiMetricToDefinition:
    """Tests for _osi_metric_to_definition helper."""

    def test_converts_ansi_sql_to_postgresql(self) -> None:
        osi_metric = OsiMetric(
            name="revenue",
            description="Total revenue",
            expression=[OsiDialectExpression(dialect="ANSI_SQL", expression="SELECT SUM(x) FROM t")],
            custom_extensions=OsiCustomExtension(data_source_id="ds-1", source_table="orders"),
        )
        doc = OsiDocument(metrics=[osi_metric])

        result = _osi_metric_to_definition(osi_metric, doc, "user@test.com")

        assert result.expression_dialects[0].dialect == "POSTGRESQL"
        assert result.data_source_id == "ds-1"
        assert result.source_table == "orders"
        assert result.defined_by == "user@test.com"

    @pytest.mark.parametrize(
        ("name", "description", "dialect", "expression", "expected"),
        [
            pytest.param(
                "count", "Count", "SNOWFLAKE", "SELECT COUNT(*) FROM t", "SNOWFLAKE", id="converts_snowflake_dialect"
            ),
            # #140: a real dialect named directly is kept, not collapsed/lowercased.
            pytest.param(
                "rs",
                "Redshift metric",
                "REDSHIFT",
                "SELECT SUM(x) FROM t",
                "REDSHIFT",
                id="passes_through_real_dialect_redshift",
            ),
            # #140: a mis-cased real dialect is normalized, never stored lowercase.
            pytest.param(
                "rs2", "lower redshift", "redshift", "SELECT 1 FROM t", "REDSHIFT", id="normalizes_lowercase_dialect"
            ),
            # An unknown dialect is still imported via the lenient try/except and used
            # as-is (lowercased). Real dialects (#140) never reach this path — they
            # pass through osi_dialect_to_internal — so this only covers genuinely
            # unknown values.
            pytest.param(
                "odd-dialect",
                "unknown dialect",
                "BigQuery",
                "SELECT 1 FROM t",
                "bigquery",
                id="unknown_dialect_falls_back_lowercased",
            ),
        ],
    )
    def test_converts_snowflake_dialect_cases(self, name, description, dialect, expression, expected) -> None:
        osi_metric = OsiMetric(
            name=name,
            description=description,
            expression=[OsiDialectExpression(dialect=dialect, expression=expression)],
            custom_extensions=OsiCustomExtension(data_source_id="ds-1", source_table="t"),
        )
        doc = OsiDocument(metrics=[osi_metric])

        result = _osi_metric_to_definition(osi_metric, doc, "user")

        assert result.expression_dialects[0].dialect == expected

    def test_sqlglot_supported_external_dialect_uses_its_real_parser(self) -> None:
        """Lenient OSI dialect preservation must not imply generic SQL parsing.

        TSQL is outside COA's internal enum but is understood by sqlglot. Its
        SELECT TOP/bracket syntax is validated in TSQL while the explicit TRINO
        variant is the expression Tier 1 executes.
        """
        osi_metric = OsiMetric(
            name="tsql-metric",
            description="external dialect",
            expression=[
                OsiDialectExpression(
                    dialect="TSQL",
                    expression="SELECT TOP 10 [value] FROM [orders]",
                ),
                OsiDialectExpression(
                    dialect="TRINO",
                    expression="SELECT value FROM orders LIMIT 10",
                ),
            ],
            custom_extensions=OsiCustomExtension(data_source_id="ds-1", source_table="orders"),
        )
        doc = OsiDocument(metrics=[osi_metric])

        result = _osi_metric_to_definition(osi_metric, doc, "user")

        assert [d.dialect for d in result.expression_dialects] == ["tsql", "TRINO"]

    def test_external_dialect_only_expression_rejected_when_tier1_cannot_execute_it(self) -> None:
        osi_metric = OsiMetric(
            name="tsql-only-metric",
            description="external dialect without a Trino execution variant",
            expression=[
                OsiDialectExpression(
                    dialect="TSQL",
                    expression="SELECT TOP 10 [value] FROM [orders]",
                )
            ],
            custom_extensions=OsiCustomExtension(data_source_id="ds-1", source_table="orders"),
        )
        doc = OsiDocument(metrics=[osi_metric])

        with pytest.raises(ValueError, match="Tier 1.*TRINO"):
            _osi_metric_to_definition(osi_metric, doc, "user")

    def test_raises_without_data_source_id(self) -> None:
        osi_metric = OsiMetric(
            name="bad",
            description="No source",
            expression=[OsiDialectExpression(dialect="ANSI_SQL", expression="SELECT 1")],
        )
        doc = OsiDocument(metrics=[osi_metric])

        with pytest.raises(ValueError, match="No data_source_id"):
            _osi_metric_to_definition(osi_metric, doc, "user")

    def test_maps_time_dimension(self) -> None:
        osi_metric = OsiMetric(
            name="monthly",
            description="Monthly",
            expression=[OsiDialectExpression(dialect="ANSI_SQL", expression="SELECT SUM(x) FROM t")],
            custom_extensions=OsiCustomExtension(data_source_id="ds-1", source_table="t", time_dimension="month"),
        )
        doc = OsiDocument(metrics=[osi_metric])

        result = _osi_metric_to_definition(osi_metric, doc, "user")

        assert result.default_time_grain == "MONTH"


class TestAiContextMapping:
    """Tests for structured ai_context mapping from OsiAiContext to MetricAiContext."""

    def test_structured_ai_context_maps_directly(self) -> None:
        osi_metric = OsiMetric(
            name="test_metric",
            description="Test",
            expression=[OsiDialectExpression(dialect="ANSI_SQL", expression="SELECT COUNT(*) FROM t")],
            ai_context=OsiAiContext(
                synonyms=["total sales", "revenue"],
                instructions="Use with order_date. Do not use for forecasting.",
                examples=["Q1 revenue", "monthly totals"],
            ),
            custom_extensions=OsiCustomExtension(data_source_id="ds-123", source_table="orders"),
        )
        doc = OsiDocument(datasets=[], metrics=[osi_metric])
        result = _osi_metric_to_definition(osi_metric, doc, "test@example.com")

        assert result.ai_context is not None
        assert result.ai_context.synonyms == ["total sales", "revenue"]
        assert result.ai_context.instructions == "Use with order_date. Do not use for forecasting."
        assert result.ai_context.examples == ["Q1 revenue", "monthly totals"]

    def test_none_ai_context_maps_to_none(self) -> None:
        osi_metric = OsiMetric(
            name="test_metric",
            description="Test",
            expression=[OsiDialectExpression(dialect="ANSI_SQL", expression="SELECT COUNT(*) FROM t")],
            ai_context=None,
            custom_extensions=OsiCustomExtension(data_source_id="ds-123", source_table="orders"),
        )
        doc = OsiDocument(datasets=[], metrics=[osi_metric])
        result = _osi_metric_to_definition(osi_metric, doc, "test@example.com")

        assert result.ai_context is None

    def test_ai_context_preserves_periods_in_instructions(self) -> None:
        """Regression test: periods in instructions must not cause data loss."""
        instructions = (
            "Use this metric when the user asks about revenue. Do not use for forecasting. Always filter by status."
        )
        osi_metric = OsiMetric(
            name="test_metric",
            description="Test",
            expression=[OsiDialectExpression(dialect="ANSI_SQL", expression="SELECT COUNT(*) FROM t")],
            ai_context=OsiAiContext(instructions=instructions),
            custom_extensions=OsiCustomExtension(data_source_id="ds-123", source_table="orders"),
        )
        doc = OsiDocument(datasets=[], metrics=[osi_metric])
        result = _osi_metric_to_definition(osi_metric, doc, "test@example.com")

        assert result.ai_context is not None
        assert result.ai_context.instructions == instructions


class TestImportSqlValidation:
    """All metric-persistence paths enforce the serve firewall's SELECT shape."""

    def _doc_for(self, expression: str) -> tuple[OsiMetric, OsiDocument]:
        osi_metric = OsiMetric(
            name="m",
            description="Metric",
            expression=[OsiDialectExpression(dialect="ANSI_SQL", expression=expression)],
            custom_extensions=OsiCustomExtension(data_source_id="ds-1", source_table="t"),
        )
        return osi_metric, OsiDocument(metrics=[osi_metric])

    def test_fragment_expression_raises(self) -> None:
        osi_metric, doc = self._doc_for("COUNT(*)")
        with pytest.raises(ValueError, match="full SELECT statement"):
            _osi_metric_to_definition(osi_metric, doc, "user")

    def test_unparseable_expression_raises(self) -> None:
        osi_metric, doc = self._doc_for("SELECT FROM WHERE (((")
        with pytest.raises(ValueError, match="could not be parsed"):
            _osi_metric_to_definition(osi_metric, doc, "user")

    @pytest.mark.parametrize(
        ("sql", "message"),
        [
            ("SELECT *", "without a FROM"),
            ("SELECT pg_read_file('/etc/passwd')", "forbidden function"),
        ],
    )
    def test_non_executable_or_forbidden_select_raises(self, sql: str, message: str) -> None:
        osi_metric, doc = self._doc_for(sql)
        with pytest.raises(ValueError, match=message):
            _osi_metric_to_definition(osi_metric, doc, "user")

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 1; DROP TABLE x",
            "WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d",
            "DROP TABLE orders",
        ],
    )
    def test_data_modifying_expression_raises(self, sql: str) -> None:
        osi_metric, doc = self._doc_for(sql)
        with pytest.raises(ValueError, match="data-modifying"):
            _osi_metric_to_definition(osi_metric, doc, "user")

    def test_oversized_expression_raises_before_sql_analysis(self) -> None:
        osi_metric, doc = self._doc_for("SELECT 1 FROM orders WHERE " + ("x" * MAX_SQL_EXPRESSION_LENGTH))
        with pytest.raises(ValueError, match=f"at most {MAX_SQL_EXPRESSION_LENGTH} characters"):
            _osi_metric_to_definition(osi_metric, doc, "user")


OSI_WITH_BAD_SOURCE_TABLE = """\
osi_spec_version: "1.0"
metrics:
  - name: bad_table_metric
    description: "References a table the catalog does not know"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT COUNT(*) FROM orders"
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-abc123
          source_table: no_such_table
"""

# No source_table in custom_extensions → import defaults it to the metric NAME.
OSI_DEFAULTED_SOURCE_TABLE = """\
osi_spec_version: "1.0"
metrics:
  - name: no_such_table
    description: "source_table defaults to the metric name"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT COUNT(*) FROM orders"
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: ds-abc123
"""


class TestImportSourceTableEnforcement:
    """Import skips a metric whose sourceTable is absent, with a warning, rather than 400ing the batch."""

    @staticmethod
    def _warnings(response: dict) -> str:
        return " ".join(json.loads(response["body"]).get("warnings", []))

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    @patch("coa_metrics.api.import_osi.check_source_table_exists")
    def test_absent_source_table_skips_metric_with_warning(self, mock_check, mock_neptune, mock_opensearch) -> None:
        mock_check.return_value = "Source table 'no_such_table' not found in data source 'ds-abc123'"
        neptune = MagicMock()
        neptune.get_metric.return_value = None
        mock_neptune.return_value = neptune
        mock_opensearch.return_value = MagicMock()

        response = handler(_make_event(OSI_WITH_BAD_SOURCE_TABLE), None)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert body["metricsCreated"] == 0
        neptune.create_metric.assert_not_called()
        assert "no_such_table" in self._warnings(response)

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    @patch("coa_metrics.api.import_osi.check_source_table_exists")
    def test_defaulted_source_table_is_checked(self, mock_check, mock_neptune, mock_opensearch) -> None:
        """The metric-NAME default must be checked too — that is the exact path
        an unchecked sourceTable slipped through."""
        mock_check.return_value = "Source table 'no_such_table' not found in data source 'ds-abc123'"
        neptune = MagicMock()
        neptune.get_metric.return_value = None
        mock_neptune.return_value = neptune
        mock_opensearch.return_value = MagicMock()

        response = handler(_make_event(OSI_DEFAULTED_SOURCE_TABLE), None)

        assert response["statusCode"] == 200
        assert json.loads(response["body"])["metricsCreated"] == 0
        neptune.create_metric.assert_not_called()
        mock_check.assert_called_once_with("test-ns", "ds-abc123", "no_such_table")

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    @patch("coa_metrics.api.import_osi.check_source_table_exists")
    def test_present_source_table_imports(self, mock_check, mock_neptune, mock_opensearch) -> None:
        mock_check.return_value = None
        neptune = MagicMock()
        neptune.get_metric.return_value = None
        mock_neptune.return_value = neptune
        mock_opensearch.return_value = MagicMock()

        response = handler(_make_event(OSI_WITH_BAD_SOURCE_TABLE), None)

        assert response["statusCode"] == 200
        assert json.loads(response["body"])["metricsCreated"] == 1

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    @patch("coa_metrics.api.import_osi.check_source_table_exists")
    def test_validation_unavailable_returns_503_not_500(self, mock_check, mock_neptune, mock_opensearch) -> None:
        """A SourceValidationUnavailableError must not escape as a 500."""
        from coa_metrics.source_status import SourceValidationUnavailableError

        mock_check.side_effect = SourceValidationUnavailableError("catalog down")
        neptune = MagicMock()
        neptune.get_metric.return_value = None
        mock_neptune.return_value = neptune
        mock_opensearch.return_value = MagicMock()

        response = handler(_make_event(OSI_WITH_BAD_SOURCE_TABLE), None)

        assert response["statusCode"] == 503
        neptune.create_metric.assert_not_called()


OSI_WITH_MARKUP_DATA_SOURCE_ID = """\
osi_spec_version: "1.0"
metrics:
  - name: markup_source_metric
    description: "dataSourceId carries markup"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT COUNT(*) FROM orders"
    custom_extensions:
      - vendor_name: COA
        data:
          data_source_id: "<script>alert(1)</script>"
          source_table: orders
"""


class TestImportDataSourceIdFormat:
    """Import builds metrics without the generated request model, so the
    dataSourceId charset check in check_source_approved is its only guard —
    and it holds even with permissive source lookup enabled (autouse fixture).
    """

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    def test_markup_data_source_id_skips_metric(self, mock_neptune, mock_opensearch) -> None:
        neptune = MagicMock()
        neptune.get_metric.return_value = None
        mock_neptune.return_value = neptune
        mock_opensearch.return_value = MagicMock()

        response = handler(_make_event(OSI_WITH_MARKUP_DATA_SOURCE_ID), None)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert body["metricsCreated"] == 0
        assert any("dataSourceId must be" in w for w in body.get("warnings", []))
        neptune.create_metric.assert_not_called()


class TestImportSourceApprovalEnforcement:
    """An unapproved source skips the metric with a warning, checked before the table."""

    @staticmethod
    def _warnings(response: dict) -> str:
        return " ".join(json.loads(response["body"]).get("warnings", []))

    @pytest.mark.parametrize("status", ["PENDING", "REJECTED", "FAILED"])
    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    @patch("coa_metrics.api.import_osi.check_source_table_exists")
    @patch("coa_metrics.api.import_osi.check_source_approved")
    def test_unapproved_source_skips_metric_with_warning(
        self, mock_approved, mock_table, mock_neptune, mock_opensearch, status: str
    ) -> None:
        mock_approved.return_value = (
            f"Data source 'ds-abc123' has status '{status}' — metrics can only reference APPROVED or COMPLETED sources"
        )
        mock_table.return_value = None
        neptune = MagicMock()
        neptune.get_metric.return_value = None
        mock_neptune.return_value = neptune
        mock_opensearch.return_value = MagicMock()

        response = handler(_make_event(OSI_WITH_BAD_SOURCE_TABLE), None)

        assert response["statusCode"] == 200
        assert json.loads(response["body"])["metricsCreated"] == 0
        neptune.create_metric.assert_not_called()
        assert status in self._warnings(response)
        # Approval short-circuits — an unapproved source is never table-checked.
        mock_table.assert_not_called()

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    @patch("coa_metrics.api.import_osi.check_source_table_exists")
    @patch("coa_metrics.api.import_osi.check_source_approved")
    def test_approved_source_imports(self, mock_approved, mock_table, mock_neptune, mock_opensearch) -> None:
        mock_approved.return_value = None
        mock_table.return_value = None
        neptune = MagicMock()
        neptune.get_metric.return_value = None
        mock_neptune.return_value = neptune
        mock_opensearch.return_value = MagicMock()

        response = handler(_make_event(OSI_WITH_BAD_SOURCE_TABLE), None)

        assert response["statusCode"] == 200
        assert json.loads(response["body"])["metricsCreated"] == 1
        mock_approved.assert_called_once_with("test-ns", "ds-abc123")

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    @patch("coa_metrics.api.import_osi.check_source_approved")
    def test_approval_unavailable_returns_503_not_500(self, mock_approved, mock_neptune, mock_opensearch) -> None:
        """An unreadable sources table is a batch-level 503, not a 500."""
        from coa_metrics.source_status import SourceValidationUnavailableError

        mock_approved.side_effect = SourceValidationUnavailableError("sources table read failed")
        neptune = MagicMock()
        neptune.get_metric.return_value = None
        mock_neptune.return_value = neptune
        mock_opensearch.return_value = MagicMock()

        response = handler(_make_event(OSI_WITH_BAD_SOURCE_TABLE), None)

        assert response["statusCode"] == 503
        neptune.create_metric.assert_not_called()


class TestGetLookupFailClosed:
    """_get_lookup must not silently degrade to the permissive fallback."""

    def _clear_cache(self) -> None:
        from coa_metrics.api import import_osi

        import_osi._lookups.clear()

    def test_lookup_unavailable_raises_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coa_metrics.api.import_osi import _get_lookup
        from coa_metrics.source_status import (
            PERMISSIVE_ENV,
            SourceValidationUnavailableError,
        )

        self._clear_cache()
        monkeypatch.delenv(PERMISSIVE_ENV, raising=False)
        with (
            patch("coa_metrics.api.import_osi.build_data_source_lookup", return_value=None),
            pytest.raises(SourceValidationUnavailableError),
        ):
            _get_lookup("ns-fail-closed")

    def test_lookup_init_error_raises_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coa_metrics.api.import_osi import _get_lookup
        from coa_metrics.source_status import (
            PERMISSIVE_ENV,
            SourceValidationUnavailableError,
        )

        self._clear_cache()
        monkeypatch.delenv(PERMISSIVE_ENV, raising=False)
        with (
            patch(
                "coa_metrics.api.import_osi.build_data_source_lookup",
                side_effect=RuntimeError("boom"),
            ),
            pytest.raises(SourceValidationUnavailableError),
        ):
            _get_lookup("ns-fail-closed-2")

    def test_permissive_env_enables_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coa_metrics.api.import_osi import _get_lookup, _PermissiveLookup
        from coa_metrics.source_status import PERMISSIVE_ENV

        self._clear_cache()
        monkeypatch.setenv(PERMISSIVE_ENV, "true")
        with patch("coa_metrics.api.import_osi.build_data_source_lookup", return_value=None):
            lookup = _get_lookup("ns-permissive")
        assert isinstance(lookup, _PermissiveLookup)
        assert lookup.data_source_exists("anything") is True


OSI_LEGACY_X_COA_SINGLE_DATASET = """\
osi_spec_version: "1.0"
datasets:
  - name: orders_db
    data_source_id: ds-abc123
metrics:
  - name: total_revenue
    description: "Revenue"
    expression:
      dialects:
        - dialect: ANSI_SQL
          expression: "SELECT SUM(amount) FROM orders"
    x_coa:
      data_source_id: ds-abc123
      source_table: orders
      unit: USD
      ontology_concepts:
        - Revenue
"""


class TestVendorBlockShapeWarnings:
    """An ``x_coa:`` block is not OSI and nothing reads it. With a single dataset the
    import still succeeds — data_source_id comes from the dataset and source_table
    silently defaults to the metric name — but unit/return_type/time_dimension/
    ontology_concepts are gone, so ontology validation has nothing to check. The response must
    say so rather than returning a clean 200.
    """

    @staticmethod
    def _warnings(response: dict) -> list[str]:
        return json.loads(response["body"]).get("warnings", [])

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    @patch("coa_metrics.api.import_osi._get_lookup")
    def test_x_coa_block_surfaces_parser_and_default_warnings(self, mock_lookup, mock_neptune, mock_opensearch) -> None:
        lookup = MagicMock()
        lookup.data_source_exists.return_value = True
        mock_lookup.return_value = lookup
        neptune = MagicMock()
        neptune.get_metric.return_value = None
        mock_neptune.return_value = neptune
        mock_opensearch.return_value = MagicMock()

        response = handler(_make_event(OSI_LEGACY_X_COA_SINGLE_DATASET), None)

        assert response["statusCode"] == 200
        body = json.loads(response["body"])
        assert body["metricsCreated"] == 1  # still imports — warnings never block

        warnings = self._warnings(response)
        assert any("$.metrics[0].x_coa" in w and "custom_extensions" in w for w in warnings), warnings
        assert any("no source_table in custom_extensions" in w and "'total_revenue'" in w for w in warnings), warnings

        # And the metric that landed is the stripped one the warnings describe.
        created = neptune.create_metric.call_args.args
        metric_def = next(a for a in created if hasattr(a, "source_table"))
        assert metric_def.source_table == "total_revenue"
        assert metric_def.unit is None
        assert metric_def.ontology_concepts == []

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    @patch("coa_metrics.api.import_osi._get_lookup")
    def test_spec_shape_import_has_no_shape_warnings(self, mock_lookup, mock_neptune, mock_opensearch) -> None:
        lookup = MagicMock()
        lookup.data_source_exists.return_value = True
        mock_lookup.return_value = lookup
        neptune = MagicMock()
        neptune.get_metric.return_value = None
        mock_neptune.return_value = neptune
        mock_opensearch.return_value = MagicMock()

        response = handler(_make_event(VALID_OSI_CONTENT), None)

        assert response["statusCode"] == 200
        assert not any("not part of OSI" in w or "no source_table" in w for w in self._warnings(response))


_INTERNAL_DETAIL = "arn:aws:neptune-db:us-east-1:123456789012:cluster-ABC/* AccessDenied"


class TestImportOsiFailureTextIsClientSafe:
    """Backend failures surface as fixed per-metric warnings; the exception text is only logged."""

    def _assert_safe(self, resp: dict) -> list[str]:
        assert resp["statusCode"] == 200, resp["body"]
        assert "123456789012" not in resp["body"] and "arn:aws" not in resp["body"]
        return json.loads(resp["body"])["warnings"]

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    def test_lookup_failure_warning_names_metric_without_exception(self, mock_neptune, mock_opensearch) -> None:
        mock_neptune.return_value.get_metric.side_effect = RuntimeError(_INTERNAL_DETAIL)
        warnings = self._assert_safe(handler(_make_event(MINIMAL_OSI_CONTENT), None))
        assert "Metric 'simple_count': lookup failed — internal error, retry the import" in warnings

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    def test_write_failure_warning_names_metric_without_exception(self, mock_neptune, mock_opensearch) -> None:
        mock_neptune.return_value.get_metric.return_value = None
        mock_neptune.return_value.create_metric.side_effect = RuntimeError(_INTERNAL_DETAIL)
        warnings = self._assert_safe(handler(_make_event(MINIMAL_OSI_CONTENT), None))
        assert "Metric 'simple_count': write failed — internal error, retry the import" in warnings

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    def test_indexing_failure_warning_names_metric_without_exception(self, mock_neptune, mock_opensearch) -> None:
        mock_neptune.return_value.get_metric.return_value = None
        mock_opensearch.return_value.embed_metrics.return_value = ["simple_count"]
        warnings = self._assert_safe(handler(_make_event(MINIMAL_OSI_CONTENT), None))
        assert any(w.startswith("Metric 'simple_count': search indexing delayed") for w in warnings)

    @patch("coa_metrics.api.import_osi._get_opensearch")
    @patch("coa_metrics.api.import_osi._get_neptune")
    def test_a_skipped_metric_s_reason_is_bounded(self, mock_neptune, mock_opensearch) -> None:
        """A conversion refusal names its reason, cut to a bound: a reason may quote most of the file."""
        with (
            patch("coa_metrics.api.import_osi._osi_metric_to_definition", side_effect=ValueError("x" * 10_000)),
            patch("coa_metrics.api.import_osi.logger") as logger,
        ):
            warnings = self._assert_safe(handler(_make_event(MINIMAL_OSI_CONTENT), None))
        (skipped,) = [w for w in warnings if w.startswith("Metric 'simple_count': skipped — ")]
        assert len(skipped) < 300 and skipped.endswith("…"), skipped
        logger.info.assert_any_call("osi_metric_skipped", metric="simple_count", error="ValueError")

    def test_lookup_init_error_message_omits_cause(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coa_metrics.api import import_osi
        from coa_metrics.source_status import PERMISSIVE_ENV, SourceValidationUnavailableError

        import_osi._lookups.clear()
        monkeypatch.delenv(PERMISSIVE_ENV, raising=False)
        with (
            patch.object(import_osi, "build_data_source_lookup", side_effect=RuntimeError(_INTERNAL_DETAIL)),
            pytest.raises(SourceValidationUnavailableError) as raised,
        ):
            import_osi._get_lookup("ns-safe-message")
        assert str(raised.value) == import_osi.SOURCE_LOOKUP_UNAVAILABLE_MESSAGE

    @patch("coa_metrics.api.import_osi._read_from_s3")
    def test_missing_s3_object_404_does_not_echo_key(self, mock_read) -> None:
        from botocore.exceptions import ClientError

        mock_read.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        event = _make_event("")
        event["body"] = json.dumps({"s3Key": upload_key("test-ns", "test@example.com", UPLOAD_ID, "<script>.yaml")})
        resp = handler(event, None)
        assert resp["statusCode"] == 404
        assert "<script>" not in resp["body"]


class TestUploadSizeIsCheckedBeforeReading:
    """A file larger than a synchronous import reads (the size the upload URL advertises) is refused from the size S3
    reports, before its body is read or decoded."""

    @patch("coa_metrics.api.import_osi._get_bucket", return_value="bucket")
    @patch("coa_metrics.api.import_osi._get_s3_client")
    def test_an_oversized_upload_is_refused_without_reading_it(self, s3: MagicMock, bucket: MagicMock) -> None:
        body = MagicMock()
        body.read.return_value = b'osi_spec_version: "1.0"\nmetrics: []\n'
        s3.return_value.get_object.return_value = {"ContentLength": 200_000_001, "Body": body}
        event = {
            "httpMethod": "POST",
            "pathParameters": {"namespaceId": "test-ns"},
            "body": json.dumps({"s3Key": upload_key("test-ns", "test@example.com", UPLOAD_ID, "big.yaml")}),
            "requestContext": {"authorizer": {"email": "test@example.com"}},
        }
        response = handler(event, None)
        assert response["statusCode"] == 400, response
        assert f"larger than {MAX_IMPORT_PARSE_BYTES} bytes" in response["body"], response
        body.read.assert_not_called()


@patch("coa_metrics.api.import_osi._read_from_s3")
def test_an_upload_s3_cannot_reach_answers_503_like_the_other_imports(read: MagicMock) -> None:
    read.side_effect = EndpointConnectionError(endpoint_url="https://s3.us-west-2.amazonaws.com")
    event = {
        "httpMethod": "POST",
        "pathParameters": {"namespaceId": "test-ns"},
        "body": json.dumps({"s3Key": upload_key("test-ns", "test@example.com", UPLOAD_ID, "file.yaml")}),
        "requestContext": {"authorizer": {"email": "test@example.com"}},
    }
    response = handler(event, None)
    assert response["statusCode"] == 503, response
    assert "retry later" in json.loads(response["body"])["message"]
