# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the dedicated federation provisioner Lambda."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

# Imported for its side effect: mock.patch() resolves dotted targets by
# attribute traversal, so this submodule must be bound on its parent
# package before any patch(f"{MODULE}...") is evaluated.
import coa_sources.database.pipeline.federation_handler  # noqa: F401
import pytest
from coa_sources.database import glue_ownership as _go

from tests.unit.conftest import dao_double

MODULE = "coa_sources.database.pipeline.federation_handler"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("SOURCES_TABLE", "sources")
    monkeypatch.setenv("SOURCE_SCAN_JOBS_TABLE", "scan-jobs")
    monkeypatch.setenv("SMUS_DOMAIN_ID", "dz-test")
    monkeypatch.setenv("NAMESPACES_TABLE", "namespaces")
    monkeypatch.setenv("AWS_REGION", "us-east-1")


@pytest.fixture(autouse=True)
def _reset():
    import coa_sources.database.pipeline.federation_handler as mod

    mod._dao = None
    yield
    mod._dao = None


@pytest.fixture(autouse=True)
def _secret_bound():
    """Default the namespace-binding re-check to "bound".

    Every JDBC case below is about provisioning, not binding, and the real check
    would reach STS/Secrets Manager. The cases that are about binding patch this
    themselves — see TestScanTimeNamespaceBinding.
    """
    with patch(f"{MODULE}.require_secret_namespace_binding") as require:
        yield require


@pytest.fixture(autouse=True)
def _connector_bound():
    """Default the custom-connector namespace-binding re-check to "bound".

    The CONNECTOR_BACKED cases below are about the queryable flip, not binding;
    the real check calls lambda:ListTags, which the network guard refuses. The
    binding re-check itself is covered in TestCustomConnectorBindingGate, which
    patches this to refuse.
    """
    with patch(f"{MODULE}.require_connector_namespace_binding") as require:
        yield require


# The account every GLUE_DATABASE case below declares as its `catalogId`, and
# the account `_deployment_account` pins the grant to — so a case is
# same-account unless it says otherwise.
_LOCAL_ACCOUNT = "123456789012"


@pytest.fixture(autouse=True)
def _deployment_account():
    """Pin the account the native LF grant would be made in.

    ``native_grant_target_error`` compares a source's declared ``catalogId``
    against this account to decide whether there is anything local to grant, and
    the real resolver calls STS.
    """
    import coa_sources.database.connectors.glue_connection_provisioner as prov

    previous = prov._account_id
    prov._account_id = _LOCAL_ACCOUNT
    yield
    prov._account_id = previous


_EVENT = {
    "datasourceId": "DS#abc",
    "sourceId": "abc",
    "namespaceId": "ns-1",
}
_JDBC_ITEM = {
    "sourceSubType": "JDBC_DATABASE",
    "configuration": {
        "engine": "POSTGRESQL",
        "host": "db.example.com",
        "port": 5432,
        "databaseName": "bird",
        "credentialSecretArn": "arn:aws:secretsmanager:us-east-1:123:secret:s-AbCdEf",
    },
}


def _patch_dao(item):
    dao = dao_double()
    dao.get.return_value = item
    return patch(f"{MODULE}._get_dao", return_value=dao), dao


@pytest.mark.unit
class TestFederationHandler:
    def test_glue_native_grants_lf_and_marks_queryable(self):
        """GLUE_DATABASE sources get an LF native grant instead of catalog provisioning.

        Regression test: accounts with strict LF mode (IAM_ALLOWED_PRINCIPALS removed)
        received PERMISSION_DENIED from Athena because no LF data permission was ever
        granted to the serve runtime role for native Glue tables.
        """
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao({"sourceSubType": "GLUE_DATABASE", "athenaDatabase": "retail_demo"})
        with (
            ctx,
            patch(f"{MODULE}.provision_federated_catalog") as prov,
            patch(f"{MODULE}._consumer_role_arn", return_value="arn:aws:iam::123:role/serve"),
            patch(f"{MODULE}.grant_consumer_select_native", return_value=True) as grant,
        ):
            out = handler(_EVENT)

        prov.assert_not_called()
        grant.assert_called_once_with(
            database_name="retail_demo",
            principal_arn="arn:aws:iam::123:role/serve",
            # No stored configuration, so the source declares no catalog — which
            # is this account's own root catalog, the one the grant is made in.
            catalog_id="",
        )
        dao.update.assert_called_once()
        assert dao.update.call_args.kwargs["update_fields"] == {"queryable": True}
        assert out == {"provisioned": False, "reason": "glue-native", "queryable": True}

    def test_glue_native_grant_is_refused_for_an_unowned_database(self):
        """This function runs as a Lake Formation admin and the principal it
        grants is the SHARED serve runtime role, so a grant here makes the database
        readable by every namespace's queries. It verifies ownership rather than
        trusting that source-create did — this step is reached from the stored row.
        """
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao(
            {
                "sourceSubType": "GLUE_DATABASE",
                "athenaDatabase": "someone_elses_db",
                "configuration": json.dumps({"catalogId": "123456789012", "databaseName": "someone_elses_db"}),
            }
        )
        with (
            ctx,
            patch(
                f"{MODULE}.assert_namespace_may_catalog",
                side_effect=_go.GlueOwnershipError("not registered to namespace"),
            ),
            patch(f"{MODULE}._consumer_role_arn", return_value="arn:aws:iam::123:role/serve"),
            patch(f"{MODULE}.grant_consumer_select_native") as grant,
        ):
            out = handler(_EVENT)

        grant.assert_not_called()
        # Left not-queryable rather than failing the step: discovery already refused
        # the same target, so a source reaching here unverified is a legacy row or
        # one whose tag was removed after onboarding.
        assert out["provisioned"] is False
        assert out["queryable"] is False
        # The reason carries the actionable message, not just a code: this dict is
        # the Step Functions output an operator reads first.
        assert out["reason"].startswith("namespace-not-owner: ")
        assert "not registered to namespace" in out["reason"]
        dao.update.assert_not_called()

    def test_glue_native_grant_checks_the_stored_target(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, _ = _patch_dao(
            {
                "sourceSubType": "GLUE_DATABASE",
                "athenaDatabase": "retail_demo",
                "configuration": json.dumps(
                    {"catalogId": "123456789012", "databaseName": "retail_demo", "region": "eu-west-1"}
                ),
            }
        )
        with (
            ctx,
            patch(f"{MODULE}.assert_namespace_may_catalog") as check,
            patch(f"{MODULE}._consumer_role_arn", return_value="arn:aws:iam::123:role/serve"),
            patch(f"{MODULE}.grant_consumer_select_native", return_value=True),
        ):
            handler(_EVENT)

        kwargs = check.call_args.kwargs
        assert kwargs["namespace_id"] == _EVENT["namespaceId"]
        assert kwargs["catalog_id"] == "123456789012"
        assert kwargs["database_name"] == "retail_demo"
        assert kwargs["region"] == "eu-west-1"

    def test_skips_non_jdbc_non_glue_source(self):
        """Other source types (e.g. DOCUMENT_SOURCE) are still skipped entirely."""
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, _ = _patch_dao({"sourceSubType": "DOCUMENT_SOURCE"})
        with ctx, patch(f"{MODULE}.provision_federated_catalog") as prov:
            out = handler(_EVENT)
        assert out == {"provisioned": False, "reason": "not-jdbc"}
        prov.assert_not_called()

    def test_glue_native_skips_when_no_athena_database(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, _ = _patch_dao({"sourceSubType": "GLUE_DATABASE"})
        with ctx, patch(f"{MODULE}.grant_consumer_select_native") as grant:
            out = handler(_EVENT)
        assert out == {"provisioned": False, "reason": "no-athena-database"}
        grant.assert_not_called()

    def test_glue_native_grant_failure_writes_queryable_false(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao({"sourceSubType": "GLUE_DATABASE", "athenaDatabase": "retail_demo"})
        with (
            ctx,
            patch(f"{MODULE}._consumer_role_arn", return_value="arn:aws:iam::123:role/serve"),
            patch(f"{MODULE}.grant_consumer_select_native", return_value=False),
        ):
            out = handler(_EVENT)

        # Grant failed → always write queryable=False so stale True from discovery is cleared.
        dao.update.assert_called_once()
        assert dao.update.call_args.kwargs["update_fields"] == {"queryable": False}
        assert out["queryable"] is False

    def test_glue_native_ddb_write_failure_is_swallowed(self):
        """DDB update failure after a successful LF grant does not raise.

        The LF grant is idempotent — even if the DDB write races with a
        concurrent source deletion, the permission persists and a re-scan
        will retry the write. The handler must not raise so the scan pipeline
        does not mark the source SCAN_FAILED.
        """
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao({"sourceSubType": "GLUE_DATABASE", "athenaDatabase": "retail_demo"})
        dao.update.side_effect = RuntimeError("ddb gone")
        with (
            ctx,
            patch(f"{MODULE}._consumer_role_arn", return_value="arn:aws:iam::123:role/serve"),
            patch(f"{MODULE}.grant_consumer_select_native", return_value=True),
        ):
            out = handler(_EVENT)
        assert out == {"provisioned": False, "reason": "glue-native", "queryable": True}

    def test_skips_incomplete_jdbc_config(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, _ = _patch_dao({"sourceSubType": "JDBC_DATABASE", "configuration": {"engine": "POSTGRESQL"}})
        with ctx, patch(f"{MODULE}.provision_federated_catalog") as prov:
            out = handler(_EVENT)
        assert out["provisioned"] is False
        prov.assert_not_called()

    def test_grant_with_no_discovered_schemas(self):
        from coa_sources.database.pipeline.federation_handler import handler

        # No discoveredSchemas on the record → grant is called with an empty list,
        # which grant_consumer_select treats as a no-op → source stays not-queryable.
        ctx, dao = _patch_dao(_JDBC_ITEM)
        with (
            ctx,
            patch(f"{MODULE}.provision_federated_catalog") as prov,
            patch(f"{MODULE}._consumer_role_arn", return_value="arn:aws:iam::123:role/consumer"),
            patch(f"{MODULE}._grant_secret_read_to_consumer"),
            patch(f"{MODULE}.grant_consumer_select", return_value=False) as grant,
        ):
            prov.return_value = {"glueConnectionName": "c", "athenaDataCatalogName": "cat"}
            out = handler(_EVENT)
        grant.assert_called_once_with(catalog_name="cat", schemas=[], principal_arn="arn:aws:iam::123:role/consumer")
        assert dao.update.call_args.kwargs["update_fields"]["queryable"] is False
        assert out["queryable"] is False

    def test_skips_when_connector_cannot_read_secret(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, _ = _patch_dao(_JDBC_ITEM)
        with (
            ctx,
            patch(f"{MODULE}._secret_readable_by_connector", return_value=False),
            patch(f"{MODULE}.provision_federated_catalog") as prov,
        ):
            out = handler(_EVENT)
        assert out == {"provisioned": False, "reason": "secret-unreadable"}
        prov.assert_not_called()

    def test_provisions_and_persists(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao(_JDBC_ITEM)
        with (
            ctx,
            patch(f"{MODULE}.provision_federated_catalog") as prov,
            patch(f"{MODULE}.grant_consumer_select", return_value=True),
        ):
            prov.return_value = {"glueConnectionName": "c", "athenaDataCatalogName": "cat"}
            out = handler(_EVENT)
        assert out == {
            "provisioned": True,
            "queryable": True,
            "glueConnectionName": "c",
            "athenaDataCatalogName": "cat",
        }
        prov.assert_called_once()
        dao.update.assert_called_once()
        assert dao.update.call_args.kwargs["update_fields"]["queryable"] is True

    def test_provision_failure_raises(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao(_JDBC_ITEM)
        with (
            ctx,
            patch(f"{MODULE}.provision_federated_catalog", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError, match="boom"),
        ):
            handler(_EVENT)
        dao.update.assert_not_called()

    def test_persist_failure_rolls_back_and_raises(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao(_JDBC_ITEM)
        dao.update.side_effect = RuntimeError("ddb down")
        with (
            ctx,
            patch(f"{MODULE}.provision_federated_catalog") as prov,
            patch(f"{MODULE}.grant_consumer_select", return_value=True),
            patch(f"{MODULE}.cleanup_federated_resources") as cleanup,
        ):
            prov.return_value = {"glueConnectionName": "c", "athenaDataCatalogName": "cat"}
            with pytest.raises(RuntimeError, match="ddb down"):
                handler(_EVENT)
        cleanup.assert_called_once_with(glue_connection_name="c", athena_catalog_name="cat")

    def test_grants_lf_select_to_consumer_role(self):
        from coa_sources.database.pipeline.federation_handler import handler

        # Schemas come from discovery's discoveredSchemas, lowercased to match the
        # federated catalog's DB names (CATALOG_CASING_FILTER=LOWERCASE_ONLY).
        ctx, dao = _patch_dao({**_JDBC_ITEM, "discoveredSchemas": ["Public", "Sales"]})
        with (
            ctx,
            patch(f"{MODULE}.provision_federated_catalog") as prov,
            patch(f"{MODULE}._consumer_role_arn", return_value="arn:aws:iam::123:role/consumer"),
            patch(f"{MODULE}._grant_secret_read_to_consumer"),
            patch(f"{MODULE}.grant_iam_allowed_principals", return_value=True) as iam_grant,
            patch(f"{MODULE}.grant_consumer_select", return_value=True) as grant,
        ):
            prov.return_value = {"glueConnectionName": "c", "athenaDataCatalogName": "cat"}
            handler(_EVENT)
        grant.assert_called_once_with(
            catalog_name="cat", schemas=["public", "sales"], principal_arn="arn:aws:iam::123:role/consumer"
        )
        # Tables inherit access from a database-level IAM_ALLOWED_PRINCIPALS grant,
        # which must target the DISCOVERED schemas — granting only the hardcoded
        # "public" governs nothing on engines that have no "public" database.
        iam_grant.assert_called_once_with(catalog_name="cat", schemas=["public", "sales"])
        assert dao.update.call_args.kwargs["update_fields"]["queryable"] is True

    def test_not_queryable_when_grant_fails(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao({**_JDBC_ITEM, "discoveredSchemas": ["public"]})
        with (
            ctx,
            patch(f"{MODULE}.provision_federated_catalog") as prov,
            patch(f"{MODULE}._consumer_role_arn", return_value=""),
            patch(f"{MODULE}.grant_iam_allowed_principals", return_value=True),
            patch(f"{MODULE}.grant_consumer_select", return_value=False) as grant,
        ):
            prov.return_value = {"glueConnectionName": "c", "athenaDataCatalogName": "cat"}
            out = handler(_EVENT)
        # No grant (no consumer principal) → provisioned but NOT queryable.
        grant.assert_called_once_with(catalog_name="cat", schemas=["public"], principal_arn="")
        assert dao.update.call_args.kwargs["update_fields"]["queryable"] is False
        assert out["queryable"] is False


class TestCustomConnectorBranch:
    """A custom-connector source needs no provisioning here — its Lambda-backed
    Athena data catalog was registered at source-create, because this sub-type's
    discovery queries it and discovery runs first. All that remains is marking the
    source queryable."""

    _ITEM = {"sourceSubType": "CUSTOM_CONNECTOR", "athenaDataCatalogName": "coadevds_abc123"}

    def test_marks_the_source_queryable(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao(dict(self._ITEM))
        with ctx:
            out = handler(_EVENT)
        assert out == {"provisioned": False, "reason": "connector-backed", "queryable": True}
        assert dao.update.call_args.kwargs["update_fields"] == {"queryable": True}
        # Guards against a concurrently-deleted row being resurrected.
        assert dao.update.call_args.kwargs["condition"] == "attribute_exists(PK)"

    def test_provisions_no_glue_or_lake_formation_resources(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, _ = _patch_dao(dict(self._ITEM))
        with (
            ctx,
            patch(f"{MODULE}.provision_federated_catalog") as prov,
            patch(f"{MODULE}.grant_consumer_select") as grant,
            patch(f"{MODULE}.grant_consumer_select_native") as grant_native,
            patch(f"{MODULE}.grant_iam_allowed_principals") as iam_grant,
        ):
            handler(_EVENT)
        # There is no Glue object behind a Lambda catalog, so there is nothing to
        # provision and nothing for Lake Formation to govern.
        prov.assert_not_called()
        grant.assert_not_called()
        grant_native.assert_not_called()
        iam_grant.assert_not_called()

    def test_a_failed_write_raises_rather_than_leaving_it_unqueryable(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao(dict(self._ITEM))
        dao.update.side_effect = RuntimeError("ddb down")
        # Silently leaving queryable False would present as a source that scanned
        # cleanly and then answers nothing. Nothing needs rolling back, and a
        # re-scan retries.
        with ctx, pytest.raises(RuntimeError):
            handler(_EVENT)


class TestDatabricksBranch:
    """The same branch as CUSTOM_CONNECTOR, reached through the shared set.

    A source that missed this branch would stay ``queryable: False`` and be skipped
    at serve.
    """

    _ITEM = {"sourceSubType": "DATABRICKS_SQL_WAREHOUSE", "athenaDataCatalogName": "coadevds_abc123"}

    def test_marks_the_source_queryable(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao(dict(self._ITEM))
        with ctx:
            out = handler(_EVENT)
        assert out == {"provisioned": False, "reason": "connector-backed", "queryable": True}
        assert dao.update.call_args.kwargs["update_fields"] == {"queryable": True}

    def test_makes_no_grant_of_any_kind(self):
        """The connector assumes the customer's role at request time, so COA makes no grant."""
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, _ = _patch_dao(dict(self._ITEM))
        with (
            ctx,
            patch(f"{MODULE}.provision_federated_catalog") as prov,
            patch(f"{MODULE}.grant_consumer_select") as grant,
            patch(f"{MODULE}.grant_consumer_select_native") as grant_native,
            patch(f"{MODULE}.grant_iam_allowed_principals") as iam_grant,
            patch(f"{MODULE}._grant_secret_read_to_consumer") as secret_grant,
        ):
            handler(_EVENT)
        prov.assert_not_called()
        grant.assert_not_called()
        grant_native.assert_not_called()
        iam_grant.assert_not_called()
        secret_grant.assert_not_called()

    def test_does_not_fall_through_to_the_not_jdbc_no_op(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao(dict(self._ITEM))
        with ctx:
            out = handler(_EVENT)
        assert out["reason"] != "not-jdbc"
        dao.update.assert_called_once()


class TestGraphBackedBranch:
    """An RDF_SPARQL source is never scanned — its reachability verify owns ``queryable``
    — so a row that reaches this handler is mis-routed and must be a no-op."""

    def test_is_a_no_op_that_leaves_queryable_alone(self):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao({"sourceSubType": "RDF_SPARQL"})
        with ctx, patch(f"{MODULE}.provision_federated_catalog") as prov:
            out = handler(_EVENT)
        assert out == {"provisioned": False, "reason": "graph-backed"}
        dao.update.assert_not_called()
        prov.assert_not_called()


class TestUnhandledSubType:
    """An absent sub-type must stay a no-op; a recognised DATABASE sub-type with
    no branch here must not."""

    def test_an_absent_sub_type_is_a_no_op(self):
        from coa_sources.database.pipeline.federation_handler import handler

        # A source deleted concurrently with its scan reads back as an empty dict.
        ctx, dao = _patch_dao({})
        with ctx:
            out = handler(_EVENT)
        assert out == {"provisioned": False, "reason": "not-jdbc"}
        dao.update.assert_not_called()

    @pytest.mark.parametrize(
        "source_sub_type",
        [
            pytest.param("SOMETHING_LEGACY", id="an_unrecognised_sub_type_is_a_no_op"),
            # These never reach this pipeline; a row carrying one is mis-stored, and
            # policing that is not this handler's job.
            pytest.param("S3", id="a_documents_sub_type_is_a_no_op"),
        ],
    )
    def test_sub_type_is_a_no_op(self, source_sub_type):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, _ = _patch_dao({"sourceSubType": source_sub_type})
        with ctx:
            assert handler(_EVENT)["reason"] == "not-jdbc"

    def test_a_recognised_database_sub_type_with_no_branch_raises(self):
        from coa_sources.database.pipeline.federation_handler import handler

        # Simulates a new DATABASE sub-type shipping without its branch. Without
        # the raise, every source of that type would scan cleanly and then stay
        # queryable=False with no other signal.
        ctx, _ = _patch_dao({"sourceSubType": "FUTURE_DATABASE"})
        with (
            ctx,
            patch(f"{MODULE}._UNHANDLED_DATABASE_SUB_TYPES", frozenset({"FUTURE_DATABASE"})),
            pytest.raises(RuntimeError, match="No federation branch"),
        ):
            handler(_EVENT)

    def test_the_set_is_empty_while_every_database_sub_type_has_a_branch(self):
        from coa_sources.database.pipeline.federation_handler import _UNHANDLED_DATABASE_SUB_TYPES

        # This is the tripwire: adding a DATABASE sub-type to the Smithy enum
        # without a branch above makes this fail, here, rather than in production.
        assert not _UNHANDLED_DATABASE_SUB_TYPES


@pytest.mark.unit
class TestGrantSecretReadToConsumer:
    """The serve runtime's read grant must be namespace-bound."""

    def _run(self, namespace_id="ns-1"):
        from botocore.exceptions import ClientError
        from coa_sources.database.pipeline.federation_handler import _grant_secret_read_to_consumer

        sm = MagicMock()
        sm.get_resource_policy.side_effect = ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "none"}}, "GetResourcePolicy"
        )
        with (
            patch(f"{MODULE}._consumer_role_arn", return_value="arn:aws:iam::123:role/consumer"),
            patch(f"{MODULE}.boto3.client", return_value=sm),
        ):
            _grant_secret_read_to_consumer("arn:aws:secretsmanager:us-east-1:123:secret:s-AbCdEf", namespace_id)
        assert sm.put_resource_policy.called
        policy = json.loads(sm.put_resource_policy.call_args.kwargs["ResourcePolicy"])
        return next(s for s in policy["Statement"] if s.get("Sid") == "SCLRuntimeSecretRead")

    def test_grant_is_conditioned_on_the_namespace_tag(self):
        from coa_common.constants import namespace_tag_condition_patterns, namespace_tag_key

        ns = "550e8400-e29b-41d4-a716-446655440000"
        stmt = self._run(namespace_id=ns)
        # StringLike, not StringEquals: the tag value may list several namespaces,
        # so the grant matches this namespace as an ENTRY. StringEquals would never
        # match a shared secret and would silently kill the direct-JDBC read path.
        assert stmt["Condition"] == {
            "StringLike": {f"secretsmanager:ResourceTag/{namespace_tag_key()}": namespace_tag_condition_patterns(ns)}
        }
        assert stmt["Action"] == "secretsmanager:GetSecretValue"

    def test_condition_matches_a_shared_multi_namespace_tag(self):
        """Evaluate the emitted patterns the way IAM would, against real values."""
        import re

        from coa_common.constants import namespace_tag_key

        ns = "550e8400-e29b-41d4-a716-446655440000"
        other = "f47ac10b-58cc-4372-a567-0e02b2c3d479"
        patterns = self._run(namespace_id=ns)["Condition"]["StringLike"][
            f"secretsmanager:ResourceTag/{namespace_tag_key()}"
        ]

        def binds(value: str) -> bool:
            return any(re.fullmatch(".*".join(re.escape(part) for part in p.split("*")), value) for p in patterns)

        assert binds(ns)
        assert binds(f"{ns} {other}")
        assert binds(f"{other} {ns}")
        assert not binds(other)
        assert not binds(f"prefixed{ns}")

    def test_no_grant_without_consumer_arn(self):
        # No consumer principal → nothing to grant; must not touch the policy.
        from coa_sources.database.pipeline.federation_handler import _grant_secret_read_to_consumer

        sm = MagicMock()
        with (
            patch(f"{MODULE}._consumer_role_arn", return_value=""),
            patch(f"{MODULE}.boto3.client", return_value=sm),
        ):
            _grant_secret_read_to_consumer("arn:aws:secretsmanager:us-east-1:123:secret:s-AbCdEf", "ns-1")
        sm.put_resource_policy.assert_not_called()


@pytest.mark.unit
class TestScanTimeNamespaceBinding:
    """The provisioner re-checks the STORED secret ARN before it touches it.

    Registration validates the ARN a caller supplies; this handler reads the ARN
    back out of the sources row. Rows written before the binding rule existed, and
    secrets re-tagged after registration, are only caught here.
    """

    def test_binding_is_checked_against_the_stored_arn_and_row_namespace(self, _secret_bound):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, _ = _patch_dao(_JDBC_ITEM)
        with (
            ctx,
            patch(f"{MODULE}.provision_federated_catalog") as prov,
            patch(f"{MODULE}.grant_consumer_select", return_value=True),
        ):
            prov.return_value = {"glueConnectionName": "c", "athenaDataCatalogName": "cat"}
            handler(_EVENT)

        _secret_bound.assert_called_once_with(
            _JDBC_ITEM["configuration"]["credentialSecretArn"],
            "ns-1",
            "DS#abc",
        )

    def test_unbound_secret_raises_before_anything_reads_it(self, _secret_bound):
        """A refusal must abort the step, not fall through to a not-queryable no-op.

        The two things that follow both act on the named secret: the readability
        precheck reads it, and the consumer grant rewrites its resource policy.
        Neither may run.
        """
        from coa_sources.database.pipeline.federation_handler import handler

        _secret_bound.side_effect = RuntimeError("Credential secret is not bound to namespace ns-1")
        ctx, _ = _patch_dao(_JDBC_ITEM)
        with (
            ctx,
            patch(f"{MODULE}._secret_readable_by_connector") as readable,
            patch(f"{MODULE}.provision_federated_catalog") as prov,
            patch(f"{MODULE}._grant_secret_read_to_consumer") as grant,
            pytest.raises(RuntimeError, match="not bound to namespace"),
        ):
            handler(_EVENT)

        readable.assert_not_called()
        prov.assert_not_called()
        grant.assert_not_called()

    def test_binding_is_not_checked_for_glue_native_sources(self, _secret_bound):
        # GLUE_DATABASE sources have no credential secret; the check must not run.
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, _ = _patch_dao({"sourceSubType": "GLUE_DATABASE", "athenaDatabase": "retail_demo"})
        with (
            ctx,
            patch(f"{MODULE}._consumer_role_arn", return_value="arn:aws:iam::123:role/serve"),
            patch(f"{MODULE}.grant_consumer_select_native", return_value=True),
        ):
            handler(_EVENT)
        _secret_bound.assert_not_called()

    @pytest.mark.parametrize(
        ("reason", "retryable", "clears"),
        [("not-listed", False, True), ("account-unresolved", True, False)],
        ids=["definite-refusal-clears", "retryable-leaves-flag"],
    )
    def test_refusal_clears_queryable_only_when_not_retryable(self, _secret_bound, reason, retryable, clears):
        """A definite refusal writes ``queryable: False`` (serve gates on it) before
        re-raising; a retryable verdict leaves the flag for the next scan. The
        binding error propagates either way.

        The existing refusal test raises a plain RuntimeError, which
        ``except SecretNamespaceBindingError`` does not catch, so it never reaches
        this write.
        """
        # Take the classes from the module the handler imported them through: another
        # test re-imports coa_common, and a fresh class would miss its isinstance check.
        from coa_sources.database.pipeline.federation_handler import handler
        from coa_sources.database.secret_binding import BindingVerdict, SecretNamespaceBindingError

        _secret_bound.side_effect = SecretNamespaceBindingError(
            f"Credential secret is not bound to namespace ns-1 [{reason}]",
            BindingVerdict(ok=False, reason=reason, retryable=retryable),
        )
        ctx, dao = _patch_dao(_JDBC_ITEM)
        with ctx, pytest.raises(SecretNamespaceBindingError):
            handler(_EVENT)

        if clears:
            dao.update.assert_called_once()
            assert dao.update.call_args.kwargs["update_fields"] == {"queryable": False}
            assert dao.update.call_args.kwargs["condition"] == "attribute_exists(PK)"
            assert dao.update.call_args.kwargs["raise_on_error"] is False
        else:
            dao.update.assert_not_called()

    def test_logs_when_the_queryable_clear_does_not_land(self, _secret_bound, caplog):
        """serve gates on the stored queryable flag, so a clear that does not land
        leaves the source routable after a refusal — the case this change closes.
        It must be logged, and the binding error must still be what propagates."""
        import logging

        from coa_sources.database.pipeline.federation_handler import handler

        # Take the classes from the module the handler imported them through: another
        # test re-imports coa_common, and a fresh class would miss its isinstance check.
        from coa_sources.database.secret_binding import BindingVerdict, SecretNamespaceBindingError

        _secret_bound.side_effect = SecretNamespaceBindingError(
            "not bound [not-listed]", BindingVerdict(ok=False, reason="not-listed")
        )
        ctx, dao = _patch_dao(_JDBC_ITEM)
        dao.update.return_value = False  # update(..., raise_on_error=False) reports it did not land
        with ctx, caplog.at_level(logging.WARNING, logger=MODULE), pytest.raises(SecretNamespaceBindingError):
            handler(_EVENT)
        failed = [r for r in caplog.records if "federation_queryable_clear_failed" in r.getMessage()]
        assert len(failed) == 1

    def test_a_failing_clear_does_not_replace_the_binding_error(self, _secret_bound):
        """A BotoCoreError from the clear's update_item is not caught by the DAO, so
        it would otherwise replace the binding error the operator needs to see. It
        must be swallowed and the SecretNamespaceBindingError re-raised unchanged."""
        # Take the classes from the module the handler imported them through: another
        # test re-imports coa_common, and a fresh class would miss its isinstance check.
        from coa_sources.database.pipeline.federation_handler import handler
        from coa_sources.database.secret_binding import BindingVerdict, SecretNamespaceBindingError

        _secret_bound.side_effect = SecretNamespaceBindingError(
            "not bound [not-listed]", BindingVerdict(ok=False, reason="not-listed")
        )
        ctx, dao = _patch_dao(_JDBC_ITEM)
        dao.update.side_effect = RuntimeError("ddb update_item boom")
        with ctx, pytest.raises(SecretNamespaceBindingError):
            handler(_EVENT)


@pytest.mark.unit
class TestCustomConnectorBindingGate:
    """The federation step re-checks a CUSTOM_CONNECTOR's namespace binding from
    the STORED ARN before it writes ``queryable: True``, mirroring the Glue
    branch's ownership re-check. On refusal it writes ``queryable: false`` (serve
    gates on that attribute) and fails the step with the client-safe message."""

    _ITEM = {
        "sourceSubType": "CUSTOM_CONNECTOR",
        "athenaDataCatalogName": "coadevds_abc123",
        "configuration": json.dumps(
            {
                "connectorFunctionArn": "arn:aws:lambda:us-east-1:111122223333:function:acme",
                "databaseName": "widgets",
            }
        ),
    }

    def test_refusal_writes_queryable_false_and_fails_the_step(self, _connector_bound):
        from coa_sources.database.connector_binding import ConnectorBindingError
        from coa_sources.database.pipeline.federation_handler import handler

        _connector_bound.side_effect = ConnectorBindingError("The connector Lambda is not bound to namespace 'ns-1'.")
        ctx, dao = _patch_dao(self._ITEM)
        with ctx, pytest.raises(ConnectorBindingError):
            handler(_EVENT)
        # queryable: false written so serve stops routing to the catalog.
        assert dao.update.call_args.kwargs["update_fields"] == {"queryable": False}

    def test_refusal_logs_when_the_queryable_false_write_does_not_land(self, _connector_bound, caplog):
        """serve gates on the stored queryable flag, so a write that fails leaves it
        routing to an unbound connector. The failure must be logged, not ignored."""
        import logging

        from coa_sources.database.connector_binding import ConnectorBindingError
        from coa_sources.database.pipeline.federation_handler import handler

        _connector_bound.side_effect = ConnectorBindingError("The connector Lambda is not bound to namespace 'ns-1'.")
        ctx, dao = _patch_dao(self._ITEM)
        dao.update.return_value = False  # update(..., raise_on_error=False) reports it did not land
        with ctx, caplog.at_level(logging.WARNING, logger=MODULE), pytest.raises(ConnectorBindingError):
            handler(_EVENT)
        assert dao.update.call_args.kwargs["update_fields"] == {"queryable": False}
        failed = [r for r in caplog.records if "custom_connector_disable_failed" in r.getMessage()]
        assert len(failed) == 1

    def test_a_bound_connector_is_marked_queryable(self, _connector_bound):
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, dao = _patch_dao(self._ITEM)
        with ctx:
            out = handler(_EVENT)
        assert out == {"provisioned": False, "reason": "connector-backed", "queryable": True}
        assert dao.update.call_args.kwargs["update_fields"] == {"queryable": True}
        # Re-checked with the STORED ARN.
        _connector_bound.assert_called_once()
        assert _connector_bound.call_args.args[0].endswith("function:acme")

    def test_databricks_is_not_tag_bound(self, _connector_bound):
        """DATABRICKS_SQL_WAREHOUSE is connector-backed but bound through the
        customer's role, not a per-function tag, so the tag check must not run."""
        from coa_sources.database.pipeline.federation_handler import handler

        ctx, _ = _patch_dao({"sourceSubType": "DATABRICKS_SQL_WAREHOUSE", "athenaDataCatalogName": "coadevds_x"})
        with ctx:
            out = handler(_EVENT)
        assert out["queryable"] is True
        _connector_bound.assert_not_called()
