# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for Update and Delete Metric handlers."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from coa_common.metadata_store.reader import VALIDATION_READ_CONFIG
from coa_metrics.api.delete_metric import handler as delete_handler
from coa_metrics.api.update_metric import handler as update_handler
from coa_metrics.neptune_client import MetricDefinition, MetricDialect
from coa_metrics.source_status import (
    DATA_SOURCE_ID_FORMAT_MESSAGE,
    PERMISSIVE_ENV,
    SourceValidationUnavailableError,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _permissive_source_lookup(monkeypatch: pytest.MonkeyPatch):
    """Skip APPROVED-source enforcement in handler tests.

    Tests that exercise the enforcement itself opt out with
    ``monkeypatch.delenv(PERMISSIVE_ENV, raising=False)`` — see
    ``TestUpdateSourceApprovalEnforcement``.
    """
    monkeypatch.setenv(PERMISSIVE_ENV, "true")
    yield


def _make_update_event(body: dict | None = None, namespace: str = "test-ns", name: str = "revenue") -> dict:
    return {
        "httpMethod": "PUT",
        "pathParameters": {"namespaceId": namespace, "name": name},
        "body": json.dumps(body) if body is not None else None,
        "requestContext": {"authorizer": {"claims": {"email": "updater@example.com"}}},
    }


def _make_delete_event(namespace: str = "test-ns", name: str = "revenue") -> dict:
    """A delete through ``view=metrics`` (v0.3.11), which reaches only main's store, the one mocked here."""
    return {
        "httpMethod": "DELETE",
        "pathParameters": {"namespaceId": namespace, "name": name},
        "queryStringParameters": {"view": "metrics"},
        "requestContext": {"authorizer": {"claims": {"email": "deleter@example.com"}}},
    }


def _valid_update_body() -> dict:
    return {
        "description": "Updated description",
        "expression": {"dialects": [{"dialect": "TRINO", "expression": "SELECT SUM(new_amount) FROM orders"}]},
        "dataSourceId": "ds-abc123",
        "sourceTable": "orders",
    }


def _existing_metric() -> MetricDefinition:
    return MetricDefinition(
        name="revenue",
        description="Old description",
        expression_dialects=[MetricDialect(dialect="TRINO", expression="SELECT SUM(x) FROM t")],
        data_source_id="ds-abc123",
        source_table="orders",
        defined_by="original@example.com",
        effective_from="2026-01-01",
    )


class TestUpdateDataSourceIdFormat:
    @pytest.mark.parametrize("data_source_id", ["<script>alert(1)</script>", "ds 1", "x" * 129])
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_malformed_data_source_id_returns_400(self, mock_neptune: MagicMock, data_source_id: str) -> None:
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        body = {**_valid_update_body(), "dataSourceId": data_source_id}
        resp = update_handler(_make_update_event(body=body), None)
        assert resp["statusCode"] == 400
        if len(data_source_id) <= 128:
            assert json.loads(resp["body"])["message"] == DATA_SOURCE_ID_FORMAT_MESSAGE
        mock_neptune.return_value.update_metric.assert_not_called()


class TestUpdateMetric:
    @patch("coa_metrics.api.update_metric._validate_soft")
    @patch("coa_metrics.api.update_metric.check_source_table_exists")
    @patch("coa_metrics.api.update_metric.check_source_approved")
    @patch("coa_metrics.data_source_lookup_factory.build_data_source_lookup")
    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_reuses_one_catalog_lookup_for_hard_and_soft_validation(
        self,
        mock_neptune: MagicMock,
        mock_opensearch: MagicMock,
        mock_eventbridge: MagicMock,
        mock_build_lookup: MagicMock,
        mock_source_approved: MagicMock,
        mock_table_exists: MagicMock,
        mock_validate_soft: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv(PERMISSIVE_ENV, raising=False)
        lookup = MagicMock(name="shared_catalog_lookup")
        mock_build_lookup.return_value = lookup
        mock_source_approved.return_value = None
        mock_table_exists.return_value = None
        mock_validate_soft.return_value = []
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_eventbridge.return_value.put_events.return_value = {}

        response = update_handler(_make_update_event(body=_valid_update_body()), None)

        assert response["statusCode"] == 200
        mock_build_lookup.assert_called_once_with("test-ns", boto_config=VALIDATION_READ_CONFIG)  # bounded reads
        mock_table_exists.assert_called_once_with(
            "test-ns",
            "ds-abc123",
            "orders",
            data_source_lookup=lookup,
        )
        mock_validate_soft.assert_called_once()
        soft_call = mock_validate_soft.call_args
        assert soft_call.args[0].source_table == "orders"
        assert soft_call.args[1] == "test-ns"
        assert soft_call.kwargs == {"data_source_lookup": lookup}

    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_success_returns_200(
        self, mock_neptune: MagicMock, mock_opensearch: MagicMock, mock_eventbridge: MagicMock
    ) -> None:
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_eventbridge.return_value.put_events.return_value = {}

        resp = update_handler(_make_update_event(body=_valid_update_body()), None)

        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        assert body["metric"]["description"] == "Updated description"
        assert body["metric"]["definedBy"] == "updater@example.com"
        assert body["metric"]["effectiveFrom"] == "2026-01-01"

    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_not_found_returns_404(self, mock_neptune: MagicMock) -> None:
        mock_neptune.return_value.get_metric.return_value = None

        resp = update_handler(_make_update_event(body=_valid_update_body()), None)

        assert resp["statusCode"] == 404

    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_missing_body_returns_400(self, mock_neptune: MagicMock) -> None:
        event = _make_update_event()
        event["body"] = None

        resp = update_handler(event, None)

        assert resp["statusCode"] == 400

    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_calls_neptune_atomically(
        self, mock_neptune: MagicMock, mock_opensearch: MagicMock, mock_eventbridge: MagicMock
    ) -> None:
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_eventbridge.return_value.put_events.return_value = {}

        update_handler(_make_update_event(body=_valid_update_body()), None)

        mock_neptune.return_value.update_metric.assert_called_once()

    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_neptune_failure_returns_500(
        self, mock_neptune: MagicMock, mock_opensearch: MagicMock, mock_eventbridge: MagicMock
    ) -> None:
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_neptune.return_value.update_metric.side_effect = RuntimeError("fail")

        resp = update_handler(_make_update_event(body=_valid_update_body()), None)

        assert resp["statusCode"] == 500

    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_scopes_neptune_calls_to_path_namespace(
        self, mock_neptune: MagicMock, mock_opensearch: MagicMock, mock_eventbridge: MagicMock
    ) -> None:
        """The namespace must come from the path, not a hardcoded or spoofable value."""
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_eventbridge.return_value.put_events.return_value = {}

        update_handler(_make_update_event(body=_valid_update_body(), namespace="ns-alpha"), None)

        assert mock_neptune.return_value.get_metric.call_args[0][0] == "ns-alpha"
        assert mock_neptune.return_value.update_metric.call_args[0][0] == "ns-alpha"

    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_emits_update_action(
        self, mock_neptune: MagicMock, mock_opensearch: MagicMock, mock_eventbridge: MagicMock
    ) -> None:
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_eventbridge.return_value.put_events.return_value = {}

        update_handler(_make_update_event(body=_valid_update_body(), namespace="ns-alpha"), None)

        entry = mock_eventbridge.return_value.put_events.call_args[1]["Entries"][0]
        detail = json.loads(entry["Detail"])
        assert detail["action"] == "UPDATE"
        assert detail["namespace"] == "ns-alpha"
        assert detail["metricName"] == "revenue"

    @patch("coa_metrics.api.update_metric._validate_soft")
    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_fragment_expression_returns_400(
        self,
        mock_neptune: MagicMock,
        mock_opensearch: MagicMock,
        mock_eventbridge: MagicMock,
        mock_validate_soft: MagicMock,
    ) -> None:
        """A fragment is rejected on update too, and not persisted."""
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_eventbridge.return_value.put_events.return_value = {}
        body = _valid_update_body()
        body["expression"] = {"dialects": [{"dialect": "TRINO", "expression": "COUNT(*)"}]}

        resp = update_handler(_make_update_event(body=body), None)

        assert resp["statusCode"] == 400
        assert "full SELECT statement" in json.loads(resp["body"])["message"]
        mock_neptune.return_value.update_metric.assert_not_called()
        mock_validate_soft.assert_not_called()

    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_data_modifying_expression_returns_400(self, mock_neptune: MagicMock) -> None:
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        body = _valid_update_body()
        body["expression"] = {"dialects": [{"dialect": "POSTGRESQL", "expression": "DROP TABLE orders"}]}

        resp = update_handler(_make_update_event(body=body), None)

        assert resp["statusCode"] == 400
        assert "data-modifying" in json.loads(resp["body"])["message"]
        mock_neptune.return_value.update_metric.assert_not_called()

    @patch("coa_metrics.api.update_metric.check_source_table_exists")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_absent_source_table_returns_400(self, mock_neptune: MagicMock, mock_check: MagicMock) -> None:
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_check.return_value = "Source table 'orders' not found in data source 'ds-abc123'"

        resp = update_handler(_make_update_event(body=_valid_update_body()), None)

        assert resp["statusCode"] == 400
        assert "not found" in json.loads(resp["body"])["message"]
        mock_neptune.return_value.update_metric.assert_not_called()

    @patch("coa_metrics.api.update_metric.check_source_table_exists")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_table_validation_unavailable_returns_503(
        self, mock_neptune: MagicMock, mock_check: MagicMock
    ) -> None:
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_check.side_effect = SourceValidationUnavailableError("catalog unreachable")

        resp = update_handler(_make_update_event(body=_valid_update_body()), None)

        assert resp["statusCode"] == 503
        mock_neptune.return_value.update_metric.assert_not_called()

    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._validate_soft")
    @patch("coa_metrics.api.update_metric.check_source_table_exists")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_error_severity_table_reference_still_publishes(
        self,
        mock_neptune: MagicMock,
        mock_opensearch: MagicMock,
        mock_check: MagicMock,
        mock_validate_soft: MagicMock,
        mock_eventbridge: MagicMock,
    ) -> None:
        """An ERROR-severity table_reference finding does not 400 an update.

        check_source_table_exists owns that decision; only sql_syntax/sql_shape block."""
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_eventbridge.return_value.put_events.return_value = {}
        mock_check.return_value = None  # can't prove absence → publish
        mock_validate_soft.return_value = [
            {"field": "table_reference", "message": "Source table 'orders' not found", "severity": "ERROR"}
        ]
        resp = update_handler(_make_update_event(body=_valid_update_body()), None)
        assert resp["statusCode"] == 200, resp
        mock_neptune.return_value.update_metric.assert_called_once()

    @patch("coa_metrics.api.update_metric._validate_soft")
    @patch("coa_metrics.api.update_metric.check_source_table_exists")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_update_sql_shape_error_still_blocks(
        self,
        mock_neptune: MagicMock,
        mock_check: MagicMock,
        mock_validate_soft: MagicMock,
    ) -> None:
        """Complement: a sql_shape ERROR (a BLOCKING_CHECK) must still 400 on
        update and not persist."""
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_check.return_value = None
        mock_validate_soft.return_value = [
            {"field": "sql_shape", "message": "expression must be a full SELECT statement", "severity": "ERROR"}
        ]
        resp = update_handler(_make_update_event(body=_valid_update_body()), None)
        assert resp["statusCode"] == 400, resp
        mock_neptune.return_value.update_metric.assert_not_called()


class TestUpdateOntologyConceptsAndBlankFields:
    """A save from a form whose concepts were withheld (no viewOntology) omits the
    field; that must keep the stored concepts, not erase them."""

    _STORED = ["http://example.com/onto#StoredConcept"]

    def _existing_with_concepts(self) -> MetricDefinition:
        metric = _existing_metric()
        metric.ontology_concepts = list(self._STORED)
        return metric

    def _run(self, mock_neptune: MagicMock, body: dict) -> tuple[dict, MetricDefinition | None]:
        mock_neptune.return_value.get_metric.return_value = self._existing_with_concepts()
        mock_neptune.return_value.resolve_class_uris.side_effect = lambda ns, concepts: concepts
        resp = update_handler(_make_update_event(body=body), None)
        call = mock_neptune.return_value.update_metric.call_args
        return resp, (call.args[2] if call else None)

    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_missing_concepts_keep_stored(self, mock_neptune: MagicMock, _os: MagicMock, _eb: MagicMock) -> None:
        resp, written = self._run(mock_neptune, _valid_update_body())
        assert resp["statusCode"] == 200
        assert written is not None and written.ontology_concepts == self._STORED
        assert json.loads(resp["body"])["metric"]["ontologyConcepts"] == self._STORED
        mock_neptune.return_value.resolve_class_uris.assert_not_called()

    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_a_schema_blind_save_keeps_concepts_without_echoing_them(
        self, mock_neptune: MagicMock, _os: MagicMock, _eb: MagicMock
    ) -> None:
        """The response withholds what the caller may not read: the kept concepts, and the source schema."""
        mock_neptune.return_value.get_metric.return_value = self._existing_with_concepts()
        event = _make_update_event(body=_valid_update_body())
        event["requestContext"]["authorizer"].update({"canViewSource": "false", "canViewOntology": "false"})
        resp = update_handler(event, None)
        assert resp["statusCode"] == 200
        assert mock_neptune.return_value.update_metric.call_args.args[2].ontology_concepts == self._STORED
        metric = json.loads(resp["body"])["metric"]
        assert "ontologyConcepts" not in metric and "StoredConcept" not in resp["body"]
        assert metric["expression"] == {"dialects": []} and metric["sourceTable"] == ""
        assert "fragment" not in metric

    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_explicit_empty_clears(self, mock_neptune: MagicMock, _os: MagicMock, _eb: MagicMock) -> None:
        resp, written = self._run(mock_neptune, {**_valid_update_body(), "ontologyConcepts": []})
        assert resp["statusCode"] == 200
        assert written is not None and written.ontology_concepts == []

    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_explicit_concepts_replace(self, mock_neptune: MagicMock, _os: MagicMock, _eb: MagicMock) -> None:
        new = ["http://example.com/onto#NewConcept"]
        resp, written = self._run(mock_neptune, {**_valid_update_body(), "ontologyConcepts": new})
        assert resp["statusCode"] == 200
        assert written is not None and written.ontology_concepts == new
        mock_neptune.return_value.resolve_class_uris.assert_called_once()

    @pytest.mark.parametrize(
        "patch_body",
        [
            {"sourceTable": ""},
            {"sourceTable": "   "},
            {"expression": {"dialects": []}},
            {"expression": {"dialects": [{"dialect": "TRINO", "expression": ""}]}},
            {"expression": {"dialects": [{"dialect": "TRINO", "expression": "   "}]}},
        ],
    )
    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_blank_sql_or_table_rejected(
        self, mock_neptune: MagicMock, _os: MagicMock, _eb: MagicMock, patch_body: dict
    ) -> None:
        resp, written = self._run(mock_neptune, {**_valid_update_body(), **patch_body})
        assert resp["statusCode"] == 400
        assert written is None
        mock_neptune.return_value.update_metric.assert_not_called()


class TestUpdateSourceApprovalEnforcement:
    """Edit must enforce the same APPROVED/COMPLETED source gate as create."""

    @patch("coa_metrics.api.update_metric.check_source_approved")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_non_approved_source_returns_400(
        self, mock_neptune: MagicMock, mock_check: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(PERMISSIVE_ENV, raising=False)
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_check.return_value = (
            "Data source 'ds-abc123' has status 'PENDING_REVIEW' — "
            "metrics can only reference APPROVED or COMPLETED sources"
        )

        resp = update_handler(_make_update_event(body=_valid_update_body()), None)

        assert resp["statusCode"] == 400
        assert "PENDING_REVIEW" in json.loads(resp["body"])["message"]
        mock_neptune.return_value.update_metric.assert_not_called()

    @patch("coa_metrics.api.update_metric.check_source_approved")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_validation_unavailable_returns_503(
        self, mock_neptune: MagicMock, mock_check: MagicMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fail closed: an unverifiable source must not be silently accepted."""
        monkeypatch.delenv(PERMISSIVE_ENV, raising=False)
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_check.side_effect = SourceValidationUnavailableError("table read failed")

        resp = update_handler(_make_update_event(body=_valid_update_body()), None)

        assert resp["statusCode"] == 503
        mock_neptune.return_value.update_metric.assert_not_called()

    @patch("coa_metrics.api.update_metric.check_source_approved")
    @patch("coa_metrics.api.update_metric._get_eventbridge")
    @patch("coa_metrics.api.update_metric._get_opensearch")
    @patch("coa_metrics.api.update_metric._get_neptune")
    def test_source_checked_against_path_namespace(
        self,
        mock_neptune: MagicMock,
        mock_opensearch: MagicMock,
        mock_eventbridge: MagicMock,
        mock_check: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The approval check must use the path namespace, not a default or spoofed one."""
        monkeypatch.delenv(PERMISSIVE_ENV, raising=False)
        mock_neptune.return_value.get_metric.return_value = _existing_metric()
        mock_eventbridge.return_value.put_events.return_value = {}
        mock_check.return_value = None

        update_handler(_make_update_event(body=_valid_update_body(), namespace="ns-alpha"), None)

        assert mock_check.call_args[0][0] == "ns-alpha"


class TestDeleteMetric:
    @patch("coa_metrics.api.delete_metric._get_eventbridge")
    @patch("coa_metrics.api.delete_metric._get_opensearch")
    @patch("coa_metrics.api.delete_metric._get_neptune")
    def test_delete_success_returns_204(
        self, mock_neptune: MagicMock, mock_opensearch: MagicMock, mock_eventbridge: MagicMock
    ) -> None:
        mock_neptune.return_value.delete_metric.return_value = True
        mock_eventbridge.return_value.put_events.return_value = {}

        resp = delete_handler(_make_delete_event(), None)

        assert resp["statusCode"] == 204

    @patch("coa_metrics.api.delete_metric._get_eventbridge")
    @patch("coa_metrics.api.delete_metric._get_opensearch")
    @patch("coa_metrics.api.delete_metric._get_neptune")
    def test_delete_scoped_to_path_namespace(
        self, mock_neptune: MagicMock, mock_opensearch: MagicMock, mock_eventbridge: MagicMock
    ) -> None:
        """Neptune deletion must be confined to the namespace in the path.

        Deliberately asserts on the *Neptune* call, not OpenSearch: the graph
        write is the destructive one, so it needs its own guard rather than
        relying on the embedding-delete assertion elsewhere in this class.
        """
        mock_neptune.return_value.delete_metric.return_value = True
        mock_eventbridge.return_value.put_events.return_value = {}

        delete_handler(_make_delete_event(namespace="ns-alpha"), None)

        assert mock_neptune.return_value.delete_metric.call_args[0][0] == "ns-alpha"

    @patch("coa_metrics.api.delete_metric._get_neptune")
    def test_delete_not_found_returns_404(self, mock_neptune: MagicMock) -> None:
        mock_neptune.return_value.delete_metric.return_value = False

        resp = delete_handler(_make_delete_event(name="nonexistent"), None)

        assert resp["statusCode"] == 404

    @patch("coa_metrics.api.delete_metric._get_eventbridge")
    @patch("coa_metrics.api.delete_metric._get_opensearch")
    @patch("coa_metrics.api.delete_metric._get_neptune")
    def test_delete_removes_opensearch_embedding(
        self, mock_neptune: MagicMock, mock_opensearch: MagicMock, mock_eventbridge: MagicMock
    ) -> None:
        mock_neptune.return_value.delete_metric.return_value = True
        mock_eventbridge.return_value.put_events.return_value = {}

        delete_handler(_make_delete_event(), None)

        (call,) = mock_opensearch.return_value.delete_metric_embeddings.call_args_list
        assert call.args[:2] == ("test-ns", ["revenue"])

    @patch("coa_metrics.api.delete_metric._get_eventbridge")
    @patch("coa_metrics.api.delete_metric._get_opensearch")
    @patch("coa_metrics.api.delete_metric._get_neptune")
    def test_delete_emits_event(
        self, mock_neptune: MagicMock, mock_opensearch: MagicMock, mock_eventbridge: MagicMock
    ) -> None:
        mock_neptune.return_value.delete_metric.return_value = True
        mock_eventbridge.return_value.put_events.return_value = {}

        delete_handler(_make_delete_event(), None)

        entry = mock_eventbridge.return_value.put_events.call_args[1]["Entries"][0]
        detail = json.loads(entry["Detail"])
        assert detail["action"] == "DELETE"
        assert detail["metricName"] == "revenue"

    @patch("coa_metrics.api.delete_metric._get_eventbridge")
    @patch("coa_metrics.api.delete_metric._get_opensearch")
    @patch("coa_metrics.api.delete_metric._get_neptune")
    def test_delete_opensearch_failure_still_succeeds(
        self, mock_neptune: MagicMock, mock_opensearch: MagicMock, mock_eventbridge: MagicMock
    ) -> None:
        mock_neptune.return_value.delete_metric.return_value = True
        mock_opensearch.return_value.delete_metric_embeddings.return_value = None
        mock_eventbridge.return_value.put_events.return_value = {}

        resp = delete_handler(_make_delete_event(), None)

        assert resp["statusCode"] == 204
