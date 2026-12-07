# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A credential secret already used in a namespace stays with the server it was registered for.

Update already refuses to change a JDBC source's host, port, engine or secret. These tests
pin the matching rule on create: a new JDBC source may reuse a secret another source in the
namespace already uses only when it names the same host, port and engine as that source.

Each test runs two real creates against a moto-backed sources table, so the second create is
judged against the row the first one actually stored.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.exceptions import ClientError
from coa_common.dao import DynamoDBDAO, QueryPageCapExceededError
from coa_control_plane_server.models.jdbc_configuration import JdbcConfiguration
from moto import mock_aws

os.environ.setdefault("SOURCES_TABLE", "test-sources")
os.environ.setdefault("SOURCE_SCAN_JOBS_TABLE", "test-scan-jobs")
os.environ.setdefault("NAMESPACES_TABLE", "test-namespaces")
os.environ.setdefault("SCAN_QUEUE_URL", "https://sqs.us-east-1.amazonaws.com/123/scan-queue")
os.environ.setdefault("SMUS_DOMAIN_ID", "test-domain-id")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import coa_sources.api.sources_handler as _sh  # noqa: I001
import coa_sources.api.database_routes as _dr  # noqa: E402, I001
from coa_sources.database.secret_destination import SecretRef  # noqa: E402

_SH = "coa_sources.api.sources_handler"

_DR = "coa_sources.api.database_routes"
_TABLE = "jdbc-secret-binding-sources"
_NS = "550e8400-e29b-41d4-a716-446655440000"
_OTHER_NS = "f47ac10b-58cc-4372-a567-0e02b2c3d479"
_SECRET = "arn:aws:secretsmanager:us-east-1:111122223333:secret:ns-a/reporting-AbCdEf"
_OTHER_SECRET = "arn:aws:secretsmanager:us-east-1:111122223333:secret:ns-a/warehouse-XyZ123"
_HOST = "reporting.cluster-abc.us-east-1.rds.amazonaws.com"


@pytest.fixture
def sources_dao() -> Iterator[DynamoDBDAO]:
    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-1").create_table(
            TableName=_TABLE,
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        dao = DynamoDBDAO(_TABLE, region="us-east-1")
        with (
            patch(f"{_DR}._get_dao", return_value=dao),
            patch(f"{_SH}._get_dao", return_value=dao),
            patch(f"{_SH}._get_sqs", return_value=MagicMock()),
            patch(f"{_SH}._get_scan_dao", return_value=MagicMock()),
            patch(f"{_DR}._get_scan_dao", return_value=MagicMock()),
            patch(f"{_DR}._get_sqs", return_value=MagicMock()),
            patch(f"{_DR}.adjust_namespace_source_count"),
            patch(f"{_DR}._validate_credential_secret_binding", return_value=None),
        ):
            yield dao


def _jdbc(
    *,
    host: str = _HOST,
    port: int = 5432,
    engine: str = "POSTGRESQL",
    secret: str | None = _SECRET,
    database: str = "reporting",
) -> JdbcConfiguration:
    return JdbcConfiguration.model_validate(
        {
            "engine": engine,
            "host": host,
            "port": port,
            "databaseName": database,
            **({"credentialSecretArn": secret} if secret else {}),
        }
    )


def _request(jdbc: JdbcConfiguration, name: str = "reporting") -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        glue_configuration=None,
        jdbc_configuration=jdbc,
        custom_connector_configuration=None,
        databricks_sql_warehouse_configuration=None,
        sparql_configuration=None,
        metadata_enrichment_enabled=None,
    )


def _create(jdbc: JdbcConfiguration, namespace_id: str = _NS, name: str = "reporting") -> tuple[int, dict[str, Any]]:
    result = _dr._create_database_source(_request(jdbc, name), namespace_id, namespace_language="en")
    return result["statusCode"], json.loads(result.get("body") or "{}")


def _delete(dao: DynamoDBDAO, source_id: str) -> None:
    """Call the delete route, then drop the row as the deletion worker finally does.

    Only the route's first step matters here: it records the binding before any teardown
    starts. The teardown itself needs tables this fixture does not create, so its status
    is not asserted beyond "not refused for the binding".
    """
    assert _sh._handle_delete(_NS, source_id)["statusCode"] != 503
    dao.delete({"PK": f"NS#{_NS}", "SK": f"SRC#{source_id}"})


def _binding_records(dao: DynamoDBDAO, namespace_id: str = _NS) -> list[dict[str, Any]]:
    """The recorded bindings for the namespace, reduced to the fields a binding decides on."""
    items = boto3.resource("dynamodb", region_name="us-east-1").Table(_TABLE).scan()["Items"]
    return [
        {k: item.get(k) for k in ("host", "port", "engine", "sourceId")}
        for item in items
        if item["PK"] == f"SECRETDEST#{namespace_id}"
    ]


def _legacy_row(source_id: str, *, sub_type: str = "JDBC_DATABASE", **config: Any) -> dict[str, Any]:
    return {
        "PK": f"NS#{_NS}",
        "SK": f"SRC#{source_id}",
        "sourceId": source_id,
        "name": source_id,
        "sourceType": "DATABASE",
        "sourceSubType": sub_type,
        "status": "APPROVED",
        "configuration": json.dumps(config),
    }


def _stored_sources(dao: DynamoDBDAO, namespace_id: str = _NS) -> list[dict[str, Any]]:
    return [
        item
        for item in boto3.resource("dynamodb", region_name="us-east-1").Table(_TABLE).scan()["Items"]
        if item["PK"] == f"NS#{namespace_id}" and item["SK"].startswith("SRC#")
    ]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("label", "changed"),
    [
        ("host", {"host": "db.elsewhere.example.com"}),
        ("port", {"port": 6543}),
        ("engine", {"engine": "MYSQL", "port": 5432}),
    ],
)
def test_create_jdbc_reusing_secret_for_another_server_is_refused(sources_dao, label, changed):
    assert _create(_jdbc())[0] == 202

    status, body = _create(_jdbc(**changed), name=f"second-{label}")

    assert status == 400
    assert "credentialSecretArn" in body["error"]
    assert len(_stored_sources(sources_dao)) == 1


@pytest.mark.unit
def test_create_jdbc_reusing_secret_by_partial_arn_for_another_host_is_refused(sources_dao):
    # Secrets Manager resolves the ARN without its random suffix to the same secret.
    assert _create(_jdbc())[0] == 202
    partial = _SECRET.rsplit("-", 1)[0]

    status, _ = _create(_jdbc(secret=partial, host="db.elsewhere.example.com"), name="second")

    assert status == 400
    assert len(_stored_sources(sources_dao)) == 1


@pytest.mark.unit
def test_create_jdbc_reusing_secret_for_the_same_server_is_allowed(sources_dao):
    # A second source on the same database (another schema filter, another database name)
    # sends the credential nowhere new.
    assert _create(_jdbc())[0] == 202

    status, _ = _create(_jdbc(host=_HOST.upper() + ".", database="finance"), name="finance")

    assert status == 202
    assert len(_stored_sources(sources_dao)) == 2


@pytest.mark.unit
def test_create_jdbc_with_a_different_secret_for_another_host_is_allowed(sources_dao):
    assert _create(_jdbc())[0] == 202

    status, _ = _create(_jdbc(secret=_OTHER_SECRET, host="warehouse.example.internal"), name="warehouse")

    assert status == 202
    assert len(_stored_sources(sources_dao)) == 2


@pytest.mark.unit
def test_create_jdbc_reusing_a_secret_held_by_a_source_with_no_stored_host_is_refused(sources_dao):
    # Another sub-type (a Databricks source keeps `workspaceHostname`) or a malformed row:
    # nothing proves the new host is the server that credential belongs to.
    sources_dao.put(
        {
            "PK": f"NS#{_NS}",
            "SK": "SRC#existing",
            "sourceId": "existing",
            "name": "warehouse",
            "configuration": json.dumps({"credentialSecretArn": _SECRET, "workspaceHostname": "x.databricks.com"}),
        }
    )

    status, _ = _create(_jdbc(), name="second")

    assert status == 400
    assert len(_stored_sources(sources_dao)) == 1


@pytest.mark.unit
def test_create_jdbc_secret_used_only_in_another_namespace_is_judged_by_its_tag(sources_dao):
    # Sharing a secret with another namespace is the tag's decision, checked by the
    # namespace binding; this rule compares sources within the registering namespace.
    assert _create(_jdbc(), namespace_id=_OTHER_NS)[0] == 202

    status, _ = _create(_jdbc(host="db.elsewhere.example.com"))

    assert status == 202


@pytest.mark.unit
def test_create_jdbc_without_a_secret_is_not_compared(sources_dao):
    assert _create(_jdbc(secret=None))[0] == 202

    status, _ = _create(_jdbc(secret=None, host="db.elsewhere.example.com"), name="second")

    assert status == 202


@pytest.mark.unit
def test_create_jdbc_fails_closed_when_existing_sources_cannot_be_read(sources_dao):
    error = ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "Query")
    with patch.object(sources_dao, "query", side_effect=error):
        status, _ = _create(_jdbc())

    assert status == 503
    assert _stored_sources(sources_dao) == []


def _update(source_id: str, jdbc: JdbcConfiguration) -> int:
    event = {"body": json.dumps({"jdbcConfiguration": jdbc.to_dict()})}
    return _dr._handle_update_metadata(event, _NS, source_id)["statusCode"]


@pytest.mark.unit
def test_update_adding_a_secret_used_for_another_server_is_refused(sources_dao):
    # A source created without a secret has none stored, so the immutability check has
    # nothing to compare; the secret it gains must still belong to its server.
    assert _create(_jdbc())[0] == 202
    status, body = _create(_jdbc(secret=None, host="db.elsewhere.example.com"), name="second")
    assert status == 202

    assert _update(body["sourceId"], _jdbc(host="db.elsewhere.example.com")) == 400


@pytest.mark.unit
def test_update_resending_its_own_configuration_is_allowed(sources_dao):
    status, body = _create(_jdbc())
    assert status == 202

    assert _update(body["sourceId"], _jdbc()) == 200


@pytest.mark.unit
def test_create_after_the_bound_source_is_deleted_still_needs_its_server(sources_dao):
    status, body = _create(_jdbc())
    assert status == 202
    _delete(sources_dao, body["sourceId"])
    assert _stored_sources(sources_dao) == []

    status, _ = _create(_jdbc(host="db.elsewhere.example.com"), name="second")

    assert status == 400
    assert _create(_jdbc(), name="back-on-its-server")[0] == 202


@pytest.mark.unit
def test_a_source_from_before_bindings_were_recorded_leaves_its_binding_when_deleted(sources_dao):
    sources_dao.put(
        {
            "PK": f"NS#{_NS}",
            "SK": "SRC#legacy",
            "sourceId": "legacy",
            "name": "legacy",
            "sourceType": "DATABASE",
            "sourceSubType": "JDBC_DATABASE",
            "status": "APPROVED",
            "configuration": json.dumps(
                {"credentialSecretArn": _SECRET, "host": _HOST, "port": 5432, "engine": "POSTGRESQL"}
            ),
        }
    )
    _delete(sources_dao, "legacy")

    assert _binding_records(sources_dao) == [
        {"host": _HOST.lower(), "port": "5432", "engine": "POSTGRESQL", "sourceId": "legacy"}
    ]
    status, _ = _create(_jdbc(host="db.elsewhere.example.com"))

    assert status == 400


@pytest.mark.unit
def test_delete_is_refused_when_the_binding_cannot_be_recorded(sources_dao):
    status, body = _create(_jdbc())
    assert status == 202
    error = ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}}, "PutItem")

    with patch.object(sources_dao, "put", side_effect=error):
        assert _sh._handle_delete(_NS, body["sourceId"])["statusCode"] == 503

    assert len(_stored_sources(sources_dao)) == 1


@pytest.mark.unit
def test_update_clearing_a_secret_does_not_free_it_for_another_server(sources_dao):
    status, first = _create(_jdbc())
    assert status == 202
    status, second = _create(_jdbc(secret=None, host="db.elsewhere.example.com"), name="second")
    assert status == 202

    assert _update(first["sourceId"], _jdbc(secret=None)) == 200

    assert _update(second["sourceId"], _jdbc(host="db.elsewhere.example.com")) == 400


@pytest.mark.unit
def test_update_of_a_source_that_already_holds_its_secret_is_not_rechecked(sources_dao):
    # Two sources registered before the rule may share a secret across servers; editing
    # one of them must stay possible.
    for source_id, host in (("legacy-a", _HOST), ("legacy-b", "db.elsewhere.example.com")):
        sources_dao.put(
            {
                "PK": f"NS#{_NS}",
                "SK": f"SRC#{source_id}",
                "sourceId": source_id,
                "name": source_id,
                "sourceType": "DATABASE",
                "sourceSubType": "JDBC_DATABASE",
                "configuration": json.dumps(
                    {"credentialSecretArn": _SECRET, "host": host, "port": 5432, "engine": "POSTGRESQL"}
                ),
            }
        )

    assert _update("legacy-b", _jdbc(host="db.elsewhere.example.com", database="renamed")) == 200


@pytest.mark.unit
def test_create_reusing_a_replica_of_the_secret_from_another_region_is_refused(sources_dao):
    assert _create(_jdbc())[0] == 202
    replica = _SECRET.replace(":us-east-1:", ":us-west-2:")

    status, _ = _create(_jdbc(secret=replica, host="db.elsewhere.example.com"), name="second")

    assert status == 400


@pytest.mark.unit
@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("ns-a/reporting-AbCdEf", "ns-a/reporting-AbCdEf", True),
        ("ns-a/reporting-AbCdEf", "ns-a/reporting", True),
        ("app-abcdef-RaNd12", "app-abcdef", True),
        ("ns-a/db-reader", "ns-a/db-writer", False),
        ("ns-a/reporting", "ns-a/reporting-extra", False),
        ("ns-a/reporting", "ns-a/reportingAbCdEf", False),
    ],
)
def test_secret_arn_spellings_that_name_one_secret_compare_equal(a, b, same):
    arn = "arn:aws:secretsmanager:us-east-1:111122223333:secret:{}"
    left, right = SecretRef.parse(arn.format(a)), SecretRef.parse(arn.format(b))
    assert left is not None and right is not None
    assert left.same_secret(right) is same
    assert right.same_secret(left) is same


@pytest.mark.unit
def test_secrets_in_other_accounts_never_compare_equal():
    left = SecretRef.parse("arn:aws:secretsmanager:us-east-1:111122223333:secret:db-AbCdEf")
    right = SecretRef.parse("arn:aws:secretsmanager:us-east-1:999988887777:secret:db-AbCdEf")
    assert left is not None and right is not None
    assert not left.same_secret(right)


@pytest.mark.unit
def test_concurrent_first_use_lets_only_one_server_bind_the_secret(sources_dao):
    # Both creates read the namespace before either recorded a binding; the conditional
    # write is what decides.
    with patch(f"{_DR}._namespace_secret_bindings", return_value=[]):
        assert _create(_jdbc())[0] == 202
        status, _ = _create(_jdbc(host="db.elsewhere.example.com"), name="racer")

    assert status == 400
    assert len(_stored_sources(sources_dao)) == 1


@pytest.mark.unit
def test_update_clearing_the_secret_of_a_source_from_before_bindings_were_recorded_keeps_its_binding(sources_dao):
    sources_dao.put(
        {
            "PK": f"NS#{_NS}",
            "SK": "SRC#legacy",
            "sourceId": "legacy",
            "name": "legacy",
            "sourceType": "DATABASE",
            "sourceSubType": "JDBC_DATABASE",
            "configuration": json.dumps(
                {"credentialSecretArn": _SECRET, "host": _HOST, "port": 5432, "engine": "POSTGRESQL"}
            ),
        }
    )
    status, second = _create(_jdbc(secret=None, host="db.elsewhere.example.com"), name="second")
    assert status == 202

    assert _update("legacy", _jdbc(secret=None)) == 200

    assert _update(second["sourceId"], _jdbc(host="db.elsewhere.example.com")) == 400


def _client_error(code: str, operation: str = "PutItem") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "x"}}, operation)


def _failing_puts(dao: DynamoDBDAO, pk_prefix: str, error: ClientError):
    """Make ``dao.put`` raise ``error`` for items whose PK starts with ``pk_prefix``."""
    real_put = dao.put

    def _put(item, **kwargs):
        if str(item.get("PK", "")).startswith(pk_prefix):
            raise error
        return real_put(item, **kwargs)

    return patch.object(dao, "put", side_effect=_put)


@pytest.mark.unit
def test_update_giving_a_hostless_legacy_row_another_server_for_its_bound_secret_is_refused(sources_dao):
    # The immutability check skips a field the row never stored, and the secret is
    # unchanged, so only the binding check stands between this update and the new host.
    assert _create(_jdbc())[0] == 202
    sources_dao.put(_legacy_row("hostless", credentialSecretArn=_SECRET, port=5432, engine="POSTGRESQL"))

    assert _update("hostless", _jdbc(host="db.elsewhere.example.com")) == 400


@pytest.mark.unit
def test_update_giving_a_hostless_legacy_row_its_bound_server_is_allowed(sources_dao):
    assert _create(_jdbc())[0] == 202
    sources_dao.put(_legacy_row("hostless", credentialSecretArn=_SECRET, port=5432, engine="POSTGRESQL"))

    assert _update("hostless", _jdbc()) == 200


@pytest.mark.unit
def test_create_whose_source_row_cannot_be_written_leaves_no_binding(sources_dao):
    with _failing_puts(sources_dao, "NS#", _client_error("InternalServerError")):
        assert _create(_jdbc(host="typo.example.com"))[0] == 500

    assert _binding_records(sources_dao) == []
    assert _create(_jdbc())[0] == 202


@pytest.mark.unit
def test_create_rolled_back_after_the_row_was_written_leaves_no_binding(sources_dao):
    sqs = MagicMock()
    sqs.send_message.side_effect = _client_error("InternalError", "SendMessage")
    with patch(f"{_DR}._get_sqs", return_value=sqs):
        status, _ = _create(_jdbc(host="typo.example.com"))

    assert status >= 500
    assert _stored_sources(sources_dao) == []
    assert _binding_records(sources_dao) == []
    assert _create(_jdbc())[0] == 202


@pytest.mark.unit
def test_create_fails_closed_when_the_binding_cannot_be_recorded(sources_dao):
    with _failing_puts(sources_dao, "SECRETDEST#", _client_error("InternalServerError")):
        status, _ = _create(_jdbc())

    assert status == 503
    assert _stored_sources(sources_dao) == []


@pytest.mark.unit
def test_create_fails_closed_when_a_conflicting_binding_vanishes_before_it_can_be_read(sources_dao):
    with (
        _failing_puts(sources_dao, "SECRETDEST#", _client_error("ConditionalCheckFailedException")),
        patch.object(sources_dao, "get", return_value=None),
    ):
        status, _ = _create(_jdbc())

    assert status == 503
    assert _stored_sources(sources_dao) == []


@pytest.mark.unit
def test_create_in_a_namespace_too_large_to_check_is_refused_without_asking_for_a_retry(sources_dao):
    with patch.object(sources_dao, "query_all", side_effect=QueryPageCapExceededError("query_all exceeded 100 pages")):
        status, body = _create(_jdbc())

    assert status == 500
    assert "retry" not in body["error"].lower()
    assert _stored_sources(sources_dao) == []


@pytest.mark.unit
def test_deleting_a_databricks_source_leaves_no_binding_for_its_secret(sources_dao):
    # Its row blocks JDBC reuse of the secret while it exists; once it is gone the
    # secret is free, because a Databricks source never sends it to a JDBC host.
    sources_dao.put(
        _legacy_row(
            "dbx",
            sub_type="DATABRICKS_SQL_WAREHOUSE",
            credentialSecretArn=_SECRET,
            workspaceHostname="x.databricks.com",
        )
    )
    assert _create(_jdbc())[0] == 400

    _delete(sources_dao, "dbx")

    assert _binding_records(sources_dao) == []
    assert _create(_jdbc())[0] == 202


@pytest.mark.unit
def test_a_failed_create_does_not_release_a_binding_another_source_recorded(sources_dao):
    assert _create(_jdbc())[0] == 202

    with _failing_puts(sources_dao, "NS#", _client_error("InternalServerError")):
        assert _create(_jdbc(database="finance"), name="finance")[0] == 500

    assert [r["host"] for r in _binding_records(sources_dao)] == [_HOST.lower()]


@pytest.mark.unit
def test_a_binding_released_while_a_same_server_create_is_in_flight_is_recorded_again(sources_dao):
    # Another create recorded the binding and then rolled back, between this create's
    # check (which relied on that record) and its own row write.
    sources_dao.put(
        {
            "PK": f"SECRETDEST#{_NS}",
            "SK": SecretRef.parse(_SECRET).key,
            "host": _HOST.lower(),
            "port": "5432",
            "engine": "POSTGRESQL",
            "sourceId": "rolled-back",
            "sourceName": "rolled-back",
        }
    )
    real_put = sources_dao.put

    def _put(item, **kwargs):
        if str(item.get("SK", "")).startswith("SRC#"):
            sources_dao.delete({"PK": f"SECRETDEST#{_NS}", "SK": SecretRef.parse(_SECRET).key})
        return real_put(item, **kwargs)

    with patch.object(sources_dao, "put", side_effect=_put):
        status, body = _create(_jdbc())

    assert status == 202
    assert [r["sourceId"] for r in _binding_records(sources_dao)] == [body["sourceId"]]
    assert _create(_jdbc(host="db.elsewhere.example.com"), name="second")[0] == 400


@pytest.mark.unit
def test_an_unrelated_runtime_error_is_reported_as_retryable(sources_dao):
    with patch.object(sources_dao, "query_all", side_effect=RuntimeError("SOURCES_TABLE env var not set")):
        status, _ = _create(_jdbc())

    assert status == 503


@pytest.mark.unit
def test_deleting_a_hostless_legacy_row_does_not_lock_its_secret(sources_dao):
    # The row never named a server, so it never sent the credential anywhere; recording
    # an empty server would refuse every future source that uses the secret.
    sources_dao.put(_legacy_row("hostless", credentialSecretArn=_SECRET, port=5432, engine="POSTGRESQL"))

    _delete(sources_dao, "hostless")

    assert _binding_records(sources_dao) == []
    assert _create(_jdbc())[0] == 202
