# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Database-source route handlers.

Handles all DATABASE source operations:
  POST   /namespaces/{namespaceId}/sources                                   — create database source
  GET    /namespaces/{namespaceId}/sources/{sourceId}/tables                 — list tables (DataZone)
  GET    /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}       — get table (DataZone)
  PUT    /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/review            — review one table
  PATCH  /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/metadata          — edit table metadata
  PUT    /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/review    — review column
  PATCH  /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/metadata — edit column meta
  GET    /namespaces/{namespaceId}/sources/{sourceId}/scan/{jobId}           — get scan job
  PUT    /namespaces/{namespaceId}/sources/{sourceId}/metadata               — update source-level metadata
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

import boto3
import structlog
from botocore.exceptions import BotoCoreError, ClientError
from coa_common.dao import QueryPageCapExceededError, QueryParams
from coa_common.domain_models import Table
from coa_common.metadata_store import AssetResult, SMUSClient
from coa_common.response import api_response, iso_to_epoch
from coa_common.s3 import get_s3_client, read_file_bytes, upload_json
from coa_common.sparql_config import (
    SparqlConfigurationError,
    SparqlSourceConfig,
    parse_sparql_configuration,
)
from coa_control_plane_server.models.custom_connector_configuration import CustomConnectorConfiguration
from coa_control_plane_server.models.databricks_sql_warehouse_configuration import DatabricksSqlWarehouseConfiguration
from coa_control_plane_server.models.glue_configuration import GlueConfiguration
from coa_control_plane_server.models.glue_execution_engine import GlueExecutionEngine
from coa_control_plane_server.models.jdbc_configuration import JdbcConfiguration
from coa_control_plane_server.models.query_engine import QueryEngine
from coa_control_plane_server.models.scan_trigger import ScanTrigger
from coa_control_plane_server.models.source_status import SourceStatus
from coa_control_plane_server.models.source_sub_type import SourceSubType
from coa_control_plane_server.models.source_type import SourceType
from coa_control_plane_server.models.sparql_configuration import SparqlConfiguration
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from coa_sources.client_errors import CLIENT_SAFE_FLAG, redact
from coa_sources.database.connector_binding import (
    arn_region,
    check_connector_namespace_binding,
    unqualified_function_arn,
)
from coa_sources.database.connectors.athena_catalog import (
    AthenaCatalogConflictError,
    AthenaCatalogError,
    delete_lambda_catalog,
    derive_catalog_name,
    register_lambda_catalog,
)
from coa_sources.database.connectors.filters import athena_federation_addressable
from coa_sources.database.connectors.jdbc import DIRECT_QUERY_ENGINES
from coa_sources.database.databricks import (
    DatabricksConfigError,
    DatabricksConfigExistsError,
    DatabricksConnectorConfig,
    DatabricksConnectorUnavailableError,
    arn_has_inner_whitespace,
    config_parameter_name,
    delete_config_parameter,
    deployment_id,
    normalise_arn,
    reserved_role_name_prefix,
    resolve_connector_function_arn,
    role_arn_is_connector_assumable,
    role_name_is_reserved,
    secret_arn_is_connector_readable,
    validate_credential_wiring,
    write_config_parameter,
)
from coa_sources.database.glue_ownership import (
    GlueOwnershipError,
    assert_namespace_may_catalog,
    claim_platform_catalog,
    release_platform_catalog,
)
from coa_sources.database.graph_verify import REACHABILITY_SCAN_TYPE, verify_message
from coa_sources.database.metrics import emit_metric
from coa_sources.database.rescan_backup import S3_ABSENT_CODES, backup_s3_key
from coa_sources.database.secret_binding import check_secret_namespace_binding
from coa_sources.database.secret_destination import (
    BINDING_PK_PREFIX,
    JdbcDestination,
    SecretBinding,
    SecretRef,
    binding_from_record,
    binding_of_source,
    binding_record,
    find_conflict,
    stored_configuration,
)

from .contract import (
    LIST_SOURCE_SCAN_JOBS_MAX_RESULTS,
    LIST_SOURCE_TABLES_LEGACY_MAX_RESULTS,
    LIST_SOURCE_TABLES_MAX_RESULTS,
    pagination_token_error,
)
from .namespace_counters import adjust_namespace_source_count
from .sources_handler import (
    _AWS_REGION,
    _BUCKET_NAME,
    _GRAPH_VERIFY_QUEUE_URL,
    _PROJECT_ACCESS_ROLE_ARN,
    _REVIEW_QUEUE_URL,
    _SCAN_QUEUE_URL,
    _SMUS_DOMAIN_ID,
    _get_dao,
    _get_ns_dao,
    _get_scan_dao,
    _get_sqs,
    _is_condition_failure,
    _now_iso,
)

logger = structlog.get_logger(__name__)


def _get_smus_client() -> SMUSClient:
    return SMUSClient(
        domain_id=_SMUS_DOMAIN_ID,
        region_name=_AWS_REGION,
        assume_role_arn=_PROJECT_ACCESS_ROLE_ARN or None,
        session_name="sources-api",
    )


def _resolve_project_id(namespace_id: str) -> str | None:
    try:
        item = _get_ns_dao().get({"PK": f"NS#{namespace_id}", "SK": "METADATA"})
    except ClientError:
        logger.exception("ddb_get_namespace_failed", namespace_id=namespace_id)
        return None
    if not item or "dataZoneProjectId" not in item:
        return None
    return item["dataZoneProjectId"]


# Athena's account-default Glue Data Catalog name.
_DEFAULT_ATHENA_CATALOG = "AwsDataCatalog"

# The mutually-exclusive configuration members of CreateDatabaseSourceInput.
#
# Adding an entry here is HALF a change: the sub-type resolution in
# `_create_database_source` ends in an `else` assigning GLUE_DATABASE, so a member
# accepted here but unrecognised there is persisted as a Glue source, with the stored
# blob and the sourceSubType silently disagreeing.
_CONFIG_MEMBERS = (
    "glueConfiguration",
    "jdbcConfiguration",
    "customConnectorConfiguration",
    "databricksSqlWarehouseConfiguration",
    "sparqlConfiguration",
)


def _resolve_glue_athena_catalog(glue_config: Any) -> str:
    """Resolve the Athena QueryExecutionContext.Catalog for a Glue source.

    - An explicit ``athenaDataCatalogName`` wins (caller knows their catalog).
    - A nested/cross-account ``catalogId`` of the form ``account:catalogName``
      maps to the nested catalog name.
    - A bare account-id ``catalogId`` (the account's root Data Catalog) maps to
      Athena's default ``AwsDataCatalog``.
    """
    if glue_config.athena_data_catalog_name:
        return glue_config.athena_data_catalog_name
    catalog_id = (glue_config.catalog_id or "").strip()
    if ":" in catalog_id:
        return catalog_id.split(":", 1)[1]
    return _DEFAULT_ATHENA_CATALOG


def _optional_int(value: Any) -> int | None:
    """Coerce a DynamoDB number to ``int``, passing ``None`` through.

    Needed wherever a response is built as a raw dict rather than through a Smithy
    model. The DAO reads via boto3's resource interface, so numbers arrive as
    ``Decimal``, and ``api_response`` serialises with ``default=str`` — so an
    uncoerced ``Decimal`` ships as a JSON string and a typed client hands its
    consumer a string where the schema promised a number.
    """
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        logger.warning("non_numeric_dynamodb_number_ignored", value=repr(value))
        return None


def _scan_total(scan_item: dict[str, Any], source_item: dict[str, Any]) -> Any:
    """Denominator for scan progress, most authoritative first.

    Only ``tablesTotal`` is guaranteed to match ``tablesProcessed``, but it
    lands with enrichment and this scan's ``tablesDiscovered`` only once
    discovery finishes, so the previous scan's count carries the bar until then.
    """
    candidates = (
        scan_item.get("tablesTotal"),
        scan_item.get("tablesDiscovered"),
        source_item.get("tablesDiscovered"),
    )
    return next((n for n in candidates if n is not None), None)


def _arn_region(arn: str) -> str:
    """Region segment of an ARN, or ``""`` when it has no parsable one."""
    parts = (arn or "").split(":")
    return parts[3] if len(parts) > 5 else ""


# The credential secret must carry a ``<prefix>:namespace`` tag listing the
# registering namespace (see ``coa_sources.database.secret_binding``). Checking
# here keeps an unbound ARN from being persisted; the scan-time re-check in the
# pipeline handlers catches rows that predate the rule or tags changed since.


def _validate_credential_secret_binding(jdbc_config: Any, namespace_id: str) -> dict[str, Any] | None:
    """Bind a JDBC source's ``credentialSecretArn`` to the registering namespace.

    An IN-ACCOUNT secret must carry a ``<prefix>:namespace`` tag whose value lists
    the registering namespace; the value is one or more namespace UUIDs separated
    by a single space, so a shared credential can serve several namespaces.

    Returns an error response, or ``None`` when the binding holds or does not
    apply. A retryable failure (this deployment's account could not be resolved)
    is a 503 so the caller retries rather than believing the ARN was rejected;
    every refusal is a 400.
    """
    if jdbc_config is None:
        return None
    verdict = check_secret_namespace_binding(getattr(jdbc_config, "credential_secret_arn", None), namespace_id)
    if verdict.ok:
        return None
    return api_response(503 if verdict.retryable else 400, {"error": verdict.message})


def _secret_destination_conflict(conflict: SecretBinding) -> dict[str, Any]:
    logger.warning("jdbc_secret_reused_for_other_destination", existing_source_id=conflict.source_id)
    return api_response(
        400,
        {
            "error": (
                "jdbcConfiguration.credentialSecretArn is bound in this namespace to the server of "
                f"source '{conflict.source_name}' ({conflict.source_id}), which has a different host, "
                "port or engine. A credential secret can be shared only by sources on the same host, "
                "port and engine, and the binding stays after that source is deleted. Store the "
                "credentials for this database in their own secret."
            )
        },
    )


_SECRET_DESTINATION_UNAVAILABLE = "Could not verify credentialSecretArn against this namespace's sources; retry."
_SECRET_DESTINATION_TOO_MANY = (
    "This namespace holds too many sources for credentialSecretArn to be checked against them, "
    "so the request was refused and the same request will be refused again. Contact your administrator."
)


class _BindingVanishedError(RuntimeError):
    """A conditional write found a binding that could not then be read: retryable, never a pass."""


def _namespace_secret_bindings(namespace_id: str) -> list[SecretBinding]:
    """Every binding in the namespace: live sources' secrets plus the recorded bindings.

    Raises ``ClientError`` / ``BotoCoreError`` on a failed read, and
    ``QueryPageCapExceededError`` when ``query_all`` hits its page cap.
    """
    return [*_live_secret_bindings(namespace_id), *_recorded_secret_bindings(namespace_id)]


def _live_secret_bindings(namespace_id: str) -> list[SecretBinding]:
    """The bindings the namespace's source rows hold."""
    source_items = _get_dao().query_all(
        QueryParams(
            key_condition="PK = :pk AND begins_with(SK, :sk)",
            expression_values={":pk": f"NS#{namespace_id}", ":sk": "SRC#"},
            consistent_read=True,
        )
    )
    return [b for b in (binding_of_source(item) for item in source_items) if b is not None]


def _binding_record_items(namespace_id: str) -> list[dict[str, Any]]:
    return _get_dao().query_all(
        QueryParams(
            key_condition="PK = :pk",
            expression_values={":pk": f"{BINDING_PK_PREFIX}{namespace_id}"},
            consistent_read=True,
        )
    )


def _recorded_secret_bindings(namespace_id: str) -> list[SecretBinding]:
    """The bindings recorded for the namespace, including those of deleted sources."""
    return [b for b in (binding_from_record(item) for item in _binding_record_items(namespace_id)) if b is not None]


def _record_secret_binding(namespace_id: str, binding: SecretBinding) -> SecretBinding | None:
    """Write ``binding`` unless this spelling of the secret is already bound; return the existing one.

    Raises ``ClientError`` other than a failed condition, and :class:`_BindingVanishedError`
    when the condition failed but the record that failed it cannot be read back.
    """
    record = binding_record(namespace_id, binding)
    try:
        _get_dao().put(record, condition="attribute_not_exists(PK)", auto_timestamp=True)
    except ClientError as exc:
        if not _is_condition_failure(exc):
            raise
        existing = _get_dao().get({"PK": record["PK"], "SK": record["SK"]}, consistent_read=True)
        recorded = binding_from_record(existing) if existing else None
        if recorded is None:
            raise _BindingVanishedError(
                f"binding record {record['SK']!r} failed its condition but is unreadable"
            ) from exc
        return recorded
    return None


def _release_secret_bindings(namespace_id: str, source_id: str) -> None:
    """Remove the bindings a create recorded for ``source_id`` when that create is undone.

    Only for a source the caller never got (its row was never written, or was rolled
    back): a binding it recorded describes a server nothing uses. A binding whose secret a
    live source still holds is kept. Best-effort, because a surviving binding only refuses
    later reuse of the secret elsewhere.

    A same-server create that relied on the released record while its own row was not yet
    written records the binding again once its row exists (``_reassert_secret_binding``).
    """
    try:
        live = [b for b in _live_secret_bindings(namespace_id) if b.source_id != source_id]
        for record in _binding_record_items(namespace_id):
            owned = binding_from_record(record)
            if record.get("sourceId") != source_id or owned is None:
                continue
            if any(b.secret.same_secret(owned.secret) for b in live):
                continue
            _get_dao().delete({"PK": record["PK"], "SK": record["SK"]})
    except (ClientError, BotoCoreError, RuntimeError):
        logger.warning("jdbc_secret_binding_release_failed", source_id=source_id, exc_info=True)


def _reassert_secret_binding(jdbc_config: Any, namespace_id: str, *, source_id: str, source_name: str) -> None:
    """Record the binding again once a created source's row exists.

    Covers a same-server create whose check relied on another create's record that was
    released (rolled back) before this row was written. Best-effort and logged: the row
    is already stored, and losing this race to another server is reported, not undone.
    """
    secret = SecretRef.parse(getattr(jdbc_config, "credential_secret_arn", None) if jdbc_config is not None else None)
    if secret is None:
        return
    binding = SecretBinding(
        secret=secret,
        destination=JdbcDestination.of(jdbc_config.host, jdbc_config.port, jdbc_config.engine),
        source_id=source_id,
        source_name=source_name,
    )
    try:
        existing = _record_secret_binding(namespace_id, binding)
    except (ClientError, BotoCoreError, RuntimeError):
        logger.warning("jdbc_secret_binding_reassert_failed", source_id=source_id, exc_info=True)
        return
    if existing is not None and existing.conflicts_with(secret, binding.destination):
        logger.error("jdbc_secret_binding_race_lost", source_id=source_id, bound_source_id=existing.source_id)


def _bind_secret_destination(
    jdbc_config: Any,
    namespace_id: str,
    *,
    source_id: str,
    source_name: str,
    updating_source_id: str = "",
) -> dict[str, Any] | None:
    """Bind a JDBC source's secret to its server, refusing a secret already bound to another one.

    The create-time counterpart of ``_JDBC_IMMUTABLE_FIELDS``: a source cannot be
    re-pointed after creation, so no other source may take the same credential somewhere
    else either. Reuse for the same host, port and engine is allowed. An update passes
    ``updating_source_id`` so the source is not compared with its own stored row.

    Returns an error response, or ``None`` once the binding is recorded. A failed read or
    write is a 503: the check cannot be skipped. A namespace too large to read in full is a
    500 that does not invite a retry.
    """
    secret = SecretRef.parse(getattr(jdbc_config, "credential_secret_arn", None))
    if secret is None:
        return None
    candidate = SecretBinding(
        secret=secret,
        destination=JdbcDestination.of(jdbc_config.host, jdbc_config.port, jdbc_config.engine),
        source_id=source_id,
        source_name=source_name,
    )
    try:
        bindings = [
            b
            for b in _namespace_secret_bindings(namespace_id)
            if not updating_source_id or b.source_id != updating_source_id
        ]
        conflict = find_conflict(bindings, secret, candidate.destination)
        if conflict is None:
            raced = _record_secret_binding(namespace_id, candidate)
            if raced is not None and raced.conflicts_with(secret, candidate.destination):
                conflict = raced
    except QueryPageCapExceededError:
        logger.exception("jdbc_secret_destination_namespace_too_large", namespace_id=namespace_id)
        return api_response(500, {"error": _SECRET_DESTINATION_TOO_MANY})
    except (ClientError, BotoCoreError, RuntimeError):
        logger.exception("jdbc_secret_destination_check_failed", namespace_id=namespace_id)
        return api_response(503, {"error": _SECRET_DESTINATION_UNAVAILABLE})
    return _secret_destination_conflict(conflict) if conflict else None


def _remember_secret_binding(item: dict[str, Any], namespace_id: str) -> dict[str, Any] | None:
    """Record the binding a source row holds before the row stops holding it.

    Called before a delete and before an update clears the secret, so a source created
    before bindings were recorded still leaves its binding behind. A binding already
    recorded for that spelling of the secret is kept. Returns a 503 response if the
    record cannot be written. Only JDBC rows (and legacy rows with no sub-type) leave a
    binding; another sub-type's secret blocks JDBC reuse only while its row exists.
    """
    if item.get("sourceSubType") not in (SourceSubType.JDBC_DATABASE.value, None, ""):
        return None
    binding = binding_of_source(item)
    # A row that never named a server never sent the credential anywhere; recording an
    # empty server would refuse every later source that uses the secret.
    if binding is None or not binding.destination.host:
        return None
    try:
        _record_secret_binding(namespace_id, binding)
    except (ClientError, BotoCoreError, _BindingVanishedError):
        logger.exception("jdbc_secret_binding_record_failed", source_id=binding.source_id)
        return api_response(503, {"error": "Could not record this source's credential binding; retry."})
    return None


def _guard_jdbc_secret_change(
    item: dict[str, Any], new_config: Any, namespace_id: str, source_id: str
) -> dict[str, Any] | None:
    """Keep the secret binding intact across a JDBC configuration update.

    An update that keeps the stored secret and server changes nothing here. One that clears
    the secret records the binding first, so the secret stays tied to this server. One that
    gives a source a secret it did not have, or a server its row never stored (a legacy row
    with no host, port or engine, which the immutability check cannot compare), is held to
    the create rule.
    """
    stored = binding_of_source(item)
    new_secret = SecretRef.parse(getattr(new_config, "credential_secret_arn", None))
    new_destination = JdbcDestination.of(
        getattr(new_config, "host", None), getattr(new_config, "port", None), getattr(new_config, "engine", None)
    )
    if (
        stored is not None
        and new_secret is not None
        and stored.secret.same_secret(new_secret)
        and stored.destination == new_destination
    ):
        return None
    if stored is not None and new_secret is None:
        error = _remember_secret_binding(item, namespace_id)
        if error:
            return error
    return _bind_secret_destination(
        new_config,
        namespace_id,
        source_id=source_id,
        source_name=str(item.get("name") or ""),
        updating_source_id=source_id,
    )


# Fields a JDBC source cannot re-point after creation: each decides which host
# receives the source's database credentials, so allowing edits would let
# `manageSource` redirect them to an attacker-controlled host. Delete and
# re-create to change them.
_JDBC_IMMUTABLE_FIELDS = ("host", "port", "engine", "credentialSecretArn")


def _apply_jdbc_configuration_update(
    item: dict[str, Any],
    new_config: dict[str, Any],
) -> dict[str, Any] | None:
    """Reject an update that re-points a JDBC source at a different server or secret.

    Only rejects a value that CHANGES; an update echoing the stored value is
    allowed, so a client may PUT the whole configuration back to edit a filter. A
    legacy row with no stored value for a field is not second-guessed — there is
    nothing to compare against, and refusing would only remove a way to repair it.

    Returns an error response, or ``None`` when the update may proceed.
    """
    stored = stored_configuration(item)

    for field in _JDBC_IMMUTABLE_FIELDS:
        stored_value = stored.get(field)
        new_value = new_config.get(field)
        if stored_value in (None, "") or new_value in (None, ""):
            continue
        # `port` arrives as an int from the model and may be stored as a
        # Decimal/str, so compare on the string form rather than by type.
        if str(stored_value) == str(new_value):
            continue
        logger.warning(
            "jdbc_configuration_immutable_field_rejected",
            source_id=item.get("sourceId"),
            field=field,
        )
        return api_response(
            400,
            {
                "error": (
                    f"jdbcConfiguration.{field} cannot be changed after creation. It decides which "
                    "server receives this source's database credentials, and the discovered tables, "
                    "their approved metadata and the induced ontology all describe the current one. "
                    "Delete the source and create it again against the new target."
                )
            },
        )
    return None


def _validate_custom_connector_configuration(custom_connector_config: Any) -> dict[str, Any] | None:
    """Reject a connector ARN outside this deployment's region.

    Athena can technically invoke a connector in another region when given its
    full ARN, but we do not support that topology: the IAM grant on both the
    discovery and serve roles is region-pinned, so a cross-region connector
    registers fine — registration only records a name → ARN mapping — and then
    fails every ``SHOW``/``DESCRIBE``/``SELECT`` with an AccessDenied that says
    nothing about the region. Catching it here turns that into a 400 that names
    the problem.

    Returns an error response, or ``None`` when the configuration is usable.
    """
    for field, arn in (("connectorFunctionArn", custom_connector_config.connector_function_arn),):
        if not arn:
            continue
        region = _arn_region(arn)
        if region != _AWS_REGION:
            return api_response(
                400,
                {
                    "error": (
                        f"customConnectorConfiguration.{field} must be in region '{_AWS_REGION}' "
                        f"(got '{region or 'none'}'). Deploy the connector Lambda in "
                        f"'{_AWS_REGION}'; cross-region connectors are not supported."
                    )
                },
            )
    return None


@dataclass(frozen=True)
class _ValidatedDatabricks:
    """What a passing validation hands the create path.

    The two ARNs come back **normalised**, and the create path must use these rather than
    the request's own values: the stored blob and the connector's parameter have to agree
    about one spelling, and the Java side trims where the Smithy validator does not.
    """

    connector_function_arn: str
    role_arn: str
    secret_arn: str


def _validate_databricks_configuration(
    databricks_config: Any,
    namespace_id: str,
    source_id: str,
) -> tuple[dict[str, Any] | None, _ValidatedDatabricks | None]:
    """Validate everything about a Databricks source before anything is persisted.

    ARN normalisation comes first: Python's ``$`` matches before a trailing newline, so
    an ARN carrying one passes the generated Smithy validator, and the connector then
    trims it where COA does not. Both are stripped before the prefix check reads one, and
    whitespace surviving the strip is refused.

    The field patterns are re-run here even though the generated model already carries
    them, because they are the only things standing between a customer-typed string and a
    ``;``-delimited JDBC property list plus generated ``information_schema`` SQL inside
    the connector, and this function is reachable from any caller of the module.

    Neither ARN's account is compared against the deployment's: COA is deployed *into*
    the customer's account, so a role in the deployment account is the common topology.

    Returns ``(error_response, validated)``; ``validated`` is ``None`` on any refusal.
    """
    try:
        DatabricksSqlWarehouseConfiguration.model_validate(databricks_config.to_dict())
    except PydanticValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "databricksSqlWarehouseConfiguration"
        error = api_response(400, {"error": f"Invalid databricksSqlWarehouseConfiguration.{field}: {first['msg']}"})
        return error, None

    # Normalised before the prefix check reads one, so nothing downstream ever sees
    # two spellings of one role.
    role_arn = normalise_arn(databricks_config.cross_account_role_arn)
    secret_arn = normalise_arn(databricks_config.credential_secret_arn)
    for field, arn in (("crossAccountRoleArn", role_arn), ("credentialSecretArn", secret_arn)):
        if arn_has_inner_whitespace(arn):
            error = api_response(
                400,
                {
                    "error": (
                        f"databricksSqlWarehouseConfiguration.{field} contains whitespace, which no "
                        f"ARN does. Surrounding whitespace is trimmed; whitespace inside the value "
                        f"means it is not the ARN you meant."
                    )
                },
            )
            return error, None

    # Two refusals in one pattern, both narrower than the shared `IamRoleArn` shape.
    # Checked before the prefix rule so the message names the actual problem.
    if not role_arn_is_connector_assumable(role_arn):
        error = api_response(
            400,
            {
                "error": (
                    "databricksSqlWarehouseConfiguration.crossAccountRoleArn is not a shape this "
                    "deployment can assume. The partition must be 'aws': this deployment's "
                    "sts:AssumeRole grant is written arn:aws:iam::*:role/..., so an aws-cn or "
                    "aws-us-gov role would register and then have every assume denied by our own "
                    "policy, with a message pointing at your trust policy instead. And the role's "
                    "path and name may contain only letters, digits and +=,.@_/- , because the "
                    "connector re-validates this value on every request — a source registered with "
                    "any other spelling would scan and then answer nothing."
                )
            },
        )
        return error, None

    if not role_name_is_reserved(role_arn):
        error = api_response(
            400,
            {
                "error": (
                    f"databricksSqlWarehouseConfiguration.crossAccountRoleArn must name a role whose "
                    f"resource path begins '{reserved_role_name_prefix()}'. This deployment's "
                    f"sts:AssumeRole grant is scoped to that prefix, so a correctly configured role "
                    f"under any other name is denied with an error naming nothing useful. Note the "
                    f"grant matches everything after 'role/', so a role under an IAM PATH does not "
                    f"match however its trailing name is spelled. The role's ACCOUNT is "
                    f"unconstrained — the deployment account is fine."
                )
            },
        )
        return error, None

    secret_region = _arn_region(secret_arn)
    if secret_region != _AWS_REGION:
        error = api_response(
            400,
            {
                "error": (
                    f"databricksSqlWarehouseConfiguration.credentialSecretArn must be in region "
                    f"'{_AWS_REGION}' (got '{secret_region or 'none'}'). Athena does not support "
                    f"cross-Region federated queries, and secrets are region-scoped. The secret's "
                    f"ACCOUNT is unconstrained; only its region is."
                )
            },
        )
        return error, None

    # As above: narrower than the shared `SecretArn` shape, which the JDBC and Glue
    # sub-types also use, so narrowing that shape instead would retroactively invalidate
    # their registered sources.
    if not secret_arn_is_connector_readable(secret_arn):
        error = api_response(
            400,
            {
                "error": (
                    "databricksSqlWarehouseConfiguration.credentialSecretArn is not a shape the "
                    "connector accepts: the secret name may contain only letters, digits and "
                    "/_+=.@- . A source registered with any other spelling would scan and then "
                    "answer nothing, because the connector re-validates this value on every request."
                )
            },
        )
        return error, None

    # No secret namespace-tag check and no role-ARN claim here, unlike the JDBC path: the
    # role's own trust policy answers "which namespace may use this credential", because
    # COA never reads the secret with its own identity and `validate_credential_wiring`
    # refuses a role whose trust policy does not require this namespace's sts:ExternalId.
    wiring = validate_credential_wiring(
        role_arn=role_arn,
        secret_arn=secret_arn,
        namespace_id=namespace_id,
        source_id=source_id,
    )
    if not wiring.ok:
        return api_response(503 if wiring.retryable else 400, {"error": wiring.message}), None

    try:
        connector_function_arn = resolve_connector_function_arn()
    except DatabricksConnectorUnavailableError as exc:
        logger.warning("databricks_connector_not_deployed", namespace_id=namespace_id, source_id=source_id)
        return api_response(400, {"error": str(exc)}), None
    except DatabricksConfigError:
        logger.exception("databricks_connector_arn_lookup_failed", source_id=source_id)
        return api_response(503, {"error": "Could not resolve the Databricks connector; retry."}), None

    return None, _ValidatedDatabricks(
        connector_function_arn=connector_function_arn,
        role_arn=role_arn,
        secret_arn=secret_arn,
    )


def _resolve_query_engine(glue_config: Any, jdbc_config: Any) -> QueryEngine:
    """Preferred single-source execution engine for the source.

    ``JDBC`` (direct, low-latency) only when a direct dialect is implemented for
    the engine (today PostgreSQL, Redshift, MySQL, and SQL Server —
    ``connectors/jdbc.py:DIRECT_QUERY_ENGINES``). ``REDSHIFT`` when a Glue/Iceberg
    source opts in to Redshift Serverless (`awsdatacatalog` auto-mount) via
    ``GlueConfiguration.executionEngine`` — else Glue defaults to Athena. JDBC
    engines without a direct path also go through Athena — so serve never routes
    to a path that doesn't exist.

    The connector-backed sub-types (``CUSTOM_CONNECTOR``,
    ``DATABRICKS_SQL_WAREHOUSE``) pass neither config and fall through to ``ATHENA``,
    which is correct and the only option: there is no direct adapter for either, and
    serve's own gate (``_fetch_jdbc_source`` requires ``queryEngine == "JDBC"``) keeps
    them off the direct route without a route-selection change.
    """
    if jdbc_config is not None:
        engine = getattr(jdbc_config.engine, "value", jdbc_config.engine) or ""
        if str(engine).upper() in DIRECT_QUERY_ENGINES:
            return QueryEngine.JDBC
        return QueryEngine.ATHENA
    if glue_config is not None:
        execution_engine = getattr(glue_config, "execution_engine", None)
        engine = getattr(execution_engine, "value", execution_engine) or ""
        if str(engine).upper() == GlueExecutionEngine.REDSHIFT.value:
            return QueryEngine.REDSHIFT
    return QueryEngine.ATHENA


def _mark_source_scan_failed(namespace_id: str, source_id: str, message: str) -> None:
    """Move a source row to ``SCAN_FAILED``, which is deletable and re-scannable.

    Best-effort: every caller is already returning a 500.
    """
    with contextlib.suppress(ClientError):
        _get_dao().update(
            key={"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
            update_fields={
                "status": SourceStatus.SCAN_FAILED,
                "errorMessage": message,
                "updatedAt": _now_iso(),
            },
            condition="attribute_exists(PK)",
        )


def _rollback_unscanned_source(
    namespace_id: str,
    source_id: str,
    catalog_name: str = "",
    *,
    parameter_name: str = "",
) -> bool:
    """Remove a source row whose scan never started; mark it recoverable if that fails.

    The row is written with ``status=REGISTERED``, which is one of
    ``SOURCE_ACTIVE_STATUSES``. So a row that survives a failed rollback is
    genuinely stuck: DELETE returns 409, re-scan is refused (it requires
    ``SCAN_FAILED``), namespace deletion counts it as blocking, and the scan
    reaper never fires because no Step Functions execution was ever started —
    leaving DynamoDB surgery as the only exit.

    Falling back to ``SCAN_FAILED`` costs one extra write and makes the row both
    deletable and re-scannable, which is the difference between a retryable
    failure and an operator ticket.

    ``catalog_name`` is the platform catalog this source claimed at create, when it
    has one. The claim is released with the row so the record does not outlive what
    it describes; leaving it would be harmless (the name derives from the source id,
    so nothing else can ever be given it) but misleading in an audit.

    ``parameter_name`` is the configuration parameter a ``DATABRICKS_SQL_WAREHOUSE``
    create can have written by the time it fails. Nothing else would ever clean one up,
    so if it cannot be removed the row STAYS as the record that it exists, left
    ``SCAN_FAILED`` so the customer's own delete is the retry.

    Order matters, and is the same order the delete path uses: parameter, then claim,
    then the row. None of the three may outlive the record.

    Returns:
        Whether the row was actually removed — ``False`` when the parameter could not
        be removed, or when the row's own delete failed. The scan-enqueue caller has
        incremented the namespace source count by the time it calls this and decrements
        only on ``True``, so a surviving row stays counted.
    """
    if parameter_name:
        try:
            delete_config_parameter(parameter_name=parameter_name)
        except DatabricksConfigError:
            logger.exception(
                "rollback_databricks_parameter_delete_failed",
                source_id=source_id,
                parameter_name=parameter_name,
            )
            _mark_source_scan_failed(
                namespace_id,
                source_id,
                "Source creation failed and its connector configuration could not be removed; "
                "delete the source to retry.",
            )
            return False
    if catalog_name:
        try:
            release_platform_catalog(_get_dao(), catalog_name=catalog_name)
        except ClientError:
            # Logged rather than suppressed silently: a surviving claim is harmless
            # on its own (the name derives from the source id, so nothing else can
            # be given it), but a run of these is a DynamoDB health signal, and
            # swallowing it hides the only place that would show it.
            logger.warning("rollback_claim_release_failed", source_id=source_id, catalog_name=catalog_name)
    try:
        _get_dao().delete({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    except ClientError:
        logger.exception("rollback_source_delete_failed", source_id=source_id)
        _mark_source_scan_failed(
            namespace_id,
            source_id,
            "Source creation failed before the scan started; delete and re-create it.",
        )
        return False
    _release_secret_bindings(namespace_id, source_id)
    return True


def _strip_external_id(config_dict: dict[str, Any], existing_config: Any = None) -> dict[str, Any]:
    """Drop a caller-supplied ``externalId`` from a source configuration.

    The ExternalId presented on a cross-account assume is derived from the
    namespace at discovery time (``discovery_handler._external_id``). Persisting
    one from the request would hand the caller back control of the value that
    binds the assume to its namespace, which is the whole control.

    LEGACY BRIDGE: an ``externalId`` already on the record predates that control
    and the customer's trust policy still pins it, so it is carried forward on
    update — updating a source must not break its next scan. Delete this
    alongside the stored branch in ``discovery_handler._external_id``.
    """
    config_dict.pop("externalId", None)
    # Stored configuration is a JSON string on records written by the API and a
    # plain dict on some older ones — discovery_handler tolerates both, so this
    # must too or a legacy ExternalId is dropped and the next scan breaks.
    if isinstance(existing_config, str):
        try:
            existing_config = json.loads(existing_config)
        except (json.JSONDecodeError, TypeError):
            existing_config = None
    if isinstance(existing_config, dict):
        stored = existing_config.get("externalId")
        if stored:
            config_dict["externalId"] = stored
    return config_dict


def _parse_sparql_source_configuration(requested: dict[str, Any]) -> SparqlSourceConfig:
    """The create/update contract, including this deployment's signing region."""
    config = parse_sparql_configuration({"region": _AWS_REGION, **requested})
    if config.signing_region(_AWS_REGION) != _AWS_REGION:
        raise SparqlConfigurationError(f"the cluster must be in this deployment's region {_AWS_REGION}")
    return config


def _create_sparql_source(sparql_config: Any, name: str, namespace_id: str) -> dict[str, Any]:
    """Create an RDF_SPARQL (graph) source and enqueue its reachability verify.

    A graph source is bring-your-own-ontology: its instance data lives as triples in
    the SPARQL store and its classes come from a separately imported ontology, so
    there is nothing to discover, enrich or federate. The record is written
    ``REGISTERED`` and not ``queryable``; the graph-verify Lambda probes the endpoint
    and moves it to ``APPROVED``/``queryable`` or ``SCAN_FAILED``.

    The stored ``configuration`` is the normalised ``SparqlSourceConfig`` contract
    (:class:`coa_common.sparql_config.SparqlSourceConfig`), with the store, auth mode
    and signing region defaults filled in, so serve and the verify Lambda never have
    to re-derive them.
    """
    try:
        config = _parse_sparql_source_configuration(sparql_config.to_dict())
    except SparqlConfigurationError as exc:
        return api_response(400, {"error": f"Invalid sparqlConfiguration: {exc}"})

    source_id = str(uuid.uuid4())
    now = _now_iso()
    item: dict[str, Any] = {
        "PK": f"NS#{namespace_id}",
        "SK": f"SRC#{source_id}",
        "sourceId": source_id,
        "namespaceId": namespace_id,
        "name": name,
        "sourceType": SourceType.DATABASE,
        "sourceSubType": SourceSubType.RDF_SPARQL,
        "status": SourceStatus.REGISTERED,
        "configuration": json.dumps(config.to_record()),
        "region": config.signing_region(_AWS_REGION),
        # Flipped by the verify once the endpoint answers; never asserted here, where
        # nothing has proved the endpoint reachable.
        "queryable": False,
        "createdAt": now,
        "updatedAt": now,
        "sourceTypeCreatedAt": f"{SourceType.DATABASE.value}#{now}",
    }
    try:
        _get_dao().put(item)
    except ClientError:
        logger.exception("ddb_put_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})

    adjust_namespace_source_count(namespace_id, SourceType.DATABASE, 1)

    scan_job_sk = now
    try:
        _get_scan_dao().put(
            {
                "PK": f"SRC#{source_id}",
                "SK": scan_job_sk,
                "sourceId": source_id,
                "namespaceId": namespace_id,
                "status": "IN_PROGRESS",
                "scanType": REACHABILITY_SCAN_TYPE,
                "triggerType": ScanTrigger.INITIAL,
                "startedAt": now,
                "createdAt": now,
            }
        )
    except ClientError:
        logger.exception("ddb_put_scan_job_failed", source_id=source_id)

    if not _enqueue_graph_verify(source_id, namespace_id, scan_job_sk):
        # Nothing would ever verify this source, and REGISTERED is an active status
        # (delete and re-scan both refuse it), so leaving the row would strand it.
        # Same rollback as a SQL create whose scan could not be enqueued.
        with contextlib.suppress(ClientError):
            _get_scan_dao().delete({"PK": f"SRC#{source_id}", "SK": scan_job_sk})
        if _rollback_unscanned_source(namespace_id, source_id):
            adjust_namespace_source_count(namespace_id, SourceType.DATABASE, -1)
        return api_response(500, {"error": "Failed to create source. Please retry."})

    logger.info("sparql_source_created", source_id=source_id, namespace_id=namespace_id, store=config.store.value)
    return api_response(
        202,
        {
            "sourceId": source_id,
            "status": SourceStatus.REGISTERED,
            "scanJobId": scan_job_sk,
            "createdAt": iso_to_epoch(now),
        },
    )


def _enqueue_graph_verify(source_id: str, namespace_id: str, scan_job_sk: str) -> bool:
    """Send the reachability verify for a new graph source; False when it was not sent.

    A deployment without a verify queue counts as a failed send: the source would
    otherwise sit REGISTERED with nothing to verify it.
    """
    if not _GRAPH_VERIFY_QUEUE_URL:
        logger.error("graph_verify_queue_not_configured", source_id=source_id)
        return False
    try:
        _get_sqs().send_message(
            QueueUrl=_GRAPH_VERIFY_QUEUE_URL,
            MessageBody=verify_message(source_id, namespace_id, scan_job_sk),
        )
    except (ClientError, BotoCoreError):
        logger.exception("graph_verify_enqueue_failed", source_id=source_id)
        return False
    return True


def _create_database_source(db_req: Any, namespace_id: str, *, namespace_language: str) -> dict[str, Any]:
    """Create a DATABASE source. db_req is a CreateDatabaseSourceInput model instance.

    ``namespace_language`` is the canonical language the caller resolved from the
    namespace item. It is recorded on the scan job and carried in the scan job
    input as the enrichment worker's snapshot.
    """
    name: str = db_req.name.strip()
    if not name:
        return api_response(400, {"error": "name is required"})

    glue_config = db_req.glue_configuration
    jdbc_config = db_req.jdbc_configuration
    custom_connector_config = db_req.custom_connector_configuration
    databricks_config = db_req.databricks_sql_warehouse_configuration
    sparql_config = db_req.sparql_configuration
    supplied = [
        c
        for c in (glue_config, jdbc_config, custom_connector_config, databricks_config, sparql_config)
        if c is not None
    ]
    if not supplied:
        return api_response(
            400,
            {"error": f"One of {', '.join(_CONFIG_MEMBERS)} is required"},
        )
    # The config member is what selects the sub-type, so more than one is
    # ambiguous rather than additive — silently preferring one would persist a
    # record whose stored blob does not match its sourceSubType.
    if len(supplied) > 1:
        return api_response(
            400,
            {"error": f"Provide exactly one of {', '.join(_CONFIG_MEMBERS)}"},
        )

    # A graph source shares none of the catalog, claim or scan machinery below, so it
    # is created on its own path before any of it runs. Returning here is also what
    # keeps the trailing `else` of the sub-type resolution from reading it as Glue.
    if sparql_config is not None:
        return _create_sparql_source(sparql_config, name, namespace_id)

    if custom_connector_config is not None:
        error = _validate_custom_connector_configuration(custom_connector_config)
        if error:
            return error
        # Bind the connector Lambda to this namespace before anything is stored or
        # any Athena data catalog is registered. The function must carry a
        # `<prefix>:namespace` tag listing this namespace (the same tag and parser
        # that bind a credential secret and a Glue database). An unbound ARN never
        # reaches the sources table, so neither discovery nor serve can invoke it;
        # the scan-time re-checks in the pipeline handlers catch a row written
        # before the rule or a connector whose tag changed since. The message names
        # the tag and the namespace, not the ARN's account.
        verdict = check_connector_namespace_binding(custom_connector_config.connector_function_arn, namespace_id)
        if not verdict.ok:
            _arn = (custom_connector_config.connector_function_arn or "").strip()
            logger.warning(
                "custom_connector_binding_denied",
                namespace_id=namespace_id,
                reason=verdict.reason,
                function_name=unqualified_function_arn(_arn).rsplit(":", 1)[-1],
                region=arn_region(_arn),
            )
            return api_response(403, {"error": verdict.message})

    # Bind a JDBC source's credential secret to this namespace before persisting.
    # An ARN not bound to this namespace never reaches the sources table, so
    # neither scan-time discovery nor serve-time query can read it.
    if jdbc_config is not None:
        error = _validate_credential_secret_binding(jdbc_config, namespace_id)
        if error:
            return error

    # A Glue source opting into Redshift execution must name the workgroup that
    # runs its queries — the backend cannot infer which Serverless workgroup to
    # use. Athena (the default) needs no workgroup.
    if glue_config is not None:
        execution_engine = getattr(glue_config, "execution_engine", None)
        engine_value = getattr(execution_engine, "value", execution_engine) or ""
        if str(engine_value).upper() == GlueExecutionEngine.REDSHIFT.value and not getattr(
            glue_config, "redshift_workgroup", None
        ):
            return api_response(
                400,
                {"error": "redshiftWorkgroup is required when executionEngine is REDSHIFT"},
            )

    # A Glue source's catalogId/databaseName decide which data discovery reads,
    # samples through Athena, and self-grants Lake Formation access to. Nothing
    # upstream binds them to the caller: manageSource authorizes against the
    # NAMESPACE, and the Smithy shape only checks their form. Bind them here,
    # before any of it is stored. See coa_sources.database.glue_ownership.
    if glue_config is not None:
        try:
            assert_namespace_may_catalog(
                _get_dao(),
                namespace_id=namespace_id,
                catalog_id=glue_config.catalog_id or "",
                database_name=glue_config.database_name or "",
                region=glue_config.region or _AWS_REGION,
                cross_account_role_arn=getattr(glue_config, "cross_account_role_arn", None),
                # Create has never required the database to exist — it persists the
                # config and the async scan reports a bad target — and a source may
                # legitimately be registered before its database is built. A missing
                # database has no owner to have opted in, so refusing it here would
                # be a 403 telling the caller to tag something that isn't there.
                # Nothing is read at create, and the pipeline re-checks against
                # whatever exists by then, so deferring costs no ground.
                allow_missing_database=True,
            )
        except GlueOwnershipError as exc:
            logger.warning(
                "glue_source_ownership_denied",
                namespace_id=namespace_id,
                database_name=glue_config.database_name,
                catalog_id=glue_config.catalog_id,
            )
            return api_response(403, {"error": str(exc)})

    # Extended together with _CONFIG_MEMBERS, never separately: the trailing `else` makes
    # an unrecognised member a Glue source rather than an error.
    if jdbc_config:
        sub_type = SourceSubType.JDBC_DATABASE
    elif custom_connector_config:
        sub_type = SourceSubType.CUSTOM_CONNECTOR
    elif databricks_config:
        sub_type = SourceSubType.DATABRICKS_SQL_WAREHOUSE
    else:
        sub_type = SourceSubType.GLUE_DATABASE
    source_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    now = _now_iso()

    error = _bind_secret_destination(jdbc_config, namespace_id, source_id=source_id, source_name=name)
    if error:
        return error

    # Everything a Databricks source can be refused for is decided here, before the
    # record exists.
    databricks_validated: _ValidatedDatabricks | None = None
    if databricks_config is not None:
        error, databricks_validated = _validate_databricks_configuration(databricks_config, namespace_id, source_id)
        if error:
            return error

    config_dict = _strip_external_id(supplied[0].to_dict())

    # Lowercase the two Unity Catalog identifiers and write back the NORMALISED ARNs,
    # in the STORED BLOB as well as in the parameter written from it.
    #
    # `information_schema` stores identifiers lowercase and the connector compares against
    # what Databricks reports, so the customer-typed identifiers are lowercased here. The
    # normalised ARNs go back into the blob because the parameter is built from it below.
    databricks_catalog = ""
    databricks_schema = ""
    if databricks_config is not None and databricks_validated is not None:
        databricks_catalog = (config_dict.get("databricksCatalog") or "").lower()
        databricks_schema = (config_dict.get("databaseName") or "").lower()
        config_dict["databricksCatalog"] = databricks_catalog
        config_dict["databaseName"] = databricks_schema
        config_dict["crossAccountRoleArn"] = databricks_validated.role_arn
        config_dict["credentialSecretArn"] = databricks_validated.secret_arn

    # We derive the Athena data-catalog name rather than letting the caller name
    # it: catalog names are account+region-global, so a caller-chosen name would
    # let two sources collide, and under the get-then-create guard the second
    # would bind to the first's connector Lambda. Deriving from the source id
    # guarantees a 1:1 source↔catalog mapping, so teardown removes only this
    # source's catalog.
    #
    # Both sub-types that get a catalog derive its name from the source id, so it is
    # known here — before the catalog exists — which is what lets the ownership claim
    # be written ahead of the resource rather than racing it. Derived once and
    # narrowed, rather than twice: the Athena attributes below are for the
    # custom-connector catalog only, while the claim covers both.
    connector_backed = bool(custom_connector_config or databricks_config)
    provisioned_catalog_name = derive_catalog_name(source_id) if (connector_backed or jdbc_config) else ""
    athena_catalog_name = provisioned_catalog_name if connector_backed else ""

    item: dict[str, Any] = {
        "PK": f"NS#{namespace_id}",
        "SK": f"SRC#{source_id}",
        "sourceId": source_id,
        "namespaceId": namespace_id,
        "name": name,
        "sourceType": SourceType.DATABASE,
        "sourceSubType": sub_type,
        "status": SourceStatus.REGISTERED,
        "currentRunId": run_id,
        "configuration": json.dumps(config_dict),
        # A custom connector's catalog is a top-level Lambda-backed catalog, so it
        # names itself; Glue catalogs resolve from catalogId and JDBC federated
        # catalogs nest under AwsDataCatalog.
        "athenaCatalog": (
            athena_catalog_name
            if connector_backed
            else (_resolve_glue_athena_catalog(glue_config) if glue_config else _DEFAULT_ATHENA_CATALOG)
        ),
        "queryEngine": _resolve_query_engine(glue_config, jdbc_config),
        "region": (glue_config.region if glue_config else _AWS_REGION),
        "queryable": False,
        "tablesDiscovered": 0,
        "tablesApproved": 0,
        "createdAt": now,
        "updatedAt": now,
        "sourceTypeCreatedAt": f"{SourceType.DATABASE.value}#{now}",
    }
    # For native Glue sources the Athena Database is the Glue database name.
    # JDBC federated sources resolve schema per-table, so no single database.
    if glue_config:
        item["athenaDatabase"] = glue_config.database_name
    # A custom-connector source is scoped to exactly one database inside its
    # catalog; record it up front so serve has it even if a scan finds no tables.
    if connector_backed:
        item["athenaDatabase"] = (
            databricks_schema if databricks_config is not None else custom_connector_config.database_name
        )
        # Serve routes on the presence of this attribute.
        item["athenaDataCatalogName"] = athena_catalog_name
    if databricks_config is not None:
        # Required for this sub-type: the namespace-qualifier check builds its
        # schema allowlist from `discoveredSchemas`, so an empty list denies queries.
        item["discoveredSchemas"] = [databricks_schema]
    # Persist the metadata enrichment toggle whenever the caller specifies it;
    # records that omit it fall back to "enabled" in the enrichment handler.
    if db_req.metadata_enrichment_enabled is not None:
        item["metadataEnrichmentEnabled"] = db_req.metadata_enrichment_enabled
    # A Glue source's caller-declared nested catalog is NOT written to
    # `athenaDataCatalogName`: DELETE runs a Lake-Formation-admin teardown against
    # whatever name is stored there, so a caller-supplied value would be a request
    # to tear down a named catalog. `athenaCatalog` carries it for serve.
    #
    # Persist redshiftWorkgroup only for Glue sources executing via Redshift.
    if glue_config and item["queryEngine"] == QueryEngine.REDSHIFT and getattr(glue_config, "redshift_workgroup", None):
        item["redshiftWorkgroup"] = glue_config.redshift_workgroup

    # Ownership-verified marker for a native Glue source in a DISTINCT (non-root)
    # Athena catalog. Serve's `sql_namespace_scope` authorizes the nested catalog
    # only when `assert_namespace_may_catalog` (keyed on `catalogId`) covered it.
    # `athenaCatalog` is taken from a caller-declared `athenaDataCatalogName` when
    # set, a value that check never saw, so the marker is set only when
    # `athenaCatalog` was derived from `catalog_id`. Root `AwsDataCatalog` needs
    # no marker.
    _declared_catalog_name = getattr(glue_config, "athena_data_catalog_name", None) if glue_config else None
    if (
        glue_config
        and item["athenaCatalog"]
        and item["athenaCatalog"] != _DEFAULT_ATHENA_CATALOG
        and not _declared_catalog_name
    ):
        item["athenaCatalogOwnershipVerified"] = True

    try:
        _get_dao().put(item)
    except ClientError:
        logger.exception("ddb_put_failed", source_id=source_id)
        _release_secret_bindings(namespace_id, source_id)
        return api_response(500, {"error": "Internal server error"})
    _reassert_secret_binding(jdbc_config, namespace_id, source_id=source_id, source_name=name)

    # Record which namespace owns the catalog this source is about to be given, so
    # that no OTHER namespace can later name it as a Glue source's catalogId and
    # read this source's data through it. Best-effort by design: an unwritten claim
    # leaves the catalog owned by nobody, which the ownership check refuses for
    # every namespace including this one — the fail-closed direction. It does not
    # affect this source, which reaches its own catalog through its sub-type's
    # config rather than through the claim.
    if provisioned_catalog_name:
        try:
            claim_platform_catalog(
                _get_dao(),
                catalog_name=provisioned_catalog_name,
                namespace_id=namespace_id,
                source_id=source_id,
            )
        except ClientError:
            logger.exception(
                "glue_catalog_claim_failed",
                source_id=source_id,
                catalog_name=provisioned_catalog_name,
            )

    # Register the Athena data catalog for a connector-backed source.
    #
    # AFTER the DynamoDB put, deliberately: every delete path keys off the source
    # record, so a catalog registered first would be orphaned with nothing able to
    # find it. The worst case this way is a recorded source with no catalog, which
    # the rollback removes and a retry re-creates.
    #
    # At onboarding rather than in the scan pipeline, because discovery for this
    # sub-type runs Athena SQL against the catalog.
    if connector_backed:
        try:
            register_lambda_catalog(
                catalog_name=athena_catalog_name,
                connector_function_arn=(
                    databricks_validated.connector_function_arn
                    if databricks_validated is not None
                    else custom_connector_config.connector_function_arn
                ),
                # A Databricks catalog is bound to the ONE connector this deployment
                # operates, so `register_lambda_catalog`'s ownership check — catalog type
                # plus the set of handler ARNs — is trivially true for every such catalog,
                # and a real collision would return False ("a retried create") instead of
                # raising. Requiring ABSENCE restores the discrimination the shared ARN
                # removed; delete verifies the `coa:sourceId` tag instead.
                #
                # CUSTOM_CONNECTOR keeps the ARN comparison: its ARN is per-source, so it
                # still discriminates, and its retried creates must keep converging.
                require_absent=databricks_config is not None,
                source_id=source_id if databricks_config is not None else "",
            )
        except AthenaCatalogError as exc:
            logger.exception(
                "athena_data_catalog_registration_failed",
                source_id=source_id,
                catalog_name=athena_catalog_name,
            )
            # A read timeout after Athena committed the create is
            # indistinguishable from a failure, so the catalog may exist. The
            # source row is about to go away and it is the only handle on that
            # name, so delete the catalog before dropping the row — otherwise it
            # is orphaned with nothing able to find it again.
            #
            # NOT on a conflict: that catalog demonstrably belongs to something
            # else, and deleting it would destroy a resource we did not create.
            if not isinstance(exc, AthenaCatalogConflictError):
                with contextlib.suppress(AthenaCatalogError):
                    delete_lambda_catalog(catalog_name=athena_catalog_name)
            _rollback_unscanned_source(
                namespace_id,
                source_id,
                provisioned_catalog_name,
            )
            return api_response(
                500,
                {"error": "Failed to register the Athena data catalog for the connector. Please retry."},
            )

    # The connector's per-source configuration: how it learns which workspace and
    # credential the catalog it was invoked under stands for.
    #
    # LAST of the create's side effects because it is the only one whose absence is
    # harmless: a catalog with no parameter fails every request loudly, whereas a
    # parameter with no catalog answers nothing and still points at a credential.
    databricks_parameter_name = ""
    if databricks_config is not None:
        try:
            databricks_parameter_name = write_config_parameter(
                catalog_name=athena_catalog_name,
                config=DatabricksConnectorConfig(
                    source_id=source_id,
                    # The REQUESTING namespace, written server-side: the connector derives
                    # its assume's ExternalId from this value.
                    namespace_id=namespace_id,
                    # The Java connector derives its own by the same rule and refuses a
                    # parameter that disagrees, so the two change together.
                    deployment_id=deployment_id(),
                    workspace_hostname=config_dict["workspaceHostname"],
                    http_path=config_dict["httpPath"],
                    databricks_catalog=databricks_catalog,
                    database_name=databricks_schema,
                    credential_secret_arn=config_dict["credentialSecretArn"],
                    cross_account_role_arn=config_dict["crossAccountRoleArn"],
                ),
            )
        except DatabricksConfigError as exc:
            logger.exception(
                "databricks_config_parameter_write_failed",
                source_id=source_id,
                catalog_name=athena_catalog_name,
            )
            with contextlib.suppress(AthenaCatalogError):
                delete_lambda_catalog(catalog_name=athena_catalog_name)
            # A collision means this create wrote nothing; do not delete the other source's parameter.
            collided = isinstance(exc, DatabricksConfigExistsError)
            # `PutParameter` can commit and then time out, leaving a parameter holding
            # the role and secret ARNs that nothing else would remove.
            rollback_parameter_name = ""
            if not collided:
                with contextlib.suppress(DatabricksConfigError):
                    rollback_parameter_name = config_parameter_name(athena_catalog_name)
            _rollback_unscanned_source(
                namespace_id,
                source_id,
                provisioned_catalog_name,
                parameter_name=rollback_parameter_name,
            )
            if collided:
                message = (
                    "A connector configuration already exists for this source's catalog name; "
                    "the source was not created."
                )
            else:
                message = "Failed to write the connector configuration. Please retry."
            return api_response(500, {"error": message})

    # Increment the namespace sourceCount. Best-effort: counter drift
    # is undesirable but must never block source creation.
    adjust_namespace_source_count(namespace_id, SourceType.DATABASE, 1)

    # Write initial scan job record — SK is the ISO timestamp (used as scanJobSK in SFN)
    scan_job_sk = now
    try:
        _get_scan_dao().put(
            {
                "PK": f"SRC#{source_id}",
                "SK": scan_job_sk,
                "sourceId": source_id,
                "namespaceId": namespace_id,
                "namespaceLanguage": namespace_language,
                "status": "IN_PROGRESS",
                "scanType": "full",
                "triggerType": ScanTrigger.INITIAL,
                "startedAt": now,
                "createdAt": now,
            }
        )
    except ClientError:
        logger.exception("ddb_put_scan_job_failed", source_id=source_id)

    # Enqueue to database scan queue — include scanJobPK/scanJobSK so the state machine
    # can update the correct source-scan-jobs record (PK=SRC#{sourceId}, SK=scanJobSK).
    # scanJobId uses a fresh UUID (matching old logic) so each execution has a unique name.
    if _SCAN_QUEUE_URL:
        try:
            _get_sqs().send_message(
                QueueUrl=_SCAN_QUEUE_URL,
                MessageBody=json.dumps(
                    {
                        "datasourceId": f"DS#{source_id}",
                        "sourceId": source_id,
                        "runId": run_id,
                        "scanJobId": f"SCAN#{str(uuid.uuid4())}",
                        "scanJobPK": f"SRC#{source_id}",
                        "scanJobSK": scan_job_sk,
                        "namespaceId": namespace_id,
                        "namespaceLanguage": namespace_language,
                        "scanType": "full",
                    }
                ),
            )
        except ClientError:
            # The scan never started, so the source must not be left orphaned
            # (a REGISTERED source that never scans) or mislabeled SCAN_FAILED
            # (which implies a scan ran and failed). Roll back the partial create
            # so DDB state matches the 500 the client receives and a retry is clean.
            logger.exception("sqs_send_failed", source_id=source_id)
            with contextlib.suppress(ClientError):
                _get_scan_dao().delete({"PK": f"SRC#{source_id}", "SK": scan_job_sk})
            # The catalog is registered by now, and the source row is about to go
            # away — which is what every delete path keys off — so remove it here
            # or it is orphaned for good. Best-effort: a failure is logged and the
            # 500 still returned, because failing the rollback must not turn a
            # retryable create failure into an unretryable one.
            if connector_backed:
                try:
                    delete_lambda_catalog(catalog_name=athena_catalog_name)
                except AthenaCatalogError:
                    logger.exception(
                        "rollback_athena_data_catalog_delete_failed",
                        source_id=source_id,
                        catalog_name=athena_catalog_name,
                    )
            source_deleted = _rollback_unscanned_source(
                namespace_id,
                source_id,
                provisioned_catalog_name,
                parameter_name=databricks_parameter_name,
            )
            # Only adjust the counter if the source row was actually removed, else
            # we'd drift the count. adjust_* is itself best-effort, so the 500 below
            # is always returned.
            if source_deleted:
                adjust_namespace_source_count(namespace_id, SourceType.DATABASE, -1)
            return api_response(
                500,
                {"error": "Failed to create source. Please retry."},
            )

    logger.info("database_source_created", source_id=source_id, namespace_id=namespace_id)
    return api_response(
        202,
        {
            "sourceId": source_id,
            "status": SourceStatus.REGISTERED,
            "scanJobId": scan_job_sk,
            "createdAt": iso_to_epoch(now),
        },
    )


def _read_rescan_backup(source_id: str) -> dict[str, Any] | None:
    """Load a source's re-scan backup blob, or ``None`` when there is none.

    ``None`` means the object genuinely does not exist, which is the normal state
    for a source with no open re-scan. Every other failure — throttling, denied
    permission, a corrupt or truncated object — is raised, so callers surface it
    rather than rendering a page that quietly claims nothing changed.

    That distinction is the point. Treating a failed read as "nothing to report"
    hid pending deletions from the review page while approve still deleted them
    (the worker reads this same blob itself), so a steward could approve removals
    they were never shown. Failing loudly is the safe direction here.
    """
    try:
        raw = read_file_bytes(get_s3_client(), _BUCKET_NAME, backup_s3_key(source_id))
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in S3_ABSENT_CODES:
            return None
        raise
    return json.loads(raw)


def _removed_sets(namespace_id: str, source_id: str) -> tuple[set[str], dict[str, set[str]], set[str]]:
    """Removed/added tables + removed columns for a re-scan under review, from S3.

    Returns ``(removed_table_ids, removed_columns_by_table, added_table_ids)`` so
    the list/get handlers can flag ``pendingDeletion`` (removed) and ``added``
    (net-new) off a single backup read. Non-empty ONLY when the source is in
    RESCAN_REVIEW — a stale backup from a prior re-scan must not flag an approved
    source.

    Empty means there is genuinely nothing flagged. A failed backup read is NOT
    reported as empty — it propagates, because a page that hides pending
    deletions is worse than an error (see ``_read_rescan_backup``).
    """
    empty: tuple[set[str], dict[str, set[str]], set[str]] = (set(), {}, set())
    if not _BUCKET_NAME:
        return empty
    try:
        item = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"}, projection=["status"])
    except ClientError:
        logger.exception("removed_sets_status_read_failed", source_id=source_id)
        return empty
    if not item or item.get("status") != SourceStatus.RESCAN_REVIEW:
        return empty
    blob = _read_rescan_backup(source_id)
    if blob is None:
        logger.info("removed_sets_backup_absent", source_id=source_id)
        return empty
    removed_tables = set(blob.get("removed_tables") or [])
    removed_columns = {tid: set(cols) for tid, cols in (blob.get("removed_columns") or {}).items()}
    added_tables = set(blob.get("added_tables") or [])
    return removed_tables, removed_columns, added_tables


def _effective_review_status(stored: str | None, *, pending_deletion: bool) -> str | None:
    """Review status to report for a table/column, accounting for pending deletion.

    A re-scan-dropped table or column is retained (not deleted until the steward
    approves the removal) and keeps its stored review status — often APPROVED — so
    it would read "Approved" and be missed by the pending-review filter. Report it
    as PENDING_REVIEW instead, so it surfaces for the steward to decide
    delete-vs-Keep. A stored REJECTED status is preserved (mirrors the re-scan
    merge's status rules). Otherwise the stored value passes through unchanged
    (``None`` stays ``None`` so callers keep their own default). Derived at read
    time only — the stored asset is never mutated, so a reject still reverts by
    doing nothing.

    Pending deletion is reported as PENDING_REVIEW rather than a new status,
    because a fourth ReviewStatus member would break clients that switch on the
    enum; the ``pendingDeletion`` flag carries what is unsettled.
    """
    from coa_control_plane_server.models.review_status import ReviewStatus

    if pending_deletion and stored != ReviewStatus.REJECTED:
        return ReviewStatus.PENDING_REVIEW
    return stored


def _rescan_table_diff(namespace_id: str, source_id: str, table_id: str, current: Table) -> dict[str, Any] | None:
    """Old-vs-new field breakdown for a modified table under re-scan review.

    Reconstructs the pre-rescan (last-approved) form of the table from the S3
    backup and diffs it against the freshly-merged ``current`` asset, reusing the
    same pure ``diff_tables`` rules the discovery merge used — so a Data Steward
    sees exactly what changed before approving. Columns the source dropped are
    folded in from the backup's ``removed_columns`` because ``diff_tables`` cannot
    see them: the merge keeps a removed column in the live asset (tagged
    pendingDeletion), so it is present on both sides of the diff. Returns None (no
    before/after) unless the source is in RESCAN_REVIEW, this table has a stored
    pre-image (only *modified* tables do), and there is at least one change to
    show (a table field, a diffed column, or a backed-up removed column).
    Degrades to None on any read/parse error — a missing panel beats a 500.
    """
    from coa_common.datazone_forms import deserialize_form
    from coa_control_plane_server.models.rescan_column_change import RescanColumnChange
    from coa_control_plane_server.models.rescan_field_change import RescanFieldChange
    from coa_control_plane_server.models.rescan_table_diff import RescanTableDiff

    from coa_sources.database.rescan import FieldChange, diff_tables

    if not _BUCKET_NAME:
        return None
    try:
        item = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"}, projection=["status"])
    except ClientError:
        logger.exception("rescan_diff_status_read_failed", source_id=source_id)
        return None
    if not item or item.get("status") != SourceStatus.RESCAN_REVIEW:
        return None
    blob = _read_rescan_backup(source_id)
    if blob is None:
        logger.info("rescan_diff_backup_absent", source_id=source_id)
        return None
    payload = (blob.get("modified_backup") or {}).get(table_id)
    if not payload:
        return None  # added / removed / unchanged tables carry no pre-image
    try:
        old = deserialize_form(payload, data_source_id=source_id)
    except Exception:
        logger.warning("rescan_diff_deserialize_failed", source_id=source_id, table_id=table_id)
        return None

    diff = diff_tables([old], [current])
    change = diff.modified[0] if diff.modified else None

    def _fc(fc: FieldChange) -> dict[str, Any]:
        return RescanFieldChange(
            var_field=fc.field, kind=fc.kind.value, old=fc.old or None, new=fc.new or None
        ).to_dict()

    table_fields = [_fc(fc) for fc in change.table_fields] if change else []
    columns = (
        [
            RescanColumnChange(name=cc.name, status=cc.status, fields=[_fc(fc) for fc in cc.fields] or None).to_dict()
            for cc in change.columns
        ]
        if change
        else []
    )

    # Fold in columns the source dropped. ``diff_tables`` structurally can't see
    # them: the discovery merge RETAINS a removed column in the live ``current``
    # asset (tagged pendingDeletion so the steward can "Keep" it), so the column
    # is present on BOTH sides of the diff and never registers as a removal. The
    # backup's ``removed_columns`` is the authoritative record of what the source
    # dropped — add each as a status="removed" entry the diff missed, skipping any
    # already surfaced (e.g. if the current asset did not retain it).
    removed = (blob.get("removed_columns") or {}).get(table_id) or []
    already = {c["name"] for c in columns}
    for col_name in removed:
        if col_name not in already:
            columns.append(RescanColumnChange(name=col_name, status="removed", fields=None).to_dict())

    # Render whenever there is anything to show. A dropped-columns-only re-scan has
    # no table_fields and an empty diff, yet must still surface the removals.
    if not table_fields and not columns:
        return None

    return RescanTableDiff(
        tableFields=table_fields or None,
        columns=columns or None,
    ).to_dict()


def _scl_form_content(forms_data: list[dict[str, Any]] | None) -> str | None:
    """Content string of the SCL table form in *forms_data*, or ``None``.

    ``None`` covers every shape that carries no usable payload: no forms list at
    all, a list with no SCL form, and an SCL form whose ``content`` key is
    absent, ``null`` or empty. Collapsing those into one answer is what lets the
    caller probe usability at CONTENT level rather than list level — DataZone
    ``Search`` with ``additionalAttributes=["FORMS"]`` can return a *non-empty*
    ``formsOutput`` whose matching form has no content, and a list-level probe
    calls that usable, then dies on ``json.loads(form["content"])``
    (``KeyError``/``TypeError``, neither caught by the JSON except) — a 500 for
    the whole page instead of a per-asset skip.
    """
    from coa_common.datazone_forms import FORM_TYPE_NAME

    for form in forms_data or []:
        if form.get("formName") == FORM_TYPE_NAME:
            return form.get("content") or None
    return None


def _find_table_asset(
    client: SMUSClient,
    project_id: str,
    source_id: str,
    table_id: str,
) -> AssetResult | None:
    """Find one table, tolerating temporary disagreement between search indexes.

    The exact-name lookup restricts DataZone search to the name attribute,
    while list-tables uses the normal search index. Immediately after asset
    creation, the latter can expose a table before the former does. On an
    exact-name miss, issue one unrestricted search for the full asset name and
    verify candidates by exact equality.

    The fallback deliberately does not paginate: synchronous review and
    key-validation requests can resolve several assets, so each miss must cost
    at most one additional DataZone call rather than multiplying a source-wide
    page budget.
    """
    ds_key = f"DS#{source_id}"
    asset_name = f"{ds_key}:{table_id}"
    asset = client.find_asset_by_name(project_id=project_id, name=asset_name)
    if asset is not None:
        return asset

    result = client.search_assets(
        project_id=project_id,
        search_text=asset_name,
        max_results=50,
        next_token=None,
    )
    for candidate in result.items:
        if candidate.name == asset_name:
            logger.info(
                "table_asset_source_search_fallback_recovered",
                source_id=source_id,
                table_id=table_id,
                asset_id=candidate.asset_id,
            )
            return candidate

    logger.info(
        "table_asset_source_search_fallback_missed",
        source_id=source_id,
        table_id=table_id,
        additional_results_available=bool(result.next_token),
    )
    return None


def _is_search_validation_error(exc: BaseException) -> bool:
    """True if ``exc`` (or the client error it wraps) is the catalog refusing the request as invalid.

    Matches the ``ValidationException`` code and, for any other code, a plain
    400 status: throttling, access and not-found refusals carry their own
    statuses, so a 400 can only be a malformed request.
    """
    cause = exc if isinstance(exc, ClientError) else exc.__cause__
    if not isinstance(cause, ClientError):
        return False
    if cause.response.get("Error", {}).get("Code") == "ValidationException":
        return True
    return cause.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 400


# Names the range the route actually accepts (1-1000, values above 50 reduced to
# 50), not the model's 1-50, so a caller is not told that 60 is invalid when it works.
_MSG_LIST_SOURCE_TABLES_MAX_RESULTS = (
    f"maxResults must be between 1 and {LIST_SOURCE_TABLES_LEGACY_MAX_RESULTS}; "
    f"values above {LIST_SOURCE_TABLES_MAX_RESULTS} return at most {LIST_SOURCE_TABLES_MAX_RESULTS} tables"
)


def _source_uses_athena_federation(namespace_id: str, source_id: str) -> bool:
    """True when the source serves queries through Athena federation.

    Only JDBC sources whose resolved ``queryEngine`` is ``ATHENA`` (Snowflake,
    Oracle, and the other engines without a direct driver, see
    ``_resolve_query_engine``) route through the federation connectors that
    cannot address non-ASCII or punctuated identifiers. Direct-driver JDBC
    engines quote identifiers themselves, and Glue-native tables are addressed
    through Athena's own catalog, so neither is flagged.
    """
    try:
        item = _get_dao().get(
            {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
            projection=["sourceSubType", "queryEngine"],
        )
    except (ClientError, BotoCoreError):
        # Display enrichment only: a failed read must not break the table
        # view, so degrade to "no warning".
        logger.warning("federation_probe_failed", source_id=source_id, exc_info=True)
        return False
    if not item or item.get("sourceSubType") != SourceSubType.JDBC_DATABASE:
        return False
    # A JDBC row with no queryEngine is served through Athena (serve defaults a
    # missing value to ATHENA in governed_model/sources.py), so flag it too.
    query_engine = item.get("queryEngine")
    return query_engine is None or query_engine == QueryEngine.ATHENA


def _federation_query_warning(table_name: str, column_names: list[str]) -> str | None:
    """Warning for a table whose name or a column is not federation-addressable.

    Returns ``None`` when the table and every column are addressable. Callers
    apply it only to Athena-federated sources.
    """
    if table_name and not athena_federation_addressable(table_name):
        return (
            "This table cannot be queried. Its name contains characters this "
            "source's query engine (Athena federation) cannot address. Discovery "
            "and review still work, but queries that reference it will fail."
        )
    bad_columns = [c for c in column_names if c and not athena_federation_addressable(c)]
    if not bad_columns:
        return None
    shown = ", ".join(bad_columns[:5])
    more = f" (and {len(bad_columns) - 5} more)" if len(bad_columns) > 5 else ""
    return (
        f"Some columns cannot be queried through this source's query engine "
        f"(Athena federation): {shown}{more}. Queries that reference them will fail."
    )


def _handle_list_tables(event: dict[str, Any], namespace_id: str, source_id: str) -> dict[str, Any]:
    """GET /namespaces/{namespaceId}/sources/{sourceId}/tables."""
    from coa_common.datazone_forms import FORM_TYPE_NAME
    from coa_control_plane_server.models.review_status import ReviewStatus
    from coa_control_plane_server.models.table_summary import TableSummary

    if not _SMUS_DOMAIN_ID:
        return api_response(500, {"error": "SMUS_DOMAIN_ID not configured"})

    qs = event.get("queryStringParameters") or {}
    review_status_filter = qs.get("reviewStatus")
    next_token = qs.get("nextToken")
    token_error = pagination_token_error(next_token)
    if token_error:
        return api_response(400, {"error": token_error})
    try:
        max_results = int(qs.get("maxResults", str(LIST_SOURCE_TABLES_MAX_RESULTS)))
    except (ValueError, TypeError):
        return api_response(400, {"error": "maxResults must be a valid integer"})
    # The model bound is 1-50 (the DataZone Search page limit). 51-1000 was valid
    # under the earlier bound, so it is still reduced to 50 rather than rejected.
    if not 1 <= max_results <= LIST_SOURCE_TABLES_LEGACY_MAX_RESULTS:
        return api_response(400, {"error": _MSG_LIST_SOURCE_TABLES_MAX_RESULTS})
    max_results = min(max_results, LIST_SOURCE_TABLES_MAX_RESULTS)

    if review_status_filter:
        try:
            ReviewStatus(review_status_filter)
        except ValueError:
            allowed = ", ".join(s.value for s in ReviewStatus)
            return api_response(400, {"error": f"reviewStatus must be one of: {allowed}"})

    project_id = _resolve_project_id(namespace_id)
    if not project_id:
        return api_response(404, {"error": f"Namespace {namespace_id} not found"})

    client = _get_smus_client()
    removed_tables, removed_columns, added_tables = _removed_sets(namespace_id, source_id)
    # The engine probe is a DynamoDB read; run it at most once, and only when
    # some name is actually unaddressable, so clean sources pay nothing.
    federated: bool | None = None
    ds_key = f"DS#{source_id}"
    try:
        result = client.search_assets(
            project_id=project_id,
            search_text=ds_key,
            max_results=max_results,
            next_token=next_token,
            include_forms=True,
        )
    except Exception as exc:
        # The token is the catalog search's own opaque cursor, passed through
        # unchanged, so it cannot be checked here. Every other search parameter
        # is built by this route, so a request the search rejects as invalid
        # while carrying a caller token was rejected for that token.
        if next_token and _is_search_validation_error(exc):
            return api_response(400, {"error": "Invalid nextToken"})
        logger.exception("list_tables_search_failed", source_id=source_id, project_id=project_id)
        return api_response(500, {"error": "Failed to search tables"})

    items: list[dict[str, Any]] = []
    skipped_assets: int = 0
    fallback_count: int = 0
    for asset in result.items:
        if not asset.name.startswith(f"{ds_key}:"):
            continue

        # Prefer inline forms from search; fall back to get_asset_forms per-asset
        # when the inline payload carries no usable SCL form content. The probe is
        # deliberately at content level (see _scl_form_content): a non-empty
        # forms_output whose SCL form has null/absent content is exactly the
        # empty-form-content case this fallback exists for, so treating it as
        # usable would both 500 the page and silently drop the table.
        content = _scl_form_content(asset.forms_output)
        if content is None:
            fallback_count += 1
            logger.info(
                "list_tables_forms_fallback",
                source_id=source_id,
                asset_id=asset.asset_id,
                asset_name=asset.name,
            )
            try:
                detail = client.get_asset_forms(asset_id=asset.asset_id)
                content = _scl_form_content(detail.get("formsOutput"))
            except Exception:
                skipped_assets += 1
                logger.warning(
                    "list_tables_asset_forms_failed",
                    source_id=source_id,
                    asset_id=asset.asset_id,
                    asset_name=asset.name,
                    exc_info=True,
                )
                continue

        if content is None:
            skipped_assets += 1
            logger.warning(
                "list_tables_asset_forms_failed",
                source_id=source_id,
                asset_id=asset.asset_id,
                asset_name=asset.name,
            )
            continue

        try:
            payload = json.loads(content)
        except (json.JSONDecodeError, ValueError):
            skipped_assets += 1
            logger.warning(
                "list_tables_form_parse_failed",
                source_id=source_id,
                asset_id=asset.asset_id,
                asset_name=asset.name,
                form_name=FORM_TYPE_NAME,
            )
            continue
        table_id = f"{payload.get('databaseName', '')}.{payload.get('tableName', '')}"
        cols_field = payload.get("columns", "[]")
        try:
            columns_raw = json.loads(cols_field) if isinstance(cols_field, str) else (cols_field or [])
        except (json.JSONDecodeError, ValueError):
            skipped_assets += 1
            logger.warning(
                "list_tables_columns_parse_failed",
                source_id=source_id,
                asset_id=asset.asset_id,
                asset_name=asset.name,
                table_id=table_id,
            )
            continue
        # A re-scan RETAINS a dropped column in the merged asset (tagged
        # pending-deletion) so the steward can Keep it, so the merged
        # columns list is the honest total. A column slated for deletion is
        # not "approved" even if its stored review_status still says so.
        removed_for_table = removed_columns.get(table_id, set())
        columns_approved = sum(
            1
            for c in columns_raw
            if isinstance(c, dict)
            and c.get("business_metadata", {}).get("review_status") == ReviewStatus.APPROVED
            and c.get("name") not in removed_for_table
        )
        columns_pending_deletion = sum(
            1 for c in columns_raw if isinstance(c, dict) and c.get("name") in removed_for_table
        )
        # Cross-source inference from a later-onboarded source can propose new
        # relationships on this table AFTER the source was approved. Bulk approve
        # doesn't re-enter APPROVED, so those PENDING FKs would be invisible
        # without a per-table drill-in. Surface a count so the UI can badge the
        # table; the steward reviews per-relationship (PATCH /keys) or clicks
        # per-table Approve to settle them.
        fks_field = payload.get("foreignKeys", "[]")
        try:
            fks_raw = json.loads(fks_field) if isinstance(fks_field, str) else (fks_field or [])
        except (json.JSONDecodeError, ValueError):
            fks_raw = []
        pending_relationships = sum(
            1 for fk in fks_raw if isinstance(fk, dict) and fk.get("review_status") == ReviewStatus.PENDING_REVIEW
        )
        query_warning = _federation_query_warning(
            payload.get("tableName", ""),
            [c.get("name", "") for c in columns_raw if isinstance(c, dict)],
        )
        if query_warning is not None:
            if federated is None:
                federated = _source_uses_athena_federation(namespace_id, source_id)
            if not federated:
                query_warning = None
        summary = TableSummary(
            table_id=table_id,
            name=payload.get("tableName", ""),
            database=payload.get("databaseName", ""),
            columnCount=len(columns_raw),
            columnsApproved=columns_approved,
            columnsPendingDeletion=columns_pending_deletion or None,
            pendingRelationships=pending_relationships or None,
            # A fully-removed table is retained (deleted only on approve) with
            # its old status (often APPROVED); report it as PENDING_REVIEW so it
            # shows in the pending filter/count. A column-losing table already
            # reads PENDING_REVIEW (the merge reset it).
            review_status=_effective_review_status(
                payload.get("reviewStatus"), pending_deletion=table_id in removed_tables
            )
            or ReviewStatus.PENDING_REVIEW,
            enrichmentSource=payload.get("enrichmentSource"),
            pendingDeletion=(table_id in removed_tables) or None,
            added=(table_id in added_tables) or None,
            queryWarning=query_warning,
        )
        if review_status_filter and summary.review_status != review_status_filter:
            continue
        items.append(summary.to_dict())

    if fallback_count > 0:
        logger.info(
            "list_tables_forms_fallback_summary",
            source_id=source_id,
            fallback_count=fallback_count,
            total_assets=len(result.items),
        )

    response: dict[str, Any] = {"items": items}
    if skipped_assets > 0:
        response["skippedAssets"] = skipped_assets
    if result.next_token:
        response["nextToken"] = result.next_token
    return api_response(200, response)


def _handle_get_table(namespace_id: str, source_id: str, table_id: str) -> dict[str, Any]:
    """GET /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}."""
    from coa_common.datazone_forms import FORM_TYPE_NAME, deserialize_form
    from coa_control_plane_server.models.business_metadata_output import BusinessMetadataOutput
    from coa_control_plane_server.models.column_metadata import ColumnMetadata
    from coa_control_plane_server.models.foreign_key_output import ForeignKeyOutput
    from coa_control_plane_server.models.primary_key_output import PrimaryKeyOutput
    from coa_control_plane_server.models.review_status import ReviewStatus as RS
    from coa_control_plane_server.models.technical_metadata_output import TechnicalMetadataOutput

    if not _SMUS_DOMAIN_ID:
        return api_response(500, {"error": "SMUS_DOMAIN_ID not configured"})

    project_id = _resolve_project_id(namespace_id)
    if not project_id:
        return api_response(404, {"error": f"Namespace {namespace_id} not found"})

    client = _get_smus_client()
    removed_tables, removed_columns, added_tables = _removed_sets(namespace_id, source_id)
    try:
        asset = _find_table_asset(client, project_id, source_id, table_id)
    except Exception:
        logger.exception("get_table_search_failed", source_id=source_id, table_id=table_id)
        return api_response(500, {"error": "Failed to search for table"})

    if asset is None:
        return api_response(404, {"error": f"Table {table_id} not found"})

    try:
        detail = client.get_asset_forms(asset_id=asset.asset_id)
    except Exception:
        logger.exception("get_table_forms_failed", source_id=source_id, table_id=table_id)
        return api_response(500, {"error": "Failed to retrieve table metadata"})

    for form in detail.get("formsOutput", []):
        if form.get("formName") != FORM_TYPE_NAME:
            continue
        try:
            payload = json.loads(form["content"])
            table = deserialize_form(payload, data_source_id=source_id)
        except Exception:
            logger.exception("get_table_deserialize_failed", source_id=source_id)
            return api_response(500, {"error": "Failed to parse table metadata"})

        biz = table.business_metadata
        # A re-scan-dropped table is retained (deleted only on approve) with its
        # stored status; report the table AND its columns as PENDING_REVIEW so a
        # dropped table is never shown as still-Approved.
        table_removed = table_id in removed_tables
        pk = None
        if table.primary_key and table.primary_key.columns:
            pk = PrimaryKeyOutput(
                columns=table.primary_key.columns,
                source=table.primary_key.source or None,
                confidence=table.primary_key.confidence or None,
            ).to_dict()
        fks = [
            ForeignKeyOutput(
                column=fk.column,
                targetTable=fk.target_table,
                targetColumn=fk.target_column or None,
                source=fk.source or None,
                confidence=fk.confidence or None,
                reviewStatus=fk.review_status or None,
                targetDatasourceId=fk.target_datasource_id or None,
                provenance=fk.provenance or None,
            ).to_dict()
            for fk in table.foreign_keys
        ] or None
        columns = []
        for col in table.columns:
            col_removed = col.name in removed_columns.get(table_id, set())
            col_biz = None
            if col.business_metadata:
                col_biz = BusinessMetadataOutput(
                    description=col.business_metadata.description or None,
                    synonyms=col.business_metadata.synonyms or None,
                    glossaryTerms=col.business_metadata.glossary_terms or None,
                    tags=col.business_metadata.tags or None,
                    enrichmentSource=col.business_metadata.enrichment_source or None,
                    # A pending-deletion column — or any column of a dropped
                    # table — reads as PENDING_REVIEW (see _effective_review_status)
                    # so it isn't shown as still-Approved.
                    reviewStatus=_effective_review_status(
                        col.business_metadata.review_status,
                        pending_deletion=col_removed or table_removed,
                    )
                    or None,
                    confidence=col.business_metadata.confidence or None,
                ).to_dict()
            columns.append(
                ColumnMetadata(
                    name=col.name,
                    data_type=col.data_type,
                    nullable=col.nullable,
                    isPartitionKey=col.is_partition_key or None,
                    description=col.business_metadata.description or None,
                    businessMetadata=col_biz,
                    distinctValues=col.distinct_values or None,
                    pendingDeletion=col_removed or None,
                ).to_dict()
            )
        tech = TechnicalMetadataOutput(
            columnCount=table.technical_metadata.column_count or None,
            partitionKeys=table.technical_metadata.partition_keys or None,
            format=table.technical_metadata.format or None,
            location=table.technical_metadata.location or None,
        ).to_dict()
        rescan_diff = _rescan_table_diff(namespace_id, source_id, table_id, table)
        # A re-scan-discovered new table has no old-vs-new diff; the UI shows a
        # "new table" note instead of the before/after panel.
        table_added = table_id in added_tables
        effective_status = _effective_review_status(biz.review_status, pending_deletion=table_removed)
        query_warning = _federation_query_warning(table.name, [c.name for c in table.columns])
        if query_warning is not None and not _source_uses_athena_federation(namespace_id, source_id):
            query_warning = None
        return api_response(
            200,
            {
                "tableId": table.table_id,
                "name": table.name,
                "database": table.database,
                "reviewStatus": effective_status or RS.PENDING_REVIEW,
                "businessMetadata": BusinessMetadataOutput(
                    description=biz.description or None,
                    synonyms=biz.synonyms or None,
                    glossaryTerms=biz.glossary_terms or None,
                    tags=biz.tags or None,
                    enrichmentSource=biz.enrichment_source or None,
                    reviewStatus=effective_status or None,
                ).to_dict(),
                "primaryKey": pk,
                "foreignKeys": fks,
                "columns": columns,
                "technicalMetadata": tech,
                "pendingDeletion": table_removed or None,
                "rescanDiff": rescan_diff,
                "added": table_added or None,
                "queryWarning": query_warning,
            },
        )

    return api_response(404, {"error": f"Table {table_id} not found"})


# REVIEW: single-asset endpoints. Approving a table cascades to its PENDING
# columns (never overriding REJECTED); rejecting sets all non-REJECTED columns to
# REJECTED. Edit endpoints never change reviewStatus. A review that changes
# nothing writes no DataZone revision and leaves the counter alone.


def _smus_or_500() -> tuple[SMUSClient | None, dict[str, Any] | None]:
    """Build the SMUS client or return a 500 if domain not configured."""
    if not _SMUS_DOMAIN_ID:
        return None, api_response(500, {"error": "SMUS_DOMAIN_ID not configured"})
    return _get_smus_client(), None


def _project_or_404(namespace_id: str) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve namespace → DataZone project ID, or return 404."""
    project_id = _resolve_project_id(namespace_id)
    if not project_id:
        return None, api_response(404, {"error": f"Namespace {namespace_id} not found"})
    return project_id, None


def _load_single_asset(
    client: SMUSClient,
    project_id: str,
    source_id: str,
    table_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Search-and-load a single table asset by exact name match.

    The normal path performs an exact-name search followed by
    ``get_asset_forms``. If the exact-name index lags, the lookup performs one
    additional unrestricted search for the full asset name before loading
    forms or returning 404. Returns ``(asset_dict, None)`` or
    ``(None, error_response)``.
    """
    try:
        asset = _find_table_asset(client, project_id, source_id, table_id)
    except Exception:
        logger.exception("load_single_asset_search_failed", source_id=source_id, table_id=table_id)
        return None, api_response(500, {"error": "Failed to load table from catalog"})

    if asset is None:
        return None, api_response(404, {"error": f"Table '{table_id}' not found"})

    return _load_asset_metadata(client, source_id, table_id, asset)


def _load_asset_metadata(
    client: SMUSClient,
    source_id: str,
    table_id: str,
    asset: AssetResult,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Load and deserialize a table when its exact catalog asset is known."""
    from coa_common.datazone_forms import FORM_TYPE_NAME, deserialize_form

    try:
        detail = client.get_asset_forms(asset_id=asset.asset_id)
    except Exception:
        logger.exception("load_single_asset_forms_failed", source_id=source_id, table_id=table_id)
        return None, api_response(500, {"error": "Failed to retrieve table metadata"})

    for form in detail.get("formsOutput", []):
        if form.get("formName") != FORM_TYPE_NAME:
            continue
        try:
            payload = json.loads(form["content"])
            table = deserialize_form(payload, data_source_id=source_id)
        except Exception:
            logger.exception("load_single_asset_deserialize_failed", source_id=source_id, table_id=table_id)
            return None, api_response(500, {"error": "Failed to parse table metadata"})
        return {"asset_id": asset.asset_id, "asset_name": asset.name, "table": table}, None

    return None, api_response(500, {"error": "Asset is missing CoaTableMetadata form"})


def _find_source_table_assets_by_name(
    client: SMUSClient,
    project_id: str,
    source_id: str,
    table_name: str,
    schemas: list[str],
) -> tuple[dict[str, AssetResult] | None, dict[str, Any] | None]:
    """Return source-local assets matching one bare table name.

    Foreign-key targets are source-local: the request carries no target source
    identifier, and persisting a reference outside this source would make the
    relationship impossible to validate or resolve later. The source record's
    discovered schema list is the complete namespace for its canonical
    ``schema.table`` IDs, so probe each possible full asset name. Each schema
    costs one exact-name lookup and, only while that index lags, one bounded
    non-paginated fallback search. The worst case is therefore two DataZone
    calls per schema; probing stops as soon as a second match proves ambiguity.
    This preserves completeness without catalog-wide pagination and retains the
    matched asset for metadata loading.
    """
    if not schemas:
        logger.warning("find_fk_target_tables_missing_schema_index", source_id=source_id, project_id=project_id)
        return None, api_response(500, {"error": "Source schema index is unavailable"})

    matching_assets: dict[str, AssetResult] = {}
    try:
        for schema in sorted(set(schemas)):
            table_id = f"{schema}.{table_name}"
            asset = _find_table_asset(client, project_id, source_id, table_id)
            if asset is not None:
                matching_assets[table_id] = asset
                # Once two exact matches exist, the bare name is known to be
                # ambiguous; no remaining schema can change that conclusion.
                if len(matching_assets) > 1:
                    return matching_assets, None
    except Exception:
        logger.exception(
            "find_fk_target_tables_failed",
            source_id=source_id,
            project_id=project_id,
            table_name=table_name,
        )
        return None, api_response(500, {"error": "Failed to validate foreign key target tables"})

    return matching_assets, None


def _resolve_fk_target_table(
    client: SMUSClient,
    project_id: str,
    target_source_id: str,
    target_source: dict[str, Any],
    target: str,
    *,
    current_source_id: str,
    current_table: Table,
    current_asset: dict[str, Any],
) -> tuple[Table | None, dict[str, Any] | None]:
    """Resolve one FK target table in its owning source, including legacy bare names."""
    if "." in target:
        target_table_id = target
        if target_source_id == current_source_id and target_table_id == current_table.table_id:
            return current_table, None
        target_asset, target_err = _load_single_asset(client, project_id, target_source_id, target_table_id)
    else:
        schemas = target_source.get("discoveredSchemas")
        if not isinstance(schemas, list) or not all(isinstance(schema, str) for schema in schemas):
            return None, api_response(500, {"error": "Source schema index is unavailable"})
        matching_assets, find_err = _find_source_table_assets_by_name(
            client,
            project_id,
            target_source_id,
            target,
            schemas,
        )
        if find_err:
            return None, find_err
        if matching_assets is None:
            return None, api_response(500, {"error": "Failed to validate foreign key target tables"})
        if target_source_id == current_source_id and current_table.table_id.rsplit(".", 1)[-1] == target:
            matching_assets.setdefault(
                current_table.table_id,
                AssetResult(
                    asset_id=current_asset["asset_id"],
                    name=current_asset["asset_name"],
                    project_id=project_id,
                ),
            )
        matches = sorted(matching_assets)
        if not matches:
            return None, api_response(400, {"error": f"Unknown foreign key target table: {target}"})
        if len(matches) > 1:
            return None, api_response(
                400,
                {"error": f"Ambiguous foreign key target table '{target}'; use its database.table identifier"},
            )
        target_table_id = matches[0]
        if target_source_id == current_source_id and target_table_id == current_table.table_id:
            return current_table, None
        target_asset, target_err = _load_asset_metadata(
            client,
            target_source_id,
            target_table_id,
            matching_assets[target_table_id],
        )

    if target_err:
        if target_err.get("statusCode") == 404:
            return None, api_response(400, {"error": f"Unknown foreign key target table: {target}"})
        return None, target_err
    if target_asset is None:
        return None, api_response(500, {"error": "Failed to load foreign key target table"})
    return target_asset["table"], None


def _decision_to_status(decision: str) -> str:
    """Map a ReviewDecision value to its corresponding ReviewStatus value."""
    from coa_control_plane_server.models.review_decision import ReviewDecision
    from coa_control_plane_server.models.review_status import ReviewStatus

    return ReviewStatus.APPROVED if decision == ReviewDecision.APPROVED else ReviewStatus.REJECTED


def _approval_delta(old_status: str, new_status: str) -> int:
    """Compute the change to apply to tablesApproved when a table transitions.

    +1 when entering APPROVED, -1 when leaving APPROVED, 0 otherwise.
    """
    from coa_control_plane_server.models.review_status import ReviewStatus

    was_approved = old_status == ReviewStatus.APPROVED
    is_approved = new_status == ReviewStatus.APPROVED
    if was_approved == is_approved:
        return 0
    return 1 if is_approved else -1


def _adjust_approval_counter(namespace_id: str, source_id: str, delta: int) -> None:
    """Atomically adjust the tablesApproved counter on the source record.

    Failures are logged but not raised — the DataZone asset is the source of
    truth; counter drift can be reconciled by re-deriving the count from
    DataZone (re-aggregation). To make systematic drift observable, every
    failed increment emits an ``ApprovalCounterUpdateFailed`` metric so an
    alarm can fire when increments fail repeatedly (manual reconciliation:
    recompute tablesApproved from the APPROVED assets in DataZone and PUT it
    back on the source record).
    """
    if delta == 0:
        return
    try:
        _get_dao().atomic_increment(
            {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
            "tablesApproved",
            amount=delta,
        )
    except ClientError:
        logger.exception(
            "tables_approved_counter_failed",
            namespace_id=namespace_id,
            source_id=source_id,
            delta=delta,
        )
        # Emit a metric so ops can alarm on systematic counter drift.
        emit_metric("ApprovalCounterUpdateFailed", 1, "Count")


def _apply_business_overrides(biz: Any, overrides: dict[str, Any]) -> bool:
    """Apply MetadataOverrides fields to a BusinessMetadata object.

    Returns True if any field was changed (forces enrichmentSource to
    STEWARD_EDITED on change). Only non-None values mutate state — passing
    null/missing leaves the existing field untouched.

    Each changed field also loses its internal ``generated_fields`` marker: the
    steward's text (or the steward's mix of generated and own values) is no
    longer wholly COA-generated. Unchanged fields keep theirs.
    """
    from coa_common.domain_models import GENERATED_FIELD_ATTRIBUTES, EnrichmentSource

    changed_fields: set[str] = set()
    for generated_field, out_attr in GENERATED_FIELD_ATTRIBUTES.items():
        in_field = generated_field.value
        if in_field in overrides and overrides[in_field] is not None:
            new_value = overrides[in_field]
            if getattr(biz, out_attr) != new_value:
                setattr(biz, out_attr, new_value)
                changed_fields.add(in_field)
    if changed_fields:
        # Record-level and coarse by design (one edited field marks the record); generated_fields tracks fields.
        biz.enrichment_source = EnrichmentSource.STEWARD_EDITED
        biz.generated_fields = [f for f in biz.generated_fields if f not in changed_fields]
    return bool(changed_fields)


def _parse_decision(body: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Validate and extract a ReviewDecision from a request body."""
    from coa_control_plane_server.models.review_decision import ReviewDecision

    decision = body.get("decision")
    if not decision:
        return None, api_response(400, {"error": "decision is required"})
    try:
        ReviewDecision(decision)
    except ValueError:
        allowed = ", ".join(d.value for d in ReviewDecision)
        return None, api_response(400, {"error": f"decision must be one of: {allowed}"})
    return decision, None


# Source statuses where per-table/column review or edit is allowed.
# Excludes transient bulk states (APPROVING, REJECTING) where the worker
# owns the source, and pre-review states (REGISTERED, SCANNING, ENRICHING).
# After-review states (APPROVED, REJECTED) and failure states
# (APPROVAL_FAILED, REJECTION_FAILED) are reviewable so stewards can adjust
# decisions or recover from a failed bulk run.
_REVIEWABLE_STATES: frozenset[str] = frozenset(
    {
        # REJECTED is absent: a rejected source is terminal.
        "PENDING_REVIEW",
        # RESCAN_REVIEW is reviewable like PENDING_REVIEW on a first scan.
        "RESCAN_REVIEW",
        "APPROVED",
        "APPROVAL_FAILED",
        "REJECTION_FAILED",
    }
)


def _reviewable_source_or_error(
    namespace_id: str, source_id: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Load a reviewable source or return its validation error.

    Prevents per-table/column review/edit operations from racing with bulk
    approve/reject workers (or from running before discovery/enrichment is
    complete). The schema list is included so key edits can resolve bare
    foreign-key targets without a second DynamoDB read.
    """
    try:
        item = _get_dao().get(
            {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
            projection=["status", "sourceType", "discoveredSchemas"],
        )
    except ClientError:
        logger.exception("assert_reviewable_get_failed", source_id=source_id)
        return None, api_response(500, {"error": "Internal server error"})

    if not item:
        return None, api_response(404, {"error": f"Source '{source_id}' not found"})
    if item.get("sourceType") != SourceType.DATABASE:
        return None, api_response(400, {"error": "Review operations only apply to DATABASE sources"})

    status = item.get("status")
    if status not in _REVIEWABLE_STATES:
        return (
            None,
            api_response(
                409,
                {
                    "error": (
                        f"Source is in '{status}' state; review operations require one of: {sorted(_REVIEWABLE_STATES)}"
                    )
                },
            ),
        )
    return item, None


def _assert_source_reviewable(namespace_id: str, source_id: str) -> dict[str, Any] | None:
    """Return an error response if the source is not reviewable."""
    _, err = _reviewable_source_or_error(namespace_id, source_id)
    return err


def _terminal_edit_block(review_status: str, kind: str) -> dict[str, Any] | None:
    """Return a 409 if the asset is in a terminal review state.

    Metadata and key edits are disabled once a table or column is REJECTED —
    the steward must re-onboard. PENDING_REVIEW and APPROVED items can still
    be edited (editing does not change the reviewStatus).
    """
    from coa_control_plane_server.models.review_status import ReviewStatus

    if review_status == ReviewStatus.REJECTED:
        return api_response(
            409,
            {
                "error": (
                    f"Cannot edit {kind} metadata: review status is '{review_status}' (terminal). "
                    f"Editing is only allowed while the {kind} is PENDING_REVIEW or APPROVED."
                )
            },
        )
    return None


def _handle_review_table(event: dict[str, Any], namespace_id: str, source_id: str, table_id: str) -> dict[str, Any]:
    """PUT /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/review.

    Apply a review decision to a single table. Cascades to columns per the
    shared rules in ``coa_common.review_logic``. Idempotent —
    only writes a DataZone revision if the table's reviewStatus changes.
    """
    from coa_common.datazone_forms import build_forms_input
    from coa_common.review_logic import apply_decision_to_table

    try:
        body: dict[str, Any] = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"error": "Invalid JSON body"})

    decision, err = _parse_decision(body)
    if err:
        return err
    assert decision is not None

    err = _assert_source_reviewable(namespace_id, source_id)
    if err:
        return err

    client, err = _smus_or_500()
    if err:
        return err
    assert client is not None
    project_id, err = _project_or_404(namespace_id)
    if err:
        return err
    assert project_id is not None
    asset, err = _load_single_asset(client, project_id, source_id, table_id)
    if err:
        return err
    assert asset is not None

    table = asset["table"]
    old_table_status = table.business_metadata.review_status

    # Cascade to columns first, then the table (see review_logic). Per-asset
    # APPROVE flips PENDING columns to APPROVED; REJECT flips every
    # non-REJECTED column to REJECTED. Persisted atomically below.
    changed = apply_decision_to_table(table, decision)
    new_table_status = table.business_metadata.review_status

    if changed:
        # Write whenever the table OR any column changed — an aggressive reject
        # can flip a still-APPROVED column even when the table was already
        # REJECTED, and that column change must be persisted.
        try:
            client.create_asset_revision(
                asset_id=asset["asset_id"],
                name=asset["asset_name"],
                description=table.business_metadata.description or "",
                forms_input=build_forms_input(table),
            )
        except Exception:
            logger.exception("review_table_revision_failed", source_id=source_id, table_id=table_id)
            return api_response(500, {"error": "Failed to write review"})
        if old_table_status != new_table_status:
            _adjust_approval_counter(namespace_id, source_id, _approval_delta(old_table_status, new_table_status))
            # Acceptance rate, single-table half. Only transitions count — a
            # re-approve of an already-APPROVED table is not a new decision.
            from coa_control_plane_server.models.review_status import ReviewStatus

            if new_table_status == ReviewStatus.APPROVED:
                emit_metric("TablesApprovedByReview", 1, "Count", ReviewScope="Table")
            elif new_table_status == ReviewStatus.REJECTED:
                emit_metric("TablesRejectedByReview", 1, "Count", ReviewScope="Table")

    return api_response(200, {"tableId": table_id, "reviewStatus": new_table_status})


def _handle_keep_rescan_removal(
    event: dict[str, Any], namespace_id: str, source_id: str, table_id: str
) -> dict[str, Any]:
    """PUT /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keep.

    Decline a re-scan-flagged removal so approving the re-scan will NOT delete
    the table (or, when ``columnName`` is given in the body, one column of it).
    "Removed from the source" is not always "deleted" — a partial scan, a
    permission change, or a narrowed include/exclude filter can drop something
    the steward wants to keep.

    Drops the item from the removal set in the S3 backup blob that the approve
    worker reads (``removed_tables`` / ``removed_columns``), so no worker change
    is needed: approve simply stops deleting it, and the surfaced
    ``pendingDeletion`` marker clears on the next read. Only valid while the
    source is in RESCAN_REVIEW. Idempotent — keeping an item that is not in the
    removal set is a 200 no-op.
    """
    try:
        body: dict[str, Any] = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"error": "Invalid JSON body"})
    column_name = body.get("columnName") or None

    if not _BUCKET_NAME:
        logger.error("keep_removal_no_bucket", source_id=source_id)
        return api_response(500, {"error": "Backup bucket not configured"})

    try:
        item = _get_dao().get(
            {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
            projection=["status", "sourceType"],
        )
    except ClientError:
        logger.exception("keep_removal_status_read_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})
    if not item:
        return api_response(404, {"error": f"Source '{source_id}' not found"})
    if item.get("sourceType") != SourceType.DATABASE:
        return api_response(400, {"error": "Keep operations only apply to DATABASE sources"})
    status = item.get("status")
    if status != SourceStatus.RESCAN_REVIEW:
        return api_response(
            409,
            {"error": f"Source is in '{status}' state; keeping a removal requires RESCAN_REVIEW"},
        )

    s3 = get_s3_client()
    key = backup_s3_key(source_id)
    try:
        blob = _read_rescan_backup(source_id)
    except ClientError:
        # Throttling, a denied permission, or a transport fault. Answering 404
        # here would read as "there is nothing to keep" and stop the caller
        # retrying, so report it as the server-side fault it actually is.
        logger.exception("keep_removal_backup_read_failed", source_id=source_id)
        return api_response(500, {"error": "Re-scan backup temporarily unavailable; retry the request"})
    if blob is None:
        return api_response(404, {"error": "No re-scan removal set found for this source"})

    changed = False
    if column_name:
        removed_columns: dict[str, list[str]] = blob.get("removed_columns") or {}
        cols = removed_columns.get(table_id) or []
        if column_name in cols:
            remaining = [c for c in cols if c != column_name]
            if remaining:
                removed_columns[table_id] = remaining
            else:
                # Drop the now-empty table entry so it does not linger as a key.
                removed_columns.pop(table_id, None)
            blob["removed_columns"] = removed_columns
            changed = True
    else:
        removed_tables: list[str] = blob.get("removed_tables") or []
        if table_id in removed_tables:
            blob["removed_tables"] = [t for t in removed_tables if t != table_id]
            changed = True

    if changed:
        try:
            upload_json(s3, _BUCKET_NAME, key, blob)
        except Exception:
            logger.exception("keep_removal_backup_write_failed", source_id=source_id, table_id=table_id)
            return api_response(500, {"error": "Failed to record kept removal"})
        logger.info("rescan_removal_kept", source_id=source_id, table_id=table_id, column_name=column_name)

    resp: dict[str, Any] = {"tableId": table_id, "pendingDeletion": False}
    if column_name:
        resp["columnName"] = column_name
    return api_response(200, resp)


def _handle_update_table_metadata(
    event: dict[str, Any], namespace_id: str, source_id: str, table_id: str
) -> dict[str, Any]:
    """PATCH /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/metadata.

    Edit the table's business metadata fields. Sets enrichmentSource =
    STEWARD_EDITED. Does NOT change reviewStatus.
    """
    from coa_common.datazone_forms import build_forms_input

    try:
        body: dict[str, Any] = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"error": "Invalid JSON body"})

    overrides = body.get("overrides")
    if not isinstance(overrides, dict) or not overrides:
        return api_response(400, {"error": "overrides is required"})

    err = _assert_source_reviewable(namespace_id, source_id)
    if err:
        return err

    client, err = _smus_or_500()
    if err:
        return err
    assert client is not None
    project_id, err = _project_or_404(namespace_id)
    if err:
        return err
    assert project_id is not None
    asset, err = _load_single_asset(client, project_id, source_id, table_id)
    if err:
        return err
    assert asset is not None

    table = asset["table"]
    if (blocked := _terminal_edit_block(table.business_metadata.review_status, "table")) is not None:
        return blocked
    if _apply_business_overrides(table.business_metadata, overrides):
        try:
            client.create_asset_revision(
                asset_id=asset["asset_id"],
                name=asset["asset_name"],
                description=table.business_metadata.description or "",
                forms_input=build_forms_input(table),
            )
        except Exception:
            logger.exception("update_table_metadata_revision_failed", source_id=source_id, table_id=table_id)
            return api_response(500, {"error": "Failed to write metadata update"})

    return api_response(
        200,
        {"tableId": table_id, "reviewStatus": table.business_metadata.review_status},
    )


def _handle_update_table_keys(
    event: dict[str, Any], namespace_id: str, source_id: str, table_id: str
) -> dict[str, Any]:
    """PATCH /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/keys.

    Replace the table's primary key and/or foreign keys. Steward edits are
    authoritative: keys that actually change are stored with
    source = STEWARD_SPECIFIED, overriding deterministic or AI-inferred keys.
    Keys that are unchanged keep their original provenance, so editing one key
    never re-stamps the others. An omitted field is left unchanged; an empty
    list clears it. Local key columns are validated against the edited table;
    foreign-key targets and target columns are validated against tables in the
    same source. Does NOT change reviewStatus.
    """
    import dataclasses

    from coa_common.datazone_forms import build_forms_input
    from coa_common.domain_models import EnrichmentSource, ForeignKey, PrimaryKey, ReviewStatus

    try:
        body: dict[str, Any] = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"error": "Invalid JSON body"})

    pk_in = body.get("primaryKey")
    fks_in = body.get("foreignKeys")
    if pk_in is None and fks_in is None:
        return api_response(400, {"error": "primaryKey or foreignKeys is required"})

    source, err = _reviewable_source_or_error(namespace_id, source_id)
    if err:
        return err
    if source is None:
        return api_response(500, {"error": "Internal server error"})
    client, err = _smus_or_500()
    if err:
        return err
    assert client is not None
    project_id, err = _project_or_404(namespace_id)
    if err:
        return err
    assert project_id is not None
    asset, err = _load_single_asset(client, project_id, source_id, table_id)
    if err:
        return err
    assert asset is not None

    table = asset["table"]
    if (blocked := _terminal_edit_block(table.business_metadata.review_status, "table")) is not None:
        return blocked
    valid_cols = {c.name for c in table.columns}

    if pk_in is not None:
        cols = pk_in.get("columns")
        if not isinstance(cols, list):
            return api_response(400, {"error": "primaryKey.columns must be a list"})
        unknown = [c for c in cols if c not in valid_cols]
        if unknown:
            return api_response(400, {"error": f"Unknown primary key column(s): {unknown}"})
        # De-duplicate while preserving composite-key order.
        cols = list(dict.fromkeys(cols))
        existing_pk = table.primary_key
        # Only stamp STEWARD_SPECIFIED when the key actually changed; an
        # unchanged key keeps its original provenance (DETERMINISTIC / AI_INFERRED).
        if existing_pk and cols == existing_pk.columns:
            table.primary_key = PrimaryKey(columns=cols, source=existing_pk.source, confidence=existing_pk.confidence)
        else:
            table.primary_key = PrimaryKey(columns=cols, source=EnrichmentSource.STEWARD_SPECIFIED)

    if fks_in is not None:
        if not isinstance(fks_in, list):
            return api_response(400, {"error": "foreignKeys must be a list"})
        parsed_fks: list[tuple[str, str, str, str]] = []
        for fk in fks_in:
            col = fk.get("column") if isinstance(fk, dict) else None
            target = fk.get("targetTable") if isinstance(fk, dict) else None
            if not isinstance(col, str) or not col or not isinstance(target, str) or not target:
                return api_response(400, {"error": "Each foreign key requires column and targetTable"})
            target_column = fk.get("targetColumn")
            if target_column is not None and not isinstance(target_column, str):
                return api_response(400, {"error": "foreignKeys.targetColumn must be a string"})
            tcol = target_column or ""
            # Optional steward decision on an inferred relationship: APPROVED or
            # REJECTED ("" leaves it unchanged). PENDING_REVIEW is not settable.
            review_status = fk.get("reviewStatus") or "" if isinstance(fk, dict) else ""
            if review_status and review_status not in (ReviewStatus.APPROVED, ReviewStatus.REJECTED):
                return api_response(
                    400,
                    {
                        "error": (
                            "foreign key reviewStatus must be one of: "
                            f"{ReviewStatus.APPROVED.value}, {ReviewStatus.REJECTED.value}"
                        )
                    },
                )
            parsed_fks.append((col, target, tcol, review_status))

        # Existing rows are already persisted catalog state. The UI re-sends
        # the complete FK list even when the steward edits only a primary key
        # or adds one relationship, so revalidating unchanged legacy rows can
        # make an unrelated edit impossible. Validate only new or changed rows.
        existing_fk_by_key = {(fk.column, fk.target_table, fk.target_column or ""): fk for fk in table.foreign_keys}
        target_table_cache: dict[tuple[str, str], Table] = {(source_id, table.table_id): table}

        def _target_validation_error(
            target_source_id: str,
            target_source: dict[str, Any],
            target: str,
            target_column: str,
        ) -> dict[str, Any] | None:
            cache_key = (target_source_id, target)
            target_table = target_table_cache.get(cache_key)
            if target_table is None:
                target_table, target_err = _resolve_fk_target_table(
                    client,
                    project_id,
                    target_source_id,
                    target_source,
                    target,
                    current_source_id=source_id,
                    current_table=table,
                    current_asset=asset,
                )
                if target_err:
                    return target_err
                if target_table is None:
                    return api_response(500, {"error": "Failed to load foreign key target table"})
                target_table_cache[cache_key] = target_table
            if target_column and target_column not in {column.name for column in target_table.columns}:
                return api_response(
                    400,
                    {"error": f"Unknown target column '{target_column}' on foreign key target table '{target}'"},
                )
            return None

        new_fks: list[ForeignKey] = []
        for col, target, tcol, review_status in parsed_fks:
            existing = existing_fk_by_key.get((col, target, tcol))
            if existing is not None:
                # Review action: APPROVE/REJECT flips review_status on the existing
                # inferred relationship, preserving source, target and provenance.
                if review_status and review_status != existing.review_status:
                    if review_status == ReviewStatus.APPROVED:
                        target_source_id = source_id
                        target_source = source
                        # A cross-source relationship must point at a source in THIS
                        # namespace. Approval is when the edge becomes ontology-visible,
                        # so validate both its source membership and target schema now.
                        if existing.target_datasource_id:
                            target_source_id = existing.target_datasource_id.removeprefix("DS#")
                            stored_target_source = _get_dao().get(
                                {"PK": f"NS#{namespace_id}", "SK": f"SRC#{target_source_id}"}
                            )
                            if stored_target_source is None:
                                return api_response(
                                    400,
                                    {
                                        "error": (
                                            f"Cross-source foreign key on '{col}' targets datasource "
                                            f"'{existing.target_datasource_id}', which is not in this namespace"
                                        )
                                    },
                                )
                            target_source = stored_target_source
                        target_err = _target_validation_error(target_source_id, target_source, target, tcol)
                        if target_err:
                            return target_err
                    new_fks.append(dataclasses.replace(existing, review_status=review_status))
                else:
                    new_fks.append(existing)
                continue
            if col not in valid_cols:
                return api_response(400, {"error": f"Unknown foreign key column: {col}"})

            target_err = _target_validation_error(source_id, source, target, tcol)
            if target_err:
                return target_err
            new_fks.append(
                ForeignKey(
                    column=col, target_table=target, target_column=tcol, source=EnrichmentSource.STEWARD_SPECIFIED
                )
            )
        table.foreign_keys = new_fks

    try:
        client.create_asset_revision(
            asset_id=asset["asset_id"],
            name=asset["asset_name"],
            description=table.business_metadata.description or "",
            forms_input=build_forms_input(table),
        )
    except Exception:
        logger.exception("update_table_keys_revision_failed", source_id=source_id, table_id=table_id)
        return api_response(500, {"error": "Failed to write keys update"})

    return api_response(
        200,
        {"tableId": table_id, "reviewStatus": table.business_metadata.review_status},
    )


def _handle_review_column(
    event: dict[str, Any],
    namespace_id: str,
    source_id: str,
    table_id: str,
    column_name: str,
) -> dict[str, Any]:
    """PUT /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/review.

    Apply a review decision to a single column. Idempotent — only writes a
    DataZone revision if the column's reviewStatus changes. Does NOT change
    table-level review status or the tablesApproved counter.
    """
    from coa_common.datazone_forms import build_forms_input

    try:
        body: dict[str, Any] = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"error": "Invalid JSON body"})

    decision, err = _parse_decision(body)
    if err:
        return err
    assert decision is not None

    err = _assert_source_reviewable(namespace_id, source_id)
    if err:
        return err

    client, err = _smus_or_500()
    if err:
        return err
    assert client is not None
    project_id, err = _project_or_404(namespace_id)
    if err:
        return err
    assert project_id is not None
    asset, err = _load_single_asset(client, project_id, source_id, table_id)
    if err:
        return err
    assert asset is not None

    table = asset["table"]
    column = next((c for c in table.columns if c.name == column_name), None)
    if column is None:
        return api_response(404, {"error": f"Column '{column_name}' not found on table '{table_id}'"})

    old_col_status = column.business_metadata.review_status
    new_col_status = _decision_to_status(decision)

    if old_col_status != new_col_status:
        column.business_metadata.review_status = new_col_status
        try:
            client.create_asset_revision(
                asset_id=asset["asset_id"],
                name=asset["asset_name"],
                description=table.business_metadata.description or "",
                forms_input=build_forms_input(table),
            )
        except Exception:
            logger.exception(
                "review_column_revision_failed",
                source_id=source_id,
                table_id=table_id,
                column_name=column_name,
            )
            return api_response(500, {"error": "Failed to write column review"})

    return api_response(
        200,
        {
            "tableId": table_id,
            "columnName": column_name,
            "reviewStatus": new_col_status,
        },
    )


def _handle_update_column_metadata(
    event: dict[str, Any],
    namespace_id: str,
    source_id: str,
    table_id: str,
    column_name: str,
) -> dict[str, Any]:
    """PATCH /namespaces/{namespaceId}/sources/{sourceId}/tables/{tableId}/columns/{columnName}/metadata.

    Edit a single column's business metadata. Sets enrichmentSource =
    STEWARD_EDITED. Does NOT change reviewStatus.
    """
    from coa_common.datazone_forms import build_forms_input

    try:
        body: dict[str, Any] = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"error": "Invalid JSON body"})

    overrides = body.get("overrides")
    if not isinstance(overrides, dict) or not overrides:
        return api_response(400, {"error": "overrides is required"})

    err = _assert_source_reviewable(namespace_id, source_id)
    if err:
        return err

    client, err = _smus_or_500()
    if err:
        return err
    assert client is not None
    project_id, err = _project_or_404(namespace_id)
    if err:
        return err
    assert project_id is not None
    asset, err = _load_single_asset(client, project_id, source_id, table_id)
    if err:
        return err
    assert asset is not None

    table = asset["table"]
    column = next((c for c in table.columns if c.name == column_name), None)
    if column is None:
        return api_response(404, {"error": f"Column '{column_name}' not found on table '{table_id}'"})

    if (blocked := _terminal_edit_block(column.business_metadata.review_status, "column")) is not None:
        return blocked

    if _apply_business_overrides(column.business_metadata, overrides):
        try:
            client.create_asset_revision(
                asset_id=asset["asset_id"],
                name=asset["asset_name"],
                description=table.business_metadata.description or "",
                forms_input=build_forms_input(table),
            )
        except Exception:
            logger.exception(
                "update_column_metadata_revision_failed",
                source_id=source_id,
                table_id=table_id,
                column_name=column_name,
            )
            return api_response(500, {"error": "Failed to write metadata update"})

    return api_response(
        200,
        {
            "tableId": table_id,
            "columnName": column_name,
            "reviewStatus": column.business_metadata.review_status,
        },
    )


# Bulk approve/reject run asynchronously via the SQS worker.


def _bulk_lifecycle(decision: str) -> tuple[str, str, tuple[str, ...]]:
    """Return (transient, failed, allowed_entry_states) for a decision.

    RESCAN_REVIEW is an allowed entry for BOTH approve and reject: a re-scan of
    an approved source lands in RESCAN_REVIEW and the steward finalizes it with
    the same approve/reject actions (the worker handles the re-scan specifics).
    """
    from coa_control_plane_server.models.review_decision import ReviewDecision

    if decision == ReviewDecision.APPROVED:
        return (
            SourceStatus.APPROVING,
            SourceStatus.APPROVAL_FAILED,
            (SourceStatus.PENDING_REVIEW, SourceStatus.APPROVAL_FAILED, SourceStatus.RESCAN_REVIEW),
        )
    if decision == ReviewDecision.REJECTED:
        return (
            SourceStatus.REJECTING,
            SourceStatus.REJECTION_FAILED,
            (SourceStatus.PENDING_REVIEW, SourceStatus.REJECTION_FAILED, SourceStatus.RESCAN_REVIEW),
        )
    raise ValueError(f"Unsupported decision: {decision}")


def _enqueue_bulk_review(
    namespace_id: str, source_id: str, decision: str, *, is_rescan: bool = False
) -> dict[str, Any] | None:
    """Send a bulk-review SQS message. Returns an error response on failure."""
    if not _REVIEW_QUEUE_URL:
        return api_response(500, {"error": "REVIEW_QUEUE_URL not configured"})
    payload = {
        "namespaceId": namespace_id,
        "sourceId": source_id,
        "decision": decision,
        # Tells the worker to finalize a re-scan (approve deletes removed items;
        # reject restores the pre-rescan state and returns the source to APPROVED).
        "isRescan": is_rescan,
    }
    try:
        _get_sqs().send_message(
            QueueUrl=_REVIEW_QUEUE_URL,
            MessageBody=json.dumps(payload),
        )
    except ClientError:
        logger.exception("enqueue_bulk_review_failed", source_id=source_id)
        return api_response(500, {"error": "Failed to enqueue bulk review"})
    return None


def _transition_to_transient(
    namespace_id: str,
    source_id: str,
    transient_status: str,
    allowed_entry_states: tuple[str, ...],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Atomically transition source status to a bulk transient state.

    The conditional update only fires if the source is currently in one of
    ``allowed_entry_states`` (typically PENDING_REVIEW or the matching
    *_FAILED). On condition failure we return 409 with the actual current
    status. Returns (source_item, None) on success, (None, error_response)
    on failure.
    """
    try:
        item = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    except ClientError:
        logger.exception("ddb_get_for_transition_failed", source_id=source_id)
        return None, api_response(500, {"error": "Internal server error"})
    if not item:
        return None, api_response(404, {"error": f"Source '{source_id}' not found"})
    if item.get("sourceType") != SourceType.DATABASE:
        return None, api_response(400, {"error": "Bulk review only applies to DATABASE sources"})

    # Bulk approve / reject is meaningless when no tables have been discovered
    # yet (the worker would no-op against an empty asset set). Reject the
    # request rather than transition the source into a transient state and
    # leave the user staring at an APPROVING / REJECTING badge that never
    # resolves. The UI also disables the buttons in this case but we enforce
    # here to prevent direct API misuse.
    tables_discovered = int(item.get("tablesDiscovered") or 0)
    if tables_discovered <= 0:
        return None, api_response(
            400,
            {
                "error": (
                    "Bulk review requires at least one discovered table; "
                    "the source has 0 tables. Wait for the scan to complete or re-scan the source first."
                ),
                "sourceId": source_id,
                "tablesDiscovered": tables_discovered,
            },
        )

    # Build IN-clause placeholders dynamically so the helper supports any tuple
    # of allowed entry states.
    placeholders = [f":entry{i}" for i in range(len(allowed_entry_states))]
    condition = f"#status IN ({', '.join(placeholders)})"
    condition_values = dict(zip(placeholders, allowed_entry_states, strict=True))

    try:
        _get_dao().update(
            {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
            {"status": transient_status},
            condition=condition,
            condition_names={"#status": "status"},
            condition_values=condition_values,
            raise_on_error=True,
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return None, api_response(
                409,
                {
                    "error": (
                        f"Source is in '{item.get('status')}' state; "
                        f"bulk review requires one of: {list(allowed_entry_states)}"
                    )
                },
            )
        logger.exception("transition_to_transient_failed", source_id=source_id)
        return None, api_response(500, {"error": "Internal server error"})

    return item, None


def _handle_bulk_review(
    event: dict[str, Any],  # noqa: ARG001 — body is unused; decision is path-derived
    namespace_id: str,
    source_id: str,
    decision: str,
) -> dict[str, Any]:
    """Shared implementation for ApproveSource / RejectSource.

    Action endpoints — no body is consumed. Returns 202 with the new
    transient status, leaving the actual DataZone writes to the worker.
    """
    transient, failed, allowed_entry = _bulk_lifecycle(decision)

    item, err = _transition_to_transient(namespace_id, source_id, transient, allowed_entry)
    if err:
        return err

    # A re-scan is finalized differently by the worker (approve deletes the
    # removed items; reject restores the pre-rescan state and returns to
    # APPROVED). Detect it from the status the source held BEFORE this
    # transition — RESCAN_REVIEW — captured in the returned item.
    is_rescan = bool(item and item.get("status") == SourceStatus.RESCAN_REVIEW)

    err = _enqueue_bulk_review(namespace_id, source_id, decision, is_rescan=is_rescan)
    if err:
        # Best-effort rollback: if SQS enqueue failed, restore status so the user
        # can retry. We don't fail-fast on rollback errors; the worker has its
        # own status check and the source can be manually un-stuck.
        try:
            _get_dao().update(
                {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
                {"status": failed},
                condition="attribute_exists(PK)",
                raise_on_error=False,
            )
        except Exception:
            logger.exception("rollback_to_failed_state_failed", source_id=source_id)
        return err

    return api_response(202, {"sourceId": source_id, "status": transient})


def _handle_approve_source(event: dict[str, Any], namespace_id: str, source_id: str) -> dict[str, Any]:
    """POST /namespaces/{namespaceId}/sources/{sourceId}/approve (202)."""
    from coa_control_plane_server.models.review_decision import ReviewDecision

    return _handle_bulk_review(event, namespace_id, source_id, ReviewDecision.APPROVED)


def _handle_reject_source(event: dict[str, Any], namespace_id: str, source_id: str) -> dict[str, Any]:
    """POST /namespaces/{namespaceId}/sources/{sourceId}/reject (202)."""
    from coa_control_plane_server.models.review_decision import ReviewDecision

    return _handle_bulk_review(event, namespace_id, source_id, ReviewDecision.REJECTED)


def _handle_get_scan_job(namespace_id: str, source_id: str, job_id: str) -> dict[str, Any]:
    """GET /namespaces/{namespaceId}/sources/{sourceId}/scan/{jobId}.

    Reads from source-scan-jobs table.
    PK = SRC#{sourceId}, SK = <ISO timestamp stored at job creation>
    The jobId path param is the ISO timestamp SK.
    """
    job_id = unquote(job_id)
    try:
        source_item = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    except ClientError:
        logger.exception("ddb_get_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})

    if not source_item:
        return api_response(404, {"error": f"Source '{source_id}' not found"})

    try:
        scan_item = _get_scan_dao().get({"PK": f"SRC#{source_id}", "SK": job_id})
    except ClientError:
        logger.exception("ddb_get_scan_job_failed", source_id=source_id, job_id=job_id)
        return api_response(500, {"error": "Internal server error"})

    if not scan_item:
        return api_response(404, {"error": f"Scan job '{job_id}' not found"})

    response: dict[str, Any] = {
        "scanJobId": job_id,
        "sourceId": source_id,
        "status": scan_item.get("status"),
        "scanType": scan_item.get("scanType"),
        "tablesDiscovered": _optional_int(scan_item.get("tablesDiscovered")),
        "columnsDiscovered": _optional_int(scan_item.get("columnsDiscovered")),
        "tablesProcessed": _optional_int(scan_item.get("tablesProcessed")),
        "tablesTotal": _optional_int(_scan_total(scan_item, source_item)),
        "startedAt": iso_to_epoch(scan_item.get("startedAt")),
        "completedAt": iso_to_epoch(scan_item.get("completedAt")),
        # Redacted on read too, so rows written before the write side stored
        # client-safe text do not return raw exception text.
        "errorMessage": _client_error_text(scan_item),
        # Absent on a clean scan.
        "tablesFailed": _optional_int(scan_item.get("tablesFailed")),
        "failedTables": scan_item.get("failedTables"),
        # Filters that looked like a regex and matched nothing (filters are globs),
        # so the scan succeeded without the intended filtering. Absent when none.
        "filterWarnings": scan_item.get("filterWarnings"),
        # Enrichment can fail per table while the scan completes; absent on a clean scan.
        "enrichmentPartialFailure": scan_item.get("enrichmentPartialFailure"),
        "enrichmentFailedTables": scan_item.get("enrichmentFailedTables"),
    }
    return api_response(200, {k: v for k, v in response.items() if v is not None})


def _client_error_text(item: dict[str, Any]) -> str | None:
    """A stored scan-job ``errorMessage`` as returned to the caller, or None.

    Redacted, except for a message the writer flagged as written for the caller
    (``CLIENT_SAFE_FLAG``), which is returned unchanged.
    """
    value = item.get("errorMessage")
    if not value:
        return None
    return redact(str(value), client_safe=item.get(CLIENT_SAFE_FLAG) is True)


def _scan_job_to_entry(item: dict[str, Any]) -> dict[str, Any]:
    """Map one source-scan-jobs row to a ListSourceScanJobs entry.

    Rows written before the review-event feature carry no ``eventType``; those
    are scans, so a missing ``eventType`` defaults to ``"SCAN"``. ``at`` is the
    row's SK (the ISO timestamp it was written at). None-valued fields are
    dropped by the caller so the response only carries what applies to the row.
    """
    entry: dict[str, Any] = {
        "at": iso_to_epoch(item.get("SK")),
        "eventType": item.get("eventType") or "SCAN",
        "status": item.get("status"),
        "scanType": item.get("scanType"),
        "triggerType": item.get("triggerType"),
        "tablesDiscovered": item.get("tablesDiscovered"),
        "tablesApproved": item.get("tablesApproved"),
        "completedAt": iso_to_epoch(item.get("completedAt")),
        "errorMessage": _client_error_text(item),
        "decision": item.get("decision"),
        "isRescan": item.get("isRescan"),
    }
    return {k: v for k, v in entry.items() if v is not None}


def _encode_scan_jobs_token(last_evaluated_key: dict[str, Any]) -> str:
    """Opaque cursor carrying only the last row's SK; the PK is re-derived from the route."""
    return base64.urlsafe_b64encode(json.dumps({"SK": str(last_evaluated_key["SK"])}).encode()).decode()


def _decode_scan_jobs_token(token: str, source_id: str) -> dict[str, Any] | None:
    """The DynamoDB start key for ``token`` within ``source_id``'s partition, or None if malformed.

    Only the SK comes from the caller; the PK is this route's own, so a token
    can never start a query in another source's history.
    """
    try:
        decoded = json.loads(base64.urlsafe_b64decode(token.encode()).decode())
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(decoded, dict) or set(decoded) != {"SK"} or not isinstance(decoded["SK"], str):
        return None
    if not decoded["SK"] or len(decoded["SK"]) > _MAX_SCAN_JOB_SK_LENGTH:
        return None
    return {"PK": f"SRC#{source_id}", "SK": decoded["SK"]}


# Scan-job SKs are ISO timestamps; GetSourceScanJob bounds a jobId (the SK) at 128.
_MAX_SCAN_JOB_SK_LENGTH = 128


def _handle_list_scan_jobs(event: dict[str, Any], namespace_id: str, source_id: str) -> dict[str, Any]:
    """GET /namespaces/{namespaceId}/sources/{sourceId}/scan.

    Lists the source's scan-job and review-event rows, newest first, one page at
    a time. PK = SRC#{sourceId}; rows are read by SK (ISO timestamp) descending.
    No ``nextToken`` returns the newest page; ``maxResults`` defaults to the
    maximum (``LIST_SOURCE_SCAN_JOBS_MAX_RESULTS``, 1000), which covers a typical
    source's whole history in one page.
    """
    qs = event.get("queryStringParameters") or {}
    next_token = qs.get("nextToken")
    token_error = pagination_token_error(next_token)
    if token_error:
        return api_response(400, {"error": token_error})
    try:
        max_results = int(qs.get("maxResults", str(LIST_SOURCE_SCAN_JOBS_MAX_RESULTS)))
    except (ValueError, TypeError):
        return api_response(400, {"error": "maxResults must be a valid integer"})
    if not 1 <= max_results <= LIST_SOURCE_SCAN_JOBS_MAX_RESULTS:
        return api_response(400, {"error": f"maxResults must be between 1 and {LIST_SOURCE_SCAN_JOBS_MAX_RESULTS}"})
    start_key: dict[str, Any] | None = None
    if next_token:
        start_key = _decode_scan_jobs_token(next_token, source_id)
        if start_key is None:
            return api_response(400, {"error": "Invalid nextToken"})

    try:
        source_item = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    except ClientError:
        logger.exception("ddb_get_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})

    if not source_item:
        return api_response(404, {"error": f"Source '{source_id}' not found"})

    try:
        page = _get_scan_dao().query(
            QueryParams(
                key_condition="#pk = :pk",
                expression_values={":pk": f"SRC#{source_id}"},
                expression_names={"#pk": "PK"},
                limit=max_results,
                exclusive_start_key=start_key,
                scan_forward=False,
            )
        )
    except ClientError:
        logger.exception("ddb_query_scan_jobs_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})

    # Sort newest-first by SK regardless of the store's return order (belt and
    # suspenders alongside scan_forward=False).
    rows = sorted(page.items, key=lambda r: str(r.get("SK", "")), reverse=True)
    body: dict[str, Any] = {"items": [_scan_job_to_entry(r) for r in rows]}
    if page.last_evaluated_key and page.last_evaluated_key.get("SK"):
        body["nextToken"] = _encode_scan_jobs_token(page.last_evaluated_key)
    return api_response(200, body)


# EventBridge Scheduler wiring, injected by the sources stack. The schedule
# targets the Sources API Lambda itself with a synthetic {"scheduledRescan":
# true, ...} payload (handled in sources_handler.handler), so there is no
# separate invoker function.
_RESCAN_SCHEDULE_GROUP: str = os.environ.get("RESCAN_SCHEDULE_GROUP", "")
_RESCAN_TARGET_ARN: str = os.environ.get("RESCAN_TARGET_ARN", "")
_RESCAN_SCHEDULE_ROLE_ARN: str = os.environ.get("RESCAN_SCHEDULE_ROLE_ARN", "")
# Floor on how often a source may re-scan itself. EventBridge only syntax-checks
# the expression, and every tick is a full discovery plus enrichment, so an
# unbounded cadence bills one Bedrock pass per table per tick.
try:
    _MIN_RESCAN_INTERVAL_S: int = int(os.environ.get("MIN_RESCAN_INTERVAL_S", "3600"))
except (ValueError, TypeError):
    _MIN_RESCAN_INTERVAL_S = 3600

_RATE_UNIT_SECONDS: dict[str, int] = {"minute": 60, "hour": 3600, "day": 86400}
_RATE_RE = re.compile(r"^rate\(\s*(\d+)\s+(minute|minutes|hour|hours|day|days)\s*\)$", re.IGNORECASE)
_CRON_RE = re.compile(r"^cron\((.+)\)$", re.IGNORECASE)

_scheduler = None


def _get_scheduler():
    global _scheduler
    if _scheduler is None:
        _scheduler = boto3.client("scheduler", region_name=_AWS_REGION)
    return _scheduler


# A trigger armed on a source in these statuses outlives it: the delete has
# already run its trigger teardown.
_DYING_STATUSES = frozenset({SourceStatus.DELETING, SourceStatus.DELETE_FAILED})
# The trigger PUTs' record write re-checks the status, so a source that started
# dying after the read takes the rollback path instead of keeping its trigger.
_LIVE_SOURCE_GUARD: dict[str, Any] = {
    "condition": "attribute_exists(PK) AND NOT (#status IN (:deleting, :delete_failed))",
    "condition_names": {"#status": "status"},
    "condition_values": {":deleting": SourceStatus.DELETING, ":delete_failed": SourceStatus.DELETE_FAILED},
}


# Log events of a trigger PUT's record write, per trigger field: lost to a
# delete, failed, and the just-armed trigger rolled back.
_TRIGGER_WRITE_EVENTS: dict[str, tuple[str, str, str]] = {
    "rescanSchedule": (
        "rescan_schedule_put_lost_to_delete",
        "ddb_update_schedule_failed",
        "rescan_schedule_rolled_back",
    ),
    "eventRescan": ("event_rescan_put_lost_to_delete", "ddb_update_event_rescan_failed", "event_rule_rolled_back"),
}


def _being_deleted(source_id: str) -> dict[str, Any]:
    return api_response(409, {"error": f"Source '{source_id}' is being deleted"})


def _write_trigger_record(
    namespace_id: str,
    source_id: str,
    field: str,
    value: dict[str, Any],
    remove_trigger: Callable[[str], bool],
) -> dict[str, Any] | None:
    """Store a trigger PUT's ``value`` on the source row: the error response, or None once written.

    When the write fails, a trigger the PUT just armed is removed. Left live, it
    would fire while the record and the console both read OFF, and only source
    deletion would reap it.
    """
    lost_event, failed_event, rolled_back_event = _TRIGGER_WRITE_EVENTS[field]
    key = {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"}
    try:
        _get_dao().update(key, {field: value, "updatedAt": _now_iso()}, **_LIVE_SOURCE_GUARD)
        return None
    except ClientError as exc:
        lost = exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"
        if lost:
            logger.warning(lost_event, source_id=source_id)
        else:
            logger.exception(failed_event, source_id=source_id)
    if value.get("enabled"):
        logger.warning(rolled_back_event, source_id=source_id)
        remove_trigger(source_id)
    if not lost:
        return api_response(500, {"error": "Internal server error"})
    # The guard fails on a missing row as well as a dying one.
    try:
        gone = _get_dao().get(key, consistent_read=True) is None
    except ClientError:
        logger.warning("trigger_put_source_reread_failed", source_id=source_id, exc_info=True)
        gone = False
    if gone:
        return api_response(404, {"error": f"Source '{source_id}' not found"})
    return _being_deleted(source_id)


def _schedule_name(source_id: str) -> str:
    """Deterministic EventBridge schedule name for a source (<=64 chars)."""
    return f"rescan-{source_id}"[:64]


def _scheduling_configured() -> bool:
    return bool(_RESCAN_SCHEDULE_GROUP and _RESCAN_TARGET_ARN and _RESCAN_SCHEDULE_ROLE_ARN)


def _schedule_expression_error(expression: str) -> str | None:
    """Reject a cadence that would re-scan faster than the floor, else None.

    ``rate()`` is parsed and measured. ``cron()`` cannot be reduced to an
    interval in general, so instead its minute field must be a single literal,
    which caps it at hourly and rejects the steps, lists, ranges and wildcards
    that fire sub-hourly. ``at()`` fires once and would leave a dead schedule
    behind, so it is not a cadence at all.

    Syntax is still EventBridge's job; this only bounds the frequency.
    """
    expr = (expression or "").strip()
    if expr.lower().startswith("at("):
        return "one-time at() schedules are not supported; use rate() or cron()"

    rate = _RATE_RE.match(expr)
    if rate:
        every = int(rate.group(1)) * _RATE_UNIT_SECONDS[rate.group(2).rstrip("s").lower()]
        if every < _MIN_RESCAN_INTERVAL_S:
            return f"rescans may run at most every {_MIN_RESCAN_INTERVAL_S}s; this expression asks for every {every}s"
        return None

    cron = _CRON_RE.match(expr)
    if cron:
        minute = (cron.group(1).strip().split() or [""])[0]
        if not minute.isdigit():
            return "cron minute field must be a single value so the cadence can be bounded"
        # A literal minute bounds it at hourly, which is the strongest bound
        # available without a full cron interval analysis.
        if _MIN_RESCAN_INTERVAL_S > 3600:
            return f"cron cannot be bounded below {_MIN_RESCAN_INTERVAL_S}s; use rate() for a longer cadence"
        return None

    return "scheduleExpression must be a rate() or cron() expression"


def _upsert_rescan_schedule(namespace_id: str, source_id: str, expression: str, timezone: str) -> None:
    """Create or update the source's EventBridge schedule (idempotent)."""
    params: dict[str, Any] = {
        "Name": _schedule_name(source_id),
        "GroupName": _RESCAN_SCHEDULE_GROUP,
        "ScheduleExpression": expression,
        "ScheduleExpressionTimezone": timezone,
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "State": "ENABLED",
        "Target": {
            "Arn": _RESCAN_TARGET_ARN,
            "RoleArn": _RESCAN_SCHEDULE_ROLE_ARN,
            "Input": json.dumps({"scheduledRescan": True, "namespaceId": namespace_id, "sourceId": source_id}),
        },
    }
    scheduler = _get_scheduler()
    try:
        scheduler.create_schedule(**params)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConflictException":
            scheduler.update_schedule(**params)
        else:
            raise


def _delete_rescan_schedule(source_id: str) -> bool:
    """Delete a source's rescan schedule.

    Returns True when the schedule is gone (deleted, already absent, or
    scheduling not configured) and False when the delete failed and the
    schedule may still be live. Never raises, so cleanup callers can treat it
    as best-effort; the disable route reads the result instead.
    """
    if not _RESCAN_SCHEDULE_GROUP:
        return True
    try:
        _get_scheduler().delete_schedule(Name=_schedule_name(source_id), GroupName=_RESCAN_SCHEDULE_GROUP)
    except BotoCoreError:
        logger.warning("rescan_schedule_delete_failed", source_id=source_id, exc_info=True)
        return False
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            logger.warning("rescan_schedule_delete_failed", source_id=source_id, exc_info=True)
            return False
    return True


def _handle_put_rescan_schedule(event: dict[str, Any], namespace_id: str, source_id: str) -> dict[str, Any]:
    """PUT /namespaces/{namespaceId}/sources/{sourceId}/rescan-schedule.

    Configure or disable a recurring rescan. enabled=true creates/updates an
    EventBridge schedule that fires a SCHEDULED rescan on the given cadence;
    enabled=false removes it. The cadence is persisted on the source record.
    """
    try:
        raw: dict[str, Any] = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"error": "Invalid JSON body"})

    enabled = bool(raw.get("enabled"))
    expression = raw.get("scheduleExpression")
    timezone = raw.get("timezone") or "UTC"

    try:
        item = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    except ClientError:
        logger.exception("ddb_get_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})
    if not item:
        return api_response(404, {"error": f"Source '{source_id}' not found"})
    if item.get("sourceType") != SourceType.DATABASE:
        return api_response(400, {"error": "Rescan schedules are only supported for DATABASE sources"})
    if item.get("status") in _DYING_STATUSES:
        return _being_deleted(source_id)

    if enabled:
        if not expression:
            return api_response(400, {"error": "scheduleExpression is required when enabled=true"})
        cadence_error = _schedule_expression_error(str(expression))
        if cadence_error:
            return api_response(400, {"error": f"Invalid schedule: {cadence_error}"})
        if not _scheduling_configured():
            logger.error("rescan_scheduling_not_configured", source_id=source_id)
            return api_response(500, {"error": "Rescan scheduling is not configured"})
        try:
            _upsert_rescan_schedule(namespace_id, source_id, expression, timezone)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "ValidationException":
                # EventBridge's own message is not forwarded: it is raw service text.
                logger.info("rescan_schedule_rejected_by_scheduler", source_id=source_id, exc_info=True)
                return api_response(
                    400,
                    {"error": "Invalid schedule: EventBridge Scheduler rejected the scheduleExpression or timezone"},
                )
            logger.exception("rescan_schedule_upsert_failed", source_id=source_id)
            return api_response(500, {"error": "Failed to configure schedule"})
        schedule: dict[str, Any] = {"enabled": True, "scheduleExpression": expression, "timezone": timezone}
    else:
        # A schedule that survived a failed delete keeps firing, so recording
        # OFF here would tell the steward the source is frozen when it is not.
        # Leave the record as it was and let the caller retry.
        if not _delete_rescan_schedule(source_id):
            return api_response(500, {"error": "Failed to remove schedule"})
        schedule = {"enabled": False}

    failed = _write_trigger_record(namespace_id, source_id, "rescanSchedule", schedule, _delete_rescan_schedule)
    if failed:
        return failed
    return api_response(200, {"sourceId": source_id, "rescanSchedule": schedule})


# Per-source EventBridge rules match the source's Glue Data Catalog changes and
# route them to the Glue-event SQS queue (queue policy allows EventBridge), which
# a consumer Lambda drains into EVENT rescans. Injected by the sources stack.
_GLUE_EVENT_QUEUE_ARN: str = os.environ.get("GLUE_EVENT_QUEUE_ARN", "")
_GLUE_EVENT_RULE_PREFIX: str = os.environ.get("GLUE_EVENT_RULE_PREFIX", "")

# Glue typeOfChange values worth a re-scan. Partition operations are excluded:
# partition values are data, not schema (partition KEYS change via UpdateTable),
# so including them would re-scan a partitioned table every cooldown window.
_GLUE_RESCAN_TYPES_OF_CHANGE: tuple[str, ...] = (
    "CreateTable",
    "DeleteTable",
    "BatchDeleteTable",
    "UpdateTable",
    "CreateDatabase",
    "DeleteDatabase",
)

_events = None


def _get_events():
    global _events
    if _events is None:
        _events = boto3.client("events", region_name=_AWS_REGION)
    return _events


def _event_rule_name(source_id: str) -> str:
    """Deterministic EventBridge rule name for a source (<=64 chars)."""
    return f"{_GLUE_EVENT_RULE_PREFIX}-{source_id}"[:64]


def _event_config_ready() -> bool:
    return bool(_GLUE_EVENT_QUEUE_ARN and _GLUE_EVENT_RULE_PREFIX)


def _glue_database_name(item: dict[str, Any]) -> str | None:
    """Resolve the Glue database name from a source record's stored config."""
    return _glue_config(item).get("databaseName") or None


def _glue_config(item: dict[str, Any]) -> dict[str, Any]:
    """The source's Glue configuration, whichever key and shape it is stored under."""
    for key in ("configuration", "glueConfiguration"):
        raw = item.get(key)
        if not raw:
            continue
        cfg = raw
        if isinstance(raw, str):
            try:
                cfg = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                continue
        if isinstance(cfg, dict) and cfg.get("databaseName"):
            return cfg
    return {}


def _own_account_id() -> str:
    """This deployment's account, taken from an injected ARN to avoid an STS call."""
    for arn in (_GLUE_EVENT_QUEUE_ARN, _RESCAN_TARGET_ARN):
        parts = (arn or "").split(":")
        if len(parts) > 4 and parts[4]:
            return parts[4]
    return ""


def _event_rescan_scope_error(item: dict[str, Any]) -> str | None:
    """Reject a Glue catalog this deployment's event bus cannot observe.

    Glue publishes catalog changes to the default bus in its own account and
    region, and the rule is created on ours, so a remote catalog silently never
    delivers while the API reports success.
    """
    cfg = _glue_config(item)
    region = str(cfg.get("region") or "").strip()
    if region and region != _AWS_REGION:
        return f"the Glue catalog must be in {_AWS_REGION}; this source uses {region}"
    if cfg.get("crossAccountRoleArn"):
        return "cross-account Glue catalogs are not supported"
    catalog_account = str(cfg.get("catalogId") or "").split(":")[0].strip()
    own = _own_account_id()
    if catalog_account and own and catalog_account != own:
        return f"the Glue catalog must be in account {own}; this source uses {catalog_account}"
    return None


def _enable_event_rule(namespace_id: str, source_id: str, database_name: str) -> None:
    """Create/update the EventBridge rule that routes Glue changes to the queue."""
    events = _get_events()
    name = _event_rule_name(source_id)
    pattern = json.dumps(
        {
            "source": ["aws.glue"],
            "detail-type": [
                "Glue Data Catalog Database State Change",
                "Glue Data Catalog Table State Change",
            ],
            "detail": {
                "databaseName": [database_name],
                "typeOfChange": list(_GLUE_RESCAN_TYPES_OF_CHANGE),
            },
        }
    )
    events.put_rule(
        Name=name,
        EventPattern=pattern,
        State="ENABLED",
        Description=f"Event-driven rescan for source {source_id}",
    )
    events.put_targets(
        Rule=name,
        Targets=[
            {
                "Id": "glue-event-queue",
                "Arn": _GLUE_EVENT_QUEUE_ARN,
                # Constant payload: the consumer only needs to know which source
                # to rescan, not the Glue event detail.
                "InputTransformer": {
                    "InputPathsMap": {},
                    "InputTemplate": json.dumps(
                        {"namespaceId": namespace_id, "sourceId": source_id, "trigger": "EVENT"}
                    ),
                },
            }
        ],
    )


def _disable_event_rule(source_id: str) -> bool:
    """Delete a source's Glue-event rule and its target.

    Returns True when the rule is gone (deleted, already absent, or event
    rescans not configured) and False when either call failed and the rule may
    still route events to the queue. Never raises, so cleanup callers can treat
    it as best-effort; the disable route reads the result instead.
    """
    if not _GLUE_EVENT_RULE_PREFIX:
        return True
    events = _get_events()
    name = _event_rule_name(source_id)
    try:
        resp = events.remove_targets(Rule=name, Ids=["glue-event-queue"])
    except BotoCoreError:
        logger.warning("event_rule_target_remove_failed", source_id=source_id, exc_info=True)
        return False
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            logger.warning("event_rule_target_remove_failed", source_id=source_id, exc_info=True)
            return False
    else:
        # RemoveTargets reports per-target failures in the body, not as an error.
        if isinstance(resp, dict) and resp.get("FailedEntryCount"):
            logger.warning(
                "event_rule_target_remove_failed",
                source_id=source_id,
                failed_entries=resp.get("FailedEntries"),
            )
            return False
    try:
        events.delete_rule(Name=name)
    except BotoCoreError:
        logger.warning("event_rule_delete_failed", source_id=source_id, exc_info=True)
        return False
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            logger.warning("event_rule_delete_failed", source_id=source_id, exc_info=True)
            return False
    return True


def _handle_put_event_rescan(event: dict[str, Any], namespace_id: str, source_id: str) -> dict[str, Any]:
    """PUT /namespaces/{namespaceId}/sources/{sourceId}/event-rescan.

    Enable/disable event-driven rescans for a Glue source. enabled=true creates
    an EventBridge rule matching the source's Glue Data Catalog changes;
    enabled=false removes it. The config is persisted on the source record.
    """
    try:
        raw: dict[str, Any] = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"error": "Invalid JSON body"})

    enabled = bool(raw.get("enabled"))

    try:
        item = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    except ClientError:
        logger.exception("ddb_get_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})
    if not item:
        return api_response(404, {"error": f"Source '{source_id}' not found"})
    if item.get("sourceType") != SourceType.DATABASE:
        return api_response(400, {"error": "Event-driven rescans are only supported for DATABASE sources"})
    if item.get("sourceSubType") != SourceSubType.GLUE_DATABASE:
        # JDBC engines have no upstream change-event feed.
        return api_response(400, {"error": "Event-driven rescans are only supported for Glue Data Catalog sources"})
    if item.get("status") in _DYING_STATUSES:
        return _being_deleted(source_id)

    if enabled:
        if not _event_config_ready():
            logger.error("event_rescan_not_configured", source_id=source_id)
            return api_response(500, {"error": "Event-driven rescans are not configured"})
        scope_error = _event_rescan_scope_error(item)
        if scope_error:
            return api_response(400, {"error": f"Event-driven rescans unavailable: {scope_error}"})
        database_name = _glue_database_name(item)
        if not database_name:
            return api_response(500, {"error": "Could not resolve the source's Glue database name"})
        try:
            _enable_event_rule(namespace_id, source_id, database_name)
        except ClientError:
            logger.exception("event_rule_upsert_failed", source_id=source_id)
            return api_response(500, {"error": "Failed to configure event-driven rescans"})
        config: dict[str, Any] = {"enabled": True}
    else:
        # A rule that survived a failed delete keeps routing Glue changes to
        # the queue, so recording OFF would be untrue. Leave the record as it
        # was and let the caller retry.
        if not _disable_event_rule(source_id):
            return api_response(500, {"error": "Failed to remove event-driven rescans"})
        config = {"enabled": False}

    failed = _write_trigger_record(namespace_id, source_id, "eventRescan", config, _disable_event_rule)
    if failed:
        return failed
    return api_response(200, {"sourceId": source_id, "eventRescan": config})


def _validate_configuration_blob(config_key: str, blob: Any) -> dict[str, Any] | None:
    """Validate a configuration blob against its Smithy model.

    Returns an error response, or ``None`` when the blob is valid. Validating here
    rather than trusting the caller is what keeps a stored blob loadable by the GET
    path, which reconstructs it through the same model.
    """
    # `databricksSqlWarehouseConfiguration` is absent deliberately — see
    # `config_key_for_sub_type` in `_handle_update_metadata`, where the 400 comes from.
    models: dict[str, type[BaseModel]] = {
        "glueConfiguration": GlueConfiguration,
        "jdbcConfiguration": JdbcConfiguration,
        "customConnectorConfiguration": CustomConnectorConfiguration,
        "sparqlConfiguration": SparqlConfiguration,
    }
    model = models.get(config_key)
    if model is None:
        # Reachable only for a legacy row with no sourceSubType, where the caller's key is
        # taken as authoritative. A 400 rather than a KeyError.
        return api_response(400, {"error": f"Configuration updates are not supported for '{config_key}'."})
    try:
        model.model_validate(blob)
    except PydanticValidationError as exc:
        return api_response(400, {"error": f"Invalid {config_key}: {exc.errors()[0]['msg']}"})
    return None


def _apply_custom_connector_configuration_update(
    item: dict[str, Any],
    new_config: dict[str, Any],
    update_fields: dict[str, Any],
) -> dict[str, Any] | None:
    """Guard and extend a ``customConnectorConfiguration`` update.

    The connector Lambda ARNs and ``databaseName`` cannot change, and a change is
    rejected:

    * The ARNs are baked into the Athena data catalog's ``Parameters`` at create
      and nothing re-registers it, so a new ARN would be reported on reads while
      the catalog still invoked the old Lambda.
    * Serve prefers ``discoveredSchemas[0]`` over ``athenaDatabase``, and the
      stored tables and ontology describe the old database, so retargeting
      would leave the source describing something it no longer points at.

    An update echoing the stored value is allowed, so a client may PUT the whole
    configuration back to edit another field.

    Returns an error response, or ``None`` when the update may proceed.
    """
    try:
        stored = json.loads(item.get("configuration") or "{}")
    except (json.JSONDecodeError, TypeError):
        stored = {}

    for field in ("connectorFunctionArn",):
        stored_arn = stored.get(field) or None
        new_arn = new_config.get(field) or None
        if stored_arn != new_arn:
            return api_response(
                400,
                {
                    "error": (
                        f"customConnectorConfiguration.{field} cannot be changed after creation: the connector "
                        f"Lambda is bound into the registered Athena data catalog, which this update does not "
                        f"re-register. Delete the source and create it again with the new ARN."
                    )
                },
            )

    # Compare against the blob as well as the top-level attribute: a source created
    # before athenaDatabase was mirrored, or one whose mirror write was lost, would
    # otherwise read as "changed" for an unchanged value and reject a valid edit.
    stored_database = stored.get("databaseName") or item.get("athenaDatabase") or None
    new_database = new_config.get("databaseName") or None
    if new_database and stored_database and new_database != stored_database:
        return api_response(
            400,
            {
                "error": (
                    "customConnectorConfiguration.databaseName cannot be changed after creation: the discovered "
                    "tables, their approved metadata and the induced ontology all describe the current database, "
                    "and this update does not re-discover them. Delete the source and create it again against "
                    f"{new_database!r}."
                )
            },
        )
    # Still mirror the value when the attribute is absent, so a source whose
    # athenaDatabase was never written gets one without changing where it points.
    if new_database and not item.get("athenaDatabase"):
        update_fields["athenaDatabase"] = new_database
    return None


def _apply_glue_configuration_update(
    item: dict[str, Any],
    new_config: dict[str, Any],
) -> dict[str, Any] | None:
    """Guard a ``glueConfiguration`` update: the target database is not re-bindable.

    ``catalogId`` and ``databaseName`` are what source-create checked the caller's
    namespace against, and discovery reads the stored blob on the next scan.
    Accepting a change would let a steward repoint a source at a database their
    namespace does not own. Delete and re-create re-runs the ownership check.

    Only a CHANGE is rejected; echoing the stored value is allowed, so a client can
    PUT the whole configuration back to edit another member of it.

    Returns an error response, or ``None`` when the update may proceed.
    """
    try:
        stored = json.loads(item.get("configuration") or "{}")
    except (json.JSONDecodeError, TypeError):
        stored = {}

    # databaseName is mirrored to the top-level athenaDatabase at create, so fall
    # back to it: a row whose blob predates a field, or whose mirror write was
    # lost, must not read as "changed" for an unchanged value.
    for field, stored_value in (
        ("catalogId", stored.get("catalogId") or None),
        ("databaseName", stored.get("databaseName") or item.get("athenaDatabase") or None),
    ):
        new_value = new_config.get(field) or None
        if new_value and stored_value and new_value != stored_value:
            return api_response(
                400,
                {
                    "error": (
                        f"glueConfiguration.{field} cannot be changed after creation: the source's namespace was "
                        f"authorized against the current catalog and database, and the discovered tables, their "
                        f"approved metadata and the induced ontology all describe them. Delete the source and "
                        f"create it again against the new target."
                    )
                },
            )
    return None


def _update_sparql_policy(
    item: dict[str, Any],
    requested: dict[str, Any],
    update_fields: dict[str, Any],
    namespace_id: str,
    source_id: str,
) -> dict[str, Any] | None:
    """Edit policy without moving a bound source to a different connection or graph."""
    try:
        config = _parse_sparql_source_configuration(requested)
        previous = parse_sparql_configuration(item.get("configuration"))
    except SparqlConfigurationError as exc:
        return api_response(400, {"error": f"Invalid sparqlConfiguration: {exc}"})

    def connection(value: SparqlSourceConfig) -> tuple[Any, ...]:
        return (
            value.store,
            value.query_url,
            value.signing_region(_AWS_REGION),
            value.auth_mode,
            value.credential_secret_arn,
            value.data_named_graph,
        )

    if connection(config) != connection(previous):
        return api_response(
            400,
            {"error": "RDF_SPARQL connection fields and dataNamedGraph cannot change; register a new source."},
        )
    if (config.allowed_predicates, config.predicate_policy) == (
        previous.allowed_predicates,
        previous.predicate_policy,
    ):
        # Keep the original connection representation; a semantic echo needs no verify.
        if update_fields:
            return None
        return api_response(
            200,
            {"sourceId": source_id, "status": item["status"], "updatedAt": iso_to_epoch(item.get("updatedAt"))},
        )
    current_status = item.get("status", "")
    if current_status not in (SourceStatus.APPROVED, SourceStatus.SCAN_FAILED):
        return api_response(409, {"error": f"Source '{source_id}' is already being verified."})

    # Imported here because sources_handler dispatches into this module.
    from .sources_handler import GraphPolicyUpdate, _reverify_graph_source

    response = _reverify_graph_source(
        namespace_id,
        source_id,
        current_status,
        ScanTrigger.MANUAL,
        _now_iso(),
        policy_update=GraphPolicyUpdate(
            previous=item,
            fields={**update_fields, "configuration": json.dumps(config.to_record())},
        ),
    )
    if response["statusCode"] != 202:
        return response
    updated = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    return api_response(
        200,
        {
            "sourceId": source_id,
            "status": (updated or item).get("status"),
            "updatedAt": iso_to_epoch((updated or item).get("updatedAt")),
        },
    )


def _handle_update_metadata(event: dict[str, Any], namespace_id: str, source_id: str) -> dict[str, Any]:
    """PUT /namespaces/{namespaceId}/sources/{sourceId}/metadata.

    Updates mutable fields on a DATABASE source: name, configuration,
    metadataEnrichmentEnabled.
    """
    try:
        body: dict[str, Any] = json.loads(event.get("body") or "{}")
    except (json.JSONDecodeError, TypeError):
        return api_response(400, {"error": "Invalid JSON body"})

    if not body:
        return api_response(400, {"error": "Request body must not be empty"})

    try:
        item = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    except ClientError:
        logger.exception("ddb_get_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})

    if not item:
        return api_response(404, {"error": f"Source '{source_id}' not found"})

    if item.get("sourceType") != SourceType.DATABASE:
        return api_response(400, {"error": "Metadata update is only supported for DATABASE sources"})

    update_fields: dict[str, Any] = {}

    if "name" in body and body["name"] is not None:
        name = str(body["name"]).strip()
        if not name:
            return api_response(400, {"error": "name must not be blank"})
        update_fields["name"] = name

    if "metadataEnrichmentEnabled" in body and body["metadataEnrichmentEnabled"] is not None:
        update_fields["metadataEnrichmentEnabled"] = bool(body["metadataEnrichmentEnabled"])

    # The stored `configuration` blob is untyped, so an update must write the
    # shape the row's own sub-type declares, or GET 500s on the mismatch.
    #
    # DATABRICKS_SQL_WAREHOUSE is absent on purpose (400): its connection facts
    # also live in the connector's SSM parameter, so an update that does not
    # write both could leave the two disagreeing.
    config_key_for_sub_type = {
        SourceSubType.GLUE_DATABASE.value: "glueConfiguration",
        SourceSubType.JDBC_DATABASE.value: "jdbcConfiguration",
        SourceSubType.CUSTOM_CONNECTOR.value: "customConnectorConfiguration",
        SourceSubType.RDF_SPARQL.value: "sparqlConfiguration",
    }
    # ALL the create-input members, not just the mapped ones: a body carrying an unmapped
    # member would otherwise fall through this block and return 200 while changing nothing.
    supplied_config_keys = [
        k for k in _CONFIG_MEMBERS if body.get(k) or (k == "sparqlConfiguration" and body.get(k) is not None)
    ]
    if len(supplied_config_keys) > 1:
        return api_response(
            400,
            {"error": f"Cannot update more than one configuration at a time: {', '.join(supplied_config_keys)}"},
        )
    if supplied_config_keys:
        supplied_key = supplied_config_keys[0]
        stored_sub_type = item.get("sourceSubType", "")
        expected_key = config_key_for_sub_type.get(stored_sub_type)
        if expected_key is None and stored_sub_type:
            # Recognised-but-unmapped, or an unknown value: there is no shape to
            # check against, and guessing would be how the blob and the sub-type
            # come apart.
            return api_response(
                400,
                {"error": f"Configuration update is not supported for sub-type '{stored_sub_type}'"},
            )
        if expected_key is None:
            # No sub-type at all — a legacy row. It already fails GET validation on
            # that member alone, so refusing the update here would only remove a
            # way to work with it. Accept whatever was supplied, as before.
            logger.warning("update_configuration_without_sub_type", source_id=source_id, config_key=supplied_key)
            expected_key = supplied_key
        if supplied_key != expected_key:
            return api_response(
                400,
                {
                    "error": (
                        f"This source is a {item['sourceSubType']} source, so its configuration must be "
                        f"supplied as '{expected_key}', not '{supplied_key}'."
                    )
                },
            )
        error = _validate_configuration_blob(supplied_key, body[supplied_key])
        if error:
            return error
        if supplied_key == "sparqlConfiguration":
            response = _update_sparql_policy(item, body[supplied_key], update_fields, namespace_id, source_id)
            if response is not None:
                return response
            # An unchanged policy may accompany a name/enrichment edit below.
        # Re-run the namespace binding on an update, so a JDBC source's
        # credentialSecretArn cannot be repointed at a secret bound to a
        # different namespace after creation (the create-time check alone would
        # leave this path open).
        if supplied_key == "jdbcConfiguration":
            error = _validate_credential_secret_binding(
                JdbcConfiguration.model_validate(body[supplied_key]), namespace_id
            )
            if error:
                return error
            # The binding above proves the secret still lists this namespace. It
            # says nothing about where the credentials get sent, which is what
            # this guards.
            error = _apply_jdbc_configuration_update(item, body[supplied_key])
            if error:
                return error
            # The comparison above skips a value that is empty on either side, so a
            # secret this source gains or drops is checked against the namespace's bindings.
            error = _guard_jdbc_secret_change(
                item, JdbcConfiguration.model_validate(body[supplied_key]), namespace_id, source_id
            )
            if error:
                return error
        if supplied_key == "customConnectorConfiguration":
            error = _apply_custom_connector_configuration_update(item, body[supplied_key], update_fields)
            if error:
                return error
        if supplied_key == "glueConfiguration":
            error = _apply_glue_configuration_update(item, body[supplied_key])
            if error:
                return error
        if supplied_key != "sparqlConfiguration":
            update_fields["configuration"] = json.dumps(
                _strip_external_id(body[supplied_key], item.get("configuration"))
            )

    if not update_fields:
        return api_response(400, {"error": "No updatable fields provided"})

    try:
        _get_dao().update(
            {"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"},
            update_fields,
            condition="attribute_exists(PK)",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            logger.info("update_metadata_source_gone", source_id=source_id)
            return api_response(404, {"error": f"Source '{source_id}' not found"})
        logger.exception("ddb_update_failed", source_id=source_id)
        return api_response(500, {"error": "Internal server error"})

    updated = _get_dao().get({"PK": f"NS#{namespace_id}", "SK": f"SRC#{source_id}"})
    return api_response(
        200,
        {
            "sourceId": source_id,
            "status": (updated or item).get("status"),
            "updatedAt": iso_to_epoch((updated or item).get("updatedAt")),
        },
    )
