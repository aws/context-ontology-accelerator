# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Validate Metric Lambda handler.

POST /namespaces/{namespaceId}/metrics/validate → 200 OK

Runs all validation checks (1-6) against a metric definition supplied in the
request body, without persisting it ("validate before create"). Returns
the complete validation report. This mirrors the SQL, source approval, and
source-table gates that run implicitly on create (POST /metrics) and update
(PUT /metrics/{name}).
"""

from __future__ import annotations

import contextlib
import os
from typing import Any

import structlog
from coa_common.definition_refusal import DefinitionRefused
from coa_common.logging import setup_logging
from coa_common.response import api_response, get_caller_identity
from coa_control_plane_server.models.validate_metric_request_content import (
    ValidateMetricRequestContent,
)

from coa_metrics import metric_grant
from coa_metrics.api.contract import check_metric_label, normalize_label_member
from coa_metrics.api.create_metric import (
    EXPRESSION_IGNORED,
    exact_fragment_error,
    fragment_wins,
    parse_json_body,
    require_expression_or_fragment,
    unread_number_notes,
    validate_request,
    validator_body,
)
from coa_metrics.api.definition_refusals import refusal_response
from coa_metrics.api.fragment_mapping import fragment_from_request
from coa_metrics.data_grant import visible_lookup
from coa_metrics.data_source_lookup_factory import build_data_source_lookup
from coa_metrics.lookups import DataSourceLookup, NeptuneOntologyLookup
from coa_metrics.source_status import (
    SourceValidationUnavailableError,
    build_validation_lookup,
    check_source_approved,
    check_source_table_exists,
)
from coa_metrics.validator import ValidationResult, validate_metric

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)


# Per-namespace cache: the SMUS-backed lookup is namespace-scoped.
_data_source_lookups: dict[str, DataSourceLookup | None] = {}
_ontology_lookup: NeptuneOntologyLookup | None = None


def _get_data_source_lookup(namespace: str) -> DataSourceLookup | None:
    """Get or build the data source lookup for a namespace.

    Returns None when SMUS catalog access is not configured or the namespace
    has no DataZone project — metadata checks (2-5) are then skipped.
    """
    if namespace not in _data_source_lookups:
        try:
            _data_source_lookups[namespace] = build_data_source_lookup(namespace)
        except Exception as exc:
            logger.warning("data_source_lookup_init_failed", namespace=namespace, error=str(exc))
            _data_source_lookups[namespace] = None
    return _data_source_lookups[namespace]


def _get_ontology_lookup() -> NeptuneOntologyLookup | None:
    """Get or create the ontology lookup. Returns None if Neptune is unavailable."""
    global _ontology_lookup  # noqa: PLW0603
    if _ontology_lookup is None:
        try:
            _ontology_lookup = NeptuneOntologyLookup()
        except Exception as exc:
            logger.warning("ontology_lookup_init_failed", error=str(exc))
            return None
    return _ontology_lookup


# ── Handler ─────────────────────────────────────────────────────────────


def _unread_numbers(fragment: Any) -> list[dict[str, str]]:
    """Create's warning for each NUMBER value the compilers can't read; none for a fragment the checks below refuse."""
    with contextlib.suppress(ValueError, KeyError, TypeError):
        return unread_number_notes(fragment_from_request(fragment) if fragment else None)
    return []


@metric_grant.guarded("ValidateMetric")
def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """API Gateway proxy-integration Lambda handler for POST /namespaces/{ns}/metrics/validate."""
    namespace = (event.get("pathParameters") or {}).get("namespaceId", "")
    caller = get_caller_identity(event)
    logger.info("validate_metric", namespace=namespace, caller=caller)

    if not namespace:
        return api_response(400, {"message": "namespace is required"})

    body, rejection = parse_json_body(event)
    if rejection is not None:
        return rejection

    exact_error = exact_fragment_error(event.get("body"))
    if exact_error:
        return refusal_response(exact_error)

    # Validate request structure via Smithy-generated Pydantic model. The label
    # is NFC-normalized first, exactly as create/update do, so the dry run and
    # the real save count its length the same way.
    normalize_label_member(body)
    request = validate_request(body, ValidateMetricRequestContent)
    if not isinstance(request, ValidateMetricRequestContent):
        return request
    request, ignored = fragment_wins(request)
    notes = [EXPRESSION_IGNORED] if ignored else []  # the fragment wins, as create keeps it
    notes += _unread_numbers(request.fragment)

    # Both `expression` and `fragment` are optional in the model, so "neither"/"both"
    # passes schema validation — reject it as a malformed request, exactly as create does.
    try:
        require_expression_or_fragment(request.expression, request.fragment)  # refused as create refuses it
    except DefinitionRefused as refused:
        return refusal_response(refused)

    # The label's Unicode rules are a value check like the others: an ERROR
    # finding here predicts the 400 create/update return for the same input.
    label_error = check_metric_label(request.label)
    label_findings = [{"field": "label", "message": label_error, "severity": "ERROR"}] if label_error else []
    notes = label_findings + notes

    metric_body = {"name": request.name, "description": request.description, **validator_body(request)}

    deterministic = _deterministic_sql_check(metric_body, namespace, notes)
    if not isinstance(deterministic, ValidationResult):
        return deterministic

    # The caller's table and column grant scopes what the report says of the catalog (DATA_SURFACES).
    profile = metric_grant.for_caller(event, namespace, "ValidateMetric").data_profile
    source_findings, rejection = _source_findings(namespace, request, profile)
    if rejection is not None:
        if label_findings:
            # Create/update reject a bad label with a 400 before they reach the
            # source gate, so the outage does not change their verdict. Report
            # the label here too rather than a "try again later" 503.
            return api_response(200, {"warnings": notes + _report_findings(deterministic)})
        return rejection

    try:
        result = validate_metric(
            metric_body=metric_body,
            data_sources_lookup=visible_lookup(_get_data_source_lookup(namespace), profile),
            ontology_lookup=_get_ontology_lookup(),
            namespace=namespace,
        )
    except Exception as exc:
        logger.exception("validation_failed", error=str(exc))
        return api_response(500, {"message": "Internal error during validation"})

    # Blocking findings surface as ERROR so a "validate before create" call
    # predicts write acceptance: SQL syntax/shape matches the persistence gate,
    # and a provably absent declared sourceTable matches the dedicated source
    # gate. Advisory metadata and ontology findings stay INFO.
    return api_response(200, {"warnings": notes + source_findings + _report_findings(result)})


# ── Stages ──────────────────────────────────────────────────────────────


def _deterministic_sql_check(
    metric_body: dict[str, Any], namespace: str, notes: list[dict[str, Any]]
) -> dict[str, Any] | ValidationResult:
    """The 200 report when the pure SQL contract already fails (500 if the validator raises), else its clean result.

    Deterministic SQL findings take precedence over source-catalog outages,
    matching create/update, which reject SQL before performing external
    source validation. Running without lookups exercises only the pure SQL
    contract (plus explicit "not verified" advisories); if SQL already fails,
    return that actionable 200 report without replacing it with an unrelated
    503 from the source gate.
    """
    try:
        deterministic_result = validate_metric(
            metric_body=metric_body,
            data_sources_lookup=None,
            ontology_lookup=None,
            namespace=namespace,
        )
    except Exception as exc:
        logger.exception("validation_failed", error=str(exc))
        return api_response(500, {"message": "Internal error during validation"})

    if deterministic_result.errors:
        return api_response(200, {"warnings": notes + _report_findings(deterministic_result)})
    return deterministic_result


def _source_findings(
    namespace: str, request: ValidateMetricRequestContent, profile: dict[str, Any] | None
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """The source gate's ERROR findings, or the 503 response when the gate cannot run.

    Uses the same source acceptance gates as create/update so validate-before-
    create predicts the write verdict. Ordinary validation failures stay findings
    in the 200 report so callers receive the complete report; an operational
    inability to perform the gate remains a 503, matching the write endpoints.
    """
    try:
        source_error = check_source_approved(namespace, request.data_source_id)
        source_field = "dataSourceId"
        if source_error is None:
            scoped = (
                {"data_source_lookup": visible_lookup(build_validation_lookup(namespace), profile)} if profile else {}
            )
            source_error = check_source_table_exists(namespace, request.data_source_id, request.source_table, **scoped)
            source_field = "sourceTable"
    except SourceValidationUnavailableError as exc:
        logger.error("source_validation_unavailable", namespace=namespace, error=str(exc))
        return [], api_response(503, {"message": "Data source validation is unavailable — try again later"})

    return ([{"field": source_field, "message": source_error, "severity": "ERROR"}] if source_error else []), None


def _report_findings(result: ValidationResult) -> list[dict[str, Any]]:
    """The validation result as report findings: errors as ERROR, then warnings as INFO."""
    return [
        {"field": err.get("check", "sql_syntax"), "message": err["message"], "severity": "ERROR"}
        for err in result.errors
    ] + [
        {"field": warn.get("check", "validation"), "message": warn["message"], "severity": "INFO"}
        for warn in result.warnings
    ]
