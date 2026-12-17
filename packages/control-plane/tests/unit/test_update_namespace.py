# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for UpdateNamespace handler."""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

MODULE = "coa_control_plane.namespace.update_handler"

_NS_ITEM = {
    "PK": "NS#11111111-1111-4111-8111-111111111111",
    "SK": "METADATA",
    "namespaceId": "11111111-1111-4111-8111-111111111111",
    "name": "sales",
    "displayName": "Sales Domain",
    "description": "Sales data",
    "owner": "bob@example.com",
    "status": "ACTIVE",
    "dataZoneProjectId": "proj-abc",
    "createdAt": "2026-05-01T10:00:00Z",
    "updatedAt": "2026-05-01T10:00:00Z",
}


@pytest.fixture(autouse=True)
def env_vars(monkeypatch):
    monkeypatch.setenv("NAMESPACES_TABLE", "test-namespaces")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("ALLOWED_ORIGIN", "*")


@pytest.fixture(autouse=True)
def reset_singletons():
    import coa_control_plane.namespace.update_handler as mod

    mod._ns_dao = None
    yield
    mod._ns_dao = None


@pytest.mark.unit
class TestUpdateNamespace:
    def test_updates_display_name(self):
        with patch(f"{MODULE}._get_ns_dao") as mock:
            dao = MagicMock()
            mock.return_value = dao
            dao.get.side_effect = [
                _NS_ITEM,
                {**_NS_ITEM, "displayName": "New Name", "updatedAt": "2026-05-18T10:00:00Z"},
            ]

            from coa_control_plane.namespace.update_handler import handler

            event = {
                "pathParameters": {"namespaceId": "11111111-1111-4111-8111-111111111111"},
                "httpMethod": "PUT",
                "resource": "/namespaces/{namespaceId}",
                "body": json.dumps({"displayName": "New Name"}),
            }
            resp = handler(event, None)

        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        assert body["namespace"]["displayName"] == "New Name"
        dao.update.assert_called_once()

    def test_source_count_from_dynamodb_decimal_is_an_integer(self):
        """DynamoDB returns the counter as a Decimal; the Smithy shape is Integer."""
        with patch(f"{MODULE}._get_ns_dao") as mock:
            dao = MagicMock()
            mock.return_value = dao
            dao.get.side_effect = [_NS_ITEM, {**_NS_ITEM, "displayName": "New Name", "sourceCount": Decimal("3")}]

            from coa_control_plane.namespace.update_handler import handler

            resp = handler(
                {
                    "pathParameters": {"namespaceId": "11111111-1111-4111-8111-111111111111"},
                    "httpMethod": "PUT",
                    "resource": "/namespaces/{namespaceId}",
                    "body": json.dumps({"displayName": "New Name"}),
                },
                None,
            )

        source_count = json.loads(resp["body"])["namespace"]["sourceCount"]
        assert source_count == 3
        assert type(source_count) is int

    def test_not_found(self):
        with patch(f"{MODULE}._get_ns_dao") as mock:
            dao = MagicMock()
            mock.return_value = dao
            dao.get.return_value = None

            from coa_control_plane.namespace.update_handler import handler

            event = {
                "pathParameters": {"namespaceId": "99999999-9999-4999-8999-999999999999"},
                "body": json.dumps({"displayName": "x"}),
                "httpMethod": "PUT",
                "resource": "/namespaces/{namespaceId}",
            }
            resp = handler(event, None)

        assert resp["statusCode"] == 404

    def test_no_updatable_fields(self):
        with patch(f"{MODULE}._get_ns_dao") as mock:
            dao = MagicMock()
            mock.return_value = dao
            dao.get.return_value = _NS_ITEM

            from coa_control_plane.namespace.update_handler import handler

            event = {
                "pathParameters": {"namespaceId": "11111111-1111-4111-8111-111111111111"},
                "body": json.dumps({"unknownField": "x"}),
                "httpMethod": "PUT",
                "resource": "/namespaces/{namespaceId}",
            }
            resp = handler(event, None)

        assert resp["statusCode"] == 400

    def test_namespace_removed_before_updated_item_is_read(self):
        from coa_control_plane.namespace.update_handler import handler

        dao = MagicMock()
        dao.get.side_effect = [_NS_ITEM, None]
        with patch(f"{MODULE}._get_ns_dao", return_value=dao):
            resp = handler(
                {
                    "pathParameters": {"namespaceId": _NS_ITEM["namespaceId"]},
                    "body": json.dumps({"displayName": "New Name"}),
                    "httpMethod": "PUT",
                    "resource": "/namespaces/{namespaceId}",
                },
                None,
            )

        assert resp["statusCode"] == 404
        assert json.loads(resp["body"])["message"] == "Namespace not found"
        dao.update.assert_called_once()


@pytest.mark.unit
class TestNamespaceLanguageImmutable:
    def _put(self, dao, body):
        from coa_control_plane.namespace.update_handler import handler

        with patch(f"{MODULE}._get_ns_dao", return_value=dao):
            return handler(
                {
                    "pathParameters": {"namespaceId": "11111111-1111-4111-8111-111111111111"},
                    "httpMethod": "PUT",
                    "resource": "/namespaces/{namespaceId}",
                    "body": json.dumps(body),
                },
                None,
            )

    def test_legacy_item_without_language_reads_en(self):
        dao = MagicMock()
        dao.get.side_effect = [_NS_ITEM, {**_NS_ITEM, "displayName": "New Name"}]

        resp = self._put(dao, {"displayName": "New Name"})

        assert resp["statusCode"] == 200
        assert json.loads(resp["body"])["namespace"]["language"] == "en"

    def test_language_in_request_is_ignored_and_not_written(self):
        # UpdateNamespace has no language member; the generated model ignores
        # unknown members, so the display-name update proceeds and the stored
        # language is untouched.
        stored = {**_NS_ITEM, "language": "ja"}
        dao = MagicMock()
        dao.get.side_effect = [stored, {**stored, "displayName": "New Name"}]

        resp = self._put(dao, {"displayName": "New Name", "language": "fr"})

        assert resp["statusCode"] == 200
        assert json.loads(resp["body"])["namespace"]["language"] == "ja"
        dao.update.assert_called_once()
        assert "language" not in dao.update.call_args.kwargs["update_fields"]

    def test_language_only_request_has_no_updatable_fields(self):
        dao = MagicMock()
        dao.get.return_value = {**_NS_ITEM, "language": "ja"}

        resp = self._put(dao, {"language": "fr"})

        assert resp["statusCode"] == 400
        assert json.loads(resp["body"])["message"] == "No updatable fields provided"
        dao.update.assert_not_called()


@pytest.mark.unit
class TestUpdateNamespaceInputValidation:
    def _call(self, body: dict) -> tuple[dict, MagicMock]:
        with patch(f"{MODULE}._get_ns_dao") as mock:
            dao = MagicMock()
            mock.return_value = dao
            dao.get.return_value = _NS_ITEM

            from coa_control_plane.namespace.update_handler import handler

            event = {
                "pathParameters": {"namespaceId": "11111111-1111-4111-8111-111111111111"},
                "body": json.dumps(body),
                "httpMethod": "PUT",
                "resource": "/namespaces/{namespaceId}",
            }
            resp = handler(event, None)
        return resp, dao

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("displayName", "Sales<script>alert(1)</script>"),
            ("description", "<img src=x onerror=alert(1)>"),
            ("description", "null\u0000byte"),
        ],
    )
    def test_markup_rejected(self, field, value):
        resp, dao = self._call({field: value})
        assert resp["statusCode"] == 400
        assert json.loads(resp["body"])["message"].startswith(field)
        dao.update.assert_not_called()

    def test_empty_strings_still_allowed(self):
        resp, dao = self._call({"displayName": "", "description": ""})
        assert resp["statusCode"] == 200
        dao.update.assert_called_once()
