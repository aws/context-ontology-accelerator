# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Extended unit tests for sources_handler.py — GET, DELETE, RESCAN, CREATE routes.

Supplements test_sources_handler.py which covers LIST.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from coa_control_plane_server.models.source_type import SourceType

os.environ.setdefault("SOURCE_SCAN_JOBS_TABLE", "test-scan-jobs")
os.environ.setdefault("NAMESPACES_TABLE", "test-namespaces")
os.environ.setdefault("SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue")
os.environ.setdefault("INGESTION_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/ingestion-queue")
os.environ.setdefault("DELETION_STATE_MACHINE_ARN", "arn:aws:states:us-east-1:123:stateMachine/delete")
os.environ.setdefault("BUCKET_NAME", "test-bucket")
os.environ.setdefault("RESOURCE_PREFIX", "coa-dev-")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

_NAMESPACE_ID = "550e8400-e29b-41d4-a716-446655440000"
_SOURCE_ID = "11111111-2222-4333-8444-555555555555"

import coa_sources.api.sources_handler as _sh  # noqa: E402

from tests.unit.conftest import dao_double  # noqa: E402

_SH = "coa_sources.api.sources_handler"

# The federated Glue connection / catalog name the provisioner would have built for
# this source. Derived rather than spelled out as a literal: the delete path derives
# the same name and tears down ONLY a stored name that matches it, so a hardcoded
# string here would quietly stop exercising the teardown the day the derivation
# changed. Any other value stands in for a name the provisioner never created.
# Derived with the prefix every test runs with (conftest), scoped to the derivation so it reaches no other module.
with patch.dict(os.environ, {"RESOURCE_PREFIX": "coa-dev-"}):
    _PROVISIONED_FED_NAME = _sh.derive_catalog_name(_SOURCE_ID)

    # A federated name belonging to a different source — i.e. what a steward can seed
    # onto their own row via glueConfiguration.athenaDataCatalogName, and what the
    # teardown must refuse to touch.
    _FOREIGN_FED_NAME = _sh.derive_catalog_name("some-other-namespaces-source")


def _current_sh():
    """Get the current sources_handler module (handles reimports from test_sources_handler.py)."""
    return sys.modules.get("coa_sources.api.sources_handler", _sh)


def _parse(result):
    return result["statusCode"], json.loads(result["body"]) if result.get("body") else {}


def _make_event(method, resource, path_params=None, body=None, qs=None):
    return {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": path_params or {"namespaceId": _NAMESPACE_ID},
        "queryStringParameters": qs or {},
        "body": json.dumps(body) if body else None,
        "requestContext": {},
    }


def _db_source_item(status="APPROVED"):
    return {
        "PK": f"NS#{_NAMESPACE_ID}",
        "SK": f"SRC#{_SOURCE_ID}",
        "sourceId": _SOURCE_ID,
        "namespaceId": _NAMESPACE_ID,
        "name": "my-db",
        "sourceType": "DATABASE",
        "sourceSubType": "GLUE_DATABASE",
        "status": status,
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
    }


def _doc_source_item(status="COMPLETED"):
    return {
        "PK": f"NS#{_NAMESPACE_ID}",
        "SK": f"SRC#{_SOURCE_ID}",
        "sourceId": _SOURCE_ID,
        "namespaceId": _NAMESPACE_ID,
        "name": "my-docs",
        "sourceType": "DOCUMENTS",
        "sourceSubType": "LOCAL_UPLOAD",
        "docSourceType": "upload",
        "status": status,
        "tenantId": "tenant-123",
        "s3Prefixes": ["uploads/"],
        "extractionConfig": {},
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
    }


def _stored_doc_dao(item):
    """A DAO double whose ``update`` applies its SET/REMOVE to one stored item.

    The document rescan re-reads the item it just claimed, so a double that
    returns the pre-claim snapshot to every ``get`` cannot exercise it.
    Conditions are recorded on the call, not evaluated; a test that needs one
    to fail sets ``update.side_effect`` itself.
    """
    state = {"item": dict(item)}
    dao = dao_double()

    def _get(key, **kwargs):
        return dict(state["item"]) if state["item"] is not None else None

    def _update(key, update_fields, *, remove_fields=None, **kwargs):
        state["item"].update(update_fields)
        for field in remove_fields or []:
            state["item"].pop(field, None)
        return True

    dao.get.side_effect = _get
    dao.update.side_effect = _update
    return dao, state


@pytest.fixture(autouse=True)
def reset_lazy_clients():
    """Reset lazy clients on the current module instance (handles reimports from test_sources_handler.py)."""
    import coa_sources.api.namespace_counters as nc

    sh = sys.modules.get("coa_sources.api.sources_handler", _sh)
    sh._dao = None
    sh._sqs = None
    sh._s3 = None
    sh._sfn = None
    sh._scan_dao = None
    sh._ns_dao = None
    nc._ns_dao = None
    with patch("coa_sources.api.sources_handler.adjust_namespace_source_count"):
        yield
    sh = sys.modules.get("coa_sources.api.sources_handler", _sh)
    sh._dao = None
    sh._sqs = None
    sh._s3 = None
    sh._sfn = None
    sh._scan_dao = None
    sh._ns_dao = None
    nc._ns_dao = None


@pytest.mark.unit
class TestHandleGet:
    def test_get_source_happy_path_database(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item()

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, body = _parse(_current_sh()._handle_get(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        assert body["sourceId"] == _SOURCE_ID
        assert body["sourceType"] == "DATABASE"

    def test_get_source_happy_path_documents(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _doc_source_item()

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, body = _parse(_current_sh()._handle_get(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        assert body["sourceType"] == "DOCUMENTS"

    def test_get_source_not_found_returns_404(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = None

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, body = _parse(_current_sh()._handle_get(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 404
        assert _SOURCE_ID in body["error"]

    def test_get_source_ddb_error_returns_500(self):
        mock_dao = dao_double()
        mock_dao.get.side_effect = ClientError({"Error": {"Code": "InternalError"}}, "GetItem")

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, _ = _parse(_current_sh()._handle_get(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 500


@pytest.mark.unit
class TestHandleDelete:
    @pytest.fixture(autouse=True)
    def _mock_database_cleanup_helpers(self):
        """Mock the per-source cleanup helpers by default so tests don't make
        real AWS calls. Tests that need to assert specific behavior on these
        helpers should patch them again locally to override.
        """
        with (
            patch(f"{_SH}._delete_source_datazone_assets", return_value=(0, True)) as mock_assets,
            patch(f"{_SH}._delete_source_scan_jobs", return_value=0) as mock_scans,
        ):
            yield mock_assets, mock_scans

    def test_delete_database_source_happy_path(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item("APPROVED")

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, body = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        assert body["status"] == "DELETED"
        mock_dao.delete.assert_called_once()

    def test_delete_database_source_cleans_up_athena_federation(self):
        """If a DATABASE source has Glue Connection / Athena catalog refs,
        they must be cleaned up before the DDB row is deleted so we don't
        leave orphaned cloud resources."""
        item = _db_source_item("APPROVED")
        item["sourceSubType"] = "JDBC_DATABASE"
        item["glueConnectionName"] = _PROVISIONED_FED_NAME
        item["athenaDataCatalogName"] = _PROVISIONED_FED_NAME

        mock_dao = dao_double()
        mock_dao.get.return_value = item
        mock_sts = MagicMock()
        mock_sts.assume_role.return_value = {
            "Credentials": {"AccessKeyId": "k", "SecretAccessKey": "s", "SessionToken": "t"}
        }

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}._get_sts", return_value=mock_sts),
            patch(f"{_SH}.boto3.Session") as mock_session,
            patch(f"{_SH}.cleanup_federated_resources") as mock_cleanup,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        mock_sts.assume_role.assert_called_once()
        assert mock_sts.assume_role.call_args.kwargs["RoleArn"] == "arn:aws:iam::123:role/fed"
        mock_cleanup.assert_called_once_with(
            glue_connection_name=_PROVISIONED_FED_NAME,
            athena_catalog_name=_PROVISIONED_FED_NAME,
            session=mock_session.return_value,
        )
        # The claim, THEN the row: the claim has to go while the row is still there, or
        # the derived name is left owned by a source that no longer exists.
        assert [c.args[0]["SK"] for c in mock_dao.delete.call_args_list] == ["CLAIM", f"SRC#{_SOURCE_ID}"]

    def test_delete_tears_down_a_legacy_row_that_carries_no_sub_type(self):
        """An ABSENT ``sourceSubType`` (legacy JDBC row) still tears down the Glue
        catalog, connection and Lake Formation registration; skipping it would leak them."""
        item = _db_source_item("APPROVED")
        item.pop("sourceSubType")
        item["glueConnectionName"] = _PROVISIONED_FED_NAME
        item["athenaDataCatalogName"] = _PROVISIONED_FED_NAME

        mock_dao = dao_double()
        mock_dao.get.return_value = item
        mock_sts = MagicMock()
        mock_sts.assume_role.return_value = {
            "Credentials": {"AccessKeyId": "k", "SecretAccessKey": "s", "SessionToken": "t"}
        }

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}._get_sts", return_value=mock_sts),
            patch(f"{_SH}.boto3.Session") as mock_session,
            patch(f"{_SH}.cleanup_federated_resources") as mock_cleanup,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        mock_cleanup.assert_called_once_with(
            glue_connection_name=_PROVISIONED_FED_NAME,
            athena_catalog_name=_PROVISIONED_FED_NAME,
            session=mock_session.return_value,
        )
        # No sub-type means no claim was ever written, so only the row is deleted.
        assert [c.args[0]["SK"] for c in mock_dao.delete.call_args_list] == [f"SRC#{_SOURCE_ID}"]

    def test_delete_database_source_skips_teardown_of_a_name_it_did_not_provision(self):
        """A seeded athenaDataCatalogName is never torn down: only the name derived
        for this source id is."""
        item = _db_source_item("APPROVED")
        item["athenaDataCatalogName"] = _FOREIGN_FED_NAME

        mock_dao = dao_double()
        mock_dao.get.return_value = item
        mock_sts = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}._get_sts", return_value=mock_sts),
            patch(f"{_SH}.cleanup_federated_resources") as mock_cleanup,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        # The delete itself still succeeds: the seeded name names nothing this
        # source owns, so there is nothing to tear down and nothing to retry.
        assert status == 200
        mock_cleanup.assert_not_called()
        mock_sts.assume_role.assert_not_called()
        # GLUE_DATABASE is given no platform catalog, so there is no ownership
        # claim to release — only the source row is deleted.
        assert [c.args[0]["SK"] for c in mock_dao.delete.call_args_list] == [f"SRC#{_SOURCE_ID}"]

    def test_delete_database_source_skips_teardown_of_a_seeded_glue_connection_name(self):
        """Same guard on the other name. glueConnectionName is system-written today,
        so this is defence in depth rather than a reachable path — but both names
        reach the same prefix-scoped admin role, so both are derived not trusted."""
        item = _db_source_item("APPROVED")
        item["sourceSubType"] = "JDBC_DATABASE"
        item["glueConnectionName"] = _FOREIGN_FED_NAME

        mock_dao = dao_double()
        mock_dao.get.return_value = item
        mock_sts = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}._get_sts", return_value=mock_sts),
            patch(f"{_SH}.cleanup_federated_resources") as mock_cleanup,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        mock_cleanup.assert_not_called()
        mock_sts.assume_role.assert_not_called()
        assert [c.args[0]["SK"] for c in mock_dao.delete.call_args_list] == ["CLAIM", f"SRC#{_SOURCE_ID}"]

    def test_delete_database_source_tears_down_only_the_name_that_matches(self):
        """A row carrying one provisioned name and one seeded name must tear down the
        provisioned one and drop the other, rather than passing both through because
        one of them looked legitimate."""
        item = _db_source_item("APPROVED")
        item["sourceSubType"] = "JDBC_DATABASE"
        item["glueConnectionName"] = _PROVISIONED_FED_NAME
        item["athenaDataCatalogName"] = _FOREIGN_FED_NAME

        mock_dao = dao_double()
        mock_dao.get.return_value = item
        mock_sts = MagicMock()
        mock_sts.assume_role.return_value = {
            "Credentials": {"AccessKeyId": "k", "SecretAccessKey": "s", "SessionToken": "t"}
        }

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}._get_sts", return_value=mock_sts),
            patch(f"{_SH}.boto3.Session"),
            patch(f"{_SH}.cleanup_federated_resources") as mock_cleanup,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        assert mock_cleanup.call_args.kwargs["glue_connection_name"] == _PROVISIONED_FED_NAME
        assert mock_cleanup.call_args.kwargs["athena_catalog_name"] is None

    def test_delete_database_source_logs_the_name_it_refused_to_tear_down(self):
        """The skip is silent to the caller, so the log line is the only signal."""
        item = _db_source_item("APPROVED")
        item["athenaDataCatalogName"] = _FOREIGN_FED_NAME

        mock_dao = dao_double()
        mock_dao.get.return_value = item

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}.logger") as mock_logger,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        mock_logger.warning.assert_called_once()
        event, kwargs = mock_logger.warning.call_args[0][0], mock_logger.warning.call_args[1]
        assert event == "federated_teardown_skipped_name_not_derived"
        # Both the name that was refused and the name that was expected, or the line
        # cannot distinguish a prefix change from an attack.
        assert kwargs["stored_names"] == [_FOREIGN_FED_NAME]
        assert kwargs["expected_name"] == _PROVISIONED_FED_NAME
        assert kwargs["source_id"] == _SOURCE_ID
        assert kwargs["namespace_id"] == _NAMESPACE_ID

    def test_delete_database_source_logs_no_warning_on_the_ordinary_path(self):
        """Most DATABASE sources carry neither federated name — a native Glue source
        never has one. Warning on those would put a line on every such delete and
        train readers to ignore the one that matters."""
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item("APPROVED")  # no federated names

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}.logger") as mock_logger,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        mock_logger.warning.assert_not_called()

    def test_delete_database_source_skips_athena_cleanup_when_no_refs(self):
        """Sources without Athena federation (S3/Iceberg, or never scanned)
        should not assume the role or run cleanup at all."""
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item("APPROVED")  # no glueConnectionName
        mock_sts = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}._get_sts", return_value=mock_sts),
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        mock_sts.assume_role.assert_not_called()
        mock_dao.delete.assert_called_once()

    def test_delete_database_source_blocks_when_athena_cleanup_fails(self):
        """Federation cleanup failures must block the DDB delete (HTTP 500) so
        the source row remains and the delete can be retried — federated
        catalogs/connections are billable and have no automatic recovery path."""
        item = _db_source_item("APPROVED")
        item["glueConnectionName"] = _PROVISIONED_FED_NAME

        mock_dao = dao_double()
        mock_dao.get.return_value = item
        mock_sts = MagicMock()
        mock_sts.assume_role.side_effect = RuntimeError("AssumeRole denied")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}._get_sts", return_value=mock_sts),
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 500
        mock_dao.delete.assert_not_called()

    def test_delete_database_source_blocks_when_assume_role_returns_no_credentials(self):
        """A malformed AssumeRole response (missing Credentials) must be treated
        as a cleanup failure and block the delete rather than crashing."""
        item = _db_source_item("APPROVED")
        item["glueConnectionName"] = _PROVISIONED_FED_NAME

        mock_dao = dao_double()
        mock_dao.get.return_value = item
        mock_sts = MagicMock()
        mock_sts.assume_role.return_value = {}  # no Credentials

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}._get_sts", return_value=mock_sts),
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 500
        mock_dao.delete.assert_not_called()

    def test_delete_custom_connector_source_removes_the_data_catalog(self):
        """A custom-connector source owns a top-level LAMBDA-type Athena data
        catalog. That is a plain athena:DeleteDataCatalog on this role — no Glue
        object and no Lake Formation grants, so nothing to assume the federation
        provisioner's admin role for."""
        item = _db_source_item("APPROVED")
        item["sourceSubType"] = "CUSTOM_CONNECTOR"
        # A name the provisioner never built for this source. The delete derives its
        # own, so the stored value is not consulted and cannot redirect the delete at
        # a catalog belonging to something else.
        item["athenaDataCatalogName"] = _FOREIGN_FED_NAME

        mock_dao = dao_double()
        mock_dao.get.return_value = item
        mock_sts = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}._get_sts", return_value=mock_sts),
            patch(f"{_SH}.delete_lambda_catalog") as mock_delete_catalog,
            patch(f"{_SH}.cleanup_federated_resources") as mock_cleanup,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        mock_delete_catalog.assert_called_once_with(catalog_name=_PROVISIONED_FED_NAME)
        # A Lambda catalog also populates athenaDataCatalogName, so without the
        # sub-type gate it would match the federated-teardown block, assume the
        # LF-admin role, and call glue.delete_catalog — a no-op for a Lambda
        # catalog — reporting success while leaking the registration.
        mock_cleanup.assert_not_called()
        mock_sts.assume_role.assert_not_called()
        # The claim, then the row: the claim must not outlive what it describes.
        assert [c.args[0]["SK"] for c in mock_dao.delete.call_args_list] == ["CLAIM", f"SRC#{_SOURCE_ID}"]

    def test_delete_custom_connector_source_derives_the_catalog_name_from_the_source_id(self):
        """The source id is the ONLY input to the name, which is what makes the row's
        own athenaDataCatalogName unable to influence what gets deleted. Also covers a
        row that lacks the attribute (hand-written or migrated): it is still cleaned up
        rather than silently leaving its catalog behind."""
        item = _db_source_item("APPROVED")
        item["sourceSubType"] = "CUSTOM_CONNECTOR"

        mock_dao = dao_double()
        mock_dao.get.return_value = item

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}.delete_lambda_catalog") as mock_delete_catalog,
            patch(f"{_SH}.derive_catalog_name", return_value="derived-name") as mock_derive,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        mock_derive.assert_called_once_with(_SOURCE_ID)
        mock_delete_catalog.assert_called_once_with(catalog_name="derived-name")

    def test_delete_custom_connector_source_blocks_when_catalog_delete_fails(self):
        """The source row is the only handle on the catalog, so dropping the row
        after a failed teardown orphans it permanently."""
        from coa_sources.database.connectors.athena_catalog import AthenaCatalogError

        item = _db_source_item("APPROVED")
        item["sourceSubType"] = "CUSTOM_CONNECTOR"
        item["athenaDataCatalogName"] = _PROVISIONED_FED_NAME

        mock_dao = dao_double()
        mock_dao.get.return_value = item

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}.delete_lambda_catalog", side_effect=AthenaCatalogError("denied")),
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 500
        mock_dao.delete.assert_not_called()

    def test_delete_jdbc_source_still_runs_federated_teardown(self):
        """The sub-type gate must not divert a real federated JDBC source away
        from the Glue/Lake Formation teardown it does need."""
        item = _db_source_item("APPROVED")
        item["sourceSubType"] = "JDBC_DATABASE"
        item["glueConnectionName"] = _PROVISIONED_FED_NAME
        item["athenaDataCatalogName"] = _PROVISIONED_FED_NAME

        mock_dao = dao_double()
        mock_dao.get.return_value = item
        mock_sts = MagicMock()
        mock_sts.assume_role.return_value = {
            "Credentials": {"AccessKeyId": "k", "SecretAccessKey": "s", "SessionToken": "t"}
        }

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}._get_sts", return_value=mock_sts),
            patch(f"{_SH}.boto3.Session"),
            patch(f"{_SH}.delete_lambda_catalog") as mock_delete_catalog,
            patch(f"{_SH}.cleanup_federated_resources") as mock_cleanup,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        mock_cleanup.assert_called_once()
        mock_delete_catalog.assert_not_called()

    def test_delete_database_source_cleans_up_datazone_assets_and_scan_jobs(self):
        """DATABASE delete must invoke DataZone asset cleanup and scan-job
        cleanup before deleting the sources-table row."""
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item("APPROVED")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._delete_source_datazone_assets", return_value=(3, True)) as mock_assets,
            patch(f"{_SH}._delete_source_scan_jobs", return_value=2) as mock_scans,
        ):
            status, body = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        assert body["status"] == "DELETED"
        mock_assets.assert_called_once_with(_NAMESPACE_ID, _SOURCE_ID, None)
        mock_scans.assert_called_once_with(_SOURCE_ID)
        mock_dao.delete.assert_called_once()

    def test_delete_database_source_keeps_row_when_datazone_cleanup_raises(self):
        """A DataZone cleanup that RAISES must NOT delete the row: the row is the
        only handle on any surviving assets, so dropping it would orphan them.
        The delete fails (500) so it stays retryable, rather than reporting a
        success that silently leaked assets."""
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item("APPROVED")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(
                f"{_SH}._delete_source_datazone_assets",
                side_effect=RuntimeError("DataZone throttled"),
            ),
            patch(f"{_SH}._delete_source_scan_jobs", return_value=0),
        ):
            status, _body = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 500
        mock_dao.delete.assert_not_called()

    def test_delete_database_source_keeps_row_when_datazone_cleanup_incomplete(self):
        """A DataZone cleanup that returns complete=False (deadline/pagination/
        per-asset failure) also keeps the row and fails the delete, so the
        surviving assets are retried instead of orphaned."""
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item("APPROVED")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            # Deleted some, but did not finish.
            patch(f"{_SH}._delete_source_datazone_assets", return_value=(5, False)),
            patch(f"{_SH}._delete_source_scan_jobs", return_value=0),
        ):
            status, _body = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 500
        mock_dao.delete.assert_not_called()

    def test_delete_database_source_proceeds_when_scan_job_cleanup_fails(self):
        """Scan-job cleanup failures are logged but must not block the DDB
        delete; the rows are cleaned up by namespace-level deletion."""
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item("APPROVED")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._delete_source_datazone_assets", return_value=(0, True)),
            patch(
                f"{_SH}._delete_source_scan_jobs",
                side_effect=RuntimeError("DDB throttled"),
            ),
        ):
            status, body = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        assert body["status"] == "DELETED"
        mock_dao.delete.assert_called_once()

    def test_delete_document_source_happy_path(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _doc_source_item("COMPLETED")
        mock_sfn = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_sfn", return_value=mock_sfn),
            patch(f"{_SH}._DELETION_STATE_MACHINE_ARN", "arn:aws:states:us-east-1:123:stateMachine/delete"),
        ):
            status, body = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        assert body["status"] == "DELETING"
        mock_sfn.start_execution.assert_called_once()

    def test_delete_source_not_found_returns_404(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = None

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 404

    def test_delete_document_already_deleting_returns_202(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _doc_source_item("DELETING")

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, body = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        assert body["status"] == "DELETING"

    def test_delete_document_active_status_returns_409(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _doc_source_item("REGISTERED")

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, body = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 409

    def test_delete_database_active_status_returns_409(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item("SCANNING")

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, body = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 409

    def test_delete_ddb_error_returns_500(self):
        mock_dao = dao_double()
        mock_dao.get.side_effect = ClientError({"Error": {"Code": "InternalError"}}, "GetItem")

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 500

    def test_delete_document_sfn_fails_returns_500(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _doc_source_item("COMPLETED")
        mock_sfn = MagicMock()
        mock_sfn.start_execution.side_effect = ClientError({"Error": {"Code": "SFNError"}}, "StartExecution")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_sfn", return_value=mock_sfn),
            patch(f"{_SH}._DELETION_STATE_MACHINE_ARN", "arn:aws:states:us-east-1:123:stateMachine/delete"),
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 500

    def test_delete_database_ddb_delete_fails_returns_500(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item("APPROVED")
        mock_dao.delete.side_effect = ClientError({"Error": {"Code": "InternalError"}}, "DeleteItem")

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 500


@pytest.mark.unit
class TestDeleteSourceDatazoneAssets:
    def test_returns_zero_when_no_smus_domain(self):
        with patch(f"{_SH}._SMUS_DOMAIN_ID", ""):
            result, complete = _current_sh()._delete_source_datazone_assets(_NAMESPACE_ID, _SOURCE_ID)
        assert result == 0
        assert complete is True

    def test_incomplete_when_namespace_has_no_project_id(self):
        with (
            patch(f"{_SH}._SMUS_DOMAIN_ID", "dz-domain-1"),
            patch(
                "coa_sources.api.database_routes._resolve_project_id",
                return_value=None,
            ),
        ):
            result, complete = _current_sh()._delete_source_datazone_assets(_NAMESPACE_ID, _SOURCE_ID)
        assert result == 0
        assert complete is False

    def test_deletes_only_assets_with_matching_prefix(self):
        """search_assets is fuzzy; only assets whose name starts with
        ``DS#{sourceId}:`` should be deleted. A foreign asset that happens
        to surface in the search results must be skipped."""
        ds_key = f"DS#{_SOURCE_ID}"

        # MagicMock(name=...) sets the mock's repr name, not the .name attr —
        # we have to assign .name explicitly for the prefix check to see it.
        match_a = MagicMock(asset_id="a1")
        match_a.name = f"{ds_key}:public.users"
        match_b = MagicMock(asset_id="b2")
        match_b.name = f"{ds_key}:public.orders"
        unrelated = MagicMock(asset_id="x9")
        unrelated.name = "DS#other:public.invoices"

        page_one = MagicMock(items=[match_a, unrelated], next_token="tok-2")
        page_two = MagicMock(items=[match_b], next_token=None)

        mock_client = MagicMock()
        mock_client.search_assets.side_effect = [page_one, page_two]

        with (
            patch(f"{_SH}._SMUS_DOMAIN_ID", "dz-domain-1"),
            patch(
                "coa_sources.api.database_routes._resolve_project_id",
                return_value="proj-1",
            ),
            patch(
                "coa_sources.api.database_routes._get_smus_client",
                return_value=mock_client,
            ),
        ):
            removed, complete = _current_sh()._delete_source_datazone_assets(_NAMESPACE_ID, _SOURCE_ID)

        assert removed == 2
        assert complete is True
        assert mock_client.search_assets.call_count == 2
        deleted_ids = [c.kwargs["asset_id"] for c in mock_client.delete_asset.call_args_list]
        assert deleted_ids == ["a1", "b2"]

    def test_continues_when_individual_delete_fails(self):
        """A single asset delete failure must not prevent later deletes —
        we want maximum cleanup on a best-effort basis."""
        ds_key = f"DS#{_SOURCE_ID}"
        a = MagicMock(asset_id="a1")
        a.name = f"{ds_key}:t1"
        b = MagicMock(asset_id="b2")
        b.name = f"{ds_key}:t2"

        mock_client = MagicMock()
        mock_client.search_assets.return_value = MagicMock(items=[a, b], next_token=None)
        mock_client.delete_asset.side_effect = [RuntimeError("boom"), None]

        with (
            patch(f"{_SH}._SMUS_DOMAIN_ID", "dz-domain-1"),
            patch(
                "coa_sources.api.database_routes._resolve_project_id",
                return_value="proj-1",
            ),
            patch(
                "coa_sources.api.database_routes._get_smus_client",
                return_value=mock_client,
            ),
        ):
            removed, complete = _current_sh()._delete_source_datazone_assets(_NAMESPACE_ID, _SOURCE_ID)

        assert removed == 1
        assert mock_client.delete_asset.call_count == 2
        assert complete is False

    def test_collects_all_pages_before_deleting(self):
        """Regression: deleting assets must not perturb search pagination.

        DataZone search pagination is over a live result set; if the function
        deletes assets while iterating, the deletions shrink that set and the
        next-page token skips past the remaining matches (observed: 75 assets,
        page size 50 → only 50 deleted, 25 orphaned). This models a paginator
        that ONLY yields the second page while no delete has occurred yet —
        i.e. all search_assets calls must complete before any delete_asset.
        """
        ds_key = f"DS#{_SOURCE_ID}"

        def _mk(n):
            m = MagicMock(asset_id=n)
            m.name = f"{ds_key}:{n}"
            return m

        page_one = MagicMock(items=[_mk(f"p1-{i}") for i in range(50)], next_token="tok-2")
        page_two = MagicMock(items=[_mk(f"p2-{i}") for i in range(25)], next_token=None)

        mock_client = MagicMock()
        search_calls = {"n": 0}

        def _search(**_kwargs):
            # Fail loudly if a delete happened before pagination finished:
            # collect-then-delete guarantees zero deletes during search.
            assert mock_client.delete_asset.call_count == 0, (
                "delete_asset was called before pagination completed — "
                "assets are being deleted mid-search (the pagination bug)."
            )
            search_calls["n"] += 1
            return page_one if search_calls["n"] == 1 else page_two

        mock_client.search_assets.side_effect = _search

        with (
            patch(f"{_SH}._SMUS_DOMAIN_ID", "dz-domain-1"),
            patch(
                "coa_sources.api.database_routes._resolve_project_id",
                return_value="proj-1",
            ),
            patch(
                "coa_sources.api.database_routes._get_smus_client",
                return_value=mock_client,
            ),
        ):
            removed, complete = _current_sh()._delete_source_datazone_assets(_NAMESPACE_ID, _SOURCE_ID)

        assert removed == 75
        assert complete is True
        assert mock_client.search_assets.call_count == 2
        assert mock_client.delete_asset.call_count == 75

    def test_delete_phase_stops_at_wall_clock_budget(self):
        """The synchronous delete loop must bail out once the time budget is spent.

        With budget pinned to 0 the deadline is already past on entry, so
        both search pagination AND deletes are skipped.
        """
        ds_key = f"DS#{_SOURCE_ID}"
        items = []
        for i in range(10):
            m = MagicMock(asset_id=f"a{i}")
            m.name = f"{ds_key}:t{i}"
            items.append(m)

        mock_client = MagicMock()
        mock_client.search_assets.return_value = MagicMock(items=items, next_token=None)

        with (
            patch(f"{_SH}._SMUS_DOMAIN_ID", "dz-domain-1"),
            patch(f"{_SH}._DATAZONE_CLEANUP_BUDGET_S", 0),
            patch(
                "coa_sources.api.database_routes._resolve_project_id",
                return_value="proj-1",
            ),
            patch(
                "coa_sources.api.database_routes._get_smus_client",
                return_value=mock_client,
            ),
        ):
            removed, complete = _current_sh()._delete_source_datazone_assets(_NAMESPACE_ID, _SOURCE_ID)

        assert removed == 0
        assert mock_client.search_assets.call_count == 0
        assert mock_client.delete_asset.call_count == 0
        assert complete is False

    @staticmethod
    def _run_with_client(mock_client):
        """Invoke _delete_source_datazone_assets with the SMUS client patched."""
        with (
            patch(f"{_SH}._SMUS_DOMAIN_ID", "dz-domain-1"),
            patch(
                "coa_sources.api.database_routes._resolve_project_id",
                return_value="proj-1",
            ),
            patch(
                "coa_sources.api.database_routes._get_smus_client",
                return_value=mock_client,
            ),
        ):
            return _current_sh()._delete_source_datazone_assets(_NAMESPACE_ID, _SOURCE_ID)

    def test_empty_search_results(self):
        """No matching assets → one search call, zero deletes, returns 0."""
        mock_client = MagicMock()
        mock_client.search_assets.return_value = MagicMock(items=[], next_token=None)

        removed, complete = self._run_with_client(mock_client)

        assert removed == 0
        assert complete is True
        assert mock_client.search_assets.call_count == 1
        assert mock_client.delete_asset.call_count == 0

    def test_single_page_results(self):
        """A single page (next_token=None on first call) deletes all matches and stops."""
        ds_key = f"DS#{_SOURCE_ID}"
        items = []
        for i in range(3):
            m = MagicMock(asset_id=f"a{i}")
            m.name = f"{ds_key}:t{i}"
            items.append(m)
        mock_client = MagicMock()
        mock_client.search_assets.return_value = MagicMock(items=items, next_token=None)

        removed, complete = self._run_with_client(mock_client)

        assert removed == 3
        assert complete is True
        assert mock_client.search_assets.call_count == 1
        assert mock_client.delete_asset.call_count == 3

    def test_pagination_limit_hit_stops_at_max_pages(self):
        """A paginator that never returns a falsy next_token stops at max_pages (100).

        Every page yields a fresh token, so the loop is bounded only by the
        max_pages guard. Assets collected across those pages are still deleted.
        """
        ds_key = f"DS#{_SOURCE_ID}"

        def _page(**_kwargs):
            m = MagicMock(asset_id="dup")
            m.name = f"{ds_key}:t"
            # Always returns a non-empty token → next_token never falsy.
            return MagicMock(items=[m], next_token="more")

        mock_client = MagicMock()
        mock_client.search_assets.side_effect = _page

        removed, complete = self._run_with_client(mock_client)

        assert mock_client.search_assets.call_count == 100
        assert mock_client.delete_asset.call_count == 100
        assert complete is False

    def test_search_assets_exception_propagates(self):
        """An exception from search_assets (collection phase) is not swallowed.

        Only per-asset delete failures are best-effort; a failure to enumerate
        the assets must surface so the caller (best-effort in _handle_delete)
        logs it rather than silently reporting a clean cleanup.
        """
        mock_client = MagicMock()
        mock_client.search_assets.side_effect = RuntimeError("search boom")

        with pytest.raises(RuntimeError, match="search boom"):
            self._run_with_client(mock_client)

        assert mock_client.delete_asset.call_count == 0


@pytest.mark.unit
class TestDeleteSourceScanJobs:
    def test_paginates_and_batch_deletes_all_rows(self):
        page_one = MagicMock(
            items=[
                {"PK": f"SRC#{_SOURCE_ID}", "SK": "2026-01-01T00:00:00Z"},
                {"PK": f"SRC#{_SOURCE_ID}", "SK": "2026-01-02T00:00:00Z"},
            ],
            last_evaluated_key={"PK": f"SRC#{_SOURCE_ID}", "SK": "2026-01-02T00:00:00Z"},
        )
        page_two = MagicMock(
            items=[{"PK": f"SRC#{_SOURCE_ID}", "SK": "2026-01-03T00:00:00Z"}],
            last_evaluated_key=None,
        )
        mock_dao = dao_double()
        mock_dao.query.side_effect = [page_one, page_two]

        with patch(f"{_SH}._get_scan_dao", return_value=mock_dao):
            removed = _current_sh()._delete_source_scan_jobs(_SOURCE_ID)

        assert removed == 3
        assert mock_dao.query.call_count == 2
        mock_dao.batch_delete.assert_called_once()
        deleted_keys = mock_dao.batch_delete.call_args[0][0]
        assert len(deleted_keys) == 3
        assert all(k["PK"] == f"SRC#{_SOURCE_ID}" for k in deleted_keys)

    def test_no_rows_skips_batch_delete(self):
        mock_dao = dao_double()
        mock_dao.query.return_value = MagicMock(items=[], last_evaluated_key=None)

        with patch(f"{_SH}._get_scan_dao", return_value=mock_dao):
            removed = _current_sh()._delete_source_scan_jobs(_SOURCE_ID)

        assert removed == 0
        mock_dao.batch_delete.assert_not_called()


@pytest.mark.unit
class TestHandleDeleteCounter:
    """Deleting a source of any type must decrement the namespace
    ``sourceCount`` exactly once, and must not touch the counter when the
    delete is a no-op (source missing, or a document delete that is already
    in progress).

    The autouse ``reset_lazy_clients`` fixture patches
    ``adjust_namespace_source_count`` globally; each test re-patches it with a
    local handle so the call can be asserted.
    """

    @pytest.fixture(autouse=True)
    def _mock_database_cleanup_helpers(self):
        with (
            patch(f"{_SH}._delete_source_datazone_assets", return_value=(0, True)),
            patch(f"{_SH}._delete_source_scan_jobs", return_value=0),
        ):
            yield

    def test_delete_database_source_decrements_count(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item("APPROVED")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}.adjust_namespace_source_count") as mock_counter,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        mock_dao.delete.assert_called_once()
        mock_counter.assert_called_once_with(_NAMESPACE_ID, SourceType.DATABASE, -1)

    def test_delete_document_source_decrements_count(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _doc_source_item("COMPLETED")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_sfn", return_value=MagicMock()),
            patch(f"{_SH}.adjust_namespace_source_count") as mock_counter,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        mock_counter.assert_called_once_with(_NAMESPACE_ID, SourceType.DOCUMENTS, -1)

    def test_delete_missing_source_does_not_touch_count(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = None

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}.adjust_namespace_source_count") as mock_counter,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 404
        mock_counter.assert_not_called()

    def test_delete_document_already_deleting_does_not_double_decrement(self):
        """A document source already transitioning to DELETING returns 202
        early without decrementing again, so concurrent deletes can't drive
        the counter below the true total."""
        mock_dao = dao_double()
        mock_dao.get.return_value = _doc_source_item("DELETING")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_sfn", return_value=MagicMock()),
            patch(f"{_SH}.adjust_namespace_source_count") as mock_counter,
        ):
            status, body = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        assert body["status"] == "DELETING"
        mock_counter.assert_not_called()

    def test_delete_database_failed_federation_cleanup_does_not_decrement(self):
        """When federation teardown fails the DDB row is intentionally left in
        place (HTTP 500) so the delete can be retried; the counter must not be
        decremented for a source that still exists."""
        item = _db_source_item("APPROVED")
        item["glueConnectionName"] = _PROVISIONED_FED_NAME

        mock_dao = dao_double()
        mock_dao.get.return_value = item
        mock_sts = MagicMock()
        mock_sts.assume_role.side_effect = RuntimeError("AssumeRole denied")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._FEDERATION_PROVISIONER_ROLE_ARN", "arn:aws:iam::123:role/fed"),
            patch(f"{_SH}._get_sts", return_value=mock_sts),
            patch(f"{_SH}.adjust_namespace_source_count") as mock_counter,
        ):
            status, _ = _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 500
        mock_dao.delete.assert_not_called()
        mock_counter.assert_not_called()


@pytest.mark.unit
class TestHandleRescan:
    @pytest.fixture(autouse=True)
    def _namespace_item(self):
        # Every re-scan resolves the namespace-language snapshot first.
        ns_dao = MagicMock()
        ns_dao.get.return_value = {"PK": f"NS#{_NAMESPACE_ID}", "SK": "METADATA"}
        with patch(f"{_SH}._get_ns_dao", return_value=ns_dao):
            yield ns_dao

    def test_rescan_database_source_happy_path(self):
        mock_dao = MagicMock()
        # SCAN_FAILED with no recorded origin and nothing approved is a first scan
        # retried after failure. isRescan stays false so discovery does not take the
        # merge path (there is nothing curated to preserve). A retry of a failed
        # RE-scan keeps the merge path: test_rescan_retry_of_failed_rescan.py.
        mock_dao.get.return_value = _db_source_item("SCAN_FAILED")
        mock_scan_dao = dao_double()
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, body = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        assert body["status"] == "IN_PROGRESS"
        mock_sqs.send_message.assert_called_once()
        body_json = json.loads(mock_sqs.send_message.call_args[1]["MessageBody"])
        assert body_json["isRescan"] is False
        # SCAN_FAILED is not an open review, so no backup reconstruction.
        assert body_json["hadOpenRescan"] is False

    @pytest.mark.parametrize("entry_status", ["APPROVED", "SCAN_FAILED"])
    def test_rescan_message_lets_the_trigger_derive_source_id(self, entry_status):
        # The trigger derives the bare sourceId from datasourceId (DS#<id>) for the
        # execution input, where the state machine's SCAN_FAILED step and the reaper
        # key the sources row on it. The message carries only datasourceId, so the
        # id comes from one place, and has every field the trigger requires.
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item(entry_status)
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=dao_double()),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        body_json = json.loads(mock_sqs.send_message.call_args[1]["MessageBody"])
        assert body_json["datasourceId"] == f"DS#{_SOURCE_ID}"
        assert "sourceId" not in body_json
        for field in ("scanJobId", "namespaceId", "scanType"):
            assert body_json[field], field

    @pytest.mark.parametrize("entry_status", ["APPROVED", "RESCAN_REVIEW"])
    def test_rescan_approved_source_marks_isrescan_true(self, entry_status):
        # A drift re-scan of an already-approved (or drift-review) source flows
        # through the merge path: discovery keeps curated metadata and the
        # terminal source status becomes RESCAN_REVIEW instead of PENDING_REVIEW.
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item(entry_status)
        mock_scan_dao = MagicMock()
        mock_sqs = MagicMock()
        # Re-scanning from RESCAN_REVIEW discards the open review, so it only
        # proceeds with the acknowledgement. From APPROVED nothing is discarded
        # and no acknowledgement is needed.
        event = {"body": json.dumps({"confirmDiscardOpenReview": True})} if entry_status == "RESCAN_REVIEW" else {}

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, _body = _parse(_current_sh()._handle_rescan(event, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        body_json = json.loads(mock_sqs.send_message.call_args[1]["MessageBody"])
        assert body_json["isRescan"] is True
        # hadOpenRescan is true ONLY from RESCAN_REVIEW (a prior re-scan still
        # open, so the backup blob is the approved pre-image). From APPROVED the
        # live assets ARE the baseline and any leftover backup must be ignored.
        assert body_json["hadOpenRescan"] is (entry_status == "RESCAN_REVIEW")

    def test_rescan_approved_connector_backed_source_is_allowed(self):
        # The drift re-scan gate reads sourceType and status only, so it covers every
        # DATABASE sub-type. The customer documentation states as much, so a sub-type
        # exclusion added here would make that statement wrong silently.
        item = _db_source_item("APPROVED")
        item["sourceSubType"] = "DATABRICKS_SQL_WAREHOUSE"
        mock_dao = MagicMock()
        mock_dao.get.return_value = item
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=MagicMock()),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, _body = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        assert json.loads(mock_sqs.send_message.call_args[1]["MessageBody"])["isRescan"] is True

    def test_rescan_with_open_review_needs_confirmation(self):
        # Re-scanning a source that already has an open re-scan review throws
        # away the decisions and edits made in that review, so it must not
        # happen on an unqualified click. Nothing may be written before the
        # caller confirms — no scan job row, no status flip, no queue message.
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item("RESCAN_REVIEW")
        mock_scan_dao = MagicMock()
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
        ):
            status, body = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 409
        assert body["confirmationRequired"] == "confirmDiscardOpenReview"
        assert body["status"] == "RESCAN_REVIEW"
        mock_scan_dao.put.assert_not_called()
        mock_dao.update.assert_not_called()
        mock_sqs.send_message.assert_not_called()

    @pytest.mark.parametrize("entry_status", ["APPROVED", "SCAN_FAILED"])
    def test_rescan_without_open_review_needs_no_confirmation(self, entry_status):
        # The acknowledgement is only for the state that loses work. A re-scan
        # from APPROVED re-diffs against live assets that already are the
        # approved baseline, and SCAN_FAILED has no review at all, so neither
        # may be gated behind a prompt.
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item(entry_status)
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=MagicMock()),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        mock_sqs.send_message.assert_called_once()

    def test_rescan_with_open_review_proceeds_when_confirmed(self):
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item("RESCAN_REVIEW")
        mock_sqs = MagicMock()
        event = {"body": json.dumps({"confirmDiscardOpenReview": True})}

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=MagicMock()),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan(event, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        body_json = json.loads(mock_sqs.send_message.call_args[1]["MessageBody"])
        # The confirmation only unblocks the call; it must not change how
        # discovery treats the re-scan.
        assert body_json["hadOpenRescan"] is True
        assert body_json["isRescan"] is True

    def test_rescan_confirmation_false_is_not_a_confirmation(self):
        # An explicit false must read the same as omitting the field, not as a
        # present-and-therefore-truthy value.
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item("RESCAN_REVIEW")
        mock_sqs = MagicMock()
        event = {"body": json.dumps({"confirmDiscardOpenReview": False})}

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=MagicMock()),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
        ):
            status, body = _parse(_current_sh()._handle_rescan(event, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 409
        assert body["confirmationRequired"] == "confirmDiscardOpenReview"
        mock_sqs.send_message.assert_not_called()

    def test_rescan_rejects_malformed_body(self):
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item("APPROVED")

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, body = _parse(_current_sh()._handle_rescan({"body": "not json"}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 400
        assert body["error"] == "Invalid JSON body"

    @pytest.mark.parametrize(
        "value_0",
        [
            pytest.param("SCAN_FAILED", id="rescan_document_source_happy_path"),
            # Documents can re-scan from COMPLETED (re-ingest) unlike DATABASE sources.
            pytest.param("COMPLETED", id="rescan_document_completed_is_allowed"),
        ],
    )
    def test_rescan_document(self, value_0):
        mock_dao, _ = _stored_doc_dao(_doc_source_item(value_0))
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._INGESTION_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/ingestion-queue"),
        ):
            status, body = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        mock_sqs.send_message.assert_called_once()

    def test_rescan_document_starts_a_new_run_with_one_id_on_the_source_and_in_the_message(self):
        previous_run = "6f1c2c1e-1d7a-4a39-9a3e-0f7c2a3b4c5d"
        mock_dao, stored = _stored_doc_dao({**_doc_source_item("COMPLETED"), "currentRunId": previous_run})
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._INGESTION_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/ingestion-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        # The document rescan allocates the run in place (one conditional update).
        run_id = stored["item"]["currentRunId"]
        assert run_id != previous_run
        assert str(uuid.UUID(run_id)) == run_id
        assert json.loads(mock_sqs.send_message.call_args[1]["MessageBody"])["run_id"] == run_id

    def test_rescan_database_records_its_run_id_with_scanning_and_in_the_message(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = {
            **_db_source_item("APPROVED"),
            "currentRunId": "6f1c2c1e-1d7a-4a39-9a3e-0f7c2a3b4c5d",
        }
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=dao_double()),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        claim = mock_dao.update.call_args_list[0]
        assert claim.args[1]["status"] == "SCANNING"
        run_id = claim.args[1]["currentRunId"]
        assert run_id != "6f1c2c1e-1d7a-4a39-9a3e-0f7c2a3b4c5d"
        assert str(uuid.UUID(run_id)) == run_id
        assert json.loads(mock_sqs.send_message.call_args[1]["MessageBody"])["runId"] == run_id

    def test_rescan_source_not_found_returns_404(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = None

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 404

    @pytest.mark.parametrize(
        "status",
        [
            "REGISTERED",
            "SCANNING",
            "ENRICHING",
            "PENDING_REVIEW",
            "APPROVING",
            "REJECTING",
            "COMPLETED",
            "DELETING",
        ],
    )
    def test_rescan_database_rejects_non_allowed_status(self, status):
        # A DATABASE re-scan is allowed from SCAN_FAILED, APPROVED, or
        # RESCAN_REVIEW; every other status is rejected to protect an in-flight
        # scan or review from a concurrent re-trigger.
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item(status)

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            resp_status, body = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert resp_status == 409
        assert "SCAN_FAILED" in body["error"]
        assert "APPROVED" in body["error"]

    @pytest.mark.parametrize(
        "status",
        ["REGISTERED", "SCANNING"],
    )
    def test_rescan_document_rejects_active_statuses(self, status):
        mock_dao = dao_double()
        mock_dao.get.return_value = _doc_source_item(status)

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            resp_status, body = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert resp_status == 409

    def test_rescan_ddb_error_returns_500(self):
        mock_dao = dao_double()
        mock_dao.get.side_effect = ClientError({"Error": {"Code": "InternalError"}}, "GetItem")

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 500

    def test_rescan_document_sqs_fails_returns_500(self):
        mock_dao, _ = _stored_doc_dao(_doc_source_item("SCAN_FAILED"))
        mock_sqs = MagicMock()
        mock_sqs.send_message.side_effect = ClientError({"Error": {"Code": "SQSError"}}, "SendMessage")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._INGESTION_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/ingestion-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 500

    def test_rescan_document_missing_tenant_id_returns_500(self):
        item = _doc_source_item("SCAN_FAILED")
        item.pop("tenantId")

        mock_dao, state = _stored_doc_dao(item)

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 500
        # The claimed run is released, not left REGISTERED with nothing queued.
        assert state["item"]["status"] == "SCAN_FAILED"


_RUN_FENCE = "#run = :run AND #generation = :generation AND #cancel = :none"
_OLD_RUN = "9d1e0c2a-6b1f-4c1e-9a55-2f7d3c0b8e41"
_INGESTION_QUEUE = "https://sqs.us-east-1.amazonaws.com/123/ingestion-queue"


def _doc_item_with_run(status="COMPLETED", generation=2, **extra):
    """A document source last ingested by run ``_OLD_RUN`` at ``generation``."""
    return {
        **_doc_source_item(status),
        "currentRunId": _OLD_RUN,
        "ingestionGeneration": Decimal(generation),
        "cancellationState": "NONE",
        "currentExecutionArn": f"arn:aws:states:us-east-1:123:execution:ingest:{_OLD_RUN}",
        "filesTotal": Decimal(4),
        "errorMessage": "old failure",
        **extra,
    }


@pytest.mark.unit
class TestDocumentRescanRunAllocation:
    """Run allocation for a document RescanSource."""

    def _rescan(self, dao, sqs=None):
        sqs = sqs or MagicMock()
        ns_dao = MagicMock()
        ns_dao.get.return_value = {"PK": f"NS#{_NAMESPACE_ID}", "language": "en"}
        with (
            patch(f"{_SH}._get_dao", return_value=dao),
            patch(f"{_SH}._get_ns_dao", return_value=ns_dao),
            patch(f"{_SH}._get_sqs", return_value=sqs),
            patch(f"{_SH}._INGESTION_QUEUE_URL", _INGESTION_QUEUE),
        ):
            status, body = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))
        return status, body, sqs

    @pytest.mark.parametrize("from_status", ["COMPLETED", "SCAN_FAILED", "SCAN_STOPPED"])
    def test_rescan_allocates_a_new_run_and_the_next_generation(self, from_status):
        dao, state = _stored_doc_dao(_doc_item_with_run(from_status, generation=2))

        status, body, sqs = self._rescan(dao)

        assert status == 200
        claim_args, claim = dao.update.call_args_list[0]
        fields = claim_args[1]
        new_run = fields["currentRunId"]
        assert str(uuid.UUID(new_run)) == new_run and new_run != _OLD_RUN
        assert fields["status"] == "REGISTERED"
        assert fields["ingestionGeneration"] == 3
        assert fields["cancellationState"] == "NONE"
        # One conditional update: idle status AND the generation that was read.
        assert (
            claim["condition"]
            == "#status IN (:completed, :scan_failed, :scan_stopped) AND #generation = :previous_generation"
        )
        assert claim["condition_values"][":previous_generation"] == Decimal(2)
        assert claim["condition_names"]["#generation"] == "ingestionGeneration"
        # The previous run's execution ARN and pipeline results go in the same write.
        assert "currentExecutionArn" in claim["remove_fields"]
        assert "filesTotal" in claim["remove_fields"]
        assert "errorMessage" in claim["remove_fields"]
        assert "currentExecutionArn" not in state["item"]
        # The queued message is built from a strongly consistent re-read.
        assert dao.get.call_args_list[-1].kwargs == {"consistent_read": True}
        message = json.loads(sqs.send_message.call_args.kwargs["MessageBody"])
        assert message["run_id"] == new_run
        assert message["ingestion_generation"] == 3
        assert body["documentDetails"]["currentRunId"] == new_run
        assert body["documentDetails"]["ingestionGeneration"] == 3

    def test_rescan_of_a_source_without_run_identity_starts_at_generation_one(self):
        dao, _ = _stored_doc_dao(_doc_source_item("COMPLETED"))

        status, _, sqs = self._rescan(dao)

        assert status == 200
        claim_args, claim = dao.update.call_args_list[0]
        assert claim_args[1]["ingestionGeneration"] == 1
        assert claim["condition"].endswith("AND attribute_not_exists(#generation)")
        assert json.loads(sqs.send_message.call_args.kwargs["MessageBody"])["ingestion_generation"] == 1

    def test_rescan_that_loses_the_claim_returns_409_and_queues_nothing(self):
        from botocore.exceptions import ClientError

        dao, _ = _stored_doc_dao(_doc_item_with_run())
        dao.update.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")

        status, _, sqs = self._rescan(dao)

        assert status == 409
        sqs.send_message.assert_not_called()

    @pytest.mark.parametrize(
        "first_run_status",
        ["REGISTERED", "COMPLETED"],
        ids=["first-run-just-claimed", "first-run-already-completed"],
    )
    def test_second_rescan_from_the_same_generation_loses_the_claim(self, first_run_status):
        """Two rescans read generation 2; only the first claims generation 3.

        The double evaluates the claim's condition against the stored item, and
        every non-consistent read returns the item as both requests read it,
        before either claimed. ``COMPLETED`` is the case only the generation
        pin rejects: the first run already finished, so the status alone would
        let the second request claim generation 3 a second time.
        """
        from botocore.exceptions import ClientError

        read_by_both = _doc_item_with_run("COMPLETED", generation=2)
        dao, state = _stored_doc_dao(read_by_both)
        apply_update = dao.update.side_effect

        def _get(key, consistent_read=False, **kwargs):
            return dict(state["item"]) if consistent_read else dict(read_by_both)

        def _conditional_update(key, update_fields, *, condition=None, condition_values=None, **kwargs):
            # The claim is the only write this flow makes, so its condition is the one evaluated.
            assert (
                condition
                == "#status IN (:completed, :scan_failed, :scan_stopped) AND #generation = :previous_generation"
            )
            stored = state["item"]
            values = condition_values or {}
            if (
                stored["status"] not in (values[":completed"], values[":scan_failed"], values[":scan_stopped"])
                or stored["ingestionGeneration"] != values[":previous_generation"]
            ):
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
            return apply_update(key, update_fields, **kwargs)

        dao.get.side_effect = _get
        dao.update.side_effect = _conditional_update
        sqs = MagicMock()

        first_status, first_body, _ = self._rescan(dao, sqs)
        state["item"]["status"] = first_run_status
        second_status, second_body, _ = self._rescan(dao, sqs)

        first_run = first_body["documentDetails"]["currentRunId"]
        assert first_status == 200
        assert first_body["documentDetails"]["ingestionGeneration"] == 3
        assert second_status == 409
        assert second_body["sourceId"] == _SOURCE_ID
        # Both claims pinned the generation they read.
        claims = [c for c in dao.update.call_args_list if c.args[1].get("status") == "REGISTERED"]
        assert [c.kwargs["condition_values"][":previous_generation"] for c in claims] == [Decimal(2), Decimal(2)]
        # The source still belongs to the first run, and only that run was queued.
        assert state["item"]["currentRunId"] == first_run
        assert state["item"]["ingestionGeneration"] == 3
        sqs.send_message.assert_called_once()
        message = json.loads(sqs.send_message.call_args.kwargs["MessageBody"])
        assert (message["run_id"], message["ingestion_generation"]) == (first_run, 3)

    def test_enqueue_failure_returns_the_run_to_scan_failed_under_the_fence(self):
        from botocore.exceptions import ClientError

        dao, state = _stored_doc_dao(_doc_item_with_run(generation=2))
        sqs = MagicMock()
        sqs.send_message.side_effect = ClientError({"Error": {"Code": "SQSError"}}, "SendMessage")

        status, _, _ = self._rescan(dao, sqs)

        assert status == 500
        new_run = dao.update.call_args_list[0][0][1]["currentRunId"]
        (_, fields), restore = dao.update.call_args_list[1]
        assert fields["status"] == "SCAN_FAILED"
        assert restore["condition"] == f"#status = :registered AND {_RUN_FENCE}"
        assert restore["condition_values"] == {
            ":registered": "REGISTERED",
            ":run": new_run,
            ":generation": 3,
            ":none": "NONE",
        }
        assert set(restore["remove_fields"]) == {"currentRunId", "currentExecutionArn"}
        assert state["item"]["status"] == "SCAN_FAILED"

    def test_reread_showing_another_run_does_not_queue_this_one(self):
        """A strong re-read that no longer shows this run means another writer won."""
        dao, state = _stored_doc_dao(_doc_item_with_run())
        claim = dao.update.side_effect

        def _claim_then_lose(key, fields, **kwargs):
            claim(key, fields, **kwargs)
            if fields.get("status") == "REGISTERED":
                state["item"]["currentRunId"] = "00000000-0000-4000-8000-000000000000"
            return True

        dao.update.side_effect = _claim_then_lose

        status, _, sqs = self._rescan(dao)

        assert status == 500
        sqs.send_message.assert_not_called()


@pytest.mark.unit
class TestDocumentDeletionFence:
    """Deletion writes carry their own deletionRunId fence."""

    def _delete(self, dao, sfn):
        with (
            patch(f"{_SH}._get_dao", return_value=dao),
            patch(f"{_SH}._get_sfn", return_value=sfn),
            patch(f"{_SH}._DELETION_STATE_MACHINE_ARN", "arn:aws:states:us-east-1:123:stateMachine/delete"),
            patch(f"{_SH}.adjust_namespace_source_count"),
        ):
            return _parse(_current_sh()._handle_delete(_NAMESPACE_ID, _SOURCE_ID))

    def test_deleting_transition_sets_a_deletion_run_and_closes_the_ingestion_fence(self):
        dao, state = _stored_doc_dao(_doc_item_with_run("COMPLETED"))
        sfn = MagicMock()

        status, _ = self._delete(dao, sfn)

        assert status == 202
        (_, fields), kwargs = dao.update.call_args_list[0]
        deletion_run = fields["deletionRunId"]
        assert str(uuid.UUID(deletion_run)) == deletion_run
        assert fields["status"] == "DELETING"
        assert kwargs["remove_fields"] == ["currentRunId"]
        assert "currentRunId" not in state["item"]
        workflow_input = json.loads(sfn.start_execution.call_args.kwargs["input"])
        assert workflow_input["deletion_run_id"] == deletion_run

    def test_each_delete_attempt_gets_its_own_deletion_run(self):
        runs = []
        for _ in range(2):
            dao, _ = _stored_doc_dao(_doc_item_with_run("DELETE_FAILED"))
            self._delete(dao, MagicMock())
            runs.append(dao.update.call_args_list[0][0][1]["deletionRunId"])
        assert runs[0] != runs[1]

    def test_start_failure_marks_delete_failed_only_for_the_same_deletion_run(self):
        from botocore.exceptions import ClientError

        dao, _ = _stored_doc_dao(_doc_item_with_run("COMPLETED"))
        sfn = MagicMock()
        sfn.start_execution.side_effect = ClientError({"Error": {"Code": "SFNError"}}, "StartExecution")

        status, _ = self._delete(dao, sfn)

        assert status == 500
        deletion_run = dao.update.call_args_list[0][0][1]["deletionRunId"]
        (_, fields), kwargs = dao.update.call_args_list[1]
        assert fields["status"] == "DELETE_FAILED"
        assert kwargs["condition"] == "#status = :deleting AND #delete_run = :delete_run"
        assert kwargs["condition_values"] == {":deleting": "DELETING", ":delete_run": deletion_run}
        assert kwargs["condition_names"] == {"#status": "status", "#delete_run": "deletionRunId"}

    def test_stale_start_failure_write_is_swallowed_after_a_newer_attempt(self):
        """A newer DELETE already owns the source: the old attempt's write fails its fence."""
        from botocore.exceptions import ClientError

        dao, _ = _stored_doc_dao(_doc_item_with_run("COMPLETED"))
        claim = dao.update.side_effect

        def _fence_rejects_second_write(key, fields, **kwargs):
            if fields.get("status") == "DELETE_FAILED":
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
            return claim(key, fields, **kwargs)

        dao.update.side_effect = _fence_rejects_second_write
        sfn = MagicMock()
        sfn.start_execution.side_effect = ClientError({"Error": {"Code": "SFNError"}}, "StartExecution")

        status, _ = self._delete(dao, sfn)

        assert status == 500

    @staticmethod
    def _delete_failed_write_raises(code):
        """A DAO whose DELETE_FAILED write, after StartExecution fails, raises ``code``."""
        from botocore.exceptions import ClientError

        dao, _ = _stored_doc_dao(_doc_item_with_run("COMPLETED"))
        claim = dao.update.side_effect

        def _update(key, fields, **kwargs):
            if fields.get("status") == "DELETE_FAILED":
                raise ClientError({"Error": {"Code": code}}, "UpdateItem")
            return claim(key, fields, **kwargs)

        dao.update.side_effect = _update
        sfn = MagicMock()
        sfn.start_execution.side_effect = ClientError({"Error": {"Code": "SFNError"}}, "StartExecution")
        return dao, sfn

    def test_superseded_delete_failed_write_is_logged_as_superseded_not_as_an_error(self):
        dao, sfn = self._delete_failed_write_raises("ConditionalCheckFailedException")

        with patch(f"{_SH}.logger") as mock_logger:
            status, _ = self._delete(dao, sfn)

        # The caller's delete still failed, so the answer stays 500.
        assert status == 500
        deletion_run = dao.update.call_args_list[0][0][1]["deletionRunId"]
        mock_logger.warning.assert_called_once_with(
            "delete_failed_write_superseded", source_id=_SOURCE_ID, deletion_run_id=deletion_run
        )
        # Only the StartExecution failure is logged with a traceback.
        assert [c.args[0] for c in mock_logger.exception.call_args_list] == ["sfn_start_failed"]

    def test_store_error_on_the_delete_failed_write_is_still_logged_as_an_error(self):
        dao, sfn = self._delete_failed_write_raises("ProvisionedThroughputExceededException")

        with patch(f"{_SH}.logger") as mock_logger:
            status, _ = self._delete(dao, sfn)

        assert status == 500
        assert [c.args[0] for c in mock_logger.exception.call_args_list] == [
            "sfn_start_failed",
            "ddb_update_delete_failed_status_failed",
        ]
        mock_logger.warning.assert_not_called()


@pytest.mark.unit
class TestDocumentDetailRunIdentity:
    def test_detail_returns_the_current_run_and_an_integral_generation(self):
        dao = dao_double()
        dao.get.return_value = _doc_item_with_run(generation=7)

        with patch(f"{_SH}._get_dao", return_value=dao):
            status, body = _parse(_current_sh()._handle_get(_NAMESPACE_ID, _SOURCE_ID))

        assert status == 200
        assert body["documentDetails"]["currentRunId"] == _OLD_RUN
        generation = body["documentDetails"]["ingestionGeneration"]
        # DynamoDB returns Decimal; the API must not answer 7.0.
        assert generation == 7 and isinstance(generation, int)

    def test_detail_of_a_source_without_run_identity_omits_both_fields(self):
        dao = dao_double()
        dao.get.return_value = _doc_source_item()

        with patch(f"{_SH}._get_dao", return_value=dao):
            _, body = _parse(_current_sh()._handle_get(_NAMESPACE_ID, _SOURCE_ID))

        assert "currentRunId" not in body["documentDetails"]
        assert "ingestionGeneration" not in body["documentDetails"]


@pytest.mark.unit
class TestHandleCreate:
    def test_create_invalid_json_returns_400(self):
        mock_ns_dao = dao_double()

        with patch(f"{_SH}._get_ns_dao", return_value=mock_ns_dao):
            event = _make_event("POST", "/namespaces/{namespaceId}/sources", body=None)
            event["body"] = "not-json"
            status, body = _parse(_current_sh()._handle_create(event, _NAMESPACE_ID))

        assert status == 400

    def test_create_namespace_not_found_returns_404(self):
        mock_ns_dao = dao_double()
        mock_ns_dao.get.return_value = None

        with patch(f"{_SH}._get_ns_dao", return_value=mock_ns_dao):
            event = _make_event(
                "POST",
                "/namespaces/{namespaceId}/sources",
                body={
                    "sourceType": "DATABASE",
                    "databaseSource": {
                        "name": "my-db",
                        "glueConfiguration": {
                            "databaseName": "mydb",
                            "region": "us-east-1",
                            "catalogId": "123456789012",
                        },
                    },
                },
            )
            status, body = _parse(_current_sh()._handle_create(event, _NAMESPACE_ID))

        assert status == 404

    @pytest.mark.parametrize(
        "source_type",
        [
            pytest.param("DATABASE", id="create_database_missing_database_source_returns_400"),
            pytest.param("DOCUMENTS", id="create_documents_missing_document_source_returns_400"),
        ],
    )
    def test_source_returns_400(self, source_type):
        mock_ns_dao = dao_double()
        mock_ns_dao.get.return_value = {"PK": f"NS#{_NAMESPACE_ID}"}

        with patch(f"{_SH}._get_ns_dao", return_value=mock_ns_dao):
            event = _make_event(
                "POST",
                "/namespaces/{namespaceId}/sources",
                body={"sourceType": source_type},
            )
            status, body = _parse(_current_sh()._handle_create(event, _NAMESPACE_ID))

        assert status == 400


@pytest.mark.unit
class TestNamespaceLanguageResolution:
    """Sources resolve the language from the namespace item, never from the request."""

    _GLUE_BODY = {
        "sourceType": "DATABASE",
        "databaseSource": {
            "name": "my-db",
            "glueConfiguration": {"databaseName": "mydb", "region": "us-east-1", "catalogId": "123456789012"},
        },
    }

    def _create(self, body, ns_item):
        mock_ns_dao = MagicMock()
        mock_ns_dao.get.return_value = ns_item
        with (
            patch(f"{_SH}._get_ns_dao", return_value=mock_ns_dao),
            patch(f"{_SH}._create_database_source", return_value={"statusCode": 202, "body": "{}"}) as db_create,
            patch(f"{_SH}._create_document_source", return_value={"statusCode": 201, "body": "{}"}) as doc_create,
        ):
            event = _make_event("POST", "/namespaces/{namespaceId}/sources", body=body)
            status, _ = _parse(_current_sh()._handle_create(event, _NAMESPACE_ID))
        return status, db_create, doc_create

    def test_database_create_uses_namespace_language(self):
        _, db_create, _ = self._create(self._GLUE_BODY, {"PK": f"NS#{_NAMESPACE_ID}", "language": "ja"})
        assert db_create.call_args.kwargs["namespace_language"] == "ja"

    def test_document_create_uses_namespace_language(self):
        body = {"sourceType": "DOCUMENTS", "documentSource": {"name": "docs", "uploadId": str(uuid.uuid4())}}
        _, _, doc_create = self._create(body, {"PK": f"NS#{_NAMESPACE_ID}", "language": "ja"})
        assert doc_create.call_args.kwargs["namespace_language"] == "ja"

    def test_legacy_namespace_without_language_reads_english(self):
        _, db_create, _ = self._create(self._GLUE_BODY, {"PK": f"NS#{_NAMESPACE_ID}"})
        assert db_create.call_args.kwargs["namespace_language"] == "en"

    def test_request_cannot_override_the_namespace_language(self):
        body = {
            **self._GLUE_BODY,
            "language": "en",
            "databaseSource": {**self._GLUE_BODY["databaseSource"], "language": "en", "sourceLanguage": "en"},
        }
        _, db_create, _ = self._create(body, {"PK": f"NS#{_NAMESPACE_ID}", "language": "ja"})
        assert db_create.call_args.kwargs["namespace_language"] == "ja"

    def test_create_namespace_read_error_fails_the_request(self):
        mock_ns_dao = MagicMock()
        mock_ns_dao.get.side_effect = ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}}, "GetItem")
        with (
            patch(f"{_SH}._get_ns_dao", return_value=mock_ns_dao),
            patch(f"{_SH}._create_database_source") as db_create,
        ):
            event = _make_event("POST", "/namespaces/{namespaceId}/sources", body=self._GLUE_BODY)
            status, _ = _parse(_current_sh().handler({**event, "pathParameters": {"namespaceId": _NAMESPACE_ID}}, None))
        assert status == 500
        db_create.assert_not_called()

    def _rescan(self, source_item, *, ns_item=None, ns_error=None):
        # A document rescan re-reads the item it claimed, so the double must
        # apply the claim; a plain return_value would show the pre-claim item.
        mock_dao, _ = _stored_doc_dao(source_item)
        mock_ns_dao = MagicMock()
        if ns_error is not None:
            mock_ns_dao.get.side_effect = ns_error
        else:
            mock_ns_dao.get.return_value = ns_item
        mock_scan_dao = MagicMock()
        mock_sqs = MagicMock()
        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_ns_dao", return_value=mock_ns_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
            patch(f"{_SH}._INGESTION_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/ingestion-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))
        return status, mock_dao, mock_scan_dao, mock_sqs

    def test_database_rescan_snapshots_language_into_job(self):
        status, _, scan_dao, sqs = self._rescan(
            _db_source_item("SCAN_FAILED"), ns_item={"PK": f"NS#{_NAMESPACE_ID}", "language": "ja"}
        )
        assert status == 202
        assert scan_dao.put.call_args[0][0]["namespaceLanguage"] == "ja"
        assert json.loads(sqs.send_message.call_args[1]["MessageBody"])["namespaceLanguage"] == "ja"

    def test_document_rescan_snapshots_language_into_job(self):
        status, _, _, sqs = self._rescan(
            _doc_source_item("COMPLETED"), ns_item={"PK": f"NS#{_NAMESPACE_ID}", "language": "ja"}
        )
        assert status == 200
        assert json.loads(sqs.send_message.call_args[1]["MessageBody"])["namespace_language"] == "ja"

    @pytest.mark.parametrize("item", [_db_source_item("SCAN_FAILED"), _doc_source_item("COMPLETED")])
    def test_rescan_missing_namespace_fails_without_writes(self, item):
        status, dao, scan_dao, sqs = self._rescan(item, ns_item=None)
        assert status == 404
        dao.put.assert_not_called()
        dao.update.assert_not_called()
        scan_dao.put.assert_not_called()
        sqs.send_message.assert_not_called()

    @pytest.mark.parametrize("item", [_db_source_item("SCAN_FAILED"), _doc_source_item("COMPLETED")])
    def test_rescan_namespace_read_error_fails_without_writes(self, item):
        error = ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "GetItem")
        status, dao, scan_dao, sqs = self._rescan(item, ns_error=error)
        assert status == 500
        dao.put.assert_not_called()
        dao.update.assert_not_called()
        scan_dao.put.assert_not_called()
        sqs.send_message.assert_not_called()


@pytest.mark.unit
class TestHandlerRouting:
    def test_handler_routes_get_source(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item()

        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            event = _make_event(
                "GET",
                "/namespaces/{namespaceId}/sources/{sourceId}",
                path_params={"namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID},
            )
            status, body = _parse(_current_sh().handler(event, None))

        assert status == 200

    def test_handler_routes_delete_source(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item("APPROVED")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            # This is a routing test — stub the cleanup tail so the outcome is
            # deterministic (a complete cleanup) rather than depending on live
            # DataZone/DDB access. The cleanup contract itself is covered by
            # test_async_source_deletion.py.
            patch(f"{_SH}._delete_source_datazone_assets", return_value=(0, True)),
            patch(f"{_SH}._delete_source_scan_jobs", return_value=0),
            patch(f"{_SH}.adjust_namespace_source_count"),
            patch(f"{_SH}.release_platform_catalog"),
        ):
            event = _make_event(
                "DELETE",
                "/namespaces/{namespaceId}/sources/{sourceId}",
                path_params={"namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID},
            )
            status, _ = _parse(_current_sh().handler(event, None))

        assert status == 200

    def test_handler_routes_rescan(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item("SCAN_FAILED")
        mock_scan_dao = dao_double()
        mock_sqs = MagicMock()

        mock_ns_dao = MagicMock()
        mock_ns_dao.get.return_value = {"PK": f"NS#{_NAMESPACE_ID}", "SK": "METADATA"}

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_ns_dao", return_value=mock_ns_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            event = _make_event(
                "POST",
                "/namespaces/{namespaceId}/sources/{sourceId}/rescan",
                path_params={"namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID},
            )
            status, _ = _parse(_current_sh().handler(event, None))

        assert status == 202

    def test_handler_missing_namespace_id_returns_400(self):
        event = _make_event("GET", "/namespaces/{namespaceId}/sources", path_params={"namespaceId": ""})
        status, _ = _parse(_current_sh().handler(event, None))
        assert status == 400

    def test_handler_invalid_namespace_id_returns_400(self):
        event = _make_event(
            "GET",
            "/namespaces/{namespaceId}/sources",
            path_params={"namespaceId": "invalid@ns"},
        )
        status, _ = _parse(_current_sh().handler(event, None))
        assert status == 400

    def test_handler_unknown_route_returns_404(self):
        event = _make_event(
            "PATCH",
            "/namespaces/{namespaceId}/sources",
            path_params={"namespaceId": _NAMESPACE_ID},
        )
        status, _ = _parse(_current_sh().handler(event, None))
        assert status == 404

    def test_handler_get_scan_job_route(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item()
        mock_scan_dao = dao_double()
        mock_scan_dao.get.return_value = {
            "status": "COMPLETED",
            "scanType": "full",
            "startedAt": "2026-01-01T00:00:00Z",
        }

        _DR = "coa_sources.api.database_routes"
        with (
            patch(f"{_DR}._get_dao", return_value=mock_dao),
            patch(f"{_DR}._get_scan_dao", return_value=mock_scan_dao),
        ):
            event = _make_event(
                "GET",
                "/namespaces/{namespaceId}/sources/{sourceId}/scan/{jobId}",
                path_params={"namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID, "jobId": "job-123"},
            )
            status, _ = _parse(_current_sh().handler(event, None))

        assert status == 200

    def test_handler_update_metadata_route(self):
        mock_dao = dao_double()
        mock_dao.get.return_value = _db_source_item()

        _DR = "coa_sources.api.database_routes"
        with patch(f"{_DR}._get_dao", return_value=mock_dao):
            event = _make_event(
                "PUT",
                "/namespaces/{namespaceId}/sources/{sourceId}/metadata",
                path_params={"namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID},
                body={"name": "new-name"},
            )
            status, _ = _parse(_current_sh().handler(event, None))

        assert status == 200

    def test_handler_missing_source_id_returns_400(self):
        event = _make_event(
            "GET",
            "/namespaces/{namespaceId}/sources/{sourceId}",
            path_params={"namespaceId": _NAMESPACE_ID, "sourceId": ""},
        )
        status, _ = _parse(_current_sh().handler(event, None))
        assert status == 400


class TestPathParameterDecoding:
    """The router must percent-decode path parameters before dispatching.

    REST API Gateway proxy integration passes ``pathParameters`` exactly as
    they appear in the URL — still percent-encoded. Smithy-generated clients
    encode every httpLabel per RFC 3986, so a non-ASCII table name reaches the
    Lambda as ``db.%E5%95%86%E5%93%81...`` and, without decoding, never
    matches the stored asset name (observed as a 404 whose message echoes the
    still-encoded id). These tests pin the single decoding point in
    ``_route`` through representative routes.
    """

    _TABLE = "coa_blog_ja.商品マスタ"

    @staticmethod
    def _encoded(value):
        from urllib.parse import quote

        return quote(value, safe="")

    def test_get_table_receives_decoded_table_id(self):
        handler_mock = MagicMock(return_value={"statusCode": 200, "body": json.dumps({})})

        with patch(f"{_SH}._handle_get_table", handler_mock):
            event = _make_event(
                "GET",
                "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}",
                path_params={
                    "namespaceId": _NAMESPACE_ID,
                    "sourceId": _SOURCE_ID,
                    "tableId": self._encoded(self._TABLE),
                },
            )
            status, _ = _parse(_current_sh().handler(event, None))

        assert status == 200
        handler_mock.assert_called_once_with(_NAMESPACE_ID, _SOURCE_ID, self._TABLE)

    def test_review_table_receives_decoded_table_id(self):
        handler_mock = MagicMock(return_value={"statusCode": 200, "body": json.dumps({})})

        with patch(f"{_SH}._handle_review_table", handler_mock):
            event = _make_event(
                "PUT",
                "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/review",
                path_params={
                    "namespaceId": _NAMESPACE_ID,
                    "sourceId": _SOURCE_ID,
                    "tableId": self._encoded(self._TABLE),
                },
                body={"reviewStatus": "APPROVED"},
            )
            status, _ = _parse(_current_sh().handler(event, None))

        assert status == 200
        assert handler_mock.call_args.args[1:] == (_NAMESPACE_ID, _SOURCE_ID, self._TABLE)

    def test_column_route_receives_decoded_column_name(self):
        handler_mock = MagicMock(return_value={"statusCode": 200, "body": json.dumps({})})
        column = "商品コード"

        with patch(f"{_SH}._handle_review_column", handler_mock):
            event = _make_event(
                "PUT",
                "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/review",
                path_params={
                    "namespaceId": _NAMESPACE_ID,
                    "sourceId": _SOURCE_ID,
                    "tableId": self._encoded(self._TABLE),
                    "columnName": self._encoded(column),
                },
                body={"reviewStatus": "APPROVED"},
            )
            status, _ = _parse(_current_sh().handler(event, None))

        assert status == 200
        assert handler_mock.call_args.args[1:] == (_NAMESPACE_ID, _SOURCE_ID, self._TABLE, column)

    @pytest.mark.parametrize(
        ("table_id", "assert_called_once_with_arg"),
        [
            pytest.param("sales.orders", "sales.orders", id="plain_ascii_table_id_passes_through_unchanged"),
            # A client must send a literal "%" as "%25"; one decode restores it.
            pytest.param(
                "sales.discount%2550", "sales.discount%50", id="literal_percent_in_table_id_decodes_exactly_once"
            ),
        ],
    )
    def test_handler(self, table_id, assert_called_once_with_arg):
        handler_mock = MagicMock(return_value={"statusCode": 200, "body": json.dumps({})})

        with patch(f"{_SH}._handle_get_table", handler_mock):
            event = _make_event(
                "GET",
                "/namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}",
                path_params={
                    "namespaceId": _NAMESPACE_ID,
                    "sourceId": _SOURCE_ID,
                    "tableId": table_id,
                },
            )
            status, _ = _parse(_current_sh().handler(event, None))

        assert status == 200
        handler_mock.assert_called_once_with(_NAMESPACE_ID, _SOURCE_ID, assert_called_once_with_arg)


@pytest.fixture
def _rescan_namespace_item():
    """The namespace item every re-scan trigger resolves its language snapshot from."""
    ns_dao = MagicMock()
    ns_dao.get.return_value = {"PK": f"NS#{_NAMESPACE_ID}", "SK": "METADATA"}
    with patch(f"{_SH}._get_ns_dao", return_value=ns_dao):
        yield ns_dao


_SCHEDULE_ON = {"enabled": True, "scheduleExpression": "rate(1 day)", "timezone": "UTC"}


def _scan_started(mock_dao: MagicMock) -> bool:
    """Whether the re-scan path took the scan lock (moved the source to SCANNING)."""
    return any(
        len(c.args) > 1 and isinstance(c.args[1], dict) and c.args[1].get("status") == "SCANNING"
        for c in mock_dao.update.call_args_list
    )


@pytest.mark.unit
@pytest.mark.usefixtures("_rescan_namespace_item")
class TestScheduledRescan:
    """EventBridge Scheduler invokes the API Lambda to fire a SCHEDULED rescan."""

    def test_scheduled_event_triggers_rescan_with_scheduled_trigger(self):
        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_db_source_item("APPROVED"), "rescanSchedule": _SCHEDULE_ON}
        mock_scan_dao = MagicMock()
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            resp = _current_sh().handler(
                {"scheduledRescan": True, "namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID},
                None,
            )

        assert resp["ok"] is True
        assert resp["statusCode"] == 202
        # The scan job is stamped with the SCHEDULED trigger, not MANUAL.
        put_item = mock_scan_dao.put.call_args[0][0]
        assert put_item["triggerType"] == "SCHEDULED"
        mock_sqs.send_message.assert_called_once()

    def test_scheduled_event_missing_ids_fails_the_invocation(self):
        """A payload with no ids means the schedule itself is malformed. Scheduler
        reads any returned value as success, so returning would let a dead
        schedule tick forever; raising is what surfaces it to the retry policy
        and DLQ. The raise has to escape handler()'s catch-all to count."""
        with pytest.raises(ValueError, match="namespaceId and sourceId"):
            _current_sh().handler({"scheduledRescan": True}, None)

    def test_declined_rescan_is_reported_without_failing_the_invocation(self):
        """A 409 for an open review is the designed outcome, not a broken
        schedule, so it must not make Scheduler retry."""
        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_db_source_item("RESCAN_REVIEW"), "rescanSchedule": _SCHEDULE_ON}
        mock_scan_dao = MagicMock()
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            resp = _current_sh().handler(
                {"scheduledRescan": True, "namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID},
                None,
            )

        assert resp["ok"] is False
        assert resp["statusCode"] == 409
        mock_sqs.send_message.assert_not_called()

    def _tick(self, item):
        mock_dao = MagicMock()
        mock_dao.get.return_value = item
        mock_sqs = MagicMock()
        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=MagicMock()),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            resp = _current_sh().handler(
                {"scheduledRescan": True, "namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID},
                None,
            )
        return resp, mock_dao, mock_sqs

    @pytest.mark.parametrize(
        "schedule",
        [{"enabled": False}, None, {}, "not-a-dict"],
        ids=["disabled", "absent", "empty", "malformed"],
    )
    def test_scheduled_tick_schedule_not_enabled_skips_without_failing(self, schedule):
        """The record decides, not the delivery: a schedule that survived a
        failed delete, or a direct invocation, must not re-scan a source whose
        schedule is OFF. Returned rather than raised so Scheduler does not run
        its retry policy on every tick."""
        item = _db_source_item("APPROVED")
        if schedule is not None:
            item["rescanSchedule"] = schedule

        resp, mock_dao, mock_sqs = self._tick(item)

        assert resp == {"ok": False, "skipped": "rescanSchedule_disabled"}
        assert not _scan_started(mock_dao)
        mock_sqs.send_message.assert_not_called()

    def test_scheduled_tick_documents_source_skips(self):
        item = {**_doc_source_item("COMPLETED"), "rescanSchedule": _SCHEDULE_ON}

        resp, mock_dao, mock_sqs = self._tick(item)

        assert resp == {"ok": False, "skipped": "not_a_database_source"}
        mock_dao.put.assert_not_called()
        mock_sqs.send_message.assert_not_called()

    def test_scheduled_tick_source_gone_skips(self):
        resp, mock_dao, mock_sqs = self._tick(None)

        assert resp == {"ok": False, "skipped": "source_not_found"}
        mock_dao.update.assert_not_called()
        mock_sqs.send_message.assert_not_called()

    def test_schedule_for_missing_source_deletes_the_schedule(self):
        """The target has no DLQ, so a tick for a deleted source ticks forever unless it reaps its own schedule."""
        with patch(f"{_SH}._delete_rescan_schedule") as delete_schedule:
            resp, mock_dao, _ = self._tick(None)

        assert resp == {"ok": False, "skipped": "source_not_found"}
        delete_schedule.assert_called_once_with(_SOURCE_ID)
        # A just-written row must not read as missing and lose its schedule.
        assert mock_dao.get.call_args.kwargs.get("consistent_read") is True

    def test_schedule_for_a_source_with_its_schedule_off_is_kept(self):
        with patch(f"{_SH}._delete_rescan_schedule") as delete_schedule:
            self._tick({**_db_source_item("APPROVED"), "rescanSchedule": {"enabled": False}})

        delete_schedule.assert_not_called()

    @pytest.mark.parametrize("status", ["DELETING", "DELETE_FAILED"])
    def test_schedule_for_a_dying_source_deletes_the_schedule(self, status):
        """A delete attempt whose teardown failed leaves the row, and the schedule would tick until a retry."""
        item = {**_db_source_item(status), "rescanSchedule": {"enabled": True}}
        with patch(f"{_SH}._delete_rescan_schedule", return_value=True) as delete_schedule:
            resp, _, mock_sqs = self._tick(item)

        assert resp == {"ok": False, "skipped": "source_being_deleted"}
        delete_schedule.assert_called_once_with(_SOURCE_ID)
        mock_sqs.send_message.assert_not_called()

    def test_a_schedule_reap_that_fails_is_logged(self):
        with (
            patch(f"{_SH}._delete_rescan_schedule", return_value=False),
            patch(f"{_SH}.logger") as mock_logger,
        ):
            self._tick(None)

        mock_logger.error.assert_called_once_with(
            "rescan_trigger_reap_failed", namespace_id=_NAMESPACE_ID, source_id=_SOURCE_ID, trigger="schedule"
        )

    def test_a_missing_sources_table_fails_the_tick_and_keeps_the_schedule(self):
        """A misconfigured table is not a deleted source: deleting the schedule would lose a live trigger."""
        from coa_common.dao.dynamodb import DynamoDBDAO
        from moto import mock_aws

        with mock_aws():
            dao = DynamoDBDAO("no-such-table", region="us-east-1")
            with (
                patch(f"{_SH}._get_dao", return_value=dao),
                patch(f"{_SH}._delete_rescan_schedule") as delete_schedule,
            ):
                resp = _current_sh().handler(
                    {"scheduledRescan": True, "namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID}, None
                )

        assert resp == {"ok": False, "statusCode": 500}
        delete_schedule.assert_not_called()

    def test_scheduled_tick_source_read_fails_does_not_scan(self):
        mock_dao = MagicMock()
        mock_dao.get.side_effect = ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}}, "GetItem"
        )
        mock_sqs = MagicMock()
        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
        ):
            resp = _current_sh().handler(
                {"scheduledRescan": True, "namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID},
                None,
            )

        assert resp == {"ok": False, "statusCode": 500}
        mock_dao.update.assert_not_called()
        mock_sqs.send_message.assert_not_called()


@pytest.mark.unit
class TestAutomatedRescanSwitchLeavesManualRescanAlone:
    def test_handle_rescan_manual_with_automation_off_starts_scan(self):
        """Turning automation off must not take away the steward's own re-scan."""
        item = {
            **_db_source_item("APPROVED"),
            "rescanSchedule": {"enabled": False},
            "eventRescan": {"enabled": False},
        }
        mock_dao = MagicMock()
        mock_dao.get.return_value = item
        # Every re-scan snapshots the namespace language; a legacy item resolves to ``en``.
        mock_ns_dao = MagicMock()
        mock_ns_dao.get.return_value = {"PK": f"NS#{_NAMESPACE_ID}", "SK": "METADATA"}
        mock_sqs = MagicMock()
        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_ns_dao", return_value=mock_ns_dao),
            patch(f"{_SH}._get_scan_dao", return_value=MagicMock()),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            resp = _current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID)

        assert resp["statusCode"] in (200, 202)
        assert _scan_started(mock_dao)
        mock_sqs.send_message.assert_called_once()

    @pytest.mark.parametrize(
        ("trigger", "item_extra", "expected"),
        [
            ("SCHEDULED", {"rescanSchedule": {"enabled": True}}, None),
            ("EVENT", {"eventRescan": {"enabled": True}}, None),
            # Each trigger reads only its own switch.
            ("SCHEDULED", {"eventRescan": {"enabled": True}}, "rescanSchedule_disabled"),
            ("EVENT", {"rescanSchedule": {"enabled": True}}, "eventRescan_disabled"),
            ("MANUAL", {"rescanSchedule": {"enabled": True}}, "not_an_automated_trigger"),
        ],
    )
    def test_automated_rescan_skip_reason_reads_the_triggers_own_switch(self, trigger, item_extra, expected):
        from coa_control_plane_server.models.scan_trigger import ScanTrigger

        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_db_source_item("APPROVED"), **item_extra}
        with patch(f"{_SH}._get_dao", return_value=mock_dao):
            reason = _current_sh()._automated_rescan_skip_reason(_NAMESPACE_ID, _SOURCE_ID, ScanTrigger(trigger))

        assert reason == expected


@pytest.mark.unit
class TestRescanTriggerNamespaceLanguage:
    """SCHEDULED and EVENT re-scans snapshot the namespace language like a manual one.

    Both triggers reuse ``_handle_rescan`` with no request body, so the language
    comes only from the namespace item and reaches the scan job and its input.
    """

    def _run(self, trigger):
        from coa_control_plane_server.models.scan_trigger import ScanTrigger

        item = _db_source_item("APPROVED")
        item.pop("lastScanAt", None)
        # A SCHEDULED re-scan runs only while the source's schedule switch is on.
        item["rescanSchedule"] = _SCHEDULE_ON
        mock_dao = MagicMock()
        mock_dao.get.return_value = item
        mock_ns_dao = MagicMock()
        mock_ns_dao.get.return_value = {"PK": f"NS#{_NAMESPACE_ID}", "SK": "METADATA", "language": "ja"}
        mock_scan_dao = MagicMock()
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_ns_dao", return_value=mock_ns_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            if trigger == ScanTrigger.SCHEDULED:
                resp = _current_sh().handler(
                    {"scheduledRescan": True, "namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID}, None
                )
                assert resp["statusCode"] == 202
            else:
                status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID, trigger=trigger))
                assert status == 202
        return mock_scan_dao.put.call_args[0][0], json.loads(mock_sqs.send_message.call_args[1]["MessageBody"])

    @pytest.mark.parametrize("trigger", ["SCHEDULED", "EVENT"])
    def test_trigger_carries_the_namespace_language(self, trigger):
        scan_job, message = self._run(trigger)
        assert scan_job["triggerType"] == trigger
        assert scan_job["namespaceLanguage"] == "ja"
        assert message["namespaceLanguage"] == "ja"

    def test_namespace_read_error_fails_an_event_rescan_for_retry(self):
        """A 5xx is what the Glue-event consumer reports as a batch item failure."""
        from coa_control_plane_server.models.scan_trigger import ScanTrigger

        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item("APPROVED")
        mock_ns_dao = MagicMock()
        mock_ns_dao.get.side_effect = ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}}, "GetItem")
        mock_scan_dao = MagicMock()
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_ns_dao", return_value=mock_ns_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID, trigger=ScanTrigger.EVENT))

        assert status == 500
        mock_dao.update.assert_not_called()
        mock_scan_dao.put.assert_not_called()
        mock_sqs.send_message.assert_not_called()


@pytest.mark.unit
@pytest.mark.usefixtures("_rescan_namespace_item")
class TestEventRescanCooldown:
    """EVENT rescans coalesce upstream-change bursts via a cooldown."""

    def test_debounced_when_recently_scanned(self):
        from coa_control_plane_server.models.scan_trigger import ScanTrigger

        item = _db_source_item("APPROVED")
        item["lastScanAt"] = datetime.now(UTC).isoformat()
        mock_dao = MagicMock()
        mock_dao.get.return_value = item
        mock_scan_dao = MagicMock()
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._EVENT_RESCAN_COOLDOWN_S", 300),
        ):
            status, body = _parse(
                _current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID, trigger=ScanTrigger.EVENT)
            )

        assert status == 200
        assert body.get("debounced") is True
        mock_scan_dao.put.assert_not_called()
        mock_sqs.send_message.assert_not_called()

    def test_proceeds_when_no_recent_scan(self):
        from coa_control_plane_server.models.scan_trigger import ScanTrigger

        item = _db_source_item("APPROVED")
        item.pop("lastScanAt", None)
        mock_dao = MagicMock()
        mock_dao.get.return_value = item
        mock_scan_dao = MagicMock()
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID, trigger=ScanTrigger.EVENT))

        assert status == 202
        put_item = mock_scan_dao.put.call_args[0][0]
        assert put_item["triggerType"] == "EVENT"


@pytest.mark.unit
@pytest.mark.usefixtures("_rescan_namespace_item")
class TestRescanStatusTransition:
    """The SCANNING transition is the lock that serialises concurrent triggers."""

    def test_losing_the_status_race_returns_409_without_enqueuing(self):
        """Two triggers can both read an allowed status. The conditional update
        is what stops both starting a scan, which would otherwise have each take
        the live assets as its baseline and race on one backup key."""
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item("APPROVED")
        mock_dao.update.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        mock_scan_dao = MagicMock()
        mock_sqs = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, body = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 409
        assert body["sourceId"] == _SOURCE_ID
        mock_sqs.send_message.assert_not_called()

    def test_status_update_is_conditional_on_the_status_just_read(self):
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item("APPROVED")
        mock_scan_dao = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=MagicMock()),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        kwargs = mock_dao.update.call_args[1]
        assert kwargs["condition"] == "#st = :prev"
        assert kwargs["condition_values"] == {":prev": "APPROVED"}

    def test_failed_enqueue_releases_the_source_instead_of_wedging_it(self):
        """No state machine started, so the reaper cannot recover this. Left in
        SCANNING the source would refuse every retry as an active scan."""
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item("APPROVED")
        mock_scan_dao = MagicMock()
        mock_sqs = MagicMock()
        mock_sqs.send_message.side_effect = ClientError({"Error": {"Code": "ServiceUnavailable"}}, "SendMessage")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 500
        restores = [c for c in mock_dao.update.call_args_list if c[0][1].get("status") == "APPROVED"]
        assert len(restores) == 1
        # "FAILED" is the scan-JOB vocabulary: it is what the state machine writes
        # and the only value the console renders as a failure. SCAN_FAILED is the
        # source row's, and falls through to the default branch as "Scan completed".
        closed = [c[0][1] for c in mock_scan_dao.update.call_args_list if "status" in c[0][1]]
        assert closed and closed[0]["status"] == "FAILED"
        assert not any(c.get("status") == "SCAN_FAILED" for c in closed)

    def test_lock_loser_writes_no_scan_job_row(self):
        """The pre-check is not a lock, so the loser must be turned away before it
        writes anything. A row written first would stay IN_PROGRESS for good: the
        loser never enqueues, so no state machine starts and no reaper reconciles it."""
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item("APPROVED")
        mock_dao.update.side_effect = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        mock_scan_dao = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=MagicMock()),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 409
        mock_scan_dao.put.assert_not_called()

    def test_failed_scan_job_write_releases_the_lock(self):
        """The lock is taken first now, so whatever fails after it must hand the
        source back rather than strand it in SCANNING."""
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item("APPROVED")
        mock_scan_dao = MagicMock()
        mock_scan_dao.put.side_effect = ClientError({"Error": {"Code": "ThrottlingException"}}, "PutItem")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=MagicMock()),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 500
        assert any(c[0][1].get("status") == "APPROVED" for c in mock_dao.update.call_args_list)

    def test_lock_is_taken_before_the_scan_job_row_is_written(self):
        """Ordering is the fix, so assert the order and not just the outcome."""
        calls: list[str] = []
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item("APPROVED")
        mock_dao.update.side_effect = lambda *a, **k: calls.append("lock")
        mock_scan_dao = MagicMock()
        mock_scan_dao.put.side_effect = lambda *a, **k: calls.append("put")

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=MagicMock()),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            status, _ = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        assert status == 202
        assert calls[:2] == ["lock", "put"]

    def test_scan_job_key_has_sub_second_precision(self):
        """Two triggers in the same second would otherwise write the same row."""
        mock_dao = MagicMock()
        mock_dao.get.return_value = _db_source_item("APPROVED")
        mock_scan_dao = MagicMock()

        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=MagicMock()),
            patch(f"{_SH}._SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue"),
        ):
            _, body = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))

        sk = mock_scan_dao.put.call_args[0][0]["SK"]
        assert "." in sk and sk.endswith("Z")
        assert body["scanJobId"] == sk
        # Still an ISO timestamp, so the history's epoch conversion keeps working.
        from coa_common.response import iso_to_epoch

        assert isinstance(iso_to_epoch(sk), int)


_GRAPH_VERIFY_QUEUE = "https://sqs.us-east-1.amazonaws.com/123/graph-verify-queue"
_SCAN_QUEUE = "https://sqs.us-east-1.amazonaws.com/123/scan-queue"


def _client_error(code: str, op: str):
    return ClientError({"Error": {"Code": code}}, op)


def _graph_source_item(status="APPROVED", queryable=True, updated_ago_s=None):
    item = _db_source_item(status)
    item["sourceSubType"] = "RDF_SPARQL"
    item["queryable"] = queryable
    if updated_ago_s is not None:
        item["updatedAt"] = (datetime.now(UTC) - timedelta(seconds=updated_ago_s)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return item


@pytest.mark.unit
class TestHandleRescanGraphSource:
    """Re-scanning an RDF_SPARQL source re-runs its reachability verify, never a scan."""

    @pytest.fixture(autouse=True)
    def _namespace_item(self):
        # Every re-scan resolves the namespace-language snapshot first, graph sources included.
        ns_dao = MagicMock()
        ns_dao.get.return_value = {"PK": f"NS#{_NAMESPACE_ID}", "SK": "METADATA"}
        with patch(f"{_SH}._get_ns_dao", return_value=ns_dao):
            yield ns_dao

    def _rescan(self, item, *, dao=None, sqs=None, scan_dao=None):
        mock_dao = dao or MagicMock()
        mock_dao.get.return_value = item
        mock_scan_dao = scan_dao or MagicMock()
        mock_sqs = sqs or MagicMock()
        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=mock_scan_dao),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._SCAN_QUEUE_URL", _SCAN_QUEUE),
            patch(f"{_SH}._GRAPH_VERIFY_QUEUE_URL", _GRAPH_VERIFY_QUEUE),
        ):
            status, body = _parse(_current_sh()._handle_rescan({}, _NAMESPACE_ID, _SOURCE_ID))
        return status, body, mock_dao, mock_scan_dao, mock_sqs

    @pytest.mark.parametrize("entry_status", ["APPROVED", "SCAN_FAILED"])
    def test_rescan_graph_source_enqueues_reverify_not_scan(self, entry_status):
        status, body, _, mock_scan_dao, mock_sqs = self._rescan(_graph_source_item(entry_status))
        assert status == 202
        job_row = mock_scan_dao.put.call_args[0][0]
        assert job_row["scanType"] == "reachability"
        assert job_row["triggerType"] == "MANUAL"
        assert body["scanJobId"] == job_row["SK"]
        mock_sqs.send_message.assert_called_once()
        kwargs = mock_sqs.send_message.call_args.kwargs
        assert kwargs["QueueUrl"] == _GRAPH_VERIFY_QUEUE
        assert json.loads(kwargs["MessageBody"]) == {
            "sourceId": _SOURCE_ID,
            "namespaceId": _NAMESPACE_ID,
            "scanJobSK": job_row["SK"],
        }

    def test_rescan_graph_source_locks_status_and_keeps_queryable(self):
        """A serving source keeps serving while it is re-verified."""
        _, _, mock_dao, _, _ = self._rescan(_graph_source_item("APPROVED"))
        lock = mock_dao.update.call_args_list[0]
        assert lock.args[1]["status"] == "REGISTERED"
        assert "queryable" not in lock.args[1]
        assert lock.kwargs["condition"] == "#st = :prev"
        assert lock.kwargs["condition_values"] == {":prev": "APPROVED"}

    def test_rescan_graph_source_lost_race_is_409(self):
        mock_dao = MagicMock()
        mock_dao.update.side_effect = _client_error("ConditionalCheckFailedException", "UpdateItem")
        status, _, _, mock_scan_dao, mock_sqs = self._rescan(_graph_source_item("APPROVED"), dao=mock_dao)
        assert status == 409
        mock_scan_dao.put.assert_not_called()
        mock_sqs.send_message.assert_not_called()

    def test_rescan_graph_source_enqueue_failure_releases_lock_and_fails_job(self):
        mock_sqs = MagicMock()
        mock_sqs.send_message.side_effect = _client_error("InternalError", "SendMessage")
        status, _, mock_dao, mock_scan_dao, _ = self._rescan(_graph_source_item("APPROVED"), sqs=mock_sqs)
        assert status == 500
        release = mock_dao.update.call_args_list[-1]
        assert release.args[1]["status"] == "APPROVED"
        assert mock_scan_dao.update.call_args.args[1]["status"] == "FAILED"

    def test_rescan_graph_source_unreachable_queue_releases_lock_and_fails_job(self):
        mock_sqs = MagicMock()
        mock_sqs.send_message.side_effect = EndpointConnectionError(endpoint_url=_GRAPH_VERIFY_QUEUE)
        status, _, mock_dao, mock_scan_dao, _ = self._rescan(_graph_source_item("APPROVED"), sqs=mock_sqs)
        assert status == 500
        release = mock_dao.update.call_args_list[-1]
        assert release.args[1]["status"] == "APPROVED"
        assert mock_scan_dao.update.call_args.args[1]["status"] == "FAILED"

    def test_rescan_graph_source_while_verifying_is_409(self):
        status, _, _, _, mock_sqs = self._rescan(_graph_source_item("REGISTERED", queryable=False, updated_ago_s=60))
        assert status == 409
        mock_sqs.send_message.assert_not_called()

    def test_rescan_of_a_registered_graph_source_is_409(self):
        """Its verify may still be on the queue, so it is not re-verified a second time."""
        status, body, _, _, mock_sqs = self._rescan(_graph_source_item("REGISTERED", queryable=False, updated_ago_s=60))
        assert status == 409
        assert body["status"] == "REGISTERED"
        mock_sqs.send_message.assert_not_called()

    def test_a_graph_source_waiting_longer_than_any_verify_can_take_is_re_verified(self):
        """A source left REGISTERED by a lost verify would otherwise refuse re-verify and delete forever."""
        status, body, mock_dao, mock_scan_dao, mock_sqs = self._rescan(
            _graph_source_item("REGISTERED", queryable=False, updated_ago_s=3600)
        )
        assert status == 202
        assert mock_scan_dao.put.call_args[0][0]["scanType"] == "reachability"
        mock_sqs.send_message.assert_called_once()
        assert mock_sqs.send_message.call_args.kwargs["QueueUrl"] == _GRAPH_VERIFY_QUEUE

    def test_a_scheduled_tick_re_verifies_a_graph_source_left_waiting(self):
        mock_dao = MagicMock()
        mock_dao.get.return_value = {
            **_graph_source_item("REGISTERED", queryable=False, updated_ago_s=3600),
            "rescanSchedule": _SCHEDULE_ON,
        }
        mock_sqs = MagicMock()
        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=MagicMock()),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._GRAPH_VERIFY_QUEUE_URL", _GRAPH_VERIFY_QUEUE),
        ):
            resp = _current_sh()._handle_scheduled_rescan({"namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID})
        assert resp == {"ok": True, "statusCode": 202}
        mock_sqs.send_message.assert_called_once()

    def test_a_sql_source_left_registered_is_still_409(self):
        item = _db_source_item("REGISTERED")
        item["updatedAt"] = "2020-01-01T00:00:00Z"
        status, _, _, _, mock_sqs = self._rescan(item)
        assert status == 409
        mock_sqs.send_message.assert_not_called()

    def test_two_triggers_that_both_read_a_stale_source_enqueue_one_verify(self):
        """Both read the same stale row before either writes; only the first may take the lock."""
        stale = _graph_source_item("REGISTERED", queryable=False, updated_ago_s=3600)
        dao = _ConditionalDao(stale)
        mock_sqs = MagicMock()
        first, _, _, _, _ = self._rescan(dict(stale), dao=dao, sqs=mock_sqs)
        second, body, _, _, _ = self._rescan(dict(stale), dao=dao, sqs=mock_sqs)
        assert (first, second) == (202, 409)
        assert body["status"] == "REGISTERED"
        mock_sqs.send_message.assert_called_once()

    def test_a_lost_enqueue_on_a_stale_source_keeps_it_re_verifiable(self):
        """Releasing the lock restores the old updatedAt, so the next try doesn't wait 15 more minutes."""
        stale = _graph_source_item("REGISTERED", queryable=False, updated_ago_s=3600)
        mock_sqs = MagicMock()
        mock_sqs.send_message.side_effect = _client_error("InternalError", "SendMessage")
        status, _, mock_dao, _, _ = self._rescan(stale, sqs=mock_sqs)
        assert status == 500
        release = mock_dao.update.call_args_list[-1]
        assert release.args[1] == {"status": "REGISTERED", "updatedAt": stale["updatedAt"]}

    def test_scheduled_rescan_of_graph_source_reverifies(self):
        mock_dao = MagicMock()
        mock_dao.get.return_value = {**_graph_source_item("APPROVED"), "rescanSchedule": _SCHEDULE_ON}
        mock_sqs = MagicMock()
        with (
            patch(f"{_SH}._get_dao", return_value=mock_dao),
            patch(f"{_SH}._get_scan_dao", return_value=MagicMock()),
            patch(f"{_SH}._get_sqs", return_value=mock_sqs),
            patch(f"{_SH}._GRAPH_VERIFY_QUEUE_URL", _GRAPH_VERIFY_QUEUE),
        ):
            resp = _current_sh()._handle_scheduled_rescan({"namespaceId": _NAMESPACE_ID, "sourceId": _SOURCE_ID})
        assert resp == {"ok": True, "statusCode": 202}
        assert mock_sqs.send_message.call_args.kwargs["QueueUrl"] == _GRAPH_VERIFY_QUEUE


class _ConditionalDao:
    """One source row whose ``update`` evaluates ``a = :b AND …`` conditions like DynamoDB.

    ``get`` keeps returning the snapshot the test sets, as when two triggers read before either writes.
    """

    def __init__(self, item):
        self.item = dict(item)
        self.get = MagicMock(return_value=dict(item))

    def update(self, _key, values, condition=None, condition_names=None, condition_values=None, **_kwargs):
        names = condition_names or {}
        for clause in (condition or "").split(" AND "):
            if "=" not in clause:
                continue
            lhs, rhs = (part.strip() for part in clause.split("="))
            if self.item.get(names.get(lhs, lhs)) != (condition_values or {})[rhs]:
                raise _client_error("ConditionalCheckFailedException", "UpdateItem")
        self.item.update(values)
        return dict(self.item)


@pytest.mark.unit
class TestWaitsForALostVerify:
    """The 15-minute stale check reads any ISO-8601 updatedAt, not one exact format."""

    @staticmethod
    def _registered(updated_at):
        return {**_graph_source_item("REGISTERED", queryable=False), "updatedAt": updated_at}

    @pytest.mark.parametrize(
        "fmt",
        [
            "%Y-%m-%dT%H:%M:%SZ",
            "%Y-%m-%dT%H:%M:%S.%fZ",
            "%Y-%m-%dT%H:%M:%S+00:00",
            "%Y-%m-%dT%H:%M:%S.%f+00:00",
        ],
    )
    def test_an_hour_old_timestamp_is_stale_in_every_iso_form(self, fmt):
        an_hour_ago = (datetime.now(UTC) - timedelta(hours=1)).strftime(fmt)
        assert _current_sh()._waits_for_a_lost_verify(self._registered(an_hour_ago))

    @pytest.mark.parametrize(("minutes_ago", "offset_h", "stale"), [(60, 2, True), (5, -5, False)])
    def test_a_non_utc_offset_is_converted_before_comparing(self, minutes_ago, offset_h, stale):
        """Read as UTC, the first would look an hour ahead and the second five hours old."""
        at = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).astimezone(timezone(timedelta(hours=offset_h)))
        assert _current_sh()._waits_for_a_lost_verify(self._registered(at.isoformat())) is stale

    def test_a_recent_fractional_timestamp_is_not_stale(self):
        just_now = datetime.now(UTC).isoformat()
        assert not _current_sh()._waits_for_a_lost_verify(self._registered(just_now))

    def test_an_unreadable_timestamp_is_not_stale_and_is_logged(self):
        sh = _current_sh()
        with patch.object(sh, "logger", MagicMock()) as mock_logger:
            assert not sh._waits_for_a_lost_verify(self._registered("yesterday"))
        mock_logger.warning.assert_called_once()
        assert mock_logger.warning.call_args.args[0] == "graph_verify_stale_check_unreadable_updated_at"
